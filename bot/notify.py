"""Notificaciones por Telegram.

Regla: un fallo de notificación NUNCA debe tumbar el bot. Todo va en
try/except y solo se registra un warning.
"""
from __future__ import annotations

import logging

import requests

log = logging.getLogger("gridbot.notify")

_API = "https://api.telegram.org/bot{token}/sendMessage"
_TIMEOUT = 10


class Notifier:
    """Envía mensajes a un chat de Telegram. Si no hay credenciales, no hace nada."""

    def __init__(self, bot_token: str | None, chat_id: str | None) -> None:
        self._token = bot_token
        self._chat_id = chat_id
        self.enabled = bool(bot_token and chat_id)
        if not self.enabled:
            log.info("Telegram desactivado (sin token/chat_id). Solo se usará el log.")

    def send(self, text: str) -> None:
        """Envía un mensaje. Silencioso si Telegram está desactivado."""
        log.info("NOTIFY: %s", text.replace("\n", " | "))
        if not self.enabled:
            return
        try:
            resp = requests.post(
                _API.format(token=self._token),
                json={
                    "chat_id": self._chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=_TIMEOUT,
            )
            if resp.status_code != 200:
                log.warning("Telegram respondió %s: %s", resp.status_code, resp.text[:200])
        except requests.RequestException as exc:
            log.warning("No se pudo enviar la notificación de Telegram: %s", exc)
