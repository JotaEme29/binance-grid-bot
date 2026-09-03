"""Backtest de un seguidor de tendencia con trailing stop, contra comprar-y-aguantar.

Estrategia (decisiones al CIERRE de vela, sin mirar dentro de la vela):
  * FUERA:  entra (compra todo) si  close > EMA_fast  y  EMA_fast > EMA_slow.
  * DENTRO: mantiene el máximo alcanzado desde la entrada ("high water") y
            SALE (vende todo) si el precio cae `trail_pct` desde ese máximo.
            Opcionalmente también sale si EMA_fast cruza por debajo de EMA_slow.
  * Comisión `fee` en cada compra y cada venta.

LIMITACIONES: sin slippage, sin latencia, el stop se evalúa a cierre de vela
(un desplome intradía real saldría peor). Optimización in-sample: quedarse con
la mejor fila de la tabla es hacer trampa; mira si la MAYORÍA bate a B&H y a
qué precio en drawdown. Pasado != futuro.

Uso:
    python -m scripts.backtest_trend
    python -m scripts.backtest_trend --days 1460 --timeframe 1d
"""
from __future__ import annotations

import argparse
import sys
import time

from bot.config import load_config
from bot.exchange import Exchange
from bot.logging_setup import setup_logging

log = setup_logging()

_TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def _fetch(ex: Exchange, symbol: str, timeframe: str, days: int) -> list[list[float]]:
    step = _TF_MS.get(timeframe, 86_400_000)
    now = int(time.time() * 1000)
    cursor = now - days * 86_400_000
    out: list[list[float]] = []
    while cursor < now:
        batch = ex.ohlcv(symbol, timeframe, cursor, 1000)
        if not batch:
            break
        out.extend(batch)
        cursor = batch[-1][0] + step
        if len(batch) < 1000:
            break
    seen: set[int] = set()
    uniq = [c for c in out if not (c[0] in seen or seen.add(c[0]))]
    return uniq


def _ema(values: list[float], period: int) -> list[float]:
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def _max_drawdown(curve: list[float]) -> float:
    peak = curve[0]
    mdd = 0.0
    for x in curve:
        peak = max(peak, x)
        mdd = max(mdd, (peak - x) / peak)
    return mdd * 100.0


def _cagr(mult: float, n_bars: int, bars_per_year: float) -> float:
    if mult <= 0 or n_bars <= 0:
        return -100.0
    years = n_bars / bars_per_year
    return ((mult ** (1.0 / years)) - 1.0) * 100.0 if years > 0 else 0.0


