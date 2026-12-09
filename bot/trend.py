"""Seguidor de tendencia con trailing stop. Matemática pura, sin I/O, 100% testeable.

Modelo (idéntico al de `scripts/backtest_trend.py`, para que el bot en vivo se
comporte como el backtest):

  * FUERA (en USDT): entra (compra todo) si, en la ÚLTIMA vela CERRADA,
        close > EMA_fast  y  EMA_fast > EMA_slow.
  * DENTRO (en BASE): mantiene el máximo de precio alcanzado desde la entrada
        ("high water") y SALE (vende todo) si:
          - el precio cae `trail_pct` por debajo de ese máximo  (trailing stop), o
          - `exit_on_cross` y EMA_fast < EMA_slow en la última vela cerrada.

La ENTRADA se evalúa solo con velas cerradas (no coletea con el precio intradía).
La SALIDA por trailing usa el precio en vivo: protección en tiempo real.
"""
from __future__ import annotations

from dataclasses import dataclass


def ema(values: list[float], period: int) -> list[float]:
    """EMA sembrada con el primer valor (misma convención que el backtest)."""
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    out = [values[0]]
    for v in values[1:]:
        out.append(v * k + out[-1] * (1.0 - k))
    return out


def high_since(candles: list[list[float]], since_ms: int) -> float:
    """Máximo (`high`) de las velas que ABRIERON en `since_ms` o después.

    Sirve para recuperar el "high water" que el bot no vio porque no se
    ejecutó (Mac dormido, cortes de red...). Solo cuenta velas abiertas tras la
    entrada: el máximo de la vela del día de compra puede ser ANTERIOR a la
    compra y subiría el stop de forma injusta. Incluye la vela en curso.

    `candles` en formato ccxt: [ts_open_ms, open, high, low, close, volume].
    Devuelve 0.0 si no hay ninguna vela que cumpla.
    """
    highs = [float(c[2]) for c in candles if int(c[0]) >= since_ms]
    return max(highs) if highs else 0.0


@dataclass(frozen=True)
class TrendSignal:
    action: str          # "enter" | "exit" | "hold"
    reason: str
    ema_fast: float
    ema_slow: float
    high_water: float     # máximo de precio desde la entrada (0 si estás fuera)
    stop_price: float     # nivel de trailing stop (0 si estás fuera)
    uptrend: bool         # EMA_fast > EMA_slow en la última vela cerrada


def evaluate(
    *,
    closes: list[float],      # cierres de velas YA CERRADAS, orden ascendente
    price: float,             # precio en vivo ahora
    in_position: bool,
    high_water: float,
    ema_fast_period: int,
    ema_slow_period: int,
    trail_pct: float,
    exit_on_cross: bool,
) -> TrendSignal:
    if len(closes) < ema_slow_period + 1:
        return TrendSignal("hold", "sin datos suficientes", 0.0, 0.0, 0.0, 0.0, False)

    ef = ema(closes, ema_fast_period)[-1]
    es = ema(closes, ema_slow_period)[-1]
    last_close = closes[-1]
    uptrend = ef > es

    if in_position:
        hw = max(high_water, price)
        stop = hw * (1.0 - trail_pct)
        if price <= stop:
            return TrendSignal(
                "exit", f"trailing stop: {price:.0f} <= {stop:.0f} (máx {hw:.0f})",
                ef, es, hw, stop, uptrend,
            )
        if exit_on_cross and ef < es:
            return TrendSignal(
                "exit", f"cruce bajista: EMA{ema_fast_period} {ef:.0f} < EMA{ema_slow_period} {es:.0f}",
                ef, es, hw, stop, uptrend,
            )
        return TrendSignal("hold", "en posición, tendencia intacta", ef, es, hw, stop, uptrend)

    # Fuera de mercado
    if last_close > ef and ef > es:
        return TrendSignal(
            "enter",
            f"tendencia alcista: cierre {last_close:.0f} > EMA{ema_fast_period} {ef:.0f} > EMA{ema_slow_period} {es:.0f}",
            ef, es, 0.0, 0.0, uptrend,
        )
    return TrendSignal("hold", "esperando señal de entrada", ef, es, 0.0, 0.0, uptrend)
