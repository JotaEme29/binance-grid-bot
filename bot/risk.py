"""Frenos de seguridad (circuit breakers).

Evaluación pura: recibe números, devuelve una decisión. Quien llama es
responsable de actuar (cancelar órdenes, marcar parada, avisar).
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RiskDecision:
    action: str          # "ok" | "halt"
    reason: str
    new_peak_equity: float
    flatten: bool = False  # True => conviene vender el base a USDT (parada "a la baja")


def evaluate(
    *,
    equity_quote: float,
    price: float,
    grid_lower: float,
    grid_upper: float,
    min_equity_quote: float,
    max_drawdown_pct: float,
    price_band_buffer_pct: float,
    peak_equity: float,
) -> RiskDecision:
    """Decide si el bot debe seguir operando o pararse.

    Motivos de parada (cualquiera basta):
      1. equity total por debajo del suelo absoluto.
      2. caída desde el máximo de equity mayor que `max_drawdown_pct`.
      3. precio por debajo de `grid_lower * (1 - buffer)` (grid roto a la baja).
      4. precio por encima de `grid_upper * (1 + buffer)` (grid agotado al alza).
    """
    peak = max(peak_equity, equity_quote)

    if equity_quote < min_equity_quote:
        return RiskDecision(
            "halt",
            f"Equity {equity_quote:.2f} < suelo {min_equity_quote:.2f} USDT",
            peak,
            flatten=True,
        )

    if peak > 0:
        drawdown_pct = (peak - equity_quote) / peak * 100.0
        if drawdown_pct > max_drawdown_pct:
            return RiskDecision(
                "halt",
                (
                    f"Drawdown {drawdown_pct:.1f}% > máximo {max_drawdown_pct:.1f}% "
                    f"(peak {peak:.2f}, ahora {equity_quote:.2f})"
                ),
                peak,
                flatten=True,
            )

    low_limit = grid_lower * (1.0 - price_band_buffer_pct)
    high_limit = grid_upper * (1.0 + price_band_buffer_pct)
    if price < low_limit:
        return RiskDecision(
            "halt",
            f"Precio {price:.6g} por debajo del rango (límite {low_limit:.6g})",
            peak,
            flatten=True,
        )
    if price > high_limit:
        return RiskDecision(
            "halt",
            f"Precio {price:.6g} por encima del rango (límite {high_limit:.6g})",
            peak,
            flatten=False,  # ya estás mayormente en USDT; no vendas a mercado
        )

    return RiskDecision("ok", "", peak)
