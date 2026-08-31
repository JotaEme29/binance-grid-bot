"""Resumen de operaciones ejecutadas para los informes.

No intenta calcular un PnL contable exacto (eso lo refleja el equity real).
Cuenta fills (separando compras de ventas) y estima comisiones pagadas,
convertidas a QUOTE cuando es posible.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger("gridbot.accounting")


@dataclass
class TradeSummary:
    """Trades nuevos desde el último tick, ya desglosados por lado."""

    n_fills: int = 0
    n_buys: int = 0
    n_sells: int = 0
    buy_quote: float = 0.0        # QUOTE gastado en compras ejecutadas
    sell_quote: float = 0.0       # QUOTE recibido en ventas ejecutadas
    volume_quote: float = 0.0     # volumen total (compras + ventas)
    fees_quote: float = 0.0       # comisiones aprox. en QUOTE
    newest_ts: int = 0            # timestamp del trade más reciente
    last_buy_price: float = 0.0
    last_sell_price: float = 0.0


def summarize_new_trades(
    trades: list[dict],
    last_ts_ms: int,
    *,
    quote: str,
    base: str,
    price: float,
) -> TradeSummary:
    """Procesa los trades posteriores a `last_ts_ms` y los resume por lado.

    `trades` viene de ccxt `fetch_my_trades` (orden cronológico ascendente),
    así que `last_*_price` acaba siendo el del trade más reciente de cada lado.
    """
    s = TradeSummary(newest_ts=last_ts_ms)

    for t in trades:
        ts = int(t.get("timestamp") or 0)
        if ts <= last_ts_ms:
            continue

        cost = float(t.get("cost") or 0.0)
        tprice = float(t.get("price") or 0.0)
        side = (t.get("side") or "").lower()

        s.n_fills += 1
        s.newest_ts = max(s.newest_ts, ts)
        s.volume_quote += cost
        if side == "sell":
            s.n_sells += 1
            s.sell_quote += cost
            if tprice:
                s.last_sell_price = tprice
        else:  # "buy" (o desconocido: lo tratamos como compra)
            s.n_buys += 1
            s.buy_quote += cost
            if tprice:
                s.last_buy_price = tprice

        fee = t.get("fee") or {}
        fee_cost = float(fee.get("cost") or 0.0)
        fee_cur = (fee.get("currency") or "").upper()
        if fee_cost <= 0:
            continue
        if fee_cur == quote.upper():
            s.fees_quote += fee_cost
        elif fee_cur == base.upper():
            s.fees_quote += fee_cost * price
        else:
            # p. ej. BNB: no convertimos aquí; se registra para el log.
            log.info("Comisión en %s no convertida a quote (%.8f).", fee_cur, fee_cost)

    return s
