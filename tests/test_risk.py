"""Tests de los frenos de seguridad."""
from __future__ import annotations

from bot.risk import evaluate

BASE = dict(
    grid_lower=90_000.0,
    grid_upper=110_000.0,
    min_equity_quote=150.0,
    max_drawdown_pct=12.0,
    price_band_buffer_pct=0.02,
)


def test_ok_cuando_todo_sano() -> None:
    d = evaluate(equity_quote=180.0, price=100_000.0, peak_equity=180.0, **BASE)
    assert d.action == "ok"
    assert d.flatten is False


def test_actualiza_peak_equity() -> None:
    d = evaluate(equity_quote=200.0, price=100_000.0, peak_equity=180.0, **BASE)
    assert d.action == "ok"
    assert d.new_peak_equity == 200.0


def test_halt_por_suelo_de_equity() -> None:
    d = evaluate(equity_quote=149.0, price=100_000.0, peak_equity=180.0, **BASE)
    assert d.action == "halt"
    assert d.flatten is True
    assert "suelo" in d.reason.lower()


def test_halt_por_drawdown() -> None:
    # peak 200, ahora 170 => -15% > 12%
    d = evaluate(equity_quote=170.0, price=100_000.0, peak_equity=200.0, **BASE)
    assert d.action == "halt"
    assert d.flatten is True
    assert "drawdown" in d.reason.lower()


def test_halt_por_precio_debajo_del_rango() -> None:
    # 90_000 * (1 - 0.02) = 88_200
    d = evaluate(equity_quote=175.0, price=88_000.0, peak_equity=180.0, **BASE)
    assert d.action == "halt"
    assert d.flatten is True


def test_halt_por_precio_encima_del_rango_no_vende() -> None:
    # 110_000 * (1 + 0.02) = 112_200
    d = evaluate(equity_quote=185.0, price=113_000.0, peak_equity=180.0, **BASE)
    assert d.action == "halt"
    assert d.flatten is False


def test_borde_del_rango_no_dispara() -> None:
    d = evaluate(equity_quote=180.0, price=89_000.0, peak_equity=180.0, **BASE)
    assert d.action == "ok"  # 89_000 > 88_200
