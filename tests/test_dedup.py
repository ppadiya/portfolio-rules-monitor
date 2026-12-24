"""The dedup state machine, in isolation. No store, no Telegram, no clock.

Every case in the brief's "Dedup behaviour" section gets a test, plus the
three the brief does not state but the implementation must survive: a failed
send, a same-day re-run, and a breach that de-escalates and later returns.
"""

from __future__ import annotations

from datetime import date

import pytest

from portfolio_monitor.dedup import (
    Change,
    Transition,
    clamped_notified_severity,
    diff_breaches,
)
from portfolio_monitor.models import Breach, OpenBreach, Severity

TODAY = date(2026, 7, 30)
YESTERDAY = date(2026, 7, 29)


def breach(rule: str = "1", subject: str = "BOLT", severity: Severity = Severity.WARN) -> Breach:
    return Breach(rule, subject, 0.18, 0.15, severity)


def open_row(
    rule: str = "1",
    subject: str = "BOLT",
    severity: Severity = Severity.WARN,
    *,
    notified_severity: Severity | None = Severity.WARN,
    last_notified_on: date | None = YESTERDAY,
) -> OpenBreach:
    return OpenBreach(
        id=1,
        rule=rule,
        subject=subject,
        severity=severity,
        observed=0.18,
        threshold=0.15,
        first_seen=YESTERDAY,
        last_seen=YESTERDAY,
        last_notified_on=last_notified_on,
        notified_severity=notified_severity,
    )


def diff_of(breaches, open_breaches):
    return diff_breaches(today=TODAY, breaches=breaches, open_breaches=open_breaches)


# ---------------------------------------------------------------------------
# The five cases the brief specifies
# ---------------------------------------------------------------------------


def test_a_new_breach_notifies() -> None:
    diff = diff_of([breach()], [])

    (change,) = diff.changes
    assert change.transition is Transition.NEW
    assert change.notifies
    assert change.label == "NEW"
    assert diff.should_notify


def test_an_escalation_notifies() -> None:
    diff = diff_of([breach(severity=Severity.ACTION)], [open_row(severity=Severity.WARN)])

    (change,) = diff.changes
    assert change.transition is Transition.ESCALATED
    assert change.notifies
    assert change.label == "ESCALATED"


def test_a_persisting_breach_is_silent() -> None:
    """The whole point. A known breach with a glide path is not news."""
    diff = diff_of([breach(severity=Severity.WARN)], [open_row(severity=Severity.WARN)])

    (change,) = diff.changes
    assert change.transition is Transition.PERSISTING
    assert not change.notifies
    assert not diff.should_notify


def test_a_de_escalation_is_recorded_but_silent() -> None:
    diff = diff_of(
        [breach(severity=Severity.WARN)],
        [open_row(severity=Severity.ACTION, notified_severity=Severity.ACTION)],
    )

    (change,) = diff.changes
    assert change.transition is Transition.DE_ESCALATED
    assert not change.notifies
    assert not diff.should_notify


def test_a_cleared_breach_is_recorded_but_silent() -> None:
    diff = diff_of([], [open_row()])

    (change,) = diff.changes
    assert change.transition is Transition.RESOLVED
    assert change.breach is None
    assert change.previous is not None
    assert not change.notifies
    assert not diff.should_notify


def test_nothing_at_all_notifies_nothing() -> None:
    diff = diff_of([], [])
    assert diff.changes == ()
    assert not diff.should_notify


# ---------------------------------------------------------------------------
# The cases the brief does not state but the implementation must survive
# ---------------------------------------------------------------------------


def test_a_breach_recorded_but_never_sent_is_still_sent_later() -> None:
    """Yesterday's Telegram send failed after the row was written.

    Gating the emit on the transition would call this PERSISTING and swallow
    the alert forever. It is the severity against what was NOTIFIED that
    decides.
    """
    diff = diff_of(
        [breach(severity=Severity.WARN)],
        [open_row(severity=Severity.WARN, notified_severity=None, last_notified_on=None)],
    )

    (change,) = diff.changes
    assert change.transition is Transition.PERSISTING
    assert change.notifies
    assert change.label == "NEW"


