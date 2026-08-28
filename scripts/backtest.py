"""Backtest aproximado del grid sobre datos históricos.

LIMITACIONES (impórtate esto antes de fiarte del número):
  * Los fills son OPTIMISTAS: si el precio toca una orden límite, se asume
    que se ejecuta entera, a ese precio exacto, sin slippage ni latencia.
  * No modela huecos, cierres del exchange ni rechazos por mínimos.
  * Rendimiento pasado NO implica rendimiento futuro.
Sirve para comparar configuraciones entre sí, no para prometer resultados.

Uso:
    python -m scripts.backtest --days 120 --lower 90000 --upper 110000 --n-levels 21
"""
from __future__ import annotations

import argparse
import sys
import time

from bot.config import load_config
from bot.exchange import Exchange
from bot.grid import build_levels, desired_orders, fee_ok
from bot.logging_setup import setup_logging

log = setup_logging()


def _fetch_history(ex: Exchange, symbol: str, timeframe: str, days: int) -> list[list[float]]:
    """Descarga OHLCV paginando hacia atrás desde ahora."""
    tf_ms = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000}
    step = tf_ms.get(timeframe, 3_600_000)
    since = int(time.time() * 1000) - days * 86_400_000
    out: list[list[float]] = []
    cursor = since
    while cursor < int(time.time() * 1000):
        batch = ex.ohlcv(symbol, timeframe, cursor, 1000)
        if not batch:
            break
        out.extend(batch)
        cursor = batch[-1][0] + step
        if len(batch) < 1000:
            break
    # dedup por timestamp
    seen: set[int] = set()
    uniq: list[list[float]] = []
    for c in out:
        if c[0] not in seen:
            seen.add(c[0])
            uniq.append(c)
    return uniq


