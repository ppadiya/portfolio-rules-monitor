"""Parser tests. No network — saved XML in, dict out."""

from __future__ import annotations

import pytest

from portfolio_monitor.flex_parser import FlexParseError, parse_statement
from portfolio_monitor.loaders import snapshot_from_dict

NAV_ROW = (
    '<EquitySummaryByReportDateInBase reportDate="2026-07-30" total="262520.00" cash="47520.00" />'
)


def statement_xml(
    *,
    positions: str = "",
    nav: str = NAV_ROW,
    cash_report: str = '<CashReportCurrency currency="BASE_SUMMARY" endingCash="47520.00" />',
) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<FlexQueryResponse queryName="PortfolioRules" type="AF">
  <FlexStatements count="1">
    <FlexStatement accountId="U1234567" fromDate="2026-07-30" toDate="2026-07-30">
      <EquitySummaryInBase>{nav}</EquitySummaryInBase>
      <CashReport>{cash_report}</CashReport>
      <OpenPositions>{positions}</OpenPositions>
    </FlexStatement>
  </FlexStatements>
</FlexQueryResponse>"""


STOCK = (
    '<OpenPosition symbol="BOLT" assetCategory="STK" currency="USD" '
    'position="100" positionValue="52500.00" levelOfDetail="SUMMARY" />'
)
LONG_CALL = (
    '<OpenPosition symbol="KITE" assetCategory="OPT" currency="USD" '
    'position="2" positionValue="4500.00" putCall="C" strike="90" '
    'expiry="20270115" multiplier="100" levelOfDetail="SUMMARY" />'
)
SHORT_PUT = (
    '<OpenPosition symbol="LYNX" assetCategory="OPT" currency="USD" '
    'position="-5" positionValue="-500.00" putCall="P" strike="20" '
    'expiry="20260918" multiplier="100" levelOfDetail="SUMMARY" />'
)


def test_parses_account_and_positions() -> None:
    result = parse_statement(statement_xml(positions=STOCK))

    assert result["snapshot_date"] == "2026-07-30"
    assert result["account"] == {"nav": 262520.00, "cash": 47520.00}
    assert result["account_id"] == "U1234567"
    assert result["gross_position_value"] == 52500.00
    assert result["positions"] == [
        {
            "symbol": "BOLT",
            "asset_class": "STK",
            "market_value": 52500.00,
            "quantity": 100.0,
        }
    ]


def test_output_feeds_the_evaluator_loader_directly() -> None:
    """The parser's dict is the loader's input — one shape, no adapter."""
    snapshot = snapshot_from_dict(parse_statement(statement_xml(positions=STOCK + LONG_CALL)))

    assert len(snapshot.positions) == 2
    call = next(p for p in snapshot.positions if p.is_option)
    assert call.option is not None
    assert call.option.right.value == "CALL"
    assert call.option.direction.value == "LONG"
    assert call.option.strike == 90.0
    assert call.option.contracts == 2


def test_short_put_direction_comes_from_the_position_sign() -> None:
    """The only thing separating a put sold from a put bought."""
    result = parse_statement(statement_xml(positions=SHORT_PUT))
    option = result["positions"][0]["option"]

    assert option["direction"] == "SHORT"
    assert option["right"] == "PUT"
    assert option["contracts"] == 5
    assert option["strike"] == 20.0
    assert option["expiry"] == "2026-09-18"


def test_lot_level_rows_are_dropped() -> None:
    """A lot-detail query emits both; counting both doubles every position."""
    lots = (
        '<OpenPosition symbol="BOLT" assetCategory="STK" currency="USD" '
        'position="150" positionValue="31500.00" levelOfDetail="LOT" />'
        '<OpenPosition symbol="BOLT" assetCategory="STK" currency="USD" '
        'position="100" positionValue="21000.00" levelOfDetail="LOT" />'
    )
    result = parse_statement(statement_xml(positions=STOCK + lots))

    assert len(result["positions"]) == 1
    assert result["positions"][0]["market_value"] == 52500.00


def test_forex_cash_rows_are_not_treated_as_holdings() -> None:
    forex = (
        '<OpenPosition symbol="SGD" assetCategory="CASH" currency="SGD" '
        'position="5000" positionValue="3900.00" levelOfDetail="SUMMARY" />'
    )
    result = parse_statement(statement_xml(positions=STOCK + forex))
    assert [p["symbol"] for p in result["positions"]] == ["BOLT"]


def test_unknown_asset_category_is_refused() -> None:
    """A new instrument type must surface, not silently escape Rules 1 and 2."""
    bond = (
        '<OpenPosition symbol="T 4.5 2030" assetCategory="BOND" currency="USD" '
        'position="10" positionValue="9800.00" levelOfDetail="SUMMARY" />'
    )
    with pytest.raises(FlexParseError, match="unsupported assetCategory"):
        parse_statement(statement_xml(positions=STOCK + bond))


def test_duplicate_symbol_and_asset_class_is_refused() -> None:
    """Two contracts on one underlying collide on the positions_snapshot key.

    Writing one and losing the other would silently disable Rules 4a and 4b
    for the lost leg.
    """
    second_put = SHORT_PUT.replace('strike="20"', 'strike="25"')
    with pytest.raises(FlexParseError, match="share one \\(symbol, asset_class\\) key"):
        parse_statement(statement_xml(positions=SHORT_PUT + second_put))


def test_non_standard_option_multiplier_is_refused() -> None:
    """Rules 4a/4b hardcode 100; an adjusted contract would understate cash."""
    adjusted = LONG_CALL.replace('multiplier="100"', 'multiplier="10"')
    with pytest.raises(FlexParseError, match="multiplier is 10"):
        parse_statement(statement_xml(positions=adjusted))


def test_mixed_currencies_without_base_values_are_refused() -> None:
    foreign = (
        '<OpenPosition symbol="AMBR" assetCategory="STK" currency="EUR" '
        'position="10" positionValue="7000.00" levelOfDetail="SUMMARY" />'
    )
    with pytest.raises(FlexParseError, match="several currencies"):
        parse_statement(statement_xml(positions=STOCK + foreign))


def test_base_currency_values_are_preferred_over_local_ones() -> None:
    foreign = (
        '<OpenPosition symbol="AMBR" assetCategory="STK" currency="EUR" '
        'position="10" positionValue="7000.00" positionValueInBase="7560.00" '
        'levelOfDetail="SUMMARY" />'
    )
    local = STOCK.replace(
        'positionValue="52500.00"', 'positionValue="52500.00" positionValueInBase="52500.00"'
    )
    result = parse_statement(statement_xml(positions=local + foreign))

    values = {p["symbol"]: p["market_value"] for p in result["positions"]}
    assert values == {"BOLT": 52500.00, "AMBR": 7560.00}


def test_latest_report_date_wins_when_several_are_present() -> None:
    multi = (
        '<EquitySummaryByReportDateInBase reportDate="20260729" total="140000.00" cash="100.0" />'
        '<EquitySummaryByReportDateInBase reportDate="20260730" total="262520.00" cash="200.0" />'
    )
    result = parse_statement(statement_xml(nav=multi))

    assert result["snapshot_date"] == "2026-07-30"
    assert result["account"]["nav"] == 262520.00


def test_cash_report_beats_the_equity_summary_cash_figure() -> None:
    """Rule 5a turns on this sign, so the source matters."""
    result = parse_statement(
        statement_xml(
            cash_report='<CashReportCurrency currency="BASE_SUMMARY" endingCash="-12500.00" />'
        )
    )
    assert result["account"]["cash"] == -12500.00


def test_per_currency_cash_rows_are_ignored_in_favour_of_the_summary() -> None:
    rows = (
        '<CashReportCurrency currency="USD" endingCash="20000.00" />'
        '<CashReportCurrency currency="SGD" endingCash="4500.00" />'
        '<CashReportCurrency currency="BASE_SUMMARY" endingCash="47520.00" />'
    )
    result = parse_statement(statement_xml(cash_report=rows))
    assert result["account"]["cash"] == 47520.00


def test_missing_net_asset_value_section_is_named_in_the_error() -> None:
    xml = statement_xml(nav="")
    with pytest.raises(FlexParseError, match="Net Asset Value section"):
        parse_statement(xml)


def test_missing_strike_names_the_field_to_add() -> None:
    no_strike = LONG_CALL.replace('strike="90" ', "")
    with pytest.raises(FlexParseError, match="no strike"):
        parse_statement(statement_xml(positions=no_strike))


def test_missing_put_call_names_the_field_to_add() -> None:
    no_right = LONG_CALL.replace('putCall="C" ', "")
    with pytest.raises(FlexParseError, match="putCall"):
        parse_statement(statement_xml(positions=no_right))


def test_non_positive_nav_is_refused() -> None:
    zero_nav = '<EquitySummaryByReportDateInBase reportDate="20260730" total="0" />'
    with pytest.raises(FlexParseError, match="non-positive NAV"):
        parse_statement(statement_xml(nav=zero_nav))


def test_empty_statement_is_refused() -> None:
    with pytest.raises(FlexParseError, match="no FlexStatement"):
        parse_statement("<FlexQueryResponse></FlexQueryResponse>")


def test_unparseable_xml_is_refused() -> None:
    with pytest.raises(FlexParseError, match="unparseable"):
        parse_statement("<FlexQueryResponse><broken>")


def test_hyphenated_and_compact_dates_both_parse() -> None:
    compact = (
        '<EquitySummaryByReportDateInBase reportDate="20260730" total="262520.00" cash="1.0" />'
    )
    hyphenated = (
        '<EquitySummaryByReportDateInBase reportDate="2026-07-30" total="262520.00" cash="1.0" />'
    )
    assert parse_statement(statement_xml(nav=compact))["snapshot_date"] == "2026-07-30"
    assert parse_statement(statement_xml(nav=hyphenated))["snapshot_date"] == "2026-07-30"
