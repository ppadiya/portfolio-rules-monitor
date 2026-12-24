"""The entity-expansion guard.

`MAX_RESPONSE_BYTES` bounds the download; it does nothing about a payload that
is small on the wire and enormous once parsed. These tests pin the guard that
actually closes that vector.
"""

from __future__ import annotations

import pytest

from portfolio_monitor.flex_client import FlexClient, FlexError, FlexPolling
from portfolio_monitor.flex_parser import FlexParseError, parse_statement
from portfolio_monitor.safe_xml import UnsafeXmlError, reject_doctype

from .test_flex_parser import STOCK, statement_xml

# The classic. 1 KB on the wire, gigabytes once expanded.
BILLION_LAUGHS = """<?xml version="1.0"?>
<!DOCTYPE lolz [
  <!ENTITY lol "lol">
  <!ENTITY lol1 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">
  <!ENTITY lol2 "&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;&lol1;">
  <!ENTITY lol3 "&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;&lol2;">
]>
<FlexQueryResponse>&lol3;</FlexQueryResponse>"""


def test_a_doctype_is_refused() -> None:
    with pytest.raises(UnsafeXmlError, match="DOCTYPE"):
        reject_doctype(BILLION_LAUGHS)


def test_an_ordinary_statement_passes() -> None:
    reject_doctype(statement_xml(positions=STOCK))


@pytest.mark.parametrize("spelling", ["<!DOCTYPE", "<!doctype", "<!DocType"])
def test_the_check_is_case_insensitive(spelling: str) -> None:
    """XML keywords are case-sensitive, but the guard must not be evaded by
    a parser that is more forgiving than the spec."""
    with pytest.raises(UnsafeXmlError):
        reject_doctype(f'<?xml version="1.0"?>{spelling} foo []><a/>')


def test_the_parser_refuses_a_bomb_before_expanding_it() -> None:
    with pytest.raises(FlexParseError, match="DOCTYPE"):
        parse_statement(BILLION_LAUGHS)


def test_the_flex_client_refuses_a_bomb_in_the_reference_code_response() -> None:
    """The small responses are parsed too, and are just as capable of it."""

    class FakeResponse:
        text = BILLION_LAUGHS
        status_code = 200
        content = BILLION_LAUGHS.encode()

    class FakeSession:
        def get(self, url, params=None, timeout=None):
            return FakeResponse()

    client = FlexClient(
        token="t",
        query_id="q",
        session=FakeSession(),
        sleep=lambda _: None,
        polling=FlexPolling(delays=(0.0,)),
    )

    with pytest.raises(FlexError, match="DOCTYPE"):
        client.fetch_statement()
