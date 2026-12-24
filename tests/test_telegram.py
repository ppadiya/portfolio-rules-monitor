"""Telegram client tests. All transport mocked; nothing reaches the API.

The token sits in the URL path, so the hygiene tests here mirror the ones
guarding the Flex token.
"""

from __future__ import annotations

import logging

import pytest
import requests

from portfolio_monitor.config import TelegramSettings
from portfolio_monitor.telegram import (
    MAX_MESSAGE_CHARS,
    TelegramClient,
    TelegramError,
    truncate,
)

TOKEN = "8100000000:AAF-supersecretbottoken"
SETTINGS = TelegramSettings(bot_token=TOKEN, chat_id="123456789")

DIGEST = "📋 Portfolio Rules — 30 Jul 2026\nNAV $262,520 · Cash $47,520 (18.1%)"


class FakeResponse:
    def __init__(self, payload=None, status_code: int = 200, *, text: str | None = None) -> None:
        self._payload = {"ok": True, "result": {"message_id": 1}} if payload is None else payload
        self._text = text
        self.status_code = status_code
        self.ok = 200 <= status_code < 300

    def json(self):
        if self._text is not None:
            raise ValueError("not JSON")
        return self._payload


class FakeSession:
    def __init__(self, *responses) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def post(self, url, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        if not self._responses:
            raise AssertionError("more requests were made than the test scripted")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make_client(session: FakeSession) -> TelegramClient:
    return TelegramClient(settings=SETTINGS, session=session)


def test_the_digest_is_posted_to_the_configured_chat() -> None:
    session = FakeSession(FakeResponse())
    make_client(session).send(DIGEST)

    (call,) = session.calls
    assert call["url"].endswith("/sendMessage")
    assert call["json"] == {"chat_id": "123456789", "text": DIGEST}


def test_no_parse_mode_is_requested() -> None:
    """Plain text: an unescaped underscore in a symbol must not 400 the digest."""
    session = FakeSession(FakeResponse())
    make_client(session).send("BRK_B 20.0% NAV (warn 15%) — NEW")

    assert "parse_mode" not in session.calls[0]["json"]


def test_an_http_error_is_raised_with_the_status_only() -> None:
    session = FakeSession(FakeResponse(status_code=401))
    with pytest.raises(TelegramError, match="HTTP 401") as exc:
        make_client(session).send(DIGEST)

    assert TOKEN not in str(exc.value)


def test_a_failure_reported_in_the_body_is_still_a_failure() -> None:
    """Telegram answers 200 with ok=false for some rejections."""
    session = FakeSession(FakeResponse({"ok": False, "description": "chat not found"}))
    with pytest.raises(TelegramError, match="chat not found"):
        make_client(session).send(DIGEST)


def test_a_non_json_body_is_refused() -> None:
    session = FakeSession(FakeResponse(text="<html>bad gateway</html>"))
    with pytest.raises(TelegramError, match="non-JSON"):
        make_client(session).send(DIGEST)


def test_a_token_echoed_in_an_error_is_redacted() -> None:
    session = FakeSession(FakeResponse({"ok": False, "description": f"bad token {TOKEN}"}))
    with pytest.raises(TelegramError) as exc:
        make_client(session).send(DIGEST)

    assert TOKEN not in str(exc.value)
    assert "***" in str(exc.value)


def test_a_transport_failure_does_not_leak_the_token(caplog) -> None:
    """requests embeds the full URL — token included — in its exception text."""
    leaky = requests.ConnectionError(
        f"HTTPSConnectionPool: Max retries exceeded with url: /bot{TOKEN}/sendMessage"
    )
    session = FakeSession(leaky)

    with caplog.at_level(logging.DEBUG), pytest.raises(TelegramError) as exc:
        make_client(session).send(DIGEST)

    assert TOKEN not in str(exc.value)
    assert TOKEN not in caplog.text
    assert exc.value.__cause__ is None


def test_no_log_record_contains_the_token(caplog) -> None:
    session = FakeSession(FakeResponse())
    with caplog.at_level(logging.DEBUG):
        make_client(session).send(DIGEST)

    assert caplog.text
    assert TOKEN not in caplog.text


def test_an_oversized_digest_is_truncated_rather_than_rejected() -> None:
    long_digest = "•" * (MAX_MESSAGE_CHARS + 500)
    session = FakeSession(FakeResponse())
    make_client(session).send(long_digest)

    text = session.calls[0]["json"]["text"]
    assert len(text) == MAX_MESSAGE_CHARS
    assert text.endswith("(truncated)")


def test_a_normal_digest_is_left_alone() -> None:
    assert truncate(DIGEST) == DIGEST