def main() -> int:
    p = argparse.ArgumentParser(description="Backtest aproximado del grid.")
    p.add_argument("--symbol", default=None)
    p.add_argument("--timeframe", default="1h")
    p.add_argument("--days", type=int, default=120)
    p.add_argument("--lower", type=float, default=None)
    p.add_argument("--upper", type=float, default=None)
    p.add_argument("--n-levels", type=int, default=None)
    p.add_argument("--spacing", default=None)
    p.add_argument("--capital", type=float, default=180.0)
    p.add_argument("--fee", type=float, default=None)
    p.add_argument("--dead-band", type=float, default=None)
    p.add_argument("--max-orders-per-side", type=int, default=None)
    p.add_argument("--order-value", type=float, default=None)
    p.add_argument("--max-drawdown-pct", type=float, default=None)
    p.add_argument("--config", default="config.yaml")
    args = p.parse_args()

    cfg = load_config(args.config, require_secrets=False)
    symbol = args.symbol or cfg.symbol
    lower = args.lower or cfg.grid.lower
    upper = args.upper or cfg.grid.upper
    n_levels = args.n_levels or cfg.grid.n_levels
    spacing = args.spacing or cfg.grid.spacing
    fee = args.fee if args.fee is not None else cfg.fees.taker_fee
    dead_band = args.dead_band if args.dead_band is not None else cfg.grid.dead_band_pct
    max_ops = args.max_orders_per_side or cfg.grid.max_orders_per_side
    max_dd = args.max_drawdown_pct if args.max_drawdown_pct is not None else cfg.risk.max_drawdown_pct
    order_value = args.order_value or (args.capital / (2 * (n_levels - 1)))

    levels = build_levels(lower, upper, n_levels, spacing)
    ok, step_pct, round_trip = fee_ok(levels, fee, cfg.fees.min_step_fee_multiple)
    log.info("Escalón %.3f%% | comisión i+v %.3f%% | ok=%s", step_pct * 100, round_trip * 100, ok)

    ex = Exchange.public(testnet=cfg.secrets.binance_testnet)
    candles = _fetch_history(ex, symbol, args.timeframe, args.days)
    if len(candles) < 50:
        log.error("Histórico insuficiente (%d velas).", len(candles))
        return 1
    log.info("Velas: %d (%s)", len(candles), args.timeframe)

    # --- Estado de la simulación --------------------------------
    first_price = candles[0][4]
    target_base_value = min(order_value * max_ops, cfg.sizing.max_base_alloc_pct * args.capital)
    base = (target_base_value / first_price) * (1 - fee)
    cash = args.capital - target_base_value
    start_equity = cash + base * first_price

    resting: dict[tuple[int, str], tuple[float, float]] = {}  # (nivel, lado) -> (precio, amount)
    fills = 0
    fees_paid = target_base_value * fee  # comisión de la compra inicial de inventario
    equity_curve: list[float] = []
    in_range = 0
    halted_at: str | None = None

    def refresh_orders(ref_price: float) -> None:
        want = desired_orders(levels, ref_price, order_value, dead_band, max_ops)
        want_keys = {(o.level, o.side) for o in want}
        for k in list(resting):
            if k not in want_keys:
                del resting[k]
        for o in want:
            k = (o.level, o.side)
            if k in resting:
                continue
            if o.side == "buy" and o.price * o.amount > cash:
                continue
            if o.side == "sell" and o.amount > base:
                continue
            resting[k] = (o.price, o.amount)

    for c in candles:
        _, o_, h_, l_, close_ = c[0], c[1], c[2], c[3], c[4]
        refresh_orders(o_)

        # Orden de recorrido dentro de la vela: si es bajista, primero compras.
        down = close_ < o_
        keys = sorted(
            resting.keys(),
            key=lambda k: resting[k][0],
            reverse=not down,
        )
        for k in keys:
            price_k, amt_k = resting[k]
            side = k[1]
            if side == "buy" and l_ <= price_k:
                cost = price_k * amt_k
                if cost <= cash:
                    cash -= cost
                    base += amt_k * (1 - fee)
                    fees_paid += cost * fee
                    fills += 1
                    del resting[k]
            elif side == "sell" and h_ >= price_k:
                if amt_k <= base:
                    proceeds = price_k * amt_k
                    base -= amt_k
                    cash += proceeds * (1 - fee)
                    fees_paid += proceeds * fee
                    fills += 1
                    del resting[k]

        equity = cash + base * close_
        equity_curve.append(equity)
        if lower <= close_ <= upper:
            in_range += 1

        peak = max(equity_curve)
        if halted_at is None and peak > 0 and (peak - equity) / peak * 100 > max_dd:
            halted_at = time.strftime("%Y-%m-%d", time.gmtime(c[0] / 1000))
            # a partir de aquí: plano en cash
            cash = equity
            base = 0.0
            resting.clear()

    final_equity = equity_curve[-1]
    ret_pct = (final_equity / start_equity - 1) * 100
    bh_pct = (candles[-1][4] / candles[0][4] - 1) * 100

    # Max drawdown en una sola pasada.
    running_peak = equity_curve[0]
    max_dd_real = 0.0
    for e in equity_curve:
        running_peak = max(running_peak, e)
        if running_peak > 0:
            max_dd_real = max(max_dd_real, (running_peak - e) / running_peak * 100)

    days_real = (candles[-1][0] - candles[0][0]) / 86_400_000

    print("\n" + "=" * 64)
    print(f"  BACKTEST  —  {symbol}  {args.timeframe}  ~{days_real:.0f} días")
    print("=" * 64)
    print(f"  Rango .............. {lower:.6g} – {upper:.6g}  ({n_levels} líneas, {spacing})")
    print(f"  Valor por orden ... {order_value:.2f}   capital {args.capital:.0f}")
    print(f"  Escalón ........... {step_pct * 100:.3f}%   (i+v comisión {round_trip * 100:.3f}%)")
    print("-" * 64)
    print(f"  Equity inicial .... {start_equity:.2f}")
    print(f"  Equity final ...... {final_equity:.2f}")
    print(f"  Retorno grid ..... {ret_pct:+.2f}%")
    print(f"  Retorno buy&hold .. {bh_pct:+.2f}%")
    print(f"  Max drawdown ..... {max_dd_real:.2f}%")
    print(f"  Fills ............ {fills}")
    print(f"  Comisiones ....... {fees_paid:.2f}")
    print(f"  Tiempo en rango .. {in_range / len(candles) * 100:.1f}%")
    if halted_at:
        print(f"  ⚠️  Freno de drawdown disparado el {halted_at} (resto plano en cash)")
    print("=" * 64)
    print("  Fills optimistas, sin slippage. El pasado no predice el futuro.")
    print("=" * 64 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
