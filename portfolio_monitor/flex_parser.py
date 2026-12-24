"""Flex statement XML -> the canonical snapshot dict.

Pure: text in, dict out. No network, no clock, no database — which is what
lets the awkward parts (lot-level rows, assigned multipliers, mixed
currencies) be tested against saved XML rather than against IBKR.

The output shape is the one `loaders.snapshot_from_dict` consumes, so the
same dict feeds the evaluator, the snapshot tables and a saved-to-disk
statement replayed months later.

Every ambiguity here is resolved by refusing rather than guessing. A monitor
that quietly drops a position reports "no breach" for a book it never fully
saw, which is worse than a monitor that fails and says so.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from collections import Counter
from datetime import date
from typing import Any

from .safe_xml import UnsafeXmlError, reject_doctype

# Flex assetCategory values this monitor understands.
#
# CASH rows are forex balances, not equity positions: they are covered by the
# Cash Report and would be double-counted (and misread as single-name
# exposure) if treated as holdings. Anything not listed raises, so a new
# instrument type surfaces loudly instead of silently escaping Rules 1 and 2.
OPTION_CATEGORY = "OPT"
EQUITY_CATEGORIES = frozenset({"STK", "FUND", "ETF"})
IGNORED_CATEGORIES = frozenset({"CASH"})

# Rules 4a and 4b are written as `strike * 100 * contracts`. An adjusted
# contract (multiplier 10 after a split, say) would make that arithmetic
# wrong, so the parser refuses rather than let the rule under-state the cash
# a put requires.
STANDARD_OPTION_MULTIPLIER = 100

BASE_CURRENCY_SUMMARY = "BASE_SUMMARY"


class FlexParseError(ValueError):
    """The statement could not be turned into a trustworthy snapshot."""


def parse_statement(xml_text: str) -> dict[str, Any]:
    """Parse a FlexQueryResponse into the canonical snapshot dict."""
    try:
        reject_doctype(xml_text)
    except UnsafeXmlError as exc:
        raise FlexParseError(str(exc)) from None

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise FlexParseError(f"unparseable statement XML: {exc}") from None

    statement = root.find(".//FlexStatement")
    if statement is None:
        raise FlexParseError("no FlexStatement element — check the Flex query returns data")

    nav, nav_date, equity_cash = _parse_net_asset_value(statement)
    cash = _parse_cash_report(statement, fallback=equity_cash)
    positions = _parse_open_positions(statement)

    snapshot_date = nav_date or _statement_date(statement)
    if snapshot_date is None:
        raise FlexParseError("could not determine a report date for the statement")

    return {
        "snapshot_date": snapshot_date.isoformat(),
        "account": {"nav": nav, "cash": cash},
        "positions": positions,
        # Extras the snapshot tables want; snapshot_from_dict ignores them.
        "account_id": statement.get("accountId"),
        "gross_position_value": round(sum(p["market_value"] for p in positions), 2),
    }


# ---------------------------------------------------------------------------
# Net Asset Value
# ---------------------------------------------------------------------------


def _parse_net_asset_value(
    statement: ET.Element,
) -> tuple[float, date | None, float | None]:
    """NAV from the Net Asset Value section.

    Flex emits one EquitySummaryByReportDateInBase per report date. A query
    covering several days would give several; the latest is the one that
    describes the book as it now stands.
    """
    rows = statement.findall(".//EquitySummaryByReportDateInBase")
    if not rows:
        raise FlexParseError(
            "no EquitySummaryByReportDateInBase — add the Net Asset Value section to the Flex query"
        )

    dated = [(_optional_date(row.get("reportDate")), row) for row in rows]
    # Undated rows sort first so a dated row always wins.
    dated.sort(key=lambda item: (item[0] is not None, item[0] or date.min))
    report_date, row = dated[-1]

    nav = _required_float(row, "total", "EquitySummaryByReportDateInBase")
    if nav <= 0:
        raise FlexParseError(f"statement reports a non-positive NAV ({nav})")

    return nav, report_date, _optional_float(row, "cash")


# ---------------------------------------------------------------------------
# Cash Report
# ---------------------------------------------------------------------------


def _parse_cash_report(statement: ET.Element, *, fallback: float | None) -> float:
    """Ending cash in base currency.

    Rule 5a turns on the sign of this number, so it is worth being exact
    about which figure it is: the base-currency summary row, not a
    per-currency row that would omit part of the balance.
    """
    for row in statement.findall(".//CashReportCurrency"):
        if (row.get("currency") or "").upper() == BASE_CURRENCY_SUMMARY:
            return _required_float(row, "endingCash", "CashReportCurrency")

    if fallback is not None:
        return fallback

    raise FlexParseError(
        "no BASE_SUMMARY row in the Cash Report — set the Cash Report section to "
        "'Base Currency Summary' in the Flex query"
    )


# ---------------------------------------------------------------------------
# Open Positions
# ---------------------------------------------------------------------------


def _parse_open_positions(statement: ET.Element) -> list[dict[str, Any]]:
    rows = statement.findall(".//OpenPosition")
    summary_rows = [row for row in rows if _is_summary_row(row)]

    positions: list[dict[str, Any]] = []
    currencies: set[str] = set()
    used_base_values = False

    for row in summary_rows:
        category = (row.get("assetCategory") or "").upper()
        if category in IGNORED_CATEGORIES:
            continue

        symbol = (row.get("symbol") or "").strip()
        if not symbol:
            raise FlexParseError("an OpenPosition row has no symbol")

        market_value, from_base = _position_value(row, symbol)
        used_base_values = used_base_values or from_base
        if not from_base:
            currency = (row.get("currency") or "").upper()
            if currency:
                currencies.add(currency)

        quantity = _optional_float(row, "position")

        if category == OPTION_CATEGORY:
            positions.append(_option_position(row, symbol, market_value, quantity))
        elif category in EQUITY_CATEGORIES:
            positions.append(
                {
                    "symbol": symbol,
                    "asset_class": "STK",
                    "market_value": market_value,
                    "quantity": quantity,
                }
            )
        else:
            raise FlexParseError(
                f"{symbol}: unsupported assetCategory {category!r}. Add it to "
                "EQUITY_CATEGORIES (and confirm Rules 1-2 should count it) or to "
                "IGNORED_CATEGORIES."
            )

    if not used_base_values and len(currencies) > 1:
        raise FlexParseError(
            f"positions span several currencies ({', '.join(sorted(currencies))}) and "
            "no base-currency values were reported. Summing them into a NAV ratio "
            "would be meaningless — configure the Flex query to report in base currency."
        )

    _reject_duplicate_keys(positions)
    return positions


def _is_summary_row(row: ET.Element) -> bool:
    """Keep summary rows, drop lot-level ones.

    A query configured for lot detail emits both, and counting both doubles
    every position. Rows without the attribute are kept — older statements
    omit it and contain summary rows only.
    """
    level = (row.get("levelOfDetail") or "").upper()
    return level in {"", "SUMMARY"}


def _position_value(row: ET.Element, symbol: str) -> tuple[float, bool]:
    """Market value, preferring an explicit base-currency figure."""
    in_base = _optional_float(row, "positionValueInBase")
    if in_base is not None:
        return in_base, True

    value = _optional_float(row, "positionValue")
    if value is None:
        raise FlexParseError(
            f"{symbol}: OpenPosition has no positionValue — add Position Value to "
            "the Flex query's Open Positions fields"
        )
    return value, False


def _option_position(
    row: ET.Element, symbol: str, market_value: float, quantity: float | None
) -> dict[str, Any]:
    if quantity is None or quantity == 0:
        raise FlexParseError(f"{symbol}: option row has no position size")

    multiplier = _optional_float(row, "multiplier")
    if multiplier is not None and int(multiplier) != STANDARD_OPTION_MULTIPLIER:
        raise FlexParseError(
            f"{symbol}: option multiplier is {int(multiplier)}, not "
            f"{STANDARD_OPTION_MULTIPLIER}. Rules 4a and 4b are written as "
            "'strike * 100 * contracts' and would understate the cash required."
        )

    strike = _optional_float(row, "strike")
    if strike is None:
        raise FlexParseError(
            f"{symbol}: option row has no strike — add Strike to the Flex query's "
            "Open Positions fields (Rule 4a needs it)"
        )

    return {
        "symbol": symbol,
        "asset_class": "OPT",
        "market_value": market_value,
        "quantity": quantity,
        "option": {
            "right": _option_right(row, symbol),
            # Sign of the position is the only thing that distinguishes a put
            # sold from a put bought, and Rules 4a-4d hinge on the difference.
            "direction": "LONG" if quantity > 0 else "SHORT",
            "strike": strike,
            "contracts": int(abs(quantity)),
            "expiry": _iso_or_none(row.get("expiry")),
            "multiplier": STANDARD_OPTION_MULTIPLIER,
        },
    }


def _option_right(row: ET.Element, symbol: str) -> str:
    raw = (row.get("putCall") or "").strip().upper()
    if raw in {"C", "CALL"}:
        return "CALL"
    if raw in {"P", "PUT"}:
        return "PUT"
    raise FlexParseError(
        f"{symbol}: option row has putCall={raw!r} — add Put/Call to the Flex "
        "query's Open Positions fields"
    )


def _reject_duplicate_keys(positions: list[dict[str, Any]]) -> None:
    """positions_snapshot is keyed (snapshot_date, symbol, asset_class).

    Two contracts on one underlying on the same day collide on that key. The
    schema cannot hold both, so the collector refuses the statement instead of
    writing one and losing the other — losing a short put would silently
    disable Rules 4a and 4b for it.
    """
    counts = Counter((p["symbol"], p["asset_class"]) for p in positions)
    clashes = sorted(key for key, count in counts.items() if count > 1)
    if clashes:
        listed = ", ".join(f"{symbol}/{asset_class}" for symbol, asset_class in clashes)
        raise FlexParseError(
            f"several positions share one (symbol, asset_class) key: {listed}. "
            "positions_snapshot cannot store both. Extend its primary key with a "
            "contract identifier before running this statement."
        )


# ---------------------------------------------------------------------------
# Attribute helpers
# ---------------------------------------------------------------------------


def _optional_float(element: ET.Element, name: str) -> float | None:
    raw = element.get(name)
    if raw is None or raw.strip() == "":
        return None
    try:
        return float(raw)
    except ValueError:
        raise FlexParseError(f"attribute {name}={raw!r} is not a number") from None


def _required_float(element: ET.Element, name: str, context: str) -> float:
    value = _optional_float(element, name)
    if value is None:
        raise FlexParseError(f"{context} is missing the {name} attribute")
    return value


def _optional_date(raw: str | None) -> date | None:
    """Flex dates come as yyyyMMdd or yyyy-MM-dd depending on query settings."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    for fmt in ("%Y%m%d", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            return date.fromisoformat(text) if fmt == "%Y-%m-%d" else _strptime(text, fmt)
        except ValueError:
            continue
    raise FlexParseError(f"unrecognised date format: {raw!r}")


def _strptime(text: str, fmt: str) -> date:
    from datetime import datetime

    return datetime.strptime(text, fmt).date()


def _iso_or_none(raw: str | None) -> str | None:
    parsed = _optional_date(raw)
    return None if parsed is None else parsed.isoformat()


def _statement_date(statement: ET.Element) -> date | None:
    for attribute in ("toDate", "reportDate", "fromDate"):
        parsed = _optional_date(statement.get(attribute))
        if parsed is not None:
            return parsed
    return None
