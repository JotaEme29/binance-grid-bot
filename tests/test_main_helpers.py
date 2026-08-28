"""Tests de los helpers de main.py (compounding / cadencias)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from bot.main import _clamp_step, _due


def test_due_true_si_nunca() -> None:
    assert _due("", 7) is True
    assert _due("no-es-una-fecha", 7) is True


def test_due_respeta_periodo() -> None:
    ahora = datetime.now(timezone.utc)
    hace_3 = (ahora - timedelta(days=3)).isoformat(timespec="seconds")
    hace_10 = (ahora - timedelta(days=10)).isoformat(timespec="seconds")
    assert _due(hace_3, 7) is False
    assert _due(hace_10, 7) is True


def test_clamp_step_limita_subida_y_bajada() -> None:
    # sube como mucho 25%
    assert _clamp_step(10.0, 100.0, 0.25) == 12.5
    # baja como mucho 25%
    assert _clamp_step(10.0, 1.0, 0.25) == 7.5
    # dentro del margen, llega al objetivo
    assert _clamp_step(10.0, 11.0, 0.25) == 11.0


def test_clamp_step_desde_cero() -> None:
    assert _clamp_step(0.0, 12.0, 0.25) == 12.0
