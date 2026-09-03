"""Inicializa (o reinicia) la estrategia de seguimiento de tendencia.

Qué hace, en orden:
  1. Cancela TODAS las órdenes abiertas del símbolo (borrón y cuenta nueva:
     el trend no usa órdenes límite residentes).
  2. Lee equity, precio y balances.
  3. Decide en qué lado estás AHORA: si tienes mayoría en BASE -> "en posición";
     si no -> "fuera" (en QUOTE). NO fuerza ninguna operación: el primer tick
     de `bot.main` aplicará la señal (entrar/salir) según toque.
  4. Escribe el estado nuevo y avisa por Telegram.

Uso:
    python -m scripts.init_trend --yes
"""
from __future__ import annotations

import argparse
import sys
import time

from bot.config import load_config
from bot.exchange import Exchange
from bot.logging_setup import setup_logging
from bot.notify import Notifier
from bot.state import BotState, load_state, save_state
from bot.trend import evaluate

log = setup_logging()

_TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def main() -> int:
    ap = argparse.ArgumentParser(description="Inicializa la estrategia trend.")
    ap.add_argument("--yes", action="store_true", help="confirma la ejecución real")
    ap.add_argument("--config", default="config.yaml")
    args = ap.parse_args()

    cfg = load_config(args.config)
    if cfg.strategy != "trend":
        log.error("config.yaml tiene strategy: %s. Pon 'strategy: trend' primero.", cfg.strategy)
        return 2
    assert cfg.trend is not None

    notifier = Notifier(cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id)
    ex = Exchange(
        cfg.secrets.binance_api_key,
        cfg.secrets.binance_api_secret,
        testnet=cfg.secrets.binance_testnet,
        dry_run=cfg.runtime.dry_run,
    )
    mi = ex.market_info(cfg.symbol)
    equity, price, bal = ex.equity_quote(cfg.symbol)
    base_value = bal["total_base"] * price
    in_position = base_value >= 0.5 * equity

    tf = cfg.trend.timeframe
    since = int(time.time() * 1000) - (cfg.trend.lookback_bars + 3) * _TF_MS[tf]
    candles = ex.ohlcv(cfg.symbol, tf, since, cfg.trend.lookback_bars + 5)
    closes = [c[4] for c in candles[:-1]]
    sig = evaluate(
        closes=closes, price=price, in_position=in_position,
        high_water=price if in_position else 0.0,
        ema_fast_period=cfg.trend.ema_fast, ema_slow_period=cfg.trend.ema_slow,
        trail_pct=cfg.trend.trail_pct, exit_on_cross=cfg.trend.exit_on_cross,
    )

    prev = load_state(cfg.secrets.state_dir)
    print("\n" + "=" * 60)
    print(f"  INIT TREND  —  {cfg.symbol}   id {cfg.grid_id}")
    print("=" * 60)
    print(f"  Equity ............ {equity:.2f} {mi.quote}")
    print(f"  Precio ........... {price:.0f}")
    print(f"  Reparto actual ... {base_value:.2f} en {mi.base} / {bal['total_quote']:.2f} en {mi.quote}")
    print(f"  Arranca ......... {'EN POSICIÓN (' + mi.base + ')' if in_position else 'FUERA (' + mi.quote + ')'}")
    print(f"  EMA{cfg.trend.ema_fast}/{cfg.trend.ema_slow} ....... {sig.ema_fast:.0f} / {sig.ema_slow:.0f}  ({'alcista' if sig.uptrend else 'bajista'})")
    print(f"  Trailing stop .... {cfg.trend.trail_pct*100:.0f}%   salida por cruce: {cfg.trend.exit_on_cross}")
    print(f"  Señal ahora ..... {sig.action.upper()} — {sig.reason}")
    if prev.grid_id and prev.grid_id != cfg.grid_id:
        print(f"  (sustituye a la config anterior: {prev.grid_id})")
    print("=" * 60)

    if not args.yes:
        log.warning("Ejecución en seco. Añade --yes para lanzar de verdad.")
        return 1

    canceled = ex.cancel_all(cfg.symbol)
    log.info("Órdenes canceladas: %d", canceled)

    now_iso = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    state = BotState(
        grid_id=cfg.grid_id,
        strategy="trend",
        halted=False,
        start_equity=equity,
        peak_equity=equity,
        last_trade_ts=int(time.time() * 1000),
        in_position=in_position,
        entry_price=price if in_position else 0.0,
        high_water_price=price if in_position else 0.0,
        position_since_iso=now_iso if in_position else "",
        last_run_iso=now_iso,
        last_resize_iso=now_iso,
        last_heartbeat_iso=now_iso,
    )
    save_state(cfg.secrets.state_dir, state)

    notifier.send(
        f"🟢 <b>Estrategia TREND iniciada</b> {cfg.symbol}\n"
        f"id: {cfg.grid_id}\n"
        f"Arranca: {'EN ' + mi.base if in_position else 'EN ' + mi.quote + ' (fuera)'}\n"
        f"Equity: {equity:.2f} {mi.quote} · Precio: {price:.0f}\n"
        f"EMA{cfg.trend.ema_fast}/{cfg.trend.ema_slow}: {sig.ema_fast:.0f}/{sig.ema_slow:.0f} · trail {cfg.trend.trail_pct*100:.0f}%\n"
        f"Señal en el próximo tick: {sig.action.upper()}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
