"""IBKR Flex Web Service client — the network half of the collector.

Flex is a two-step, read-only reporting API:

  1. SendRequest(token, query_id)      -> a reference code
  2. GetStatement(token, reference)    -> the statement XML

Three things make a naive client wrong, and all three are handled here:

* **Failures arrive as HTTP 200.** Flex reports errors in the body, as a
  `<FlexStatementResponse>` carrying an `<ErrorCode>`. A client that checks
  `response.status_code` treats an expired token as a successful fetch and
  then parses an empty statement — a monitor that reports "no breaches"
  because it never saw the portfolio. Every response is inspected for the
  error shape before it is trusted.

* **The reference code is not ready immediately.** GetStatement answers with
  error 1019 ("statement generation in progress") until it is. We wait before
  the first attempt and back off between attempts, rather than sleeping a
  fixed guess.

* **Flex is rate-limited** (error 1018). SendRequest is issued exactly once
  per run and is never retried; only GetStatement polls, and only against the
  reference code already obtained.

The token appears in the query string because the Flex service accepts
credentials no other way — it supports neither a header nor a body. That
makes it liable to appear in exception text and connection logs, so nothing
in this module ever logs a URL, transport exceptions are re-raised without
their original attached, and every message that reaches a log or an exception
goes through `redact` first.
"""

from __future__ import annotations

import logging
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field

import requests

from .redaction import redact
from .safe_xml import UnsafeXmlError, reject_doctype

log = logging.getLogger(__name__)

FLEX_BASE_URL = "https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService"
SEND_REQUEST_URL = f"{FLEX_BASE_URL}/SendRequest"
GET_STATEMENT_URL = f"{FLEX_BASE_URL}/GetStatement"
FLEX_API_VERSION = "3"

REQUEST_TIMEOUT_SECONDS = 30

# Bounds the download, and nothing more. It does NOT bound entity expansion —
# a billion-laughs payload is a kilobyte that explodes after parsing begins.
# That vector is closed separately, by refusing any DOCTYPE; see safe_xml.
# A ten-position statement is a few tens of kilobytes.
MAX_RESPONSE_BYTES = 25 * 1024 * 1024

# Transient conditions worth another GetStatement against the SAME reference
# code. Everything else — expired token (1012), invalid query (1014), IP
# restriction (1013), rate limit (1018) — is a standing fault that retrying
# would only make worse.
RETRYABLE_ERROR_CODES = frozenset({1009, 1019, 1021})


class FlexError(RuntimeError):
    """A Flex failure reported in the body of an HTTP 200 response."""

    def __init__(self, code: int | None, message: str, stage: str) -> None:
        super().__init__(f"Flex {stage} failed: [{code}] {message}")
        self.code = code
        self.message = message
        self.stage = stage


class FlexTimeout(RuntimeError):
    """The statement was still generating when the poll budget ran out."""


@dataclass(frozen=True)
class FlexPolling:
    """Delays *before* each GetStatement attempt.

    The first delay is not zero on purpose: the reference code is never ready
    the instant SendRequest returns, so an immediate attempt is a wasted call
    against a rate-limited API. Defaults give attempts at roughly t+5s, +15s,
    +35s, +65s and +95s.
    """

    delays: tuple[float, ...] = (5.0, 10.0, 20.0, 30.0, 30.0)

    def __post_init__(self) -> None:
        if not self.delays:
            raise ValueError("at least one poll attempt is required")


