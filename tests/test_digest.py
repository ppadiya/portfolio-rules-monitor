"""Digest formatting. The brief fixes the shape; these tests pin it.

The reference render is the example in the original build brief, which is fixture
2's numbers exactly: NAV 262,520.00, Technology 53.1%, BOLT 20.0%, BRIX
16.2%, Rule 3 with 9 positions.
"""

from __future__ import annotations

from datetime import date

import pytest

from portfolio_monitor.dedup import diff_breaches
from portfolio_monitor.digest import format_digest
from portfolio_monitor.evaluator import evaluate
from portfolio_monitor.models import (
    Account,
    Breach,
    ExitCondition,
    OpenBreach,
    OptionDetail,
    OptionDirection,
    OptionRight,
    Position,
    Severity,
    Snapshot,
)

from .conftest import build_snapshot

# The brief's example, with two additions: the Rule 3 line carries "— NEW",
# and the clear-families footer lists "6" (added 2026-08-24, after the brief
# was written — every symbol in this fixture is theme_map-mapped, so it is
# clear here too).
#
# In the brief that line is unmarked while the other three are marked. Both
# statements in the brief are honoured by marking exactly the lines that
# caused the digest to be sent — an unmarked line is a persisting breach,
# present for context. On this run every breach is new, including Rule 3, so
# every line is marked. A day later, with nothing changed, no digest is sent
# at all; the unmarked-Rule-3 render happens when something else breaks while
# the documentation gap is still open.
EXPECTED_FIRST_RUN = """📋 Portfolio Rules — 30 Jul 2026
NAV $262,520 · Cash $47,520 (18.1%)

🔴 ACTION
• Technology 53.1% NAV (cap 35%) — NEW

🟡 WARN
• BOLT 20.0% NAV (warn 15%) — NEW
• BRIX 16.2% NAV (warn 15%) — NEW
• Rule 3: 9 positions missing invalidation (due 31 Aug) — NEW

✅ Rules 4, 5, 6 clear"""


def render(snapshot, config, open_breaches=()):
    breaches = evaluate(snapshot, config)
    diff = diff_breaches(
        today=snapshot.snapshot_date, breaches=breaches, open_breaches=open_breaches
    )
    return format_digest(snapshot, diff, config)


def test_the_first_run_reproduces_the_briefs_example(fixtures_by_name, config) -> None:
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])
    assert render(snapshot, config) == EXPECTED_FIRST_RUN


def test_a_persisting_breach_appears_unmarked(fixtures_by_name, config) -> None:
    """Context, not news. It never triggers a digest on its own."""
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])
    already_open = OpenBreach(
        id=1,
        rule="3",
        subject="ALL",
        severity=Severity.WARN,
        observed=10,
        threshold=0,
        first_seen=date(2026, 7, 1),
        last_seen=date(2026, 7, 29),
        last_notified_on=date(2026, 7, 1),
        notified_severity=Severity.WARN,
    )

    lines = render(snapshot, config, [already_open]).splitlines()
    rule_3 = next(line for line in lines if "invalidation" in line)

    assert rule_3 == "• Rule 3: 9 positions missing invalidation (due 31 Aug)"
    assert "— NEW" in "\n".join(lines)  # the other lines are still marked


def test_an_escalated_line_says_so(fixtures_by_name, config) -> None:
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])
    warned = OpenBreach(
        id=1,
        rule="2",
        subject="Technology",
        severity=Severity.WARN,
        observed=0.31,
        threshold=0.30,
        first_seen=date(2026, 7, 1),
        last_seen=date(2026, 7, 29),
        last_notified_on=date(2026, 7, 29),
        notified_severity=Severity.WARN,
    )

    lines = render(snapshot, config, [warned]).splitlines()
    assert "• Technology 53.1% NAV (cap 35%) — ESCALATED" in lines


def test_the_header_carries_no_price_or_performance(fixtures_by_name, config) -> None:
    """Hard prohibition #2. NAV and cash are the denominator, not a return."""
    snapshot = build_snapshot(fixtures_by_name["stressed_book"])
    text = render(snapshot, config).lower()

    for forbidden in ("p&l", "pnl", "gain", "loss", "return", "today's move", "drawdown", "%chg"):
        assert forbidden not in text


