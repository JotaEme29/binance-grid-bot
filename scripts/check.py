"""Chequeo de solo lectura: valida las claves y muestra el estado actual.

No envía ninguna orden. Úsalo para:
  * confirmar que las claves de la API funcionan,
  * ver tu saldo, el precio y las órdenes abiertas,
  * comprobar que la config del grid es coherente (rango vs comisiones),
  * ver si hay un grid en marcha y su PnL.

Uso:
    python -m scripts.check
"""
from __future__ import annotations

import sys

from bot.config import load_config
from bot.exchange import Exchange
from bot.grid import build_levels, fee_ok
from bot.logging_setup import setup_logging
from bot.state import load_state
from bot.trend import evaluate as trend_evaluate

log = setup_logging()

_TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def _check_grid(cfg, ex, mi, price) -> None:
    open_all = ex.open_orders(cfg.symbol)
    g_orders = ex.grid_orders(cfg.symbol, cfg.grid_id)
    buys = [o for o in g_orders if o.side == "buy"]
    sells = [o for o in g_orders if o.side == "sell"]
    levels = build_levels(cfg.grid.lower, cfg.grid.upper, cfg.grid.n_levels, cfg.grid.spacing)
    ok, step_pct, round_trip = fee_ok(levels, cfg.fees.taker_fee, cfg.fees.min_step_fee_multiple)
    print(f"  Config grid ....... {cfg.grid.lower:.6g} – {cfg.grid.upper:.6g}  ({cfg.grid.n_levels} líneas)")
    print(f"  id ............... {cfg.grid_id}")
    print(f"  Escalón ........... {step_pct * 100:.3f}%   comisión ida+vuelta {round_trip * 100:.3f}%")
    print(f"  ¿Escalón > {cfg.fees.min_step_fee_multiple:.0f}x comisión? {'SÍ' if ok else 'NO — amplía rango o baja n_levels'}")
    print(f"  Precio dentro del rango: {'SÍ' if cfg.grid.lower < price < cfg.grid.upper else 'NO'}")
    print(f"  Órdenes abiertas (total) .. {len(open_all)}")
    print(f"  Órdenes de este grid ..... {len(g_orders)}  ({len(buys)} compra / {len(sells)} venta)")


def _check_trend(cfg, ex, mi, price, equity, bal) -> None:
    import time

    t = cfg.trend
    since = int(time.time() * 1000) - (t.lookback_bars + 3) * _TF_MS[t.timeframe]
    closes = [c[4] for c in ex.ohlcv(cfg.symbol, t.timeframe, since, t.lookback_bars + 5)[:-1]]
    in_pos = bal["total_base"] * price >= 0.5 * equity
    sig = trend_evaluate(
        closes=closes, price=price, in_position=in_pos,
        high_water=price if in_pos else 0.0,
        ema_fast_period=t.ema_fast, ema_slow_period=t.ema_slow,
        trail_pct=t.trail_pct, exit_on_cross=t.exit_on_cross,
    )
    print(f"  Config trend ...... EMA{t.ema_fast}/{t.ema_slow} · trail {t.trail_pct*100:.0f}% · {t.timeframe} · cruce={t.exit_on_cross}")
    print(f"  id ............... {cfg.grid_id}")
    print(f"  EMA{t.ema_fast} / EMA{t.ema_slow} ..... {sig.ema_fast:.0f} / {sig.ema_slow:.0f}   ({'alcista' if sig.uptrend else 'bajista'})")
    print(f"  Lado según balance: {'EN ' + mi.base if in_pos else 'EN ' + mi.quote + ' (fuera)'}")
    print(f"  Señal ahora ...... {sig.action.upper()} — {sig.reason}")


def main() -> int:
    cfg = load_config()
    # dry_run=True: aunque solo llamamos a métodos de lectura, así es imposible
    # que este script escriba nada por error.
    ex = Exchange(
        cfg.secrets.binance_api_key,
        cfg.secrets.binance_api_secret,
        testnet=cfg.secrets.binance_testnet,
        dry_run=True,
    )

    mi = ex.market_info(cfg.symbol)
    try:
        equity, price, bal = ex.equity_quote(cfg.symbol)
    except Exception as exc:  # noqa: BLE001
        log.error("No se pudo leer el balance. ¿Claves correctas y con permiso de lectura?")
        log.error("Detalle: %s", exc)
        return 1

    state = load_state(cfg.secrets.state_dir)
    init_cmd = "init_trend" if cfg.strategy == "trend" else "init_grid"

    entorno = "TESTNET" if cfg.secrets.binance_testnet else "REAL"
    print("\n" + "=" * 60)
    print(f"  CHECK  —  {cfg.symbol}  ({entorno})  ·  estrategia: {cfg.strategy}")
    print("=" * 60)
    print("  Claves ............. OK (lectura de balance correcta)")
    print(f"  Precio actual ..... {price:.6g} {mi.quote}")
    print(f"  Saldo {mi.base:<12} {bal['total_base']:.8f}  (~{bal['total_base'] * price:.2f} {mi.quote})")
    print(f"  Saldo {mi.quote:<12} {bal['total_quote']:.2f}")
    print(f"  EQUITY TOTAL ...... {equity:.2f} {mi.quote}")
    print("-" * 60)

    if cfg.strategy == "trend":
        _check_trend(cfg, ex, mi, price, equity, bal)
    else:
        _check_grid(cfg, ex, mi, price)

    print("-" * 60)
    if not state.grid_id:
        print(f"  Estado ........... sin inicializar  ->  ejecuta: python -m scripts.{init_cmd} --yes")
    elif state.grid_id != cfg.grid_id:
        print(f"  Estado ........... id ANTIGUO ({state.grid_id});  re-ejecuta {init_cmd}")
    elif state.halted:
        print(f"  Estado ........... PARADO: {state.halt_reason}")
    else:
        pnl = equity - state.start_equity if state.start_equity else 0.0
        pct = (pnl / state.start_equity * 100.0) if state.start_equity else 0.0
        print(f"  Estado ........... activo (runs={state.runs})")
        print(f"  Equity inicial ... {state.start_equity:.2f}  ->  PnL {pnl:+.2f} ({pct:+.2f}%)")
        print(f"  Fills totales .... {state.fills_total}   comisiones acum. {state.cum_fees_quote:.2f} {mi.quote}")
        if cfg.strategy == "trend":
            lado = f"EN {mi.base} desde {state.entry_price:.0f}" if state.in_position else f"EN {mi.quote} (fuera)"
            print(f"  Posición ......... {lado}")
            if state.in_position:
                stop = state.high_water_price * (1 - cfg.trend.trail_pct)
                print(f"  Máx / stop ....... {state.high_water_price:.0f}  /  {stop:.0f}")
        else:
            print(f"  Valor/orden ...... {state.order_value_quote:.2f} {mi.quote}")
    print("=" * 60 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
