"""Configuración central de logging. Nunca usamos print() en el bot."""
from __future__ import annotations

import logging
import os
import sys


def setup_logging() -> logging.Logger:
    """Configura el logger raíz con formato estructurado y nivel desde entorno."""
    level_name = os.getenv("LOG_LEVEL", "INFO").upper()
    level = getattr(logging, level_name, logging.INFO)

    root = logging.getLogger()
    # Evita handlers duplicados si se llama más de una vez (tests, reruns).
    if root.handlers:
        root.setLevel(level)
        return logging.getLogger("gridbot")

    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
            datefmt="%Y-%m-%dT%H:%M:%S%z",
        )
    )
    root.addHandler(handler)
    root.setLevel(level)

    # ccxt es muy verboso en DEBUG; lo mantenemos en WARNING salvo petición expresa.
    logging.getLogger("ccxt").setLevel(logging.WARNING)
    logging.getLogger("urllib3").setLevel(logging.WARNING)

    return logging.getLogger("gridbot")
