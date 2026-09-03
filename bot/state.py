"""Estado persistente del bot.

La FUENTE DE VERDAD de las órdenes y posiciones es siempre Binance
(se reconstruye leyendo las órdenes abiertas etiquetadas con el grid_id).

Este archivo solo guarda metadatos ligeros que no se pueden derivar del
exchange: equity inicial y máximo, comisiones acumuladas, nº de fills,
flag de parada y marcas de tiempo. Se escribe de forma atómica y se deja
un rastro append-only en `history.jsonl` para auditoría.
"""
from __future__ import annotations

import json
import logging
import os
import tempfile
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("gridbot.state")

STATE_FILENAME = "state.json"
HISTORY_FILENAME = "history.jsonl"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass
class BotState:
    grid_id: str = ""                    # id de la configuración activa (grid o trend)
    strategy: str = "grid"              # "grid" | "trend"
    halted: bool = False
    halt_reason: str = ""

    start_equity: float = 0.0            # equity al inicializar
    peak_equity: float = 0.0             # máximo de equity alcanzado
    order_value_quote: float = 0.0       # (grid) valor por orden vigente

    cum_fees_quote: float = 0.0          # comisiones pagadas acumuladas (aprox., en quote)
    fills_total: int = 0                 # nº de órdenes ejecutadas
    last_trade_ts: int = 0              # timestamp (ms) del último trade contabilizado

    # --- Estado de la estrategia trend (una sola posición) ---
    in_position: bool = False           # True = estás en BASE (BTC); False = en QUOTE
    entry_price: float = 0.0            # precio de la entrada vigente
    high_water_price: float = 0.0       # máximo de precio alcanzado desde la entrada
    position_since_iso: str = ""

    last_run_iso: str = ""
    last_resize_iso: str = ""
    last_heartbeat_iso: str = ""
    runs: int = 0

    # ------------------------------------------------------------------ #
    def touch_run(self) -> None:
        self.last_run_iso = _now_iso()
        self.runs += 1

    def mark_halted(self, reason: str) -> None:
        self.halted = True
        self.halt_reason = reason
        self.last_run_iso = _now_iso()


def _paths(state_dir: str | os.PathLike[str]) -> tuple[Path, Path, Path]:
    d = Path(state_dir)
    return d, d / STATE_FILENAME, d / HISTORY_FILENAME


def load_state(state_dir: str | os.PathLike[str]) -> BotState:
    """Carga el estado; si no existe devuelve un `BotState` por defecto."""
    _, state_file, _ = _paths(state_dir)
    if not state_file.is_file():
        log.info("No hay estado previo en %s; se usa estado por defecto.", state_file)
        return BotState()

    try:
        with state_file.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        known = set(BotState.__dataclass_fields__)  # type: ignore[attr-defined]
        return BotState(**{k: v for k, v in data.items() if k in known})
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        log.error("Estado corrupto (%s). Se usa estado por defecto.", exc)
        return BotState()


def save_state(state_dir: str | os.PathLike[str], state: BotState) -> None:
    """Escribe el estado de forma atómica y añade una línea al historial."""
    d, state_file, history_file = _paths(state_dir)
    d.mkdir(parents=True, exist_ok=True)

    payload = json.dumps(asdict(state), indent=2, ensure_ascii=False)

    fd, tmp_path = tempfile.mkstemp(dir=str(d), prefix=".state-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(payload)
        os.replace(tmp_path, state_file)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)

    try:
        with history_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": _now_iso(), **asdict(state)}, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("No se pudo escribir el historial: %s", exc)
