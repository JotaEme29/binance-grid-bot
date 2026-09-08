"""Envoltura fina sobre ccxt para Binance Spot.

- Reintentos con backoff SOLO en errores de red / disponibilidad.
- `dry_run=True`: los métodos que MODIFICAN estado (crear/cancelar órdenes)
  se registran pero no se envían. Los de lectura siempre consultan de verdad.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass

import ccxt
from tenacity import (
    before_sleep_log,
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .grid import client_order_id, parse_client_order_id

log = logging.getLogger("gridbot.exchange")

# Errores transitorios que merecen reintento.
_TRANSIENT = (
    ccxt.NetworkError,
    ccxt.RequestTimeout,
    ccxt.DDoSProtection,
    ccxt.ExchangeNotAvailable,
)
TRANSIENT_EXCEPTIONS = _TRANSIENT

_retry = retry(
    retry=retry_if_exception_type(_TRANSIENT),
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    before_sleep=before_sleep_log(log, logging.WARNING),
    reraise=True,
)


@dataclass(frozen=True)
class MarketInfo:
    symbol: str
    base: str
    quote: str
    min_amount: float
    min_notional: float
    amount_precision: float
    price_precision: float
    taker_fee: float
    maker_fee: float


@dataclass(frozen=True)
class ParsedOrder:
    id: str
    client_id: str
    level: int
    side: str          # "buy" | "sell"
    price: float
    amount: float
    remaining: float


class Exchange:
    """Operaciones de alto nivel que necesita el bot."""

    def __init__(
        self,
        api_key: str | None,
        api_secret: str | None,
        *,
        testnet: bool = False,
        dry_run: bool = False,
    ) -> None:
        self.dry_run = dry_run
        self.public_only = not (api_key and api_secret)
        params: dict = {
            "timeout": 30000,  # 30 s de timeout para tolerar picos de latencia de Binance
            "enableRateLimit": True,
            "options": {
                "defaultType": "spot",
                "adjustForTimeDifference": True,
                # Solo mercados spot y sin metadatos de red/retiros: evita
                # llamadas firmadas a /sapi/ al cargar mercados y arranca antes.
                "fetchCurrencies": False,
                "fetchMarkets": ["spot"],
            },
        }
        if not self.public_only:
            params["apiKey"] = api_key
            params["secret"] = api_secret
        self._client = ccxt.binance(params)
        if testnet:
            self._client.set_sandbox_mode(True)
            log.warning("Binance en modo TESTNET (dinero falso).")
        self._load_markets()

    @_retry
    def _load_markets(self) -> None:
        self._client.load_markets()

    @classmethod
    def public(cls, *, testnet: bool = False) -> "Exchange":
        """Instancia solo para datos públicos (OHLCV, precios): sin claves."""
        return cls(None, None, testnet=testnet, dry_run=True)

    # --------------------------------------------------------------- #
    #  Lectura
    # --------------------------------------------------------------- #
    @_retry
    def market_info(self, symbol: str) -> MarketInfo:
        m = self._client.market(symbol)
        limits = m.get("limits", {})
        cost_min = (limits.get("cost") or {}).get("min")
        amount_min = (limits.get("amount") or {}).get("min")
        return MarketInfo(
            symbol=symbol,
            base=m["base"],
            quote=m["quote"],
            min_amount=float(amount_min) if amount_min else 0.0,
            min_notional=float(cost_min) if cost_min else 5.0,  # Binance ~5 USDT por defecto
            amount_precision=float(m["precision"]["amount"]),
            price_precision=float(m["precision"]["price"]),
            taker_fee=float(m.get("taker") or 0.001),
            maker_fee=float(m.get("maker") or 0.001),
        )

    @_retry
    def last_price(self, symbol: str) -> float:
        return float(self._client.fetch_ticker(symbol)["last"])

    @_retry
    def balances(self, base: str, quote: str) -> dict[str, float]:
        b = self._client.fetch_balance()
        return {
            "free_base": float(b.get(base, {}).get("free", 0.0) or 0.0),
            "free_quote": float(b.get(quote, {}).get("free", 0.0) or 0.0),
            "total_base": float(b.get(base, {}).get("total", 0.0) or 0.0),
            "total_quote": float(b.get(quote, {}).get("total", 0.0) or 0.0),
        }

    def equity_quote(self, symbol: str) -> tuple[float, float, dict[str, float]]:
        """Devuelve (equity_total_en_quote, precio, balances)."""
        mi = self.market_info(symbol)
        price = self.last_price(symbol)
        bal = self.balances(mi.base, mi.quote)
        equity = bal["total_quote"] + bal["total_base"] * price
        return equity, price, bal

    @_retry
    def open_orders(self, symbol: str) -> list[dict]:
        return list(self._client.fetch_open_orders(symbol))

    def grid_orders(self, symbol: str, grid_id: str) -> list[ParsedOrder]:
        """Órdenes abiertas que pertenecen a ESTE grid (por clientOrderId)."""
        out: list[ParsedOrder] = []
        for o in self.open_orders(symbol):
            cid = o.get("clientOrderId") or ""
            parsed = parse_client_order_id(cid, grid_id)
            if parsed is None:
                continue
            level, side = parsed
            out.append(
                ParsedOrder(
                    id=str(o["id"]),
                    client_id=cid,
                    level=level,
                    side=side,
                    price=float(o["price"]),
                    amount=float(o["amount"]),
                    remaining=float(o.get("remaining") or o["amount"]),
                )
            )
        return out

    @_retry
    def recent_trades(self, symbol: str, since_ms: int | None) -> list[dict]:
        return list(self._client.fetch_my_trades(symbol, since=since_ms, limit=200))

    @_retry
    def ohlcv(
        self, symbol: str, timeframe: str, since_ms: int | None, limit: int
    ) -> list[list[float]]:
        return list(self._client.fetch_ohlcv(symbol, timeframe, since=since_ms, limit=limit))

    # --------------------------------------------------------------- #
    #  Formato
    # --------------------------------------------------------------- #
    def fmt_amount(self, symbol: str, amount: float) -> float:
        return float(self._client.amount_to_precision(symbol, amount))

    def fmt_price(self, symbol: str, price: float) -> float:
        return float(self._client.price_to_precision(symbol, price))

    # --------------------------------------------------------------- #
    #  Escritura (respeta dry_run)
    # --------------------------------------------------------------- #
    @_retry
    def place_limit(
        self, symbol: str, grid_id: str, level: int, side: str, amount: float, price: float
    ) -> dict:
        amount = self.fmt_amount(symbol, amount)
        price = self.fmt_price(symbol, price)
        cid = client_order_id(grid_id, level, side)
        if self.dry_run:
            log.info("[dry_run] LIMIT %s %s x%s @ %s (cid=%s)", side, symbol, amount, price, cid)
            return {"id": f"dry-{cid}", "clientOrderId": cid, "dry_run": True}
        order = self._client.create_order(
            symbol, "limit", side, amount, price, {"clientOrderId": cid}
        )
        log.info("LIMIT %s %s x%s @ %s -> id=%s", side, symbol, amount, price, order.get("id"))
        return order

    @_retry
    def market_buy_base(self, symbol: str, amount: float) -> dict:
        amount = self.fmt_amount(symbol, amount)
        if self.dry_run:
            log.info("[dry_run] MARKET buy %s x%s", symbol, amount)
            return {"id": "dry-market-buy", "dry_run": True}
        order = self._client.create_order(symbol, "market", "buy", amount)
        log.info("MARKET buy %s x%s -> id=%s", symbol, amount, order.get("id"))
        return order

    @_retry
    def market_sell_base(self, symbol: str, amount: float) -> dict:
        amount = self.fmt_amount(symbol, amount)
        if self.dry_run:
            log.info("[dry_run] MARKET sell %s x%s", symbol, amount)
            return {"id": "dry-market-sell", "dry_run": True}
        order = self._client.create_order(symbol, "market", "sell", amount)
        log.info("MARKET sell %s x%s -> id=%s", symbol, amount, order.get("id"))
        return order

    @_retry
    def cancel(self, symbol: str, order_id: str) -> None:
        if self.dry_run:
            log.info("[dry_run] cancel %s %s", symbol, order_id)
            return
        try:
            self._client.cancel_order(order_id, symbol)
            log.info("Cancelada orden %s", order_id)
        except ccxt.OrderNotFound:
            log.info("Orden %s ya no existe (nada que cancelar).", order_id)

    @_retry
    def cancel_all(self, symbol: str) -> int:
        orders = self.open_orders(symbol)
        if self.dry_run:
            log.info("[dry_run] cancel_all %s (%d órdenes)", symbol, len(orders))
            return len(orders)
        n = 0
        for o in orders:
            try:
                self._client.cancel_order(o["id"], symbol)
                n += 1
            except ccxt.OrderNotFound:
                pass
        log.warning("Canceladas %d órdenes de %s", n, symbol)
        return n
