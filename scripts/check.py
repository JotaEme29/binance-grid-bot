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

log = setup_logging()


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

    open_all = ex.open_orders(cfg.symbol)
    grid_orders = ex.grid_orders(cfg.symbol, cfg.grid_id)
    buys = [o for o in grid_orders if o.side == "buy"]
    sells = [o for o in grid_orders if o.side == "sell"]

    levels = build_levels(cfg.grid.lower, cfg.grid.upper, cfg.grid.n_levels, cfg.grid.spacing)
    ok, step_pct, round_trip = fee_ok(levels, cfg.fees.taker_fee, cfg.fees.min_step_fee_multiple)

    state = load_state(cfg.secrets.state_dir)

    entorno = "TESTNET" if cfg.secrets.binance_testnet else "REAL"
    print("\n" + "=" * 60)
    print(f"  CHECK  —  {cfg.symbol}  ({entorno})")
    print("=" * 60)
    print("  Claves ............. OK (lectura de balance correcta)")
    print(f"  Precio actual ..... {price:.6g} {mi.quote}")
    print(f"  Saldo {mi.base:<12} {bal['total_base']:.8f}  (~{bal['total_base'] * price:.2f} {mi.quote})")
    print(f"  Saldo {mi.quote:<12} {bal['total_quote']:.2f}")
    print(f"  EQUITY TOTAL ...... {equity:.2f} {mi.quote}")
    print("-" * 60)
    print(f"  Config grid ....... {cfg.grid.lower:.6g} – {cfg.grid.upper:.6g}  ({cfg.grid.n_levels} líneas)")
    print(f"  grid_id ........... {cfg.grid_id}")
    print(f"  Escalón ........... {step_pct * 100:.3f}%   comisión ida+vuelta {round_trip * 100:.3f}%")
    print(f"  ¿Escalón > {cfg.fees.min_step_fee_multiple:.0f}x comisión? {'SÍ' if ok else 'NO — amplía rango o baja n_levels'}")
    print(f"  Precio dentro del rango: {'SÍ' if cfg.grid.lower < price < cfg.grid.upper else 'NO'}")
    print("-" * 60)
    print(f"  Órdenes abiertas (total) .. {len(open_all)}")
    print(f"  Órdenes de este grid ..... {len(grid_orders)}  ({len(buys)} compra / {len(sells)} venta)")
    if not state.grid_id:
        print("  Estado ........... sin inicializar  ->  ejecuta: python -m scripts.init_grid --yes")
    elif state.grid_id != cfg.grid_id:
        print(f"  Estado ........... grid_id ANTIGUO ({state.grid_id});  re-ejecuta init_grid")
    elif state.halted:
        print(f"  Estado ........... PARADO: {state.halt_reason}")
    else:
        pnl = equity - state.start_equity if state.start_equity else 0.0
        pct = (pnl / state.start_equity * 100.0) if state.start_equity else 0.0
        print(f"  Estado ........... activo (runs={state.runs})")
        print(f"  Equity inicial ... {state.start_equity:.2f}  ->  PnL {pnl:+.2f} ({pct:+.2f}%)")
        print(f"  Fills totales .... {state.fills_total}   comisiones acum. {state.cum_fees_quote:.2f} {mi.quote}")
        print(f"  Valor/orden ...... {state.order_value_quote:.2f} {mi.quote}")
    print("=" * 60 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
