"""Reconciliación del grid: lleva las órdenes vivas al estado deseado.

Diseño pensado para un cron poco frecuente (p. ej. cada 15 min) sobre un
runner efímero (GitHub Actions):

  * Las órdenes límite quedan RESIDENTES en Binance. El exchange es la
    fuente de verdad; el bot solo "mantiene" el grid.
  * Cada orden lleva un clientOrderId determinista (grid_id + nivel + lado),
    así que el estado se reconstruye leyendo las órdenes abiertas.
  * Cuando una compra en el nivel L se ejecuta, en la siguiente pasada la
    reconciliación coloca de forma natural una venta por encima y rearma
    la compra si hay saldo: eso ES el grid.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

import ccxt

from .exchange import Exchange, MarketInfo
from .grid import DesiredOrder, build_levels, desired_orders

log = logging.getLogger("gridbot.strategy")

# Tolerancia relativa para considerar que dos precios son "el mismo nivel".
_PRICE_TOL = 1e-4


@dataclass
class ReconcileResult:
    placed_buys: int = 0
    placed_sells: int = 0
    canceled: int = 0
    skipped: list[tuple[int, str, str]] = field(default_factory=list)  # (nivel, lado, motivo)
    errors: list[str] = field(default_factory=list)

    def summary(self) -> str:
        parts = [
            f"compras+{self.placed_buys}",
            f"ventas+{self.placed_sells}",
            f"canceladas {self.canceled}",
        ]
        if self.skipped:
            reasons: dict[str, int] = {}
            for _, _, r in self.skipped:
                reasons[r] = reasons.get(r, 0) + 1
            parts.append("saltadas " + ", ".join(f"{k}={v}" for k, v in reasons.items()))
        if self.errors:
            parts.append(f"errores {len(self.errors)}")
        return " | ".join(parts)

    @property
    def changed(self) -> bool:
        return bool(self.placed_buys or self.placed_sells or self.canceled or self.errors)


def reconcile(
    ex: Exchange,
    *,
    symbol: str,
    grid_id: str,
    lower: float,
    upper: float,
    n_levels: int,
    spacing: str,
    dead_band_pct: float,
    max_orders_per_side: int,
    order_value_quote: float,
    price: float,
    equity_quote: float,
    balances: dict[str, float],
    market: MarketInfo,
    max_position_pct: float,
) -> ReconcileResult:
    """Coloca / cancela órdenes hasta dejar el grid en su estado deseado."""
    res = ReconcileResult()

    levels = build_levels(lower, upper, n_levels, spacing)
    want: list[DesiredOrder] = desired_orders(
        levels, price, order_value_quote, dead_band_pct, max_orders_per_side
    )
    want_keys = {(o.level, o.side): o for o in want}

    have = ex.grid_orders(symbol, grid_id)
    have_keys = {(o.level, o.side): o for o in have}

    # --- 1. Cancelar lo que sobra o está descolocado ------------------
    freed_quote = 0.0
    freed_base = 0.0
    for key, o in have_keys.items():
        wanted = want_keys.get(key)
        misplaced = wanted is not None and abs(o.price - wanted.price) / wanted.price > _PRICE_TOL
        if wanted is None or misplaced:
            try:
                ex.cancel(symbol, o.id)
                res.canceled += 1
                if o.side == "buy":
                    freed_quote += o.remaining * o.price
                else:
                    freed_base += o.remaining
            except (ccxt.InvalidOrder, ccxt.ExchangeError) as exc:
                res.errors.append(f"cancel {o.client_id}: {exc}")

    # --- 2. Presupuesto disponible por lado --------------------------
    budget_quote = balances["free_quote"] + freed_quote
    budget_base = balances["free_base"] + freed_base

    base_value = balances["total_base"] * price
    base_ratio = base_value / equity_quote if equity_quote > 0 else 1.0
    buys_blocked = base_ratio >= max_position_pct
    if buys_blocked:
        log.info(
            "Compras bloqueadas: exposición base %.1f%% >= tope %.1f%%",
            base_ratio * 100, max_position_pct * 100,
        )

    # --- 3. Colocar lo que falta (más cerca del precio primero) ------
    for o in want:  # `want` ya viene ordenado por cercanía al precio
        if (o.level, o.side) in have_keys:
            existing = have_keys[(o.level, o.side)]
            if abs(existing.price - o.price) / o.price <= _PRICE_TOL:
                continue  # ya está bien colocada

        amount = ex.fmt_amount(symbol, o.amount)
        notional = amount * o.price

        if amount < market.min_amount or notional < market.min_notional:
            res.skipped.append((o.level, o.side, "notional<min"))
            continue

        if o.side == "buy":
            if buys_blocked:
                res.skipped.append((o.level, o.side, "max_position"))
                continue
            if notional > budget_quote:
                res.skipped.append((o.level, o.side, "sin_quote"))
                continue
        else:  # sell
            if amount > budget_base:
                res.skipped.append((o.level, o.side, "sin_base"))
                continue

        try:
            ex.place_limit(symbol, grid_id, o.level, o.side, amount, o.price)
            if o.side == "buy":
                budget_quote -= notional
                res.placed_buys += 1
            else:
                budget_base -= amount
                res.placed_sells += 1
        except ccxt.InsufficientFunds as exc:
            res.skipped.append((o.level, o.side, "insufficient_funds"))
            log.warning("Fondos insuficientes en nivel %s %s: %s", o.level, o.side, exc)
        except (ccxt.InvalidOrder, ccxt.ExchangeError) as exc:
            res.errors.append(f"place L{o.level} {o.side}: {exc}")

    return res
