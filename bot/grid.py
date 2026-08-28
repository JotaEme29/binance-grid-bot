"""Matemática pura del grid. Sin efectos secundarios, 100% testeable.

Un "nivel" es una línea de precio del grid. Con `n_levels` líneas hay
`n_levels - 1` escalones. El bot quiere, en todo momento:

  * una orden de COMPRA en cada línea por debajo del precio actual
  * una orden de VENTA  en cada línea por encima del precio actual

dejando una zona muerta alrededor del precio para no cruzar el spread.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class GridLevel:
    index: int
    price: float


@dataclass(frozen=True)
class DesiredOrder:
    level: int
    side: str          # "buy" | "sell"
    price: float
    amount: float      # cantidad en activo BASE


def build_levels(
    lower: float,
    upper: float,
    n_levels: int,
    spacing: str = "geometric",
) -> list[GridLevel]:
    """Devuelve las líneas del grid ordenadas de menor a mayor precio.

    - geometric: separación porcentual constante entre líneas (recomendado
      en cripto, donde los movimientos son multiplicativos).
    - arithmetic: separación absoluta constante.
    """
    if n_levels < 3:
        raise ValueError("n_levels debe ser >= 3")
    if upper <= lower:
        raise ValueError("upper debe ser mayor que lower")

    levels: list[GridLevel] = []
    if spacing == "geometric":
        ratio = (upper / lower) ** (1.0 / (n_levels - 1))
        for i in range(n_levels):
            levels.append(GridLevel(index=i, price=lower * (ratio ** i)))
    elif spacing == "arithmetic":
        step = (upper - lower) / (n_levels - 1)
        for i in range(n_levels):
            levels.append(GridLevel(index=i, price=lower + step * i))
    else:
        raise ValueError(f"spacing desconocido: {spacing!r}")

    return levels


def min_step_pct(levels: list[GridLevel]) -> float:
    """Menor separación relativa entre dos líneas adyacentes (en tanto por uno)."""
    steps = [
        (levels[i + 1].price - levels[i].price) / levels[i].price
        for i in range(len(levels) - 1)
    ]
    return min(steps)


def fee_ok(
    levels: list[GridLevel],
    taker_fee: float,
    min_step_multiple: float,
) -> tuple[bool, float, float]:
    """Comprueba que cada escalón deja beneficio tras comisiones.

    Devuelve (ok, paso_minimo_pct, comision_ida_y_vuelta_pct).
    Regla: paso_minimo >= min_step_multiple * (2 * taker_fee).
    """
    step = min_step_pct(levels)
    round_trip = 2.0 * taker_fee
    return step >= min_step_multiple * round_trip, step, round_trip


def desired_orders(
    levels: list[GridLevel],
    price: float,
    order_value_quote: float,
    dead_band_pct: float,
    max_orders_per_side: int,
) -> list[DesiredOrder]:
    """Órdenes que el grid quiere tener vivas dado el precio actual.

    - Compras: líneas con precio <= price * (1 - dead_band_pct).
    - Ventas:  líneas con precio >= price * (1 + dead_band_pct).
    - Se priorizan las líneas más cercanas al precio y se recorta a
      `max_orders_per_side` por lado.
    - `amount` se calcula para que cada orden valga ~`order_value_quote`.
    """
    if price <= 0:
        raise ValueError("price debe ser positivo")

    lo = price * (1.0 - dead_band_pct)
    hi = price * (1.0 + dead_band_pct)

    buys: list[DesiredOrder] = []
    sells: list[DesiredOrder] = []
    for lv in levels:
        if lv.price <= lo:
            buys.append(
                DesiredOrder(lv.index, "buy", lv.price, order_value_quote / lv.price)
            )
        elif lv.price >= hi:
            sells.append(
                DesiredOrder(lv.index, "sell", lv.price, order_value_quote / lv.price)
            )

    # Más cercanas al precio primero.
    buys.sort(key=lambda o: o.price, reverse=True)
    sells.sort(key=lambda o: o.price)

    return buys[:max_orders_per_side] + sells[:max_orders_per_side]


def client_order_id(grid_id: str, level: int, side: str) -> str:
    """ID de cliente compacto y determinista para reconstruir el grid.

    Formato: g<grid_id>L<nivel:02d><B|S>   (<= 36 chars, charset válido en Binance)
    """
    side_char = "B" if side == "buy" else "S"
    return f"g{grid_id}L{level:02d}{side_char}"


def parse_client_order_id(client_id: str, grid_id: str) -> tuple[int, str] | None:
    """Inverso de `client_order_id`. Devuelve (nivel, side) o None si no es nuestro."""
    prefix = f"g{grid_id}L"
    if not client_id.startswith(prefix):
        return None
    rest = client_id[len(prefix):]
    if len(rest) != 3 or rest[-1] not in ("B", "S"):
        return None
    try:
        level = int(rest[:2])
    except ValueError:
        return None
    return level, ("buy" if rest[-1] == "B" else "sell")
