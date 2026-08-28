# CLAUDE.md — binance-grid-bot

Documento de arquitectura para una futura sesión de Claude (o de Miguel) que
quiera **entender el bot y añadirle funciones**. El README es la guía de uso;
esto es el "cómo está hecho y por qué".

---

## 1. Qué es y filosofía de diseño

Bot de **grid trading** para **Binance Spot**, capital objetivo ~180 USDT,
pensado para correr un año en **GitHub Actions (cron cada 15 min)** con
reinversión (compounding).

Cuatro principios que hay que respetar al tocar el código:

1. **Determinista y auditable.** Reglas fijas, sin discrecionalidad ni ML. Cada
   decisión se registra (logging + `state/history.jsonl`). Dado el mismo estado
   del exchange y la misma config, el bot hace lo mismo.
2. **El exchange es la fuente de verdad.** El estado del grid (qué órdenes hay,
   en qué nivel) se **reconstruye leyendo las órdenes abiertas de Binance**, no
   de un fichero. `state.json` solo guarda lo que NO se puede derivar (equity
   inicial/máximo, comisiones acumuladas, flag de parada, timestamps).
3. **Apto para cron poco frecuente sobre runner efímero.** Las órdenes límite
   quedan **residentes en Binance**. Que GitHub retrase o se salte una ejecución
   no rompe nada: solo retrasa la reacción de los frenos. Nada de procesos
   long-running, websockets ni estado en RAM entre ejecuciones.
4. **Seguridad primero.** API key solo-spot y sin retiros. Circuit breakers que
   ante la duda **paran y avisan**. Reanudar es siempre manual (`init_grid`).

---

## 2. Mapa del repo

```
bot/
  config.py        Carga config.yaml + .env, valida con pydantic. Expone Config.grid_id.
  logging_setup.py Logger raíz con formato estructurado. setup_logging() es idempotente.
  exchange.py      Envoltura de ccxt.binance. Reintentos (tenacity) SOLO en errores de red.
                   Respeta dry_run en los métodos de escritura. Exchange.public() = sin claves.
  grid.py          MATEMÁTICA PURA. Sin I/O. 100% testeable. Aquí vive el algoritmo.
  risk.py          Circuit breakers. Función pura evaluate() -> RiskDecision.
  strategy.py      reconcile(): lleva las órdenes vivas al estado deseado.
  state.py         BotState (dataclass) + load/save atómico + history.jsonl append-only.
  accounting.py    Resume trades nuevos (nº fills, comisiones aprox en quote) para informes.
  notify.py        Telegram. NUNCA lanza excepción hacia arriba.
  main.py          run_tick(): UNA pasada del cron. Orquesta todo lo anterior.

scripts/
  check.py         Solo lectura: valida claves, muestra saldo/precio/órdenes/PnL y fee-check.
  suggest_grid.py  Sugerencia de rango desde volatilidad histórica (percentile/minmax/atr).
  init_grid.py     Inicializa/reinicia: fee-check, cancela todo, compra inventario base,
                   escribe estado nuevo, coloca el grid. Requiere --yes.
  backtest.py      Backtest aproximado sobre OHLCV. Fills optimistas (documentado).
  panic_close.py   Cancela todo, (opcional) vende base a USDT, marca PARADO.

tests/             pytest. test_grid, test_risk, test_strategy (con FakeExchange), test_main_helpers.
.github/workflows/
  grid-bot.yml     Cron */15. Recupera/guarda estado en la rama 'bot-state'. Input manual: tick|panic.
  tests.yml        pytest en cada push/PR.
```

---

## 3. Flujo de una ejecución (`bot/main.py::run_tick`)

```
1.  load_config()                      config.yaml + .env -> Config (pydantic)
2.  load_state(state_dir)              state.json -> BotState (o defaults)
3.  if state.halted: log + return 0    parada persistente; solo init_grid la levanta
4.  Exchange(...)                      ccxt.binance, load_markets (solo spot, sin sapi)
5.  market_info(symbol)                min_notional, precisiones, fees
6.  coherencia grid_id:
      - sin grid_id           -> return 2 (hay que ejecutar init_grid)
      - grid_id != cfg.grid_id -> return 2 (cambiaste config.yaml; re-init)
7.  equity_quote(symbol)               -> (equity_total_en_quote, price, balances)
8.  risk.evaluate(...)                 -> RiskDecision(action, reason, new_peak_equity, flatten)
      state.peak_equity = decision.new_peak_equity
      if halt:
        cancel_all()
        if decision.flatten and cfg.risk.flatten_on_downside_halt: market_sell_base(free_base)
        state.mark_halted(reason); save_state(); notify(); return 3
9.  _apply_compounding(...)            si toca (cada compounding.every_days):
      target = order_value_inicial * (equity / start_equity)
      clamp ±max_step_pct, suelo = min_notional * 1.5
      -> order_value vigente; state.order_value_quote = order_value
10. strategy.reconcile(...)            coloca/cancela hasta el estado deseado (ver §4)
11. accounting.summarize_new_trades()  cuenta fills nuevos y comisiones desde state.last_trade_ts
12. state.touch_run(); save_state()    UNA escritura (history.jsonl gana una línea)
13. notify si: hubo cambios | hubo fills | toca heartbeat (runtime.heartbeat_hours)
14. return 0
```

