"""The evaluator must reproduce monitor-fixtures.json exactly.

Exactly means: same rules, same subjects, same severities, no extras and
nothing missing. Order is not compared — fixture 1 lists its breaches in
neither rule nor severity order — but the *set* must match precisely.
"""

from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from portfolio_monitor import Severity, clear_rules, evaluate
from portfolio_monitor.models import (
    Account,
    ExitCondition,
    OptionDetail,
    OptionDirection,
    OptionRight,
    Position,
    Snapshot,
)

from .conftest import OBSERVED_TOLERANCE, build_snapshot

FIXTURE_NAMES = ["stressed_book", "boundary_book"]


def _identity(breach: Any) -> tuple[str, str, str]:
    """(rule, subject, severity) — the part compared exactly."""
    severity = breach["severity"] if isinstance(breach, dict) else breach.severity.value
    rule = breach["rule"] if isinstance(breach, dict) else breach.rule
    subject = breach["subject"] if isinstance(breach, dict) else breach.subject
    return (rule, subject, severity)


@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
def test_breach_set_matches_fixture(fixture_name, fixtures_by_name, config) -> None:
    fixture = fixtures_by_name[fixture_name]
    actual = evaluate(build_snapshot(fixture), config)

    expected_ids = sorted(_identity(b) for b in fixture["expected_breaches"])
    actual_ids = sorted(_identity(b) for b in actual)

    assert actual_ids == expected_ids


@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
def test_observed_and_threshold_match_fixture(fixture_name, fixtures_by_name, config) -> None:
    fixture = fixtures_by_name[fixture_name]
    actual = {(b.rule, b.subject): b for b in evaluate(build_snapshot(fixture), config)}

    for expected in fixture["expected_breaches"]:
        breach = actual[(expected["rule"], expected["subject"])]
        assert breach.observed == pytest.approx(expected["observed"], abs=OBSERVED_TOLERANCE), (
            f"{expected['rule']}/{expected['subject']} observed"
        )
        assert breach.threshold == pytest.approx(expected["threshold"], abs=OBSERVED_TOLERANCE), (
            f"{expected['rule']}/{expected['subject']} threshold"
        )


@pytest.mark.parametrize("fixture_name", FIXTURE_NAMES)
def test_clear_rules_match_fixture(fixture_name, fixtures_by_name, config) -> None:
    fixture = fixtures_by_name[fixture_name]
    breaches = evaluate(build_snapshot(fixture), config)
    assert clear_rules(breaches) == fixture["expected_clear"]


def test_bolt_boundary_is_warn_not_action(fixtures_by_name, config) -> None:
    """The deliberate boundary case, asserted on its own.

    BOLT is 52,500.00 / 262,520.00 = 0.19998476 of NAV — just under the 0.20
    ACTION threshold. If this returns ACTION the comparison is >= where it
    must be >, or the ratio is being rounded to 0.2000 before comparison.
    """
    fixture = fixtures_by_name["boundary_book"]
    breaches = {(b.rule, b.subject): b for b in evaluate(build_snapshot(fixture), config)}

    bolt = breaches[("1", "BOLT")]
    assert bolt.severity is Severity.WARN
    assert bolt.observed < 0.20
    assert bolt.observed > 0.1999


def test_theme_exposure_excludes_options(fixtures_by_name, config) -> None:
    """Technology is 0.5780, not 0.5960.

    The difference is the KITE long call's $4,500 market value. Counting a
    derivative's premium as sector exposure would double-count the underlying
    it is written against.
    """
    fixture = fixtures_by_name["stressed_book"]
    breaches = {(b.rule, b.subject): b for b in evaluate(build_snapshot(fixture), config)}

    theme = breaches[("2", "Technology")]
    assert theme.observed == pytest.approx(0.5780, abs=OBSERVED_TOLERANCE)
    assert theme.observed != pytest.approx(0.5960, abs=OBSERVED_TOLERANCE)


def test_margin_debit_suppresses_cash_floor_warning(fixtures_by_name, config) -> None:
    """Fixture 1's cash ratio is -5.00%, below the 5% floor, yet 5b is clear.

    A margin debit is reported once, at ACTION, by Rule 5a.
    """
    fixture = fixtures_by_name["stressed_book"]
    breaches = evaluate(build_snapshot(fixture), config)

    rules = {b.rule for b in breaches}
    assert "5a" in rules
    assert "5b" not in rules
    assert "5b" in clear_rules(breaches)


def test_rule_4a_clear_without_short_puts(fixtures_by_name, config) -> None:
    """With no short puts, SUM() is 0 and `0 > -12500.00` is literally true.

    The rule must not fire for puts that do not exist.
    """
    fixture = fixtures_by_name["stressed_book"]
    breaches = evaluate(build_snapshot(fixture), config)
    assert "4a" not in {b.rule for b in breaches}