def test_the_digest_proposes_nothing(fixtures_by_name, config) -> None:
    """Hard prohibition #3. It reports observed against threshold, full stop."""
    snapshot = build_snapshot(fixtures_by_name["stressed_book"])
    text = render(snapshot, config).lower()

    for forbidden in ("consider", "suggest", "recommend", "should", "trim", "buy", "sell"):
        assert forbidden not in text


def test_a_fully_clear_family_list_is_omitted_when_every_rule_breaches(config) -> None:
    """No "✅ ... clear" footer when there is nothing to celebrate."""
    every_family = [
        Breach("1", "BOLT", 0.3, 0.2, Severity.ACTION),
        Breach("2", "Technology", 0.6, 0.35, Severity.ACTION),
        Breach("3", "ALL", 4, 0, Severity.WARN),
        Breach("4a", "ALL", 10_000.0, 500.0, Severity.ACTION),
        Breach("5a", "CASH", -100.0, 0.0, Severity.ACTION),
        Breach("6", "ALL", 2, 0, Severity.WARN),
    ]
    snapshot = Snapshot(date(2026, 7, 30), Account(nav=100_000.0, cash=1_000.0))
    diff = diff_breaches(today=snapshot.snapshot_date, breaches=every_family, open_breaches=())

    assert "clear" not in format_digest(snapshot, diff, config)


def test_a_single_clear_family_is_singular(config) -> None:
    breaches = [
        Breach("1", "BOLT", 0.3, 0.2, Severity.ACTION),
        Breach("2", "Technology", 0.6, 0.35, Severity.ACTION),
        Breach("3", "ALL", 4, 0, Severity.WARN),
        Breach("4a", "ALL", 10_000.0, 500.0, Severity.ACTION),
        Breach("6", "ALL", 2, 0, Severity.WARN),
    ]
    snapshot = Snapshot(date(2026, 7, 30), Account(nav=100_000.0, cash=1_000.0))
    diff = diff_breaches(today=snapshot.snapshot_date, breaches=breaches, open_breaches=())

    assert "✅ Rule 5 clear" in format_digest(snapshot, diff, config)


# ---------------------------------------------------------------------------
# Every rule needs a line. A new rule must not reach the phone as a repr.
# ---------------------------------------------------------------------------

RULE_LINE_CASES = [
    (
        Breach("1", "BOLT", 0.2100, 0.20, Severity.ACTION),
        "• BOLT 21.0% NAV (cap 20%) — NEW",
    ),
    (
        Breach("2", "Healthcare", 0.1600, 0.15, Severity.ACTION),
        "• Healthcare 16.0% NAV (cap 15%) — NEW",
    ),
    (
        Breach("3", "ALL", 12, 0, Severity.WARN, detail="BAKR, BOLT"),
        "• Rule 3: 12 positions missing invalidation (due 31 Aug) — NEW",
    ),
    (
        Breach("4a", "ALL", 10_000.0, 8_500.0, Severity.ACTION),
        "• Rule 4a: short puts require $10,000 against $8,500 cash — NEW",
    ),
    (
        Breach("4b", "ALL", 2, 0, Severity.ACTION, detail="assignment would breach Rule 1 BOLT"),
        "• Rule 4b: assignment would breach Rule 1 BOLT — NEW",
    ),
    (
        Breach("4c", "LYNX", 0.66, 0.35, Severity.ACTION, detail="Technology is over its cap"),
        "• LYNX ineligible for short puts (Technology is over its cap) — NEW",
    ),
    (
        Breach("4d", "ALL", 0.0300, 0.02, Severity.ACTION),
        "• Rule 4d: long option premium 3.0% NAV (cap 2%) — NEW",
    ),
    (
        Breach("4d", "KITE", 0.0700, 0.05, Severity.ACTION),
        "• KITE long call duplicates a 7.0% NAV holding (cap 5%) — NEW",
    ),
    (
        Breach("5a", "CASH", -12500.00, 0.0, Severity.ACTION),
        "• Cash -$12,500 (margin debit) — NEW",
    ),
    (
        Breach("5b", "CASH", 0.0321, 0.05, Severity.WARN),
        "• Cash 3.2% NAV (floor 5%) — NEW",
    ),
    (
        Breach("6", "ALL", 2, 0, Severity.WARN, detail="BAKR, JIB"),
        "• Rule 6: 2 positions missing theme mapping — NEW",
    ),
]