Códigos de salida: `0` ok · `1` error inesperado · `2` config incoherente / sin
init · `3` freno disparado (bot queda PARADO). El workflow no distingue, pero son
útiles al ejecutar a mano y para alertas.

---

## 4. El algoritmo del grid

### 4.1 Niveles (`grid.build_levels`)

`n_levels` líneas de precio entre `lower` y `upper`. Por defecto **geométrico**
(separación porcentual constante — correcto en cripto, donde los movimientos son
multiplicativos): `ratio = (upper/lower) ** (1/(n_levels-1))`.

### 4.2 Órdenes deseadas (`grid.desired_orders`)

Dado el precio actual `P`:
- líneas con `price <= P*(1-dead_band_pct)` -> **compra** límite
- líneas con `price >= P*(1+dead_band_pct)` -> **venta** límite
- la **zona muerta** alrededor de `P` evita colocar órdenes que se ejecutarían
  al instante como taker (sin capturar el escalón).
- se ordena por cercanía a `P` y se recorta a `max_orders_per_side` por lado
  (limita riesgo y nº de llamadas API).
- `amount = order_value_quote / price` (cada orden vale ~lo mismo en quote).

### 4.3 Reconciliación (`strategy.reconcile`) — el corazón

**No hay máquina de estados de "si se llenó X entonces coloca Y".** En su lugar:

1. `want` = `desired_orders(...)` (lo que el grid quiere ahora mismo).
2. `have` = `exchange.grid_orders(symbol, grid_id)` (órdenes abiertas nuestras,
   identificadas por `clientOrderId`).
3. **Cancelar** las de `have` que no están en `want` o están descolocadas
   (precio distinto > `_PRICE_TOL`). El saldo liberado se añade al presupuesto.
4. **Colocar** las de `want` que faltan, más cercanas a `P` primero, sujeto a:
   - `notional >= min_notional` y `amount >= min_amount`
   - compras: bloqueadas si `base_value/equity >= max_position_pct`; si no,
     limitadas por `budget_quote`
   - ventas: limitadas por `budget_base`

**Por qué esto ES grid trading:** cuando una compra en el nivel `L` se ejecuta,
`P` baja hacia `L`. En la siguiente pasada, `desired_orders` quiere una compra
en `L` (línea justo por debajo de `P`) y una **venta en `L+1`** (línea justo por
encima). Tienes más base (acabas de comprar) para colocar esa venta, y si hay
quote rearmas la compra. La diferencia `precio(L+1) - precio(L)` menos
comisiones es el beneficio de la celda. El "compounding" aumenta
`order_value_quote` conforme crece el equity, así que las celdas nuevas mueven
más capital.

`ReconcileResult` devuelve `placed_buys/placed_sells/canceled/skipped/errors` y
`.changed` / `.summary()` para logs y notificaciones.

### 4.4 Identidad de las órdenes

- `Config.grid_id` = `sha1(symbol|lower|upper|n_levels|spacing)[:6]`. Cambiar
  cualquiera de esos campos cambia el `grid_id` y `main.py` **se niega a operar**
  hasta re-`init_grid` (evita mezclar geometrías).
- `client_order_id(grid_id, level, side)` -> `g<grid_id>L<NN><B|S>` (<=36 chars,
  charset válido en Binance). `parse_client_order_id` es el inverso y **descarta
  órdenes de otro grid o ajenas** (colocadas a mano en la web, otros bots…): el
  bot nunca las toca.

---

## 5. Estado (`bot/state.py`)

`state.json` (una sola instancia, `STATE_DIR`, por defecto `./state`):

| Campo | Para qué |
|---|---|
| `grid_id` | geometría activa; se compara con `cfg.grid_id` |
| `halted`, `halt_reason` | parada persistente; solo `init_grid` la limpia |
| `start_equity` | base del compounding y del % de PnL |
| `peak_equity` | para el freno de drawdown |
| `order_value_quote` | valor por orden vigente (crece/baja con compounding) |
| `cum_fees_quote`, `fills_total` | informes |
| `last_trade_ts` | cursor para `fetch_my_trades` (evita recontar) |
| `last_run_iso`, `last_resize_iso`, `last_heartbeat_iso`, `runs` | cadencias |

