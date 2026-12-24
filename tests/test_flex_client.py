"""Flex client tests. Every network call is mocked; nothing touches IBKR.

The behaviour worth pinning is the behaviour a naive client gets wrong:
errors arriving as HTTP 200, polling that must not become a fixed sleep, and
a rate-limited SendRequest that must be issued exactly once.
"""

from __future__ import annotations

import logging

import pytest
import requests

from portfolio_monitor.flex_client import (
    FlexClient,
    FlexError,
    FlexPolling,
    FlexTimeout,
    redact,
)

TOKEN = "supersecrettoken123"
QUERY_ID = "778899"

SEND_OK = """<FlexStatementResponse timestamp="27 July, 2026 06:00 PM EDT">
<Status>Success</Status>
<ReferenceCode>1234567890</ReferenceCode>
<Url>https://ndcdyn.interactivebrokers.com/AccountManagement/FlexWebService/GetStatement</Url>
</FlexStatementResponse>"""

STATEMENT_OK = """<FlexQueryResponse queryName="PortfolioRules" type="AF">
<FlexStatements count="1"><FlexStatement accountId="U1"></FlexStatement></FlexStatements>
</FlexQueryResponse>"""


def flex_error(code: int, message: str, status: str = "Fail") -> str:
    return (
        f"<FlexStatementResponse timestamp='x'><Status>{status}</Status>"
        f"<ErrorCode>{code}</ErrorCode><ErrorMessage>{message}</ErrorMessage>"
        f"</FlexStatementResponse>"
    )


class FakeResponse:
    def __init__(self, text: str, status_code: int = 200) -> None:
        self.text = text
        self.status_code = status_code
        self.content = text.encode()


class FakeSession:
    """Records every call and replays a scripted list of responses."""

    def __init__(self, *responses: FakeResponse | Exception) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url, params=None, timeout=None):
        self.calls.append((url, dict(params or {})))
        if not self._responses:
            raise AssertionError("more requests were made than the test scripted")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    @property
    def urls(self) -> list[str]:
        return [url for url, _ in self.calls]


@pytest.fixture
def slept() -> list[float]:
    return []


def make_client(session: FakeSession, slept: list[float], **kwargs) -> FlexClient:
    return FlexClient(
        token=TOKEN,
        query_id=QUERY_ID,
        session=session,
        sleep=slept.append,
        **kwargs,
    )


# ---------------------------------------------------------------------------
# The happy path
# ---------------------------------------------------------------------------


def test_two_step_exchange_returns_the_statement(slept) -> None:
    session = FakeSession(FakeResponse(SEND_OK), FakeResponse(STATEMENT_OK))
    assert make_client(session, slept).fetch_statement() == STATEMENT_OK

    assert len(session.calls) == 2
    assert session.urls[0].endswith("/SendRequest")
    assert session.urls[1].endswith("/GetStatement")

    # Step 2 must use the reference code from step 1, not the query id.
    assert session.calls[0][1]["q"] == QUERY_ID
    assert session.calls[1][1]["q"] == "1234567890"


def test_no_retry_once_the_statement_is_retrieved(slept) -> None:
    """Flex is rate-limited: success must cost exactly two requests."""
    session = FakeSession(FakeResponse(SEND_OK), FakeResponse(STATEMENT_OK))
    make_client(session, slept).fetch_statement()
    assert len(session.calls) == 2


def test_waits_before_the_first_poll(slept) -> None:
    """The reference code is never ready instantly; an immediate GetStatement
    is a wasted call against a rate-limited API."""
    session = FakeSession(FakeResponse(SEND_OK), FakeResponse(STATEMENT_OK))
    make_client(session, slept).fetch_statement()
    assert slept == [5.0]


# ---------------------------------------------------------------------------
# Errors arriving as HTTP 200 — the trap
# ---------------------------------------------------------------------------


def test_expired_token_is_an_error_despite_http_200(slept) -> None:
    session = FakeSession(FakeResponse(flex_error(1012, "Token has expired."), 200))
    with pytest.raises(FlexError) as exc:
        make_client(session, slept).fetch_statement()

    assert exc.value.code == 1012
    assert exc.value.stage == "SendRequest"
    # It must not have proceeded to fetch a statement that does not exist.
    assert len(session.calls) == 1


def test_invalid_query_is_an_error_despite_http_200(slept) -> None:
    session = FakeSession(FakeResponse(flex_error(1014, "Query is invalid."), 200))
    with pytest.raises(FlexError, match="1014"):
        make_client(session, slept).fetch_statement()


