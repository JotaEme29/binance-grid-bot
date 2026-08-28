"""Inicializa (o reinicia) el grid.

Qué hace, en orden:
  1. Valida que cada escalón deja beneficio tras comisiones.
  2. Cancela TODAS las órdenes abiertas del símbolo (borrón y cuenta nueva).
  3. Compra a mercado el inventario base necesario para cubrir las ventas
     del grid, respetando `max_base_alloc_pct`.
  4. Guarda el estado nuevo (grid_id, equity inicial, valor por orden).
  5. Coloca el grid completo mediante una reconciliación.

Uso:
    python -m scripts.init_grid --yes
    python -m scripts.init_grid --yes --force     # ignora avisos de rango/fees
"""
from __future__ import annotations

import argparse
import sys
import time

from bot.config import load_config
from bot.exchange import Exchange
from bot.grid import build_levels, fee_ok
from bot.logging_setup import setup_logging
from bot.notify import Notifier
from bot.state import BotState, save_state
from bot.strategy import reconcile

log = setup_logging()


def main() -> int:
    parser = argparse.ArgumentParser(description="Inicializa el grid bot.")
    parser.add_argument("--yes", action="store_true", help="confirma la ejecución real")
    parser.add_argument("--force", action="store_true", help="ignora avisos de rango y comisiones")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    cfg = load_config(args.config)
    notifier = Notifier(cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id)

    ex = Exchange(
        cfg.secrets.binance_api_key,
        cfg.secrets.binance_api_secret,
        testnet=cfg.secrets.binance_testnet,
        dry_run=cfg.runtime.dry_run,
    )
    mi = ex.market_info(cfg.symbol)

    # --- 1. Comprobación de comisiones -------------------------------
    levels = build_levels(cfg.grid.lower, cfg.grid.upper, cfg.grid.n_levels, cfg.grid.spacing)
    ok, step_pct, round_trip = fee_ok(levels, cfg.fees.taker_fee, cfg.fees.min_step_fee_multiple)
    log.info(
        "Escalón mínimo: %.3f%% | comisión ida+vuelta: %.3f%% | requisito: %.1fx",
        step_pct * 100, round_trip * 100, cfg.fees.min_step_fee_multiple,
    )
    if not ok and not args.force:
        log.error(
            "El escalón del grid es demasiado pequeño frente a las comisiones. "
            "Amplía el rango, baja n_levels o usa --force si lo asumes."
        )
        return 2

    equity, price, bal = ex.equity_quote(cfg.symbol)
    log.info("Equity inicial: %.2f %s | precio: %.6g", equity, mi.quote, price)

    # --- Validaciones de cordura -----------------------------------
    if not (cfg.grid.lower < price < cfg.grid.upper) and not args.force:
        log.error(
            "El precio actual (%.6g) está fuera del rango [%.6g, %.6g]. "
            "Ajusta el rango o usa --force.",
            price, cfg.grid.lower, cfg.grid.upper,
        )
        return 2

    order_value = cfg.sizing.order_value_quote
    if order_value < mi.min_notional * 1.2 and not args.force:
        log.error(
            "order_value_quote (%.2f) demasiado cerca del mínimo de Binance (%.2f). Súbelo.",
            order_value, mi.min_notional,
        )
        return 2

    if not args.yes:
        log.warning("Ejecución en seco. Añade --yes para lanzar de verdad.")
        return 1

    # --- 2. Borrón y cuenta nueva ---------------------------------
    canceled = ex.cancel_all(cfg.symbol)
    log.info("Órdenes canceladas: %d", canceled)

    # --- 3. Inventario base --------------------------------------
    target_base_value = min(
        order_value * cfg.grid.max_orders_per_side,
        cfg.sizing.max_base_alloc_pct * equity,
    )
    current_base_value = bal["total_base"] * price
    delta_value = target_base_value - current_base_value
    log.info(
        "Inventario base objetivo: %.2f %s (actual %.2f). Diferencia: %.2f",
        target_base_value, mi.quote, current_base_value, delta_value,
    )
    if delta_value >= mi.min_notional:
        ex.market_buy_base(cfg.symbol, delta_value / price)
        time.sleep(1.0)  # deja que Binance actualice el balance
    else:
        log.info("No hace falta comprar más base.")

    # Reeleer estado tras la compra.
    equity, price, bal = ex.equity_quote(cfg.symbol)
    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())

    # --- 4. Estado nuevo ----------------------------------------
    state = BotState(
        grid_id=cfg.grid_id,
        halted=False,
        halt_reason="",
        start_equity=equity,
        peak_equity=equity,
        order_value_quote=order_value,
        last_trade_ts=int(time.time() * 1000),  # ignora trades anteriores
        last_run_iso=now_iso,
        last_resize_iso=now_iso,
        last_heartbeat_iso=now_iso,
    )
    save_state(cfg.secrets.state_dir, state)

    # --- 5. Colocar el grid -----------------------------------
    res = reconcile(
        ex,
        symbol=cfg.symbol,
        grid_id=cfg.grid_id,
        lower=cfg.grid.lower,
        upper=cfg.grid.upper,
        n_levels=cfg.grid.n_levels,
        spacing=cfg.grid.spacing,
        dead_band_pct=cfg.grid.dead_band_pct,
        max_orders_per_side=cfg.grid.max_orders_per_side,
        order_value_quote=order_value,
        price=price,
        equity_quote=equity,
        balances=bal,
        market=mi,
        max_position_pct=cfg.sizing.max_position_pct,
    )
    log.info("Grid colocado: %s", res.summary())

    notifier.send(
        f"🟢 <b>Grid iniciado</b> {cfg.symbol}\n"
        f"grid_id: {cfg.grid_id}\n"
        f"Rango: {cfg.grid.lower:.6g} – {cfg.grid.upper:.6g} ({cfg.grid.n_levels} líneas)\n"
        f"Equity inicial: {equity:.2f} {mi.quote}\n"
        f"Valor/orden: {order_value:.2f} {mi.quote}\n"
        f"Órdenes: {res.summary()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