def test_a_re_run_of_the_same_day_notifies_nothing() -> None:
    """Idempotency: the first run stamped notified_severity, so this is quiet."""
    already_sent = open_row(
        severity=Severity.ACTION,
        notified_severity=Severity.ACTION,
        last_notified_on=TODAY,
    )
    diff = diff_of([breach(severity=Severity.ACTION)], [already_sent])

    (change,) = diff.changes
    assert not change.notifies


def test_re_escalation_after_a_de_escalation_notifies_again() -> None:
    """ACTION -> WARN -> ACTION must alert twice, not once.

    The middle step lowers notified_severity alongside severity, which is what
    makes the return to ACTION news rather than a persisting ACTION.
    """
    de_escalated = diff_of(
        [breach(severity=Severity.WARN)],
        [open_row(severity=Severity.ACTION, notified_severity=Severity.ACTION)],
    )
    (step_down,) = de_escalated.changes
    assert clamped_notified_severity(step_down) is Severity.WARN

    back_up = diff_of(
        [breach(severity=Severity.ACTION)],
        [open_row(severity=Severity.WARN, notified_severity=Severity.WARN)],
    )
    (step_up,) = back_up.changes
    assert step_up.notifies
    assert step_up.label == "ESCALATED"


# ---------------------------------------------------------------------------
# The stamp
# ---------------------------------------------------------------------------


def test_the_stamp_is_never_raised_before_the_message_is_sent() -> None:
    """An escalation keeps the old stamp until Telegram accepts the digest."""
    diff = diff_of([breach(severity=Severity.ACTION)], [open_row(severity=Severity.WARN)])
    (change,) = diff.changes

    assert change.notifies
    assert clamped_notified_severity(change) is Severity.WARN


def test_a_persisting_stamp_is_left_alone() -> None:
    diff = diff_of([breach(severity=Severity.WARN)], [open_row(severity=Severity.WARN)])
    (change,) = diff.changes
    assert clamped_notified_severity(change) is Severity.WARN


def test_an_unnotified_row_has_no_stamp_to_clamp() -> None:
    diff = diff_of([breach()], [])
    (change,) = diff.changes
    assert clamped_notified_severity(change) is None


# ---------------------------------------------------------------------------
# Bookkeeping
# ---------------------------------------------------------------------------


def test_breaches_are_matched_on_rule_and_subject_together() -> None:
    """Rule 1 BOLT and Rule 4c BOLT are different breaches, not one."""
    diff = diff_of(
        [breach(rule="1", subject="BOLT"), breach(rule="4c", subject="BOLT")],
        [open_row(rule="1", subject="BOLT")],
    )

    transitions = {change.key: change.transition for change in diff.changes}
    assert transitions == {
        ("1", "BOLT"): Transition.PERSISTING,
        ("4c", "BOLT"): Transition.NEW,
    }


def test_markers_cover_only_the_notifying_lines() -> None:
    diff = diff_of(
        [breach(rule="1", subject="BRIX"), breach(rule="2", subject="Technology")],
        [open_row(rule="1", subject="BRIX")],
    )

    assert diff.markers == {("2", "Technology"): "NEW"}


def test_current_preserves_evaluation_order() -> None:
    ordered = [breach(rule="1", subject="BOLT"), breach(rule="2", subject="Technology")]
    assert diff_of(ordered, []).current == tuple(ordered)


def test_resolved_rows_come_after_the_current_ones() -> None:
    diff = diff_of([breach(rule="1", subject="BRIX")], [open_row(rule="5a", subject="CASH")])
    assert [c.transition for c in diff.changes] == [Transition.NEW, Transition.RESOLVED]


def test_duplicate_open_rows_are_refused() -> None:
    """Unreachable through the partial unique index — but if it ever happens,
    every dedup decision below it is unsound."""
    with pytest.raises(ValueError, match="duplicate open"):
        diff_of([], [open_row(), open_row()])


def test_duplicate_breaches_in_one_evaluation_are_refused() -> None:
    with pytest.raises(ValueError, match="duplicate breach"):
        diff_of([breach(), breach()], [])


def test_an_empty_change_has_no_key() -> None:
    with pytest.raises(ValueError, match="must carry a breach"):
        _ = Change(Transition.NEW, None, None).key
