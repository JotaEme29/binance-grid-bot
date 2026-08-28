"""Parada de emergencia: cancela todo, (opcional) vende el base a USDT y
marca el bot como PARADO.

Uso:
    python -m scripts.panic_close --yes            # cancela y vende a mercado
    python -m scripts.panic_close --yes --no-sell  # solo cancela órdenes
"""
from __future__ import annotations

import argparse
import sys

from bot.config import load_config
from bot.exchange import Exchange
from bot.logging_setup import setup_logging
from bot.notify import Notifier
from bot.state import load_state, save_state

log = setup_logging()


def main() -> int:
    parser = argparse.ArgumentParser(description="Parada de emergencia del grid bot.")
    parser.add_argument("--yes", action="store_true", help="confirma la ejecución")
    parser.add_argument("--no-sell", action="store_true", help="no vender el base a mercado")
    parser.add_argument("--config", default="config.yaml")
    args = parser.parse_args()

    if not args.yes:
        log.warning("Añade --yes para ejecutar la parada de emergencia.")
        return 1

    cfg = load_config(args.config)
    notifier = Notifier(cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id)
    ex = Exchange(
        cfg.secrets.binance_api_key,
        cfg.secrets.binance_api_secret,
        testnet=cfg.secrets.binance_testnet,
        dry_run=cfg.runtime.dry_run,
    )
    mi = ex.market_info(cfg.symbol)

    canceled = ex.cancel_all(cfg.symbol)
    log.warning("Órdenes canceladas: %d", canceled)

    sold = 0.0
    if not args.no_sell:
        bal = ex.balances(mi.base, mi.quote)
        price = ex.last_price(cfg.symbol)
        if bal["free_base"] * price >= mi.min_notional:
            ex.market_sell_base(cfg.symbol, bal["free_base"])
            sold = bal["free_base"]
        else:
            log.info("Base libre insignificante; no se vende.")

    state = load_state(cfg.secrets.state_dir)
    state.mark_halted("panic_close manual")
    save_state(cfg.secrets.state_dir, state)

    notifier.send(
        "🛑 <b>PARADA DE EMERGENCIA</b>\n"
        f"Símbolo: {cfg.symbol}\n"
        f"Órdenes canceladas: {canceled}\n"
        f"Base vendida a mercado: {sold:.8f}\n"
        "El bot queda PARADO. Reanudar con init_grid."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
