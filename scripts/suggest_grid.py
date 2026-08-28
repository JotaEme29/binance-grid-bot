"""Sugerencia de rango de grid a partir de volatilidad histórica.

NO es una predicción ni una recomendación de inversión: solo aplica una
fórmula documentada sobre datos pasados. Tú decides los números finales.

Uso:
    python -m scripts.suggest_grid --days 30 --capital 180
    python -m scripts.suggest_grid --symbol ETH/USDT --method atr
"""
from __future__ import annotations

import argparse
import math
import sys

from bot.config import load_config
from bot.exchange import Exchange
from bot.grid import build_levels, fee_ok
from bot.logging_setup import setup_logging

log = setup_logging()

_TARGET_STEP_PCT = 0.006  # objetivo de separación por escalón (0.6%)


def _percentile(values: list[float], p: float) -> float:
    """Percentil p (0..1) con interpolación lineal. `values` no tiene por qué venir ordenado."""
    if not values:
        raise ValueError("lista vacía")
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    idx = p * (len(xs) - 1)
    lo = math.floor(idx)
    hi = math.ceil(idx)
    if lo == hi:
        return xs[int(idx)]
    return xs[lo] + (xs[hi] - xs[lo]) * (idx - lo)


def _atr(highs: list[float], lows: list[float], closes: list[float], period: int = 14) -> float:
    trs: list[float] = []
    for i in range(1, len(closes)):
        tr = max(
            highs[i] - lows[i],
            abs(highs[i] - closes[i - 1]),
            abs(lows[i] - closes[i - 1]),
        )
        trs.append(tr)
    window = trs[-period:] if len(trs) >= period else trs
    return sum(window) / len(window)


def main() -> int:
    parser = argparse.ArgumentParser(description="Sugiere un rango de grid.")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--method", choices=["percentile", "minmax", "atr"], default="percentile")
    parser.add_argument("--capital", type=float, default=180.0)
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    cfg = load_config(args.config, require_secrets=False)
    symbol = args.symbol or cfg.symbol
    ex = Exchange.public(testnet=cfg.secrets.binance_testnet)

    candles = ex.ohlcv(symbol, "1d", None, args.days + 5)
    if len(candles) < 10:
        log.error("Datos insuficientes para %s.", symbol)
        return 1
    candles = candles[-args.days:]
    highs = [c[2] for c in candles]
    lows = [c[3] for c in candles]
    closes = [c[4] for c in candles]
    last = closes[-1]

    if args.method == "minmax":
        lower, upper = min(lows), max(highs)
    elif args.method == "atr":
        atr = _atr(highs, lows, closes)
        lower, upper = last - 2 * atr, last + 2 * atr
    else:  # percentile
        lower = _percentile(lows, 0.10)
        upper = _percentile(highs, 0.90)

    lower = max(lower, last * 0.5)  # cordura
    upper = max(upper, lower * 1.05)

    # n_levels para acercarse al escalón objetivo (grid geométrico).
    n_levels = round(math.log(upper / lower) / math.log(1 + _TARGET_STEP_PCT)) + 1
    n_levels = max(5, min(60, n_levels))

    order_value = args.capital / (2 * (n_levels - 1))
    mi = ex.market_info(symbol)
    min_ov = mi.min_notional * 1.5
    note = ""
    if order_value < min_ov:
        # Reducimos n_levels hasta que el valor por orden sea viable.
        max_levels = max(5, int(args.capital / (2 * min_ov)) + 1)
        n_levels = min(n_levels, max_levels)
        order_value = args.capital / (2 * (n_levels - 1))
        note = f"  (n_levels recortado a {n_levels} para respetar el mínimo de {mi.min_notional:.2f})"

    levels = build_levels(lower, upper, n_levels, "geometric")
    ok, step_pct, round_trip = fee_ok(levels, cfg.fees.taker_fee, cfg.fees.min_step_fee_multiple)

    days_in_range = sum(1 for c in closes if lower <= c <= upper)

    print("\n" + "=" * 64)
    print(f"  SUGERENCIA DE GRID  —  {symbol}  ({args.days} días, método {args.method})")
    print("=" * 64)
    print(f"  Precio actual .......... {last:.6g}")
    print(f"  Rango sugerido ........ {lower:.6g}  –  {upper:.6g}")
    print(f"  Amplitud .............. {(upper / lower - 1) * 100:.1f}%")
    print(f"  n_levels ............. {n_levels}{note}")
    print(f"  Escalón (geométrico) .. {step_pct * 100:.3f}%   comisión ida+vuelta {round_trip * 100:.3f}%")
    print(f"  ¿Escalón > {cfg.fees.min_step_fee_multiple:.0f}x comisión? {'SÍ' if ok else 'NO — amplía rango o baja n_levels'}")
    print(f"  Valor por orden ...... {order_value:.2f} {mi.quote}  (capital {args.capital:.0f})")
    print(f"  Días (de {args.days}) con cierre dentro del rango: {days_in_range}")
    print("-" * 64)
    print("  Pega esto en config.yaml (revísalo antes):")
    print(f"    symbol: \"{symbol}\"")
    print("    grid:")
    print(f"      lower: {lower:.2f}")
    print(f"      upper: {upper:.2f}")
    print(f"      n_levels: {n_levels}")
    print("    sizing:")
    print(f"      order_value_quote: {order_value:.2f}")
    print("=" * 64)
    print("  AVISO: esto es una foto del pasado reciente. Si el mercado sale")
    print("  del rango, saltan los frenos y el grid deja de operar. Decide tú.")
    print("=" * 64 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
