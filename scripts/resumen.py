"""Resumen de rendimiento del grid (solo lectura) para validar la estrategia.

Separa lo que ha ganado/perdido el MECANISMO del grid (celdas cerradas) de
lo que es simple deriva del precio de BTC, y lo compara con haber comprado y
mantenido. No envía ninguna orden.

Uso:
    python -m scripts.resumen              # últimos 30 días de trades
    python -m scripts.resumen --days 7
"""
from __future__ import annotations

import argparse
import sys
import time
from collections import deque

from bot.config import load_config
from bot.exchange import Exchange
from bot.logging_setup import setup_logging
from bot.state import load_state

log = setup_logging()


def main() -> int:
    ap = argparse.ArgumentParser(description="Resumen de rendimiento del grid.")
    ap.add_argument("--days", type=float, default=30.0, help="ventana de trades a analizar")
    args = ap.parse_args()

    cfg = load_config()
    state = load_state(cfg.secrets.state_dir)
    ex = Exchange(
        cfg.secrets.binance_api_key,
        cfg.secrets.binance_api_secret,
        testnet=cfg.secrets.binance_testnet,
        dry_run=True,
    )
    mi = ex.market_info(cfg.symbol)
    equity, price, bal = ex.equity_quote(cfg.symbol)

    since_ms = int((time.time() - args.days * 86400) * 1000)
    trades = sorted(ex.recent_trades(cfg.symbol, since_ms), key=lambda t: t["timestamp"])

    # --- P&L realizado del grid por emparejamiento FIFO (compra -> venta) ---
    lots: deque[list[float]] = deque()  # [qty, precio_compra]
    realized = 0.0
    fees_quote = 0.0
    n_buys = n_sells = 0
    first_ts = trades[0]["timestamp"] if trades else None

    for t in trades:
        qty = float(t["amount"])
        px = float(t["price"])
        side = (t["side"] or "").lower()

        fee = t.get("fee") or {}
        fc = float(fee.get("cost") or 0.0)
        fcur = (fee.get("currency") or "").upper()
        if fc > 0:
            fees_quote += fc if fcur == mi.quote.upper() else (fc * px if fcur == mi.base.upper() else 0.0)

        if side == "buy":
            n_buys += 1
            lots.append([qty, px])
        else:
            n_sells += 1
            remaining = qty
            while remaining > 1e-12 and lots:
                lot = lots[0]
                take = min(remaining, lot[0])
                realized += take * (px - lot[1])   # beneficio bruto de esa porción
                lot[0] -= take
                remaining -= take
                if lot[0] <= 1e-12:
                    lots.popleft()

    inv_qty = sum(l[0] for l in lots)
    inv_cost = sum(l[0] * l[1] for l in lots)
    inv_now = inv_qty * price
    unrealized = inv_now - inv_cost
    realized_net = realized - fees_quote

    # --- Benchmark: mantener desde el primer trade de la ventana ---
    bench_line = "  (sin trades en la ventana para comparar)"
    if first_ts:
        p0_ohlcv = ex.ohlcv(cfg.symbol, "1m", int(first_ts) - 60_000, 2)
        p0 = p0_ohlcv[0][4] if p0_ohlcv else price
        bh_pct = (price / p0 - 1.0) * 100.0
        bench_line = f"  Comprar y mantener desde {p0:.0f}: {bh_pct:+.2f}%   (precio ahora {price:.0f})"

    pnl_total = equity - state.start_equity if state.start_equity else 0.0
    pnl_pct = (pnl_total / state.start_equity * 100.0) if state.start_equity else 0.0
    span_days = ((time.time() * 1000 - first_ts) / 86_400_000) if first_ts else 0.0
    fills = n_buys + n_sells

    print("\n" + "=" * 64)
    print(f"  RESUMEN GRID  —  {cfg.symbol}  (grid_id {cfg.grid_id})")
    print("=" * 64)
    print(f"  Ventana analizada ...... {args.days:.0f} días  ({fills} trades, {span_days:.1f} d de actividad)")
    print(f"  Equity ahora ........... {equity:.2f} {mi.quote}")
    print(f"  Equity inicial ........ {state.start_equity:.2f}  ->  PnL TOTAL {pnl_total:+.2f} ({pnl_pct:+.2f}%)")
    print("-" * 64)
    print("  DESGLOSE del PnL total:")
    print(f"    · Grid realizado (celdas cerradas) . {realized_net:+.2f} {mi.quote}   [bruto {realized:+.2f} - comis. {fees_quote:.2f}]")
    print(f"    · Inventario BTC no vendido ........ {unrealized:+.2f} {mi.quote}   ({inv_qty:.6f} BTC, coste {inv_cost:.2f} -> vale {inv_now:.2f})")
    print(f"    · (resto = reserva USDT sin mover)")
    print("-" * 64)
    print(f"  Compras ejecutadas ..... {n_buys}   (incluye la compra de inventario inicial)")
    print(f"  Ventas ejecutadas ...... {n_sells}   <- las que cierran celda y dan beneficio")
    print(f"  Comisiones pagadas ..... {fees_quote:.2f} {mi.quote}")
    if fills and span_days > 0:
        print(f"  Ritmo .................. {fills / max(span_days, 1e-9):.1f} trades/día")
    print("-" * 64)
    print("  BENCHMARK:")
    print(bench_line)
    print("=" * 64)
    if n_sells == 0:
        print("  Aún no se ha cerrado ninguna celda: el grid no ha 'trabajado'")
        print("  todavía. Lo que ves en el PnL es deriva del precio de BTC.")
        print("=" * 64)
    print()
    return 0


if __name__ == "__main__":
    sys.exit(main())
