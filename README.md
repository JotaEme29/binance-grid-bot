# binance-grid-bot

Bot de **grid trading** para Binance Spot con **$180** de capital, pensado para
correr un año en **GitHub Actions (cron)** con reinversión (compounding) y frenos
de seguridad estrictos.

> ⚠️ **Lee esto antes de nada.**
> Esto **no garantiza beneficios**. El grid gana dinero cuando el precio oscila
> dentro de un rango y **pierde valor latente cuando el precio se va con fuerza a
> la baja** (te quedas comprado a precios más altos). Con $180 y una config
> prudente, el rango realista a un año va desde **perder un 15–25%** hasta ganar
> algo modesto. La reinversión amplifica lo que ocurra, **en ambas direcciones**.
> Opera solo con dinero que puedas permitirte perder.

---

## Cómo funciona (modelo mental)

1. Defines un **rango** `[lower, upper]` y un número de **líneas** (`n_levels`).
2. El bot coloca **órdenes límite residentes en Binance**:
   - **compra** en cada línea por debajo del precio,
   - **venta** en cada línea por encima.
3. Cuando una compra se ejecuta, en la siguiente pasada del cron la
   reconciliación coloca de forma natural una **venta un escalón por encima**
   (y rearma la compra si hay saldo). Esa diferencia, menos comisiones, es el
   beneficio por celda.
4. El **cron cada 15 min** solo *mantiene* el grid y evalúa los **frenos**.
   Como las órdenes viven en Binance, que GitHub retrase una ejecución no rompe
   nada: solo retrasa la reacción de los circuit breakers.

### La fuente de verdad es Binance

Cada orden lleva un `clientOrderId` determinista (`g<grid_id>L<nivel><B|S>`).
El estado del grid se **reconstruye leyendo las órdenes abiertas**. El archivo
`state.json` solo guarda metadatos que no se pueden derivar (equity inicial y
máximo, comisiones acumuladas, flag de parada, marcas de tiempo).

---

## Frenos de seguridad (circuit breakers)

Si **cualquiera** salta: el bot **cancela todo**, se marca como **PARADO** y
avisa por Telegram. Para reanudar hay que ejecutar `init_grid` a mano.

| Freno | Config | Efecto |
|---|---|---|
| Suelo de capital | `risk.min_equity_quote` (150) | Parada + venta de todo a USDT |
| Drawdown máximo | `risk.max_drawdown_pct` (12%) | Parada + venta de todo a USDT |
| Precio bajo el rango | `risk.price_band_buffer_pct` (2%) | Parada + venta de todo a USDT |
| Precio sobre el rango | idem | Parada (ya estás en USDT) |
| Exposición base | `sizing.max_position_pct` (70%) | Deja de comprar, mantiene reserva USDT |

**Riesgo residual:** un desplome muy rápido *entre* dos ejecuciones del cron
(15 min) puede superar el `max_drawdown_pct` antes de que el bot reaccione. En
$180 la pérdida absoluta está acotada, pero existe. No hay stop-loss residente
en Binance porque bloquearía el saldo que el grid necesita para vender.

---

## Requisitos

- Cuenta de Binance con **API key de solo Spot Trading**, **sin permiso de
  retiro**, y **whitelist de IP** activada si es posible.
- Python **3.11+** (para desarrollo local; el cron usa 3.12).
- (Opcional) Un bot de Telegram para las notificaciones.

---

## Puesta en marcha

### 1. Clonar e instalar

```bash
git clone <tu-repo> binance-grid-bot
cd binance-grid-bot
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # rellena tus claves
```

### 2. Elegir el rango

```bash
python -m scripts.suggest_grid --days 30 --capital 180
# o:  python -m scripts.suggest_grid --symbol ETH/USDT --method atr
```

Copia los valores sugeridos a `config.yaml` **después de revisarlos**. La
sugerencia es una foto del pasado reciente, no una predicción.

### 3. Backtest (obligatorio antes de arriesgar dinero)

```bash
python -m scripts.backtest --days 180 --lower 90000 --upper 110000 --n-levels 21
```

Mira el retorno frente a *buy & hold*, el *max drawdown* y el **tiempo en
rango**. Si el tiempo en rango es bajo, el rango no sirve. Los fills del
backtest son optimistas (sin slippage): trátalo como comparador, no como
promesa.

