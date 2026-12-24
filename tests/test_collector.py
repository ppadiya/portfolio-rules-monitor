"""Collector wiring: Flex XML in, an evaluable Snapshot out.

Nothing here touches the network. The point is the seam between the three
layers — that the parser's dict reaches the store unchanged, and that the
Snapshot handed to the evaluator carries the exit_conditions Rule 3 needs but
the statement knows nothing about.
"""

from __future__ import annotations

from datetime import date

import pytest

from portfolio_monitor import evaluate
from portfolio_monitor.collector import Collector
from portfolio_monitor.models import ExitCondition

from .test_flex_parser import LONG_CALL, SHORT_PUT, STOCK, statement_xml


class FakeFlex:
    def __init__(self, xml: str) -> None:
        self.xml = xml
        self.calls = 0

    def fetch_statement(self) -> str:
        self.calls += 1
        return self.xml


class FakeStore:
    def __init__(self, exit_conditions: tuple[ExitCondition, ...] = ()) -> None:
        self.saved: list[dict] = []
        self._exit_conditions = exit_conditions

    def save_snapshot(self, statement: dict) -> None:
        self.saved.append(statement)

    def load_exit_conditions(self) -> tuple[ExitCondition, ...]:
        return self._exit_conditions


def test_collect_persists_then_returns_an_evaluable_snapshot() -> None:
    flex = FakeFlex(statement_xml(positions=STOCK + LONG_CALL))
    store = FakeStore()

    snapshot = Collector(flex=flex, store=store).collect()

    assert flex.calls == 1
    assert len(store.saved) == 1
    assert store.saved[0]["snapshot_date"] == "2026-07-30"

    assert snapshot.snapshot_date == date(2026, 7, 30)
    assert snapshot.account.nav == 262520.00
    assert snapshot.account.cash == 47520.00
    assert {p.symbol for p in snapshot.positions} == {"BOLT", "KITE"}


def test_exit_conditions_come_from_the_database_not_the_statement() -> None:
    """Rule 3 is evaluated against documentation Flex has never heard of."""
    documented = (
        ExitCondition(
            symbol="BOLT",
            thesis="fastener demand",
            invalidation="close below $40 weekly",
        ),
    )
    collector = Collector(
        flex=FakeFlex(statement_xml(positions=STOCK)), store=FakeStore(documented)
    )

    snapshot = collector.collect()
    assert snapshot.exit_conditions == documented


def test_the_collected_snapshot_evaluates_end_to_end(config) -> None:
    """One BOLT position at 20% of NAV, undocumented.

    Rule 1 warns (above 15%, below 20%) and Rule 3 nags. Rule 2 stays quiet:
    a single BOLT holding puts Technology at 19.998%, well under the 30%
    warn threshold for a 35% cap.
    """
    collector = Collector(flex=FakeFlex(statement_xml(positions=STOCK)), store=FakeStore())

    breaches = {(b.rule, b.subject): b for b in evaluate(collector.collect(), config)}

    assert breaches[("1", "BOLT")].severity.value == "WARN"
    assert breaches[("3", "ALL")].observed == 1
    assert breaches[("3", "ALL")].detail == "BOLT"
    assert ("2", "Technology") not in breaches


def test_a_short_put_survives_the_round_trip_into_rule_4a(config) -> None:
    """The option detail Rules 4a-4d need must reach the evaluator intact."""
    collector = Collector(
        flex=FakeFlex(statement_xml(positions=STOCK + SHORT_PUT)), store=FakeStore()
    )
    snapshot = collector.collect()

    put = next(p for p in snapshot.positions if p.is_option)
    assert put.option is not None
    assert put.option.direction.value == "SHORT"
    assert put.option.right.value == "PUT"

    # 20 * 100 * 5 = $10,000 required against $47,520.00 of cash: secured.
    breaches = {b.rule for b in evaluate(snapshot, config)}
    assert "4a" not in breaches


def test_a_parse_failure_writes_nothing() -> None:
    """A statement that cannot be trusted must not reach the snapshot tables."""
    bond = (
        '<OpenPosition symbol="T 4.5 2030" assetCategory="BOND" currency="USD" '
        'position="10" positionValue="9800.00" levelOfDetail="SUMMARY" />'
    )
    store = FakeStore()
    collector = Collector(flex=FakeFlex(statement_xml(positions=bond)), store=store)

    with pytest.raises(ValueError, match="unsupported assetCategory"):
        collector.collect()

    assert store.saved == []
