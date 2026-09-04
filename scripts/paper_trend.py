"""Paper-trading del seguidor de tendencia: simula EN TIEMPO REAL y SIN dinero
qué haría la estrategia `trend` si se arrancara hoy. Corre junto al grid real
(el wrapper de launchd lo llama cada tick). Nunca escribe en el exchange.

Estado propio en `state/paper_trend.json`. Compara contra "comprar y aguantar
desde el día que empezó la simulación".

Uso:
    python -m scripts.paper_trend            # una pasada (para launchd/cron)
    python -m scripts.paper_trend --report   # solo imprime el resumen
    python -m scripts.paper_trend --reset    # reinicia la simulación desde ahora
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from bot.config import load_config
from bot.exchange import Exchange
from bot.logging_setup import setup_logging
from bot.notify import Notifier
from bot.trend import evaluate

log = setup_logging()

_TF_MS = {"1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}
_FILE = "paper_trend.json"
_START_EQUITY = 185.0     # capital nocional de la simulación (comparable al grid real)
_FEE = 0.001


def _load(state_dir: str) -> dict:
    p = Path(state_dir) / _FILE
    if p.is_file():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            pass
    return {}


def _save(state_dir: str, data: dict) -> None:
    p = Path(state_dir) / _FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def _fresh(price: float) -> dict:
    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    return {
        "start_iso": now, "start_price": price, "start_equity": _START_EQUITY,
        "in_position": False, "entry_price": 0.0, "high_water": 0.0,
        "cash_quote": _START_EQUITY, "units_base": 0.0,
        "fills": 0, "fees_paid": 0.0, "last_bar_ts": 0, "last_hb_iso": "",
        "events": [{"iso": now, "type": "start", "price": price, "equity": _START_EQUITY}],
    }


def _equity(st: dict, price: float) -> float:
    return st["cash_quote"] + st["units_base"] * price


def _report(st: dict, price: float, closes: list[float]) -> str:
    eq = _equity(st, price)
    ret = (eq / st["start_equity"] - 1.0) * 100.0
    bh = (price / st["start_price"] - 1.0) * 100.0
    days = (time.time() - time.mktime(time.strptime(st["start_iso"], "%Y-%m-%dT%H:%M:%S+00:00"))) / 86400
    lines = [
        f"🧪 PAPEL trend  ·  {days:.1f} días",
        f"Equity simulado: {eq:.2f}  ({ret:+.2f}%)   ·   comprar y aguantar: {bh:+.2f}%",
    ]
    if st["in_position"]:
        hw = st["high_water"]
        stop = hw * (1 - st["_trail"]) if "_trail" in st else 0.0
        op = (price / st["entry_price"] - 1.0) * 100.0 if st["entry_price"] else 0.0
        lines.append(f"Posición: EN BTC (entrada {st['entry_price']:.0f}, {op:+.1f}%) · máx {hw:.0f}")
    else:
        lines.append("Posición: EN USDT (fuera)")
    lines.append(f"Operaciones simuladas: {st['fills']} · comisiones {st['fees_paid']:.2f}")
    for e in st["events"][-4:]:
        tag = {"start": "▶", "enter": "🟢", "exit": "🔴"}.get(e["type"], "·")
        extra = f"  {e.get('note','')}" if e.get("note") else ""
        lines.append(f"  {tag} {e['iso'][:16]}  {e['type']:5s} @ {e['price']:.0f}{extra}")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="Paper-trade del seguidor de tendencia.")
    ap.add_argument("--report", action="store_true", help="solo imprime el resumen")
    ap.add_argument("--reset", action="store_true", help="reinicia la simulación desde ahora")
    ap.add_argument("--config", default="config.yaml")
    args = ap.parse_args()

    cfg = load_config(args.config, require_secrets=False)
    if cfg.trend is None:
        log.error("config.yaml no tiene bloque 'trend'. Añádelo (aunque strategy siga en 'grid').")
        return 2
    t = cfg.trend
    state_dir = cfg.secrets.state_dir
    notifier = Notifier(cfg.secrets.telegram_bot_token, cfg.secrets.telegram_chat_id)

    ex = Exchange.public(testnet=cfg.secrets.binance_testnet)
    price = ex.last_price(cfg.symbol)
    since = int(time.time() * 1000) - (t.lookback_bars + 3) * _TF_MS[t.timeframe]
    candles = ex.ohlcv(cfg.symbol, t.timeframe, since, t.lookback_bars + 5)
    closed = candles[:-1]                       # descarta la vela en curso
    closes = [c[4] for c in closed]
    last_bar_ts = closed[-1][0] if closed else 0

    st = _load(state_dir)
    if args.reset or not st:
        st = _fresh(price)
        log.info("Simulación reiniciada desde %s @ %.0f", st["start_iso"], price)

    st["_trail"] = t.trail_pct  # para el reporte

    if args.report:
        print("\n" + _report(st, price, closes) + "\n")
        return 0

    # --- Simular una pasada ------------------------------------------
    if st["in_position"]:
        st["high_water"] = max(st["high_water"], price)

    new_bar = last_bar_ts != st.get("last_bar_ts", 0)
    sig = evaluate(
        closes=closes, price=price,
        in_position=st["in_position"], high_water=st["high_water"],
        ema_fast_period=t.ema_fast, ema_slow_period=t.ema_slow,
        trail_pct=t.trail_pct, exit_on_cross=t.exit_on_cross,
    )

    now = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime())
    event = None

    if sig.action == "enter" and not st["in_position"] and new_bar:
        st["units_base"] = st["cash_quote"] * (1 - _FEE) / price
        fee = st["cash_quote"] * _FEE
        st["cash_quote"] = 0.0
        st["in_position"] = True
        st["entry_price"] = price
        st["high_water"] = price
        st["fills"] += 1
        st["fees_paid"] += fee
        event = {"iso": now, "type": "enter", "price": price, "equity": _equity(st, price),
                 "note": sig.reason}
        notifier.send(f"🧪 <b>PAPEL trend · ENTRÓ a BTC</b> @ {price:.0f}\n{_report(st, price, closes)}")

    elif sig.action == "exit" and st["in_position"]:
        proceeds = st["units_base"] * price
        fee = proceeds * _FEE
        gain = (price / st["entry_price"] - 1.0) * 100.0 if st["entry_price"] else 0.0
        st["cash_quote"] = proceeds - fee
        st["units_base"] = 0.0
        st["in_position"] = False
        st["entry_price"] = 0.0
        st["high_water"] = 0.0
        st["fills"] += 1
        st["fees_paid"] += fee
        event = {"iso": now, "type": "exit", "price": price, "equity": _equity(st, price),
                 "note": f"{gain:+.1f}% · {sig.reason}"}
        notifier.send(f"🧪 <b>PAPEL trend · SALIÓ a USDT</b> @ {price:.0f} ({gain:+.1f}%)\n{_report(st, price, closes)}")

    if event:
        st["events"].append(event)
        st["events"] = st["events"][-40:]

    st["last_bar_ts"] = last_bar_ts

    # heartbeat diario del paper (una línea)
    from datetime import datetime, timezone
    hb_due = True
    if st.get("last_hb_iso"):
        try:
            last = datetime.fromisoformat(st["last_hb_iso"])
            hb_due = (datetime.now(timezone.utc) - last).total_seconds() >= 86400
        except ValueError:
            hb_due = True
    if hb_due and not event:
        st["last_hb_iso"] = now
        notifier.send(_report(st, price, closes))
    elif event:
        st["last_hb_iso"] = now

    st.pop("_trail", None)
    _save(state_dir, st)
    log.info("Paper trend: %s | equity %.2f | %s", sig.action,
             _equity(st, price), "EN BTC" if st["in_position"] else "EN USDT")
    return 0


if __name__ == "__main__":
    sys.exit(main())