def test_entry_cap_is_not_a_daily_breach(fixtures_by_name, config) -> None:
    """DELT is 12.0% of NAV, above the 10% entry cap, and must not be flagged.

    ENTRY BLOCK is a pre-trade predicate about a hypothetical post-trade
    portfolio, not a statement about the book as it stands.
    """
    fixture = fixtures_by_name["stressed_book"]
    breaches = evaluate(build_snapshot(fixture), config)
    assert ("1", "DELT") not in {(b.rule, b.subject) for b in breaches}


def test_rule_3_counts_symbols_not_position_rows(fixtures_by_name, config) -> None:
    """12 expected from 13 position rows — KITE's call shares its symbol."""
    fixture = fixtures_by_name["stressed_book"]
    assert len(fixture["positions"]) == 13

    breaches = {(b.rule, b.subject): b for b in evaluate(build_snapshot(fixture), config)}
    assert breaches[("3", "ALL")].observed == 12


# ---------------------------------------------------------------------------
# Behaviour the fixtures do not cover
# ---------------------------------------------------------------------------


def _documented(symbol: str, **kwargs: Any) -> ExitCondition:
    defaults: dict[str, Any] = {
        "thesis": "documented",
        "invalidation": "close below $100 weekly",
    }
    defaults.update(kwargs)
    return ExitCondition(symbol=symbol, **defaults)


def test_rule_3_clears_when_every_position_is_documented(config) -> None:
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("GALE", "STK", 5_000.0),),
        exit_conditions=(_documented("GALE"),),
    )
    assert "3" not in {b.rule for b in evaluate(snapshot, config)}


def test_rule_3_breaches_on_expired_review_date(config) -> None:
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("GALE", "STK", 5_000.0),),
        exit_conditions=(_documented("GALE", review_by=date(2026, 7, 31)),),
    )
    breaches = {b.rule: b for b in evaluate(snapshot, config)}
    assert breaches["3"].observed == 1


def test_rule_3_escalates_to_action_after_grace_period(config) -> None:
    """WARN on the grace date itself, ACTION the day after."""
    positions = (Position("GALE", "STK", 5_000.0),)
    account = Account(nav=100_000.0, cash=50_000.0)

    on_deadline = Snapshot(date(2026, 8, 31), account, positions)
    after_deadline = Snapshot(date(2026, 9, 1), account, positions)

    assert {b.rule: b for b in evaluate(on_deadline, config)}["3"].severity is Severity.WARN
    assert {b.rule: b for b in evaluate(after_deadline, config)}["3"].severity is Severity.ACTION


def test_rule_6_clears_when_every_position_is_mapped(config) -> None:
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("GALE", "STK", 5_000.0),),
    )
    assert "6" not in {b.rule for b in evaluate(snapshot, config)}


def test_rule_6_breaches_on_unmapped_symbol(config) -> None:
    """UNMAPPED is not in the fixture theme_map, so it must breach."""
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("GALE", "STK", 5_000.0), Position("UNMAPPED", "STK", 5_000.0)),
    )
    breaches = {b.rule: b for b in evaluate(snapshot, config)}
    assert breaches["6"].severity is Severity.WARN
    assert breaches["6"].observed == 1
    assert breaches["6"].detail == "UNMAPPED"


def test_rule_6_ignores_options(config) -> None:
    """An unmapped symbol held only as an option does not count — options are
    already excluded from theme exposure entirely, so Rule 2 never sees it."""
    put = OptionDetail(
        right=OptionRight.PUT, direction=OptionDirection.SHORT, strike=10.0, contracts=1
    )
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("UNMAPPED", "OPT", 500.0, option=put),),
    )
    assert "6" not in {b.rule for b in evaluate(snapshot, config)}


def test_rule_6_never_escalates(config) -> None:
    """Unlike Rule 3, there is no documentation deadline for theme_map — a
    stale unmapped position stays WARN indefinitely, however far in the
    future the snapshot date is."""
    snapshot = Snapshot(
        snapshot_date=date(2030, 1, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("UNMAPPED", "STK", 5_000.0),),
    )
    breaches = {b.rule: b for b in evaluate(snapshot, config)}
    assert breaches["6"].severity is Severity.WARN


def test_rule_2_warn_band_is_proportional_to_the_cap(config) -> None:
    """Industrials caps at 15%, so it warns above 15% * 6/7 = 12.86%."""
    account = Account(nav=100_000.0, cash=50_000.0)

    under = Snapshot(date(2026, 8, 1), account, (Position("GALE", "STK", 12_000.0),))
    warning = Snapshot(date(2026, 8, 1), account, (Position("GALE", "STK", 13_000.0),))
    action = Snapshot(date(2026, 8, 1), account, (Position("GALE", "STK", 16_000.0),))

    assert "2" not in {b.rule for b in evaluate(under, config)}

    warn_breach = {b.rule: b for b in evaluate(warning, config)}["2"]
    assert warn_breach.severity is Severity.WARN
    assert warn_breach.threshold == pytest.approx(0.15 * 6 / 7)

    action_breach = {b.rule: b for b in evaluate(action, config)}["2"]
    assert action_breach.severity is Severity.ACTION
    assert action_breach.threshold == pytest.approx(0.15)