@pytest.mark.parametrize(
    ("breach", "expected"),
    RULE_LINE_CASES,
    ids=[f"{b.rule}-{b.subject}" for b, _ in RULE_LINE_CASES],
)
def test_each_rule_has_its_own_line(breach: Breach, expected: str, config) -> None:
    snapshot = Snapshot(date(2026, 7, 30), Account(nav=262_520.00, cash=47_520.00))
    diff = diff_breaches(today=snapshot.snapshot_date, breaches=[breach], open_breaches=())

    assert expected in format_digest(snapshot, diff, config).splitlines()


def test_an_unknown_rule_is_refused_rather_than_rendered_raw(config) -> None:
    snapshot = Snapshot(date(2026, 7, 30), Account(nav=100_000.0, cash=5_000.0))
    diff = diff_breaches(
        today=snapshot.snapshot_date,
        breaches=[Breach("99", "ALL", 1, 0, Severity.WARN)],
        open_breaches=(),
    )

    with pytest.raises(ValueError, match="no digest line defined"):
        format_digest(snapshot, diff, config)


def test_the_whole_pipeline_renders_the_stressed_book(fixtures_by_name, config) -> None:
    """Fixture 1: an ACTION-heavy day, including Rule 5a and Rule 4d."""
    snapshot = build_snapshot(fixtures_by_name["stressed_book"])

    assert render(snapshot, config) == (
        "📋 Portfolio Rules — 26 Jul 2026\n"
        "NAV $250,000 · Cash -$12,500 (-5.0%)\n"
        "\n"
        "🔴 ACTION\n"
        "• BOLT 21.0% NAV (cap 20%) — NEW\n"
        "• Technology 57.8% NAV (cap 35%) — NEW\n"
        "• KITE long call duplicates a 7.0% NAV holding (cap 5%) — NEW\n"
        "• Cash -$12,500 (margin debit) — NEW\n"
        "\n"
        "🟡 WARN\n"
        "• BRIX 17.0% NAV (warn 15%) — NEW\n"
        "• Rule 3: 12 positions missing invalidation (due 31 Aug) — NEW\n"
        "\n"
        "✅ Rule 6 clear"
    )


def test_documented_positions_shrink_the_rule_3_count(fixtures_by_name, config) -> None:
    """The digest reads its count from the evaluator, not from a constant."""
    from dataclasses import replace

    snapshot = build_snapshot(fixtures_by_name["boundary_book"])
    documented = tuple(
        ExitCondition(symbol=symbol, thesis="t", invalidation="close below X")
        for symbol in ("BAKR", "BOLT", "BRIX", "GALE", "HALO")
    )

    text = render(replace(snapshot, exit_conditions=documented), config)
    assert "• Rule 3: 4 positions missing invalidation (due 31 Aug) — NEW" in text.splitlines()


def test_an_option_position_does_not_break_rendering(config) -> None:
    """Rule 4 lines coexist with the ratio lines."""
    snapshot = Snapshot(
        date(2026, 7, 30),
        Account(nav=100_000.0, cash=1_000.0),
        positions=(
            Position("LYNX", "STK", 3_000.0),
            Position(
                "LYNX",
                "OPT",
                -500.0,
                option=OptionDetail(
                    right=OptionRight.PUT,
                    direction=OptionDirection.SHORT,
                    strike=20.0,
                    contracts=5,
                ),
            ),
        ),
    )
    diff = diff_breaches(
        today=snapshot.snapshot_date, breaches=evaluate(snapshot, config), open_breaches=()
    )

    text = format_digest(snapshot, diff, config)
    assert "• Rule 4a: short puts require $10,000 against $1,000 cash — NEW" in text.splitlines()
