"""Tests de la reconciliación del grid con un exchange simulado."""
from __future__ import annotations

from dataclasses import dataclass, field

from bot.exchange import MarketInfo, ParsedOrder
from bot.grid import client_order_id
from bot.strategy import reconcile

SYMBOL = "BTC/USDT"
GRID_ID = "abc123"
PRICE = 100_000.0

MARKET = MarketInfo(
    symbol=SYMBOL,
    base="BTC",
    quote="USDT",
    min_amount=0.0,
    min_notional=5.0,
    amount_precision=1e-6,
    price_precision=0.01,
    taker_fee=0.001,
    maker_fee=0.001,
)


@dataclass
class FakeExchange:
    """Implementa solo lo que usa `reconcile`."""

    open_grid: list[ParsedOrder] = field(default_factory=list)
    placed: list[tuple[int, str, float, float]] = field(default_factory=list)
    canceled: list[str] = field(default_factory=list)

    def grid_orders(self, symbol: str, grid_id: str) -> list[ParsedOrder]:
        return list(self.open_grid)

    def fmt_amount(self, symbol: str, amount: float) -> float:
        return round(amount, 6)

    def fmt_price(self, symbol: str, price: float) -> float:
        return round(price, 2)

    def cancel(self, symbol: str, order_id: str) -> None:
        self.canceled.append(order_id)

    def place_limit(self, symbol, grid_id, level, side, amount, price) -> dict:
        self.placed.append((level, side, amount, price))
        return {"id": f"new-{level}-{side}"}


COMMON = dict(
    symbol=SYMBOL,
    grid_id=GRID_ID,
    lower=90_000.0,
    upper=110_000.0,
    n_levels=21,
    spacing="geometric",
    dead_band_pct=0.0015,
    max_orders_per_side=6,
    order_value_quote=12.0,
    price=PRICE,
    market=MARKET,
    max_position_pct=0.70,
)


def _balances(free_base: float, free_quote: float) -> dict[str, float]:
    """Balances coherentes: nada bloqueado, total == free."""
    return dict(
        free_base=free_base,
        free_quote=free_quote,
        total_base=free_base,
        total_quote=free_quote,
    )


def _equity(bal: dict[str, float]) -> float:
    return bal["total_quote"] + bal["total_base"] * PRICE


def test_libro_vacio_coloca_ambos_lados_con_tope() -> None:
    bal = _balances(free_base=0.001, free_quote=200.0)  # equity ~300, base ~33%
    ex = FakeExchange()
    res = reconcile(ex, equity_quote=_equity(bal), balances=bal, **COMMON)

    buys = [p for p in ex.placed if p[1] == "buy"]
    sells = [p for p in ex.placed if p[1] == "sell"]
    assert len(buys) == 6            # tope max_orders_per_side
    assert len(sells) == 6
    assert res.placed_buys == 6
    assert res.placed_sells == 6
    assert res.canceled == 0
    assert all(p[3] < PRICE for p in buys)
    assert all(p[3] > PRICE for p in sells)


def test_ordenes_correctas_no_generan_cambios() -> None:
    bal = _balances(free_base=0.001, free_quote=200.0)
    ex1 = FakeExchange()
    reconcile(ex1, equity_quote=_equity(bal), balances=bal, **COMMON)

    existing = [
        ParsedOrder(
            id=client_order_id(GRID_ID, lvl, side),
            client_id=client_order_id(GRID_ID, lvl, side),
            level=lvl,
            side=side,
            price=price,
            amount=amount,
            remaining=amount,
        )
        for (lvl, side, amount, price) in ex1.placed
    ]
    ex2 = FakeExchange(open_grid=existing)
    res = reconcile(ex2, equity_quote=_equity(bal), balances=bal, **COMMON)

    assert ex2.placed == []
    assert ex2.canceled == []
    assert res.changed is False


def test_orden_intrusa_se_cancela() -> None:
    bal = _balances(free_base=0.001, free_quote=200.0)
    stray = ParsedOrder(
        id="stray-1",
        client_id=client_order_id(GRID_ID, 0, "sell"),  # nivel 0 = precio mínimo, jamás sería venta
        level=0,
        side="sell",
        price=90_000.0,
        amount=0.0001,
        remaining=0.0001,
    )
    ex = FakeExchange(open_grid=[stray])
    res = reconcile(ex, equity_quote=_equity(bal), balances=bal, **COMMON)
    assert "stray-1" in ex.canceled
    assert res.canceled == 1


def test_sin_quote_suficiente_salta_compras() -> None:
    # base ~30 USDT (60% < tope), pero solo 20 USDT libres => 1 compra de 12.
    bal = _balances(free_base=0.0003, free_quote=20.0)
    ex = FakeExchange()
    res = reconcile(ex, equity_quote=_equity(bal), balances=bal, **COMMON)
    buys = [p for p in ex.placed if p[1] == "buy"]
    assert len(buys) == 1
    assert any(r == "sin_quote" for _, _, r in res.skipped)


def test_exposicion_base_alta_bloquea_compras() -> None:
    # base 1000 USDT sobre equity 1200 => 83% > 70%
    bal = _balances(free_base=0.01, free_quote=200.0)
    ex = FakeExchange()
    res = reconcile(ex, equity_quote=_equity(bal), balances=bal, **COMMON)
    assert res.placed_buys == 0
    assert any(r == "max_position" for _, _, r in res.skipped)
    assert res.placed_sells > 0  # las ventas sí se colocan


def test_notional_por_debajo_del_minimo_se_salta() -> None:
    bal = _balances(free_base=0.001, free_quote=200.0)
    ex = FakeExchange()
    common = {**COMMON, "order_value_quote": 3.0}  # < min_notional 5
    res = reconcile(ex, equity_quote=_equity(bal), balances=bal, **common)
    assert ex.placed == []
    assert all(r == "notional<min" for _, _, r in res.skipped)
