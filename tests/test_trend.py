"""Tests del seguidor de tendencia (bot.trend) y su ejecución (bot.strategy_trend)."""
from __future__ import annotations

from dataclasses import dataclass, field

from bot.exchange import MarketInfo
from bot.strategy_trend import reconcile_trend
from bot.trend import ema, evaluate, high_since

FAST, SLOW, TRAIL = 10, 50, 0.20

_UP = [100.0 + i for i in range(120)]        # tendencia alcista clara
_DOWN = [220.0 - i for i in range(120)]      # tendencia bajista clara

MARKET = MarketInfo(
    symbol="BTC/USDT", base="BTC", quote="USDT",
    min_amount=0.0, min_notional=5.0,
    amount_precision=1e-6, price_precision=0.01,
    taker_fee=0.001, maker_fee=0.001,
)


def _sig(**kw):
    base = dict(
        closes=_UP, price=_UP[-1], in_position=False, high_water=0.0,
        ema_fast_period=FAST, ema_slow_period=SLOW,
        trail_pct=TRAIL, exit_on_cross=True,
    )
    base.update(kw)
    return evaluate(**base)


# --- bot.trend.ema -------------------------------------------------------
def test_ema_constante_es_la_constante():
    assert ema([5.0] * 30, 10) == [5.0] * 30


def test_ema_va_por_detras_en_subida():
    e = ema(_UP, 10)
    assert e[-1] < _UP[-1]          # la EMA retrasa
    assert e[-1] > _UP[-11]         # pero por encima de hace 10 barras


# --- entradas ----------------------------------------------------------
def test_entra_en_tendencia_alcista():
    s = _sig()
    assert s.action == "enter"
    assert s.ema_fast > s.ema_slow
    assert s.uptrend is True


def test_no_entra_si_precio_bajo_la_ema_rapida():
    # último cierre por debajo de la EMA rápida aunque la serie venía subiendo
    closes = _UP[:-1] + [_UP[-1] * 0.80]
    s = _sig(closes=closes, price=closes[-1])
    assert s.action == "hold"


def test_no_entra_en_tendencia_bajista():
    s = _sig(closes=_DOWN, price=_DOWN[-1])
    assert s.action == "hold"
    assert s.uptrend is False


def test_sin_datos_suficientes_hace_hold():
    s = _sig(closes=[100.0] * 10)
    assert s.action == "hold"


# --- salidas ---------------------------------------------------------
def test_sale_por_trailing_stop():
    hw = 200.0
    s = _sig(in_position=True, high_water=hw, price=hw * (1 - TRAIL) - 1.0)
    assert s.action == "exit"
    assert "trailing" in s.reason


def test_mantiene_si_no_toca_el_stop():
    hw = 200.0
    s = _sig(in_position=True, high_water=hw, price=190.0)  # stop en 160
    assert s.action == "hold"
    assert s.stop_price == hw * (1 - TRAIL)


def test_high_water_solo_sube():
    s = _sig(in_position=True, high_water=200.0, price=250.0)
    assert s.high_water == 250.0          # se ajusta al nuevo máximo
    s2 = _sig(in_position=True, high_water=200.0, price=150.0)
    assert s2.high_water == 200.0         # nunca baja


def test_sale_por_cruce_bajista():
    # en posición, el precio no toca el stop, pero las EMAs están cruzadas a la baja
    s = _sig(closes=_DOWN, price=_DOWN[-1], in_position=True, high_water=_DOWN[-1])
    assert s.action == "exit"
    assert "cruce" in s.reason


def test_cruce_bajista_ignorado_si_exit_on_cross_false():
    s = _sig(
        closes=_DOWN, price=_DOWN[-1], in_position=True,
        high_water=_DOWN[-1], exit_on_cross=False,
    )
    assert s.action == "hold"


