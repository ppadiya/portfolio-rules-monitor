"""Telegram sendMessage — the one place this system talks to a human.

Outbound only. There is no bot polling loop, no webhook, no command handler:
nothing here can receive an instruction, so nothing here can be instructed to
do anything. That is deliberate — see hard prohibition #1.

The bot token sits in the URL path (`/bot<token>/sendMessage`) because the API
takes it no other way, so this module never logs a URL, drops the original
exception on a transport failure, and redacts any message it does surface.

Plain text, no parse_mode. Markdown or HTML mode would require escaping every
symbol, theme name and free-text invalidation that reaches the digest, and a
single unescaped underscore turns into a 400 at 06:00 with no digest sent.
The digest has no links or emphasis to lose.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import requests

from .config import TelegramSettings
from .redaction import redact

log = logging.getLogger(__name__)

TELEGRAM_API_BASE = "https://api.telegram.org"
REQUEST_TIMEOUT_SECONDS = 30

# Telegram rejects anything longer. A digest is a few hundred characters, so
# this is a guard against a pathological day (every position undocumented,
# every theme over cap), not an expected path.
MAX_MESSAGE_CHARS = 4096
TRUNCATION_MARKER = "\n… (truncated)"


class TelegramError(RuntimeError):
    """sendMessage failed. Carries a status code, never a URL or the token."""


@dataclass
class TelegramClient:
    settings: TelegramSettings
    session: requests.Session | None = None

    @classmethod
    def from_env(cls) -> TelegramClient:
        return cls(settings=TelegramSettings.from_env())

    def send(self, text: str) -> None:
        session = self.session or requests
        url = f"{TELEGRAM_API_BASE}/bot{self.settings.bot_token}/sendMessage"
        payload = {"chat_id": self.settings.chat_id, "text": truncate(text)}

        try:
            response = session.post(url, json=payload, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            # str(exc) can embed the full URL, token included. Log the class
            # name only, and raise without the original attached.
            log.error("Telegram sendMessage transport error: %s", type(exc).__name__)
            raise TelegramError(f"transport error ({type(exc).__name__})") from None

        if not response.ok:
            log.error("Telegram sendMessage returned HTTP %d", response.status_code)
            raise TelegramError(f"sendMessage returned HTTP {response.status_code}")

        self._raise_for_api_error(response)
        log.info("Digest sent (%d characters)", len(payload["text"]))

    def _raise_for_api_error(self, response: requests.Response) -> None:
        """Telegram also reports some failures in the body of a 200."""
        try:
            body: Any = response.json()
        except ValueError:
            raise TelegramError("sendMessage returned a non-JSON body") from None

        if isinstance(body, dict) and not body.get("ok", False):
            description = str(body.get("description", "no description"))
            raise TelegramError(
                f"sendMessage rejected: {redact(description, self.settings.bot_token)}"
            )


def truncate(text: str) -> str:
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