### 4. Probar en testnet (muy recomendable)

1. Crea claves en <https://testnet.binance.vision>.
2. En `.env`: `BINANCE_TESTNET=true`.
3. `python -m scripts.init_grid --yes`
4. `python -m bot.main` unas cuantas veces (o deja el cron local) y observa el
   log y Telegram durante unos días.

### 5. Ir a real

1. `BINANCE_TESTNET=false` con las claves reales.
2. Revisa `config.yaml` una última vez (rango, `order_value_quote`, frenos).
3. `python -m scripts.init_grid --yes`

### 6. Automatizar en GitHub Actions

En **Settings → Secrets and variables → Actions**:

- **Secrets:** `BINANCE_API_KEY`, `BINANCE_API_SECRET`,
  `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
- **Variables:** `BINANCE_TESTNET` = `true` o `false`.

El workflow [`grid-bot.yml`](.github/workflows/grid-bot.yml) corre cada 15 min y
guarda el estado en una rama dedicada **`bot-state`** (no toca `main`).

> **Minutos de Actions.** Cada ejecución dura ~1 min → ~2.900 min/mes con cron
> `*/15`. El plan gratis da **2.000 min/mes en repos privados** y **ilimitado en
> repos públicos**. Opciones:
> - **repo público** (recomendado; el código no tiene secretos, van en Actions Secrets),
> - repo privado con cron `*/30` en `grid-bot.yml` (reacción de los frenos más lenta),
> - o mover el cron a un VPS pequeño (~4 USD/mes) / un equipo siempre encendido.
>
> GitHub además **desactiva los cron tras 60 días sin actividad** en el repo y
> las ejecuciones programadas son *best-effort* (pueden retrasarse). Haz un
> commit al mes y no dependas de una precisión al segundo.

---

## Operación diaria

| Acción | Comando |
|---|---|
| Ver estado (solo lectura: saldo, órdenes, PnL) | `python -m scripts.check` |
| Pasada de mantenimiento | `python -m bot.main` |
| Parada de emergencia (cancela + vende a USDT) | `python -m scripts.panic_close --yes` |
| Parada de emergencia sin vender | `python -m scripts.panic_close --yes --no-sell` |
| Reanudar tras una parada | revisar mercado → `python -m scripts.init_grid --yes` |
| Panic desde GitHub | Actions → grid-bot → *Run workflow* → `panic` |

### Cambiar la configuración del grid

Si tocas `symbol` o el bloque `grid:` cambia el `grid_id` y el bot **se niega a
operar sobre el grid antiguo**. Tras el cambio: `python -m scripts.init_grid --yes`.

---

## Reinversión (compounding)

Con `compounding.enabled: true`, cada `every_days` (7) el bot recalcula el valor
por orden como `order_value_quote_inicial · (equity / equity_inicial)`, limitado
a un `max_step_pct` (25%) por recálculo y nunca por debajo del mínimo de Binance.
Es decir: si el equity sube un 10%, las órdenes nuevas suben un 10%; si baja, se
reducen (de-risk automático).

---

## Estructura

```
bot/
  config.py       carga y valida config.yaml + .env (pydantic)
  exchange.py     envoltura de ccxt (reintentos, dry_run)
  grid.py         matemática pura del grid (100% testeable)
  risk.py         circuit breakers (evaluación pura)
  strategy.py     reconciliación: lleva las órdenes al estado deseado
  state.py        estado persistente + historial append-only
  accounting.py   resumen de fills y comisiones para los informes
  notify.py       Telegram (nunca tumba el bot)
  main.py         una pasada del cron
scripts/
  suggest_grid.py rango sugerido a partir de volatilidad histórica
  init_grid.py    inicializa/reinicia el grid
  backtest.py     backtest aproximado
  panic_close.py  parada de emergencia
tests/            pytest (grid + risk)
```

## Tests

```bash
python -m pytest
```

## Descargo de responsabilidad

Software educativo, sin garantías. Operar criptomonedas conlleva riesgo de
pérdida total. Tú eres el único responsable de las claves, la configuración y
las órdenes que este código envíe a tu cuenta.