`history.jsonl`: una línea por `save_state()` = **rastro de auditoría**. En CI
vive en la rama `bot-state`; en local en `./state/` (gitignored).

Si `state.json` se pierde: `init_grid` lo regenera. Las órdenes del grid se
recuperan solas por `clientOrderId`; solo se pierden `peak_equity` y contadores.

---

## 6. Circuit breakers (`bot/risk.py`)

`evaluate()` devuelve `halt` si **cualquiera**:

| Motivo | `flatten` | Config |
|---|---|---|
| equity < suelo | sí | `risk.min_equity_quote` (150) |
| drawdown desde peak > máx | sí | `risk.max_drawdown_pct` (12) |
| precio < `lower*(1-buffer)` | sí | `risk.price_band_buffer_pct` (0.02) |
| precio > `upper*(1+buffer)` | **no** (ya estás en USDT) | idem |

`flatten=True` + `risk.flatten_on_downside_halt` -> `main.py` hace
`market_sell_base(free_base)` tras cancelar todo. Además, `sizing.max_position_pct`
(0.70) frena las compras cuando la exposición a base es alta -> siempre queda
reserva en USDT.

**Decisión de diseño:** NO hay stop-limit residente en Binance. Un stop sobre
todo el inventario **bloquearía el saldo base** que el grid necesita para
colocar sus ventas. La protección es el breaker del cron (cadencia 15 min) +
`panic_close.py` manual. Riesgo residual: un desplome más rápido que 15 min
puede superar el 12% antes de que el bot reaccione. Está documentado en el README.

---

## 7. Config (`config.yaml`) — referencia rápida

- `symbol`: par ccxt `BASE/QUOTE`.
- `grid`: `lower`, `upper`, `n_levels` (>=5), `spacing` (geometric|arithmetic),
  `dead_band_pct`, `max_orders_per_side`.
- `sizing`: `order_value_quote` (>= ~1.5× min_notional), `max_base_alloc_pct`
  (reparto en base al iniciar), `max_position_pct` (tope de exposición base).
- `compounding`: `enabled`, `every_days`, `max_step_pct`.
- `risk`: `min_equity_quote`, `max_drawdown_pct`, `price_band_buffer_pct`,
  `flatten_on_downside_halt`.
- `fees`: `taker_fee`, `min_step_fee_multiple` (exige escalón >= N× comisión i+v).
- `runtime`: `dry_run` (calcula y loguea, no envía), `heartbeat_hours`.

Validación en `bot/config.py` con pydantic; errores -> `ValueError` con mensaje.

---

## 8. Despliegue (GitHub Actions)

- **Secrets:** `BINANCE_API_KEY`, `BINANCE_API_SECRET`, `TELEGRAM_BOT_TOKEN`,
  `TELEGRAM_CHAT_ID`. **Variable:** `BINANCE_TESTNET` (`true`/`false`).
- `grid-bot.yml`: cron `*/15 * * * *` + `workflow_dispatch` con input `tick|panic`.
  `concurrency: grid-bot` evita solapes. `permissions: contents: write` para el push.
- Estado: se **clona la rama `bot-state`** a `_state/` antes de ejecutar
  (`STATE_DIR=./_state`) y se hace **push** de vuelta al terminar (preserva
  historial). Si la rama no existe, se crea.
- **Limitaciones de GitHub que hay que tener presentes:**
  - Cron *best-effort* (retrasos de minutos) y **se desactiva tras 60 días sin
    actividad** en el repo. Hacer un commit al mes.
  - **Minutos:** `*/15` ≈ 2.900 min/mes. Gratis = 2.000 min/mes en repos
    privados, **ilimitado en públicos**. Recomendación: repo público (sin
    secretos en el código) o `*/30` en privado, o mover el cron a un VPS.

---

## 9. Tests

- `test_grid.py`: geometría, fees, `desired_orders` (lados, zona muerta, tope,
  amount), roundtrip de `client_order_id`.
- `test_risk.py`: cada motivo de parada y el flag `flatten`.
- `test_strategy.py`: `reconcile` con un **`FakeExchange`** (implementa solo
  `grid_orders`, `fmt_amount`, `fmt_price`, `cancel`, `place_limit`). Cubre libro
  vacío, sin cambios, orden intrusa, sin quote, exposición alta, notional < mín.
- `test_main_helpers.py`: `_due` y `_clamp_step`.