def test_a_missing_reference_code_is_not_treated_as_success(slept) -> None:
    body = "<FlexStatementResponse><Status>Success</Status></FlexStatementResponse>"
    session = FakeSession(FakeResponse(body))
    with pytest.raises(FlexError, match="no ReferenceCode"):
        make_client(session, slept).fetch_statement()


def test_fatal_error_during_polling_stops_immediately(slept) -> None:
    """1017 (reference code expired) is not worth another attempt."""
    session = FakeSession(
        FakeResponse(SEND_OK),
        FakeResponse(flex_error(1017, "Reference code is invalid or has expired.")),
    )
    with pytest.raises(FlexError) as exc:
        make_client(session, slept).fetch_statement()

    assert exc.value.code == 1017
    assert len(session.calls) == 2


# ---------------------------------------------------------------------------
# Polling and backoff
# ---------------------------------------------------------------------------


def test_polls_with_backoff_until_the_statement_is_ready(slept) -> None:
    in_progress = flex_error(1019, "Statement generation in progress.", status="Warn")
    session = FakeSession(
        FakeResponse(SEND_OK),
        FakeResponse(in_progress),
        FakeResponse(in_progress),
        FakeResponse(STATEMENT_OK),
    )
    assert make_client(session, slept).fetch_statement() == STATEMENT_OK

    # Backoff grows rather than repeating a fixed guess.
    assert slept == [5.0, 10.0, 20.0]
    assert slept == sorted(slept)


def test_server_load_is_retried(slept) -> None:
    session = FakeSession(
        FakeResponse(SEND_OK),
        FakeResponse(flex_error(1009, "The server is under heavy load.")),
        FakeResponse(STATEMENT_OK),
    )
    assert make_client(session, slept).fetch_statement() == STATEMENT_OK


def test_gives_up_after_the_poll_budget(slept) -> None:
    in_progress = flex_error(1019, "Statement generation in progress.", status="Warn")
    session = FakeSession(
        FakeResponse(SEND_OK),
        FakeResponse(in_progress),
        FakeResponse(in_progress),
    )
    client = make_client(session, slept, polling=FlexPolling(delays=(1.0, 2.0)))

    with pytest.raises(FlexTimeout, match="still generating"):
        client.fetch_statement()
    assert slept == [1.0, 2.0]


def test_send_request_is_never_retried(slept) -> None:
    """A retry loop around step 1 is how a token burns through error 1018."""
    session = FakeSession(FakeResponse(flex_error(1009, "heavy load")))
    with pytest.raises(FlexError):
        make_client(session, slept).fetch_statement()
    assert len(session.calls) == 1


def test_empty_poll_schedule_is_rejected() -> None:
    with pytest.raises(ValueError, match="at least one poll attempt"):
        FlexPolling(delays=())


# ---------------------------------------------------------------------------
# Transport failures and secret hygiene
# ---------------------------------------------------------------------------


def test_http_error_status_is_reported(slept) -> None:
    session = FakeSession(FakeResponse("<html>502</html>", status_code=502))
    with pytest.raises(FlexError, match="HTTP 502"):
        make_client(session, slept).fetch_statement()


def test_transport_exception_does_not_leak_the_token(slept, caplog) -> None:
    """requests embeds the full URL — token included — in its exception text."""
    leaky = requests.ConnectionError(
        f"HTTPSConnectionPool: Max retries exceeded with url: /SendRequest?t={TOKEN}"
    )
    session = FakeSession(leaky)

    with caplog.at_level(logging.DEBUG), pytest.raises(FlexError) as exc:
        make_client(session, slept).fetch_statement()

    assert TOKEN not in str(exc.value)
    assert TOKEN not in caplog.text
    # The original exception must not ride along in __cause__ either.
    assert exc.value.__cause__ is None


def test_oversized_response_is_refused(slept) -> None:
    session = FakeSession(FakeResponse("<a/>" + "x" * (25 * 1024 * 1024)))
    with pytest.raises(FlexError, match="exceeded"):
        make_client(session, slept).fetch_statement()


def test_no_log_record_contains_the_token(slept, caplog) -> None:
    in_progress = flex_error(1019, "Statement generation in progress.", status="Warn")
    session = FakeSession(
        FakeResponse(SEND_OK), FakeResponse(in_progress), FakeResponse(STATEMENT_OK)
    )
    with caplog.at_level(logging.DEBUG):
        make_client(session, slept).fetch_statement()

    assert caplog.text
    assert TOKEN not in caplog.text


def test_redact_scrubs_secrets() -> None:
    assert redact(f"url?t={TOKEN}&q=1", TOKEN) == "url?t=***&q=1"
    assert redact("nothing to hide", "") == "nothing to hide"
