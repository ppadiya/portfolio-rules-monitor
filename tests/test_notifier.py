"""Notifier orchestration, against an in-memory rule_breaches table.

The headline test is the fixture oracle's dedup_test sequence — the brief
calls it "the single most important behavioural test in the suite".
"""

from __future__ import annotations

import copy
from datetime import date
from typing import Any

import pytest

from portfolio_monitor.models import Severity
from portfolio_monitor.notifier import Notifier

from .conftest import build_snapshot
from .fakes import FakeTelegram, InMemoryBreachStore


def make_notifier(store=None, telegram=None) -> Notifier:
    return Notifier(store=store or InMemoryBreachStore(), telegram=telegram or FakeTelegram())


def bolt_escalated(fixtures_by_name: dict[str, Any]) -> dict[str, Any]:
    """Fixture 2 with BOLT raised to $53,000.

    53,000 / 262,520.00 = 20.19% of an unchanged NAV, which crosses the 20%
    Rule 1 ACTION threshold. Constructed here rather than stored in the
    fixture file because monitor-fixtures.json describes it in prose only.
    """
    state = copy.deepcopy(fixtures_by_name["boundary_book"])
    for position in state["positions"]:
        if position["symbol"] == "BOLT":
            position["market_value"] = 53000.00
    return state


# ---------------------------------------------------------------------------
# The oracle
# ---------------------------------------------------------------------------


def test_the_dedup_sequence_matches_the_fixture_oracle(
    fixture_data, fixtures_by_name, config
) -> None:
    """[1, 0, 1]: emit, stay silent, emit on escalation."""
    states = {**fixtures_by_name, "bolt_escalated": bolt_escalated(fixtures_by_name)}
    dedup_test = fixture_data["dedup_test"]

    store, telegram = InMemoryBreachStore(), FakeTelegram()
    notifier = make_notifier(store, telegram)

    notifications = [
        int(notifier.run(build_snapshot(states[name]), config).sent)
        for name in dedup_test["sequence"]
    ]

    assert notifications == dedup_test["expected_notifications"]
    assert len(telegram.sent) == 2

    # Run 3 escalated exactly one breach; the other three persisted.
    assert "• BOLT 20.2% NAV (cap 20%) — ESCALATED" in telegram.sent[1].splitlines()
    assert "• BRIX 16.2% NAV (warn 15%)" in telegram.sent[1].splitlines()

    assert store.row("1", "BOLT")["severity"] == "ACTION"
    assert store.row("1", "BOLT")["notified_severity"] == "ACTION"


def test_the_first_run_opens_one_row_per_breach(fixtures_by_name, config) -> None:
    store = InMemoryBreachStore()
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])

    result = make_notifier(store).run(snapshot, config)

    assert result.sent
    assert len(store.rows) == 4
    assert {(r["rule"], r["subject"]) for r in store.rows} == {
        ("1", "BOLT"),
        ("1", "BRIX"),
        ("2", "Technology"),
        ("3", "ALL"),
    }
    for row in store.rows:
        assert row["status"] == "OPEN"
        assert row["first_seen"] == "2026-07-30"
        assert row["last_notified_on"] == "2026-07-30"


# ---------------------------------------------------------------------------
# Silence
# ---------------------------------------------------------------------------


def test_a_silent_run_sends_nothing_at_all(fixtures_by_name, config) -> None:
    """Not an empty digest — no message."""
    store, telegram = InMemoryBreachStore(), FakeTelegram()
    notifier = make_notifier(store, telegram)
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])

    notifier.run(snapshot, config)
    result = notifier.run(snapshot, config)

    assert not result.sent
    assert result.digest is None
    assert telegram.attempts == 1


def test_a_silent_run_still_records_state(fixtures_by_name, config) -> None:
    """last_seen advances even on a day nothing is sent."""
    from dataclasses import replace

    store = InMemoryBreachStore()
    notifier = make_notifier(store)
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])

    notifier.run(snapshot, config)
    notifier.run(replace(snapshot, snapshot_date=date(2026, 7, 31)), config)

    row = store.row("1", "BOLT")
    assert row["first_seen"] == "2026-07-30"
    assert row["last_seen"] == "2026-07-31"
    assert row["last_notified_on"] == "2026-07-30"


def test_a_cleared_breach_is_resolved_without_a_message(fixtures_by_name, config) -> None:
    store, telegram = InMemoryBreachStore(), FakeTelegram()
    notifier = make_notifier(store, telegram)

    # Fixture 1 breaches Rule 5a; fixture 2 has cleared the margin debit.
    notifier.run(build_snapshot(fixtures_by_name["stressed_book"]), config)
    sent_after_first = len(telegram.sent)
    notifier.run(build_snapshot(fixtures_by_name["boundary_book"]), config)

    resolved = store.row("5a", "CASH")
    assert resolved["status"] == "RESOLVED"
    assert resolved["resolved_on"] == "2026-07-30"
    # last_seen stays on the day it was last actually observed.
    assert resolved["last_seen"] == "2026-07-26"
    assert len(telegram.sent) == sent_after_first