def test_rule_2_warn_band_reproduces_the_literal_pair_for_technology(config) -> None:
    """The one theme where the rules file states both numbers outright.

    Technology's cap is 0.35, and 0.35 * 6/7 is exactly 0.30 — the WARN
    figure written in Rule 2. This is why the literal text could not
    distinguish a proportional band from a fixed five-point one.
    """
    assert config.theme_warn_threshold(0.35) == pytest.approx(0.30)


def test_healthcare_stays_clear_below_its_proportional_warn_band(fixtures_by_name, config) -> None:
    """The case that falsified a fixed five-point warn band.

    DELT puts Healthcare at 12.00% of NAV against a 15% cap. Fixture 1
    expects no Healthcare breach: a fixed band warning above 10% would emit
    one, a proportional band warning above 12.86% correctly stays quiet.
    """
    fixture = fixtures_by_name["stressed_book"]
    breaches = evaluate(build_snapshot(fixture), config)

    assert ("2", "Healthcare") not in {(b.rule, b.subject) for b in breaches}
    assert config.theme_warn_threshold(0.15) == pytest.approx(0.15 * 6 / 7)
    assert config.theme_warn_threshold(0.15) > 0.1199


def test_rule_4a_breaches_when_puts_exceed_cash(config) -> None:
    put = Position(
        "LYNX",
        "OPT",
        -500.0,
        option=OptionDetail(
            right=OptionRight.PUT,
            direction=OptionDirection.SHORT,
            strike=20.0,
            contracts=5,
        ),
    )
    # 20 * 100 * 5 = $10,000 of puts against $5,000 of cash.
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=5_000.0),
        positions=(Position("LYNX", "STK", 1_000.0), put),
    )
    breaches = {b.rule: b for b in evaluate(snapshot, config)}
    assert breaches["4a"].severity is Severity.ACTION
    assert breaches["4a"].observed == pytest.approx(10_000.0)


def test_rule_4b_flags_assignment_that_would_breach_exposure(config) -> None:
    """A put that is cash-secured but would still overweight the name."""
    put = Position(
        "GALE",
        "OPT",
        -500.0,
        option=OptionDetail(
            right=OptionRight.PUT,
            direction=OptionDirection.SHORT,
            strike=100.0,
            contracts=3,
        ),
    )
    # $30,000 of assignment risk on a $100k NAV: cash covers it, Rule 1 does not.
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=60_000.0),
        positions=(Position("GALE", "STK", 1_000.0), put),
    )
    breaches = {b.rule: b for b in evaluate(snapshot, config)}
    assert "4a" not in breaches
    assert breaches["4b"].severity is Severity.ACTION


def test_rule_4c_excludes_symbols_in_over_cap_themes(config) -> None:
    put = Position(
        "BOLT",
        "OPT",
        -500.0,
        option=OptionDetail(
            right=OptionRight.PUT,
            direction=OptionDirection.SHORT,
            strike=10.0,
            contracts=1,
        ),
    )
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=90_000.0),
        positions=(Position("BOLT", "STK", 40_000.0), put),
    )
    breaches = {(b.rule, b.subject): b for b in evaluate(snapshot, config)}
    assert breaches[("4c", "BOLT")].severity is Severity.ACTION


def test_rule_5b_warns_on_thin_cash(config) -> None:
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=4_000.0),
        positions=(Position("GALE", "STK", 5_000.0),),
    )
    breaches = {b.rule: b for b in evaluate(snapshot, config)}
    assert breaches["5b"].severity is Severity.WARN
    assert breaches["5b"].observed == pytest.approx(0.04)


def test_silence_is_a_valid_output(config) -> None:
    """A compliant portfolio produces no breaches at all."""
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=100_000.0, cash=50_000.0),
        positions=(
            Position("GALE", "STK", 5_000.0),
            Position("BAKR", "STK", 5_000.0),
        ),
        exit_conditions=(_documented("GALE"), _documented("BAKR")),
    )
    breaches = evaluate(snapshot, config)
    assert breaches == []
    assert clear_rules(breaches) == list(("1", "2", "3", "4a", "4b", "4c", "4d", "5a", "5b", "6"))


def test_zero_nav_is_rejected(config) -> None:
    snapshot = Snapshot(
        snapshot_date=date(2026, 8, 1),
        account=Account(nav=0.0, cash=1.0),
        positions=(),
    )
    with pytest.raises(ValueError, match="NAV must be positive"):
        evaluate(snapshot, config)


def test_position_rejects_mismatched_option_shape() -> None:
    with pytest.raises(ValueError, match="disagree"):
        Position("KITE", "OPT", 100.0)

    with pytest.raises(ValueError, match="disagree"):
        Position(
            "KITE",
            "STK",
            100.0,
            option=OptionDetail(
                right=OptionRight.CALL,
                direction=OptionDirection.LONG,
                strike=1.0,
                contracts=1,
            ),
        )
