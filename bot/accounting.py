"""Resumen de operaciones ejecutadas para los informes.

No intenta calcular un PnL contable exacto (eso lo refleja el equity real).
Cuenta fills y estima comisiones pagadas, convertidas a QUOTE cuando es
posible.
"""
from __future__ import annotations

import logging

log = logging.getLogger("gridbot.accounting")


def summarize_new_trades(
    trades: list[dict],
    last_ts_ms: int,
    *,
    quote: str,
    base: str,
    price: float,
) -> tuple[int, float, float, int]:
    """Procesa los trades posteriores a `last_ts_ms`.

    Devuelve (nº_fills, volumen_quote, comisiones_quote_aprox, ts_mas_reciente).
    """
    n = 0
    volume_quote = 0.0
    fees_quote = 0.0
    newest = last_ts_ms

    for t in trades:
        ts = int(t.get("timestamp") or 0)
        if ts <= last_ts_ms:
            continue
        n += 1
        newest = max(newest, ts)
        volume_quote += float(t.get("cost") or 0.0)

        fee = t.get("fee") or {}
        fee_cost = float(fee.get("cost") or 0.0)
        fee_cur = (fee.get("currency") or "").upper()
        if fee_cost <= 0:
            continue
        if fee_cur == quote.upper():
            fees_quote += fee_cost
        elif fee_cur == base.upper():
            fees_quote += fee_cost * price
        else:
            # p. ej. BNB: no convertimos aquí; se registra para el log.
            log.info("Comisión en %s no convertida a quote (%.8f).", fee_cur, fee_cost)

    return n, volume_quote, fees_quote, newest