def test_a_resolved_breach_can_open_a_second_episode(fixtures_by_name, config) -> None:
    """The partial unique index keeps history; a recurrence is news again."""
    store, telegram = InMemoryBreachStore(), FakeTelegram()
    notifier = make_notifier(store, telegram)

    notifier.run(build_snapshot(fixtures_by_name["stressed_book"]), config)
    notifier.run(build_snapshot(fixtures_by_name["boundary_book"]), config)
    notifier.run(build_snapshot(fixtures_by_name["stressed_book"]), config)

    cash_rows = [r for r in store.rows if (r["rule"], r["subject"]) == ("5a", "CASH")]
    assert [r["status"] for r in cash_rows] == ["RESOLVED", "OPEN"]
    assert "• Cash -$12,500 (margin debit) — NEW" in telegram.sent[-1].splitlines()


# ---------------------------------------------------------------------------
# Failure ordering: record, send, then stamp
# ---------------------------------------------------------------------------


def test_a_failed_send_is_retried_the_next_run(fixtures_by_name, config) -> None:
    """The alert must not be swallowed because the row was already written."""
    store = InMemoryBreachStore()
    telegram = FakeTelegram(fail_times=1)
    notifier = make_notifier(store, telegram)
    snapshot = build_snapshot(fixtures_by_name["boundary_book"])

    with pytest.raises(RuntimeError, match="Telegram is down"):
        notifier.run(snapshot, config)

    # State was recorded, but nothing claims to have been notified.
    assert len(store.rows) == 4
    assert all(row["notified_severity"] is None for row in store.rows)

    result = notifier.run(snapshot, config)
    assert result.sent
    assert "— NEW" in telegram.sent[0]
    assert all(row["notified_severity"] is not None for row in store.rows)


def test_nothing_is_stamped_before_telegram_accepts_it(fixtures_by_name, config) -> None:
    store = InMemoryBreachStore()
    telegram = FakeTelegram(fail_times=1)
    notifier = make_notifier(store, telegram)

    with pytest.raises(RuntimeError):
        notifier.run(build_snapshot(fixtures_by_name["boundary_book"]), config)

    assert all(row["last_notified_on"] is None for row in store.rows)


def test_an_escalation_keeps_the_old_stamp_until_the_send_succeeds(
    fixtures_by_name, config
) -> None:
    store = InMemoryBreachStore()
    notifier = make_notifier(store, FakeTelegram())
    notifier.run(build_snapshot(fixtures_by_name["boundary_book"]), config)

    escalating = make_notifier(store, FakeTelegram(fail_times=1))
    with pytest.raises(RuntimeError):
        escalating.run(build_snapshot(bolt_escalated(fixtures_by_name)), config)

    row = store.row("1", "BOLT")
    assert row["severity"] == "ACTION"  # state is current
    assert row["notified_severity"] == "WARN"  # the conversation is not

    # And so the next run alerts, rather than reading it as persisting.
    assert (
        make_notifier(store, FakeTelegram())
        .run(build_snapshot(bolt_escalated(fixtures_by_name)), config)
        .sent
    )


# ---------------------------------------------------------------------------
# De-escalation
# ---------------------------------------------------------------------------


def test_a_de_escalation_is_silent_but_lowers_the_stamp(fixtures_by_name, config) -> None:
    store, telegram = InMemoryBreachStore(), FakeTelegram()
    notifier = make_notifier(store, telegram)

    notifier.run(build_snapshot(bolt_escalated(fixtures_by_name)), config)
    sent = len(telegram.sent)

    notifier.run(build_snapshot(fixtures_by_name["boundary_book"]), config)

    row = store.row("1", "BOLT")
    assert row["severity"] == "WARN"
    assert row["notified_severity"] == "WARN"
    assert len(telegram.sent) == sent


def test_a_return_to_action_after_a_de_escalation_alerts_again(fixtures_by_name, config) -> None:
    """ACTION -> WARN -> ACTION is two alerts, not one."""
    store, telegram = InMemoryBreachStore(), FakeTelegram()
    notifier = make_notifier(store, telegram)

    notifier.run(build_snapshot(bolt_escalated(fixtures_by_name)), config)
    notifier.run(build_snapshot(fixtures_by_name["boundary_book"]), config)
    result = notifier.run(build_snapshot(bolt_escalated(fixtures_by_name)), config)

    assert result.sent
    assert "• BOLT 20.2% NAV (cap 20%) — ESCALATED" in telegram.sent[-1].splitlines()


# ---------------------------------------------------------------------------
# Result shape
# ---------------------------------------------------------------------------


def test_the_result_carries_the_diff_for_logging(fixtures_by_name, config) -> None:
    result = make_notifier().run(
        build_snapshot(fixtures_by_name["boundary_book"]), config
    )

    assert result.diff.today == date(2026, 7, 30)
    assert len(result.diff.notifying) == 4
    assert {c.breach.severity for c in result.diff.notifying if c.breach} == {
        Severity.WARN,
        Severity.ACTION,
    }