No hay tests que llamen a Binance. Para validar contra la API real:
`python -m scripts.suggest_grid` y `python -m scripts.backtest` (usan
`Exchange.public()`, solo endpoints públicos, sin claves).

---

## 10. Invariantes y gotchas

- **Fees vs escalón.** El grid pierde si el escalón no cubre 2× comisión con
  margen. `fee_ok()` lo comprueba; `init_grid` aborta si no (salvo `--force`).
- **Mínimo de Binance.** ~5 USDT de notional por orden. Con $180 y muchos
  niveles, `order_value_quote` se queda corto -> `suggest_grid` recorta
  `n_levels` automáticamente; `_apply_compounding` pone suelo en `min_notional*1.5`.
- **ccxt + Binance.** `load_markets()` llama a endpoints firmados de `/sapi/`
  (margin, capital) si hay claves. Por eso `Exchange` fuerza
  `options={"fetchCurrencies": False, "fetchMarkets": ["spot"]}` y existe
  `Exchange.public()` (sin claves) para los scripts de datos.
- **Market buy.** Se hace por cantidad de BASE (`create_order(..., 'market',
  'buy', amount)`), no por `quoteOrderQty`, para no depender de opciones de ccxt.
- **Python.** Código con `from __future__ import annotations`; funciona en 3.9
  (por eso `config.py` usa `Optional[...]` y no `X | None` en los modelos
  pydantic). CI usa 3.12.
- **`notify.py` nunca propaga excepción.** Si Telegram falla, se loguea y se sigue.
- **`dry_run`.** Los métodos de LECTURA del `Exchange` siempre llaman a la API
  real (necesitamos precios/balances); solo las ESCRITURAS se saltan.

---

## 11. Cómo añadir funciones (recetas)

### Nueva estrategia (que no sea grid)
`grid.py` + `strategy.reconcile` son específicos del grid. Para otra estrategia:
crea `bot/strategies/<nombre>.py` con una función `plan(ctx) -> list[DesiredOrder]`
y un `reconcile` propio, y en `main.py` elige según un campo nuevo
`strategy: "grid"` en `config.yaml`. Reutiliza `risk.py`, `state.py`,
`exchange.py`, `notify.py` tal cual.

### Nuevo circuit breaker
Añade la comprobación en `risk.evaluate()` (mantenla pura: entra números, sale
`RiskDecision`). Añade el/los parámetros a `RiskCfg` en `config.py` y a
`config.yaml`. Añade un test en `test_risk.py`. `main.py` no necesita cambios si
reutilizas `action`/`flatten`.

### Segundo par / varios grids a la vez
Hoy el bot es de un símbolo. Opciones:
- **Simple:** un `config.yaml` y un workflow por par (carpetas separadas o
  matrix en Actions con `--config`). `STATE_DIR` distinto por par.
- **Integrado:** `config.yaml` con lista `grids:` y bucle en `main.py` sobre cada
  uno; `state.json` pasa a `state-<grid_id>.json`. Más trabajo, cuidado con el
  presupuesto compartido de quote.

### Otro canal de notificación (Discord, email…)
Implementa la misma interfaz que `Notifier` (`__init__`, `send(text)`), o crea un
`MultiNotifier` que reparta. `main.py` solo usa `.send()`.

### Cambiar la fórmula de compounding
Toca solo `_apply_compounding` en `main.py`. Mantén el `clamp` y el suelo de
`min_notional`. Añade test en `test_main_helpers.py`.

### Métricas / dashboard
`state/history.jsonl` ya es un timeseries. Un script que lo lea y saque un CSV o
un gráfico no necesita tocar el bot.

### Persistencia de estado distinta (S3, Gist, DB)
Aísla en `state.py` detrás de `load_state`/`save_state`. Hoy son ficheros; cambia
la implementación sin tocar a los llamantes.

---

## 12. Limitaciones conocidas

- Grid puro: **pierde valor latente en tendencias bajistas fuertes** y se queda
  fuera del mercado en subidas fuertes (todo a USDT por encima del rango).
- El backtest asume fills optimistas (sin slippage, sin latencia, toda orden
  tocada se ejecuta entera). Sirve para comparar configs, no para prometer.
- `accounting.summarize_new_trades` no convierte comisiones pagadas en BNB a
  quote (las loguea). El PnL "de verdad" es el equity, no un número contable.
- Reacción de los frenos limitada a la cadencia del cron (15 min).
- Sin manejo de *partial fills* explícito: `reconcile` trabaja sobre
  `remaining`; una orden parcialmente llena se respeta hasta que se complete o
  se descoloque.