# --- ejecución (reconcile_trend) -----------------------------------
@dataclass
class FakeExchange:
    bought: list = field(default_factory=list)
    sold: list = field(default_factory=list)

    def fmt_amount(self, symbol, amount):
        return round(amount, 6)

    def market_buy_base(self, symbol, amount):
        self.bought.append(amount)
        return {"id": "b"}

    def market_sell_base(self, symbol, amount):
        self.sold.append(amount)
        return {"id": "s"}


def test_reconcile_entra_gasta_casi_todo_el_quote():
    ex = FakeExchange()
    sig = _sig()  # enter
    r = reconcile_trend(
        ex, symbol="BTC/USDT", signal=sig, market=MARKET,
        balances={"free_base": 0.0, "free_quote": 1000.0}, price=100.0,
    )
    assert r.action == "bought"
    assert ex.bought and 9.0 < ex.bought[0] < 10.0     # ~995/100, con buffer


def test_reconcile_sale_vende_todo_el_base():
    ex = FakeExchange()
    sig = evaluate(
        closes=_DOWN, price=_DOWN[-1], in_position=True, high_water=_DOWN[-1],
        ema_fast_period=FAST, ema_slow_period=SLOW, trail_pct=TRAIL, exit_on_cross=True,
    )
    r = reconcile_trend(
        ex, symbol="BTC/USDT", signal=sig, market=MARKET,
        balances={"free_base": 3.0, "free_quote": 0.0}, price=100.0,
    )
    assert r.action == "sold"
    assert ex.sold == [3.0]


def test_reconcile_no_entra_sin_quote_suficiente():
    ex = FakeExchange()
    r = reconcile_trend(
        ex, symbol="BTC/USDT", signal=_sig(), market=MARKET,
        balances={"free_base": 0.0, "free_quote": 3.0}, price=100.0,
    )
    assert r.action == "none"
    assert not ex.bought


def test_reconcile_hold_no_hace_nada():
    ex = FakeExchange()
    sig = _sig(closes=_DOWN, price=_DOWN[-1])  # hold
    r = reconcile_trend(
        ex, symbol="BTC/USDT", signal=sig, market=MARKET,
        balances={"free_base": 0.0, "free_quote": 1000.0}, price=100.0,
    )
    assert r.action == "none"
    assert not ex.bought and not ex.sold


# --- high_since: máximos que el bot no vio (Mac dormido) ---------------------
_DAY = 86_400_000
_CANDLES = [  # [ts, open, high, low, close, vol]
    [0 * _DAY, 100.0, 130.0, 95.0, 110.0, 1.0],   # día de la entrada (máx previo a la compra)
    [1 * _DAY, 110.0, 125.0, 105.0, 120.0, 1.0],
    [2 * _DAY, 120.0, 140.0, 115.0, 118.0, 1.0],  # pico mientras el bot dormía
    [3 * _DAY, 118.0, 121.0, 112.0, 115.0, 1.0],  # vela en curso
]


def test_high_since_ignora_la_vela_de_entrada():
    # Entrada a mitad del día 0: su máximo (130) puede ser anterior a la compra.
    assert high_since(_CANDLES, since_ms=_DAY // 2) == 140.0
    assert high_since(_CANDLES[:2], since_ms=_DAY // 2) == 125.0


def test_high_since_sin_velas_posteriores_devuelve_cero():
    assert high_since(_CANDLES, since_ms=10 * _DAY) == 0.0
    assert high_since([], since_ms=0) == 0.0


def test_trailing_usa_el_maximo_recuperado():
    # Sin recuperar el pico el stop estaría en 0.8*120=96 y no saldría a 110;
    # con el pico de 140 el stop sube a 112 y 110 lo dispara.
    hw = max(120.0, high_since(_CANDLES, since_ms=_DAY // 2))
    sig = _sig(in_position=True, high_water=hw, price=110.0)
    assert sig.action == "exit"
    assert "trailing" in sig.reason
    assert _sig(in_position=True, high_water=120.0, price=110.0).action == "hold"