def run(
    closes: list[float],
    *,
    fast: int,
    slow: int,
    trail_pct: float,
    fee: float,
    trend_exit: bool,
    bars_per_year: float,
) -> dict:
    ema_f = _ema(closes, fast)
    ema_s = _ema(closes, slow)

    equity = 1.0
    curve = [1.0]
    in_pos = False
    entry = high_water = 0.0
    trades: list[float] = []  # retorno neto por operación (fracción)
    bars_in = 0
    warmup = slow

    for i in range(1, len(closes)):
        c, cp = closes[i], closes[i - 1]

        if in_pos:
            equity *= c / cp
            bars_in += 1
            high_water = max(high_water, c)
            hit_trail = c <= high_water * (1.0 - trail_pct)
            hit_trend = trend_exit and ema_f[i] < ema_s[i]
            if i >= warmup and (hit_trail or hit_trend):
                equity *= 1.0 - fee                       # venta
                trades.append((c * (1.0 - fee)) / entry - 1.0)
                in_pos = False
        else:
            if i >= warmup and c > ema_f[i] and ema_f[i] > ema_s[i]:
                equity *= 1.0 - fee                       # compra
                in_pos = True
                entry = c * (1.0 + fee)
                high_water = c
        curve.append(equity)

    if in_pos:
        trades.append(closes[-1] / entry - 1.0)

    n = len(closes)
    wins = [t for t in trades if t > 0]
    return {
        "label": f"EMA{fast}/{slow} trail{int(trail_pct*100)}%" + ("+xEMA" if trend_exit else ""),
        "ret_pct": (equity - 1.0) * 100.0,
        "cagr": _cagr(equity, n, bars_per_year),
        "mdd": _max_drawdown(curve),
        "trades": len(trades),
        "winrate": (100.0 * len(wins) / len(trades)) if trades else 0.0,
        "time_in": 100.0 * bars_in / max(n - 1, 1),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Backtest seguidor de tendencia vs buy&hold.")
    ap.add_argument("--symbol", default=None)
    ap.add_argument("--days", type=int, default=1460)
    ap.add_argument("--timeframe", default="1d", choices=list(_TF_MS))
    ap.add_argument("--fee", type=float, default=0.001)
    args = ap.parse_args()

    cfg = load_config(require_secrets=False)
    symbol = args.symbol or cfg.symbol
    ex = Exchange.public()
    candles = _fetch(ex, symbol, args.timeframe, args.days)
    if len(candles) < 120:
        log.error("Muy pocos datos (%d velas).", len(candles))
        return 1
    closes = [c[4] for c in candles]
    bars_per_year = {"1h": 24 * 365, "4h": 6 * 365, "1d": 365}[args.timeframe]
    span_years = len(closes) / bars_per_year

    # Buy & hold de referencia
    bh_mult = closes[-1] / closes[0]
    bh = {
        "label": "COMPRAR Y AGUANTAR",
        "ret_pct": (bh_mult - 1.0) * 100.0,
        "cagr": _cagr(bh_mult, len(closes), bars_per_year),
        "mdd": _max_drawdown(closes),
        "trades": 1,
        "winrate": 100.0 if bh_mult > 1 else 0.0,
        "time_in": 100.0,
    }

    rows = [bh]
    for fast in (10, 20):
        for slow in (50, 100):
            for trail in (0.10, 0.15, 0.20):
                for te in (False, True):
                    rows.append(
                        run(
                            closes, fast=fast, slow=slow, trail_pct=trail,
                            fee=args.fee, trend_exit=te, bars_per_year=bars_per_year,
                        )
                    )

    strat = sorted(rows[1:], key=lambda r: r["cagr"], reverse=True)
    beat = sum(1 for r in strat if r["cagr"] > bh["cagr"])

    print("\n" + "=" * 78)
    print(f"  SEGUIDOR DE TENDENCIA vs BUY & HOLD  —  {symbol}  {args.timeframe}")
    print(f"  {len(closes)} velas  (~{span_years:.1f} años)   comisión {args.fee*100:.2f}%/lado")
    print("=" * 78)
    hdr = f"  {'estrategia':<24} {'retorno':>10} {'CAGR':>9} {'maxDD':>8} {'ops':>5} {'aciertos':>9} {'en merc.':>9}"
    print(hdr)
    print("  " + "-" * 74)

    def line(r: dict) -> str:
        return (
            f"  {r['label']:<24} {r['ret_pct']:>9.0f}% {r['cagr']:>8.1f}% "
            f"{r['mdd']:>7.1f}% {r['trades']:>5d} {r['winrate']:>8.0f}% {r['time_in']:>8.0f}%"
        )

    print(line(bh))
    print("  " + "-" * 74)
    for r in strat:
        print(line(r))

    print("=" * 78)
    print(f"  Variantes que baten a B&H en CAGR: {beat} de {len(strat)}")
    med = sorted(r["cagr"] for r in strat)[len(strat) // 2]
    print(f"  CAGR mediano de las variantes: {med:.1f}%   ·   B&H: {bh['cagr']:.1f}%")
    print("  Nota: quedarse con la mejor fila es overfitting. Lo que importa es")
    print("  si la MAYORÍA bate a B&H y si el menor maxDD compensa el menor retorno.")
    print("=" * 78 + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