@dataclass
class FlexClient:
    token: str
    query_id: str
    polling: FlexPolling = field(default_factory=FlexPolling)
    session: requests.Session | None = None
    sleep: Callable[[float], None] = time.sleep

    def fetch_statement(self) -> str:
        """Run the two-step exchange and return the statement XML.

        One SendRequest, then up to len(polling.delays) GetStatement calls.
        Never retries on success.
        """
        reference_code = self._send_request()
        return self._get_statement(reference_code)

    # -- step 1 ------------------------------------------------------------

    def _send_request(self) -> str:
        body = self._get(
            SEND_REQUEST_URL,
            {"t": self.token, "q": self.query_id, "v": FLEX_API_VERSION},
            stage="SendRequest",
        )
        root = _parse_xml(body)
        self._raise_for_flex_error(root, stage="SendRequest")

        reference_code = _child_text(root, "ReferenceCode")
        if not reference_code:
            raise FlexError(None, "response contained no ReferenceCode", "SendRequest")

        log.info("Flex SendRequest accepted, statement queued")
        return reference_code

    # -- step 2 ------------------------------------------------------------

    def _get_statement(self, reference_code: str) -> str:
        last_message = "statement never became available"

        for attempt, delay in enumerate(self.polling.delays, start=1):
            self.sleep(delay)

            body = self._get(
                GET_STATEMENT_URL,
                {"t": self.token, "q": reference_code, "v": FLEX_API_VERSION},
                stage="GetStatement",
            )
            root = _parse_xml(body)

            # A statement that is genuinely ready is a FlexQueryResponse. Any
            # FlexStatementResponse at this point carries an error code.
            if root.tag != "FlexStatementResponse":
                log.info("Flex statement retrieved on attempt %d", attempt)
                return body

            code, message = _flex_error(root)
            message = redact(message, self.token)
            last_message = message

            if code in RETRYABLE_ERROR_CODES:
                log.info(
                    "Flex statement not ready (code %s), attempt %d of %d",
                    code,
                    attempt,
                    len(self.polling.delays),
                )
                continue

            raise FlexError(code, message, "GetStatement")

        raise FlexTimeout(
            f"Flex statement still generating after {len(self.polling.delays)} "
            f"attempts: {last_message}"
        )

    # -- transport ---------------------------------------------------------

    def _get(self, url: str, params: dict[str, str], *, stage: str) -> str:
        """HTTP GET that never lets the token reach a log or an exception."""
        session = self.session or requests
        try:
            response = session.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
        except requests.RequestException as exc:
            # str(exc) can embed the full URL, token included. Log the class
            # name only, and raise without the original attached.
            log.error("Flex %s transport error: %s", stage, type(exc).__name__)
            raise FlexError(None, f"transport error ({type(exc).__name__})", stage) from None

        if response.status_code != 200:
            log.error("Flex %s returned HTTP %d", stage, response.status_code)
            raise FlexError(None, f"HTTP {response.status_code}", stage)

        if len(response.content) > MAX_RESPONSE_BYTES:
            raise FlexError(
                None,
                f"response exceeded {MAX_RESPONSE_BYTES} bytes",
                stage,
            )

        return response.text

    def _raise_for_flex_error(self, root: ET.Element, *, stage: str) -> None:
        """The check a status-code-only client gets wrong.

        Flex answers HTTP 200 for failures and signals them in the body,
        either with `<Status>Fail</Status>` or with an `<ErrorCode>`.
        """
        has_error_code = root.find("ErrorCode") is not None
        status = (_child_text(root, "Status") or "").lower()

        if has_error_code or status in {"fail", "warn"}:
            code, message = _flex_error(root)
            raise FlexError(code, redact(message, self.token), stage)


# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------


def _parse_xml(body: str) -> ET.Element:
    # The reference-code and error responses are parsed too, and are just as
    # capable of carrying an entity bomb as the statement itself.
    try:
        reject_doctype(body)
    except UnsafeXmlError as exc:
        raise FlexError(None, str(exc), "parse") from None

    try:
        return ET.fromstring(body)
    except ET.ParseError as exc:
        raise FlexError(None, f"unparseable XML ({exc.__class__.__name__})", "parse") from None


def _child_text(root: ET.Element, tag: str) -> str | None:
    element = root.find(tag)
    if element is None or element.text is None:
        return None
    return element.text.strip()


def _flex_error(root: ET.Element) -> tuple[int | None, str]:
    raw_code = _child_text(root, "ErrorCode")
    message = _child_text(root, "ErrorMessage") or "no error message"
    try:
        code = int(raw_code) if raw_code is not None else None
    except ValueError:
        code = None
    return code, message
