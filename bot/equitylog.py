"""Serie temporal de equity (`state/equity_log.jsonl`), una línea por tick.

Sirve para calcular la variación del día y de la semana en los avisos, y como
base para informes. Es puramente informativo: si se pierde, el bot sigue igual.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

_FILE = "equity_log.jsonl"
_MAX_LINES = 12000  # ~120 días a 1 tick / 15 min; se recorta a la mitad al pasarse
_DAY_MS = 86_400_000


def append(
    state_dir: str, *, equity: float, price: float, fills: int, fees: float
) -> None:
    """Añade un snapshot. Nunca lanza: si falla el disco, se ignora."""
    p = Path(state_dir) / _FILE
    rec = {
        "ts": int(time.time() * 1000),
        "equity": round(equity, 4),
        "price": round(price, 2),
        "fills": fills,
        "fees": round(fees, 6),
    }
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec) + "\n")
        lines = p.read_text(encoding="utf-8").splitlines()
        if len(lines) > _MAX_LINES:
            p.write_text("\n".join(lines[-_MAX_LINES // 2:]) + "\n", encoding="utf-8")
    except OSError:
        return


def _load(state_dir: str) -> list[dict]:
    p = Path(state_dir) / _FILE
    if not p.is_file():
        return []
    out: list[dict] = []
    try:
        for ln in p.read_text(encoding="utf-8").splitlines():
            ln = ln.strip()
            if ln:
                try:
                    out.append(json.loads(ln))
                except ValueError:
                    continue
    except OSError:
        return []
    return out


def _equity_at(records: list[dict], target_ms: int) -> float | None:
    """Equity del último snapshot en o antes de `target_ms`.

    Si `target_ms` es anterior al primer snapshot, devuelve el primero (el
    inicio de la serie), de modo que la variación se mide "desde el principio".
    """
    if not records:
        return None
    before = [r["equity"] for r in records if r["ts"] <= target_ms]
    return before[-1] if before else records[0]["equity"]


def variations(state_dir: str, equity_now: float) -> dict:
    """Variación de equity en ~24 h y ~7 días.

    Devuelve {'day': float|None, 'week': float|None, 'week_since_start': bool}.
    `week_since_start` es True si la serie no llega a 7 días (la cifra semanal
    es en realidad "desde el inicio").
    """
    recs = _load(state_dir)
    if not recs:
        return {"day": None, "week": None, "week_since_start": True}
    now = int(time.time() * 1000)
    e_day = _equity_at(recs, now - _DAY_MS)
    e_week = _equity_at(recs, now - 7 * _DAY_MS)
    return {
        "day": (equity_now - e_day) if e_day is not None else None,
        "week": (equity_now - e_week) if e_week is not None else None,
        "week_since_start": recs[0]["ts"] > now - 7 * _DAY_MS,
    }
