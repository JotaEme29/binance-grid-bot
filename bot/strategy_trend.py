"""Ejecución del seguidor de tendencia: lleva la cuenta al estado que pide la señal.

Una sola posición: o todo en BASE (BTC) o todo en QUOTE (USDT). Usa órdenes de
mercado (no deja límites residentes). Igual que `strategy.reconcile` para el grid,
esto es lo único que toca el exchange para escribir.
"""
from __future__ import annotations

from dataclasses import dataclass

from .exchange import Exchange, MarketInfo
from .trend import TrendSignal

# Margen para que la compra "con todo el quote" no se pase del saldo tras
# comisión y redondeos.
_BUY_BUFFER = 0.995


@dataclass
class TrendResult:
    action: str = "none"      # "bought" | "sold" | "none"
    amount_base: float = 0.0
    quote_delta: float = 0.0  # quote gastado (compra) o recibido aprox. (venta)
    note: str = ""

    @property
    def changed(self) -> bool:
        return self.action in ("bought", "sold")

    def summary(self) -> str:
        if self.action == "bought":
            return f"ENTRÓ: {self.amount_base:.6f} BASE por ~{self.quote_delta:.2f} quote"
        if self.action == "sold":
            return f"SALIÓ: {self.amount_base:.6f} BASE por ~{self.quote_delta:.2f} quote"
        return f"sin acción ({self.note})" if self.note else "sin acción"


def reconcile_trend(
    ex: Exchange,
    *,
    symbol: str,
    signal: TrendSignal,
    market: MarketInfo,
    balances: dict[str, float],
    price: float,
) -> TrendResult:
    free_base = balances["free_base"]
    free_quote = balances["free_quote"]

    if signal.action == "enter":
        spend = free_quote * _BUY_BUFFER
        if spend < market.min_notional:
            return TrendResult(note=f"quote insuficiente para entrar ({free_quote:.2f})")
        amount = ex.fmt_amount(symbol, spend / price)
        if amount * price < market.min_notional:
            return TrendResult(note="importe por debajo del mínimo")
        ex.market_buy_base(symbol, amount)
        return TrendResult("bought", amount, amount * price, signal.reason)

    if signal.action == "exit":
        if free_base * price < market.min_notional:
            return TrendResult(note=f"nada que vender ({free_base:.8f} BASE)")
        amount = ex.fmt_amount(symbol, free_base)
        ex.market_sell_base(symbol, amount)
        return TrendResult("sold", amount, amount * price, signal.reason)

    return TrendResult(note=signal.reason)
