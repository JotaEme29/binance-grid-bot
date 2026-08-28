"""Tests de la matemática pura del grid."""
from __future__ import annotations

import math

import pytest

from bot.grid import (
    build_levels,
    client_order_id,
    desired_orders,
    fee_ok,
    min_step_pct,
    parse_client_order_id,
)


# --------------------------------------------------------------------- #
#  build_levels
# --------------------------------------------------------------------- #
def test_build_levels_geometric_basico() -> None:
    levels = build_levels(100.0, 200.0, 11, "geometric")
    assert len(levels) == 11
    assert levels[0].price == pytest.approx(100.0)
    assert levels[-1].price == pytest.approx(200.0)
    # ratio constante entre líneas consecutivas
    ratios = [levels[i + 1].price / levels[i].price for i in range(len(levels) - 1)]
    assert all(r == pytest.approx(ratios[0]) for r in ratios)
    # índices correlativos
    assert [lv.index for lv in levels] == list(range(11))


def test_build_levels_arithmetic_paso_constante() -> None:
    levels = build_levels(100.0, 200.0, 6, "arithmetic")
    diffs = [levels[i + 1].price - levels[i].price for i in range(len(levels) - 1)]
    assert all(d == pytest.approx(20.0) for d in diffs)


def test_build_levels_monotono() -> None:
    levels = build_levels(90_000.0, 110_000.0, 21, "geometric")
    prices = [lv.price for lv in levels]
    assert prices == sorted(prices)


@pytest.mark.parametrize(
    "lower,upper,n",
    [(100.0, 100.0, 5), (200.0, 100.0, 5), (100.0, 200.0, 2)],
)
def test_build_levels_invalidos(lower: float, upper: float, n: int) -> None:
    with pytest.raises(ValueError):
        build_levels(lower, upper, n, "geometric")


def test_build_levels_spacing_desconocido() -> None:
    with pytest.raises(ValueError):
        build_levels(100.0, 200.0, 5, "logaritmico")


# --------------------------------------------------------------------- #
#  fees
# --------------------------------------------------------------------- #
def test_min_step_pct_geometric() -> None:
    levels = build_levels(100.0, 200.0, 11, "geometric")
    expected = (200.0 / 100.0) ** (1 / 10) - 1
    assert min_step_pct(levels) == pytest.approx(expected)


def test_fee_ok_true_cuando_escalon_amplio() -> None:
    levels = build_levels(100.0, 200.0, 11, "geometric")  # escalón ~7.2%
    ok, step, round_trip = fee_ok(levels, taker_fee=0.001, min_step_multiple=3.0)
    assert ok is True
    assert step > 3 * round_trip


def test_fee_ok_false_cuando_escalon_estrecho() -> None:
    levels = build_levels(100.0, 101.0, 21, "geometric")  # escalón ~0.05%
    ok, _, _ = fee_ok(levels, taker_fee=0.001, min_step_multiple=3.0)
    assert ok is False


# --------------------------------------------------------------------- #
#  desired_orders
# --------------------------------------------------------------------- #
def test_desired_orders_lados_correctos() -> None:
    levels = build_levels(100.0, 200.0, 11, "geometric")
    orders = desired_orders(levels, price=150.0, order_value_quote=10.0,
                            dead_band_pct=0.0, max_orders_per_side=99)
    for o in orders:
        if o.side == "buy":
            assert o.price <= 150.0
        else:
            assert o.price >= 150.0


def test_desired_orders_zona_muerta_excluye_cercanas() -> None:
    levels = build_levels(100.0, 200.0, 101, "geometric")
    price = 150.0
    orders = desired_orders(levels, price=price, order_value_quote=10.0,
                            dead_band_pct=0.02, max_orders_per_side=99)
    for o in orders:
        assert not (price * 0.98 < o.price < price * 1.02)


def test_desired_orders_respeta_tope_por_lado() -> None:
    levels = build_levels(100.0, 200.0, 51, "geometric")
    orders = desired_orders(levels, price=150.0, order_value_quote=10.0,
                            dead_band_pct=0.0, max_orders_per_side=3)
    buys = [o for o in orders if o.side == "buy"]
    sells = [o for o in orders if o.side == "sell"]
    assert len(buys) == 3
    assert len(sells) == 3
    # las compras devueltas son las más altas (más cercanas al precio)
    all_buys_below = sorted((lv.price for lv in levels if lv.price <= 150.0), reverse=True)
    assert [o.price for o in buys] == pytest.approx(all_buys_below[:3])


def test_desired_orders_amount_coincide_con_valor() -> None:
    levels = build_levels(100.0, 200.0, 11, "geometric")
    orders = desired_orders(levels, price=150.0, order_value_quote=12.0,
                            dead_band_pct=0.0, max_orders_per_side=99)
    for o in orders:
        assert o.price * o.amount == pytest.approx(12.0)


def test_desired_orders_precio_invalido() -> None:
    levels = build_levels(100.0, 200.0, 11, "geometric")
    with pytest.raises(ValueError):
        desired_orders(levels, price=0.0, order_value_quote=10.0,
                       dead_band_pct=0.0, max_orders_per_side=5)


# --------------------------------------------------------------------- #
#  client order id
# --------------------------------------------------------------------- #
def test_client_order_id_roundtrip() -> None:
    gid = "a1b2c3"
    for level in (0, 7, 20, 99):
        for side in ("buy", "sell"):
            cid = client_order_id(gid, level, side)
            assert len(cid) <= 36
            assert parse_client_order_id(cid, gid) == (level, side)


def test_parse_client_order_id_rechaza_otro_grid() -> None:
    cid = client_order_id("aaaaaa", 5, "buy")
    assert parse_client_order_id(cid, "bbbbbb") is None


def test_parse_client_order_id_rechaza_ajenas() -> None:
    assert parse_client_order_id("x-web-12345", "aaaaaa") is None
    assert parse_client_order_id("", "aaaaaa") is None
