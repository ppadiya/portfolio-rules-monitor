"""The dedup state machine: today's breaches against yesterday's open rows.

Pure, like the evaluator: state in, decisions out. It performs no I/O and
reads no clock — "today" is `snapshot.snapshot_date`, passed in. The notifier
does the database and Telegram work; this module only decides what should
happen.

WHY THIS EXISTS
---------------
A known breach is not news. The Technology concentration will be in breach
for months by design. A monitor that pings daily about it gets muted, and a
muted monitor is worse than none. So:

    a breach that is new            -> send
    a breach that got worse         -> send
    a breach that persists          -> say nothing
    a breach that got better        -> say nothing (but record it)
    a breach that cleared           -> say nothing (but record it)
    nothing new at all              -> send nothing. Silence is the output.

THE EMIT RULE
-------------
All five cases above fall out of a single comparison:

    notify when severity(today) > severity(last notified)

with "never notified" ranking below WARN. That one line also gives, for free,
three properties a transition-based rule would miss:

* **Same-day idempotency.** A re-run finds notified_severity already equal to
  the current severity and stays quiet.
* **Retry after a failed send.** The notifier stamps notified_severity only
  after Telegram accepts the message. A send that fails leaves the stamp
  behind, so tomorrow's run sees the gap and tries again instead of
  concluding "unchanged since yesterday" and swallowing the alert forever.
* **Re-escalation.** De-escalation lowers notified_severity alongside
  severity, so a breach that drops to WARN and later returns to ACTION alerts
  a second time rather than being mistaken for a persisting ACTION.

`Transition` therefore describes what happened to the portfolio, and is used
for the database write and the logs — but it is deliberately NOT the emit
gate. Gating on it would break the retry property above.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from .models import Breach, OpenBreach, Severity, StrValueEnum, severity_rank

# Ranks below Severity.WARN (1), so "never notified" compares as worse-than-
# nothing and any severity at all is worth sending.
NEVER_NOTIFIED_RANK = 0


class Transition(StrValueEnum):
    """What happened to one (rule, subject) between yesterday and today."""

    NEW = "NEW"
    ESCALATED = "ESCALATED"
    PERSISTING = "PERSISTING"
    DE_ESCALATED = "DE_ESCALATED"
    RESOLVED = "RESOLVED"


@dataclass(frozen=True)
class Change:
    """One (rule, subject) and what should happen to it.

    Exactly one of `breach` / `previous` may be absent: `breach` is None when
    a breach has cleared, `previous` is None when it has just appeared.
    """

    transition: Transition
    breach: Breach | None
    previous: OpenBreach | None

    @property
    def key(self) -> tuple[str, str]:
        if self.breach is not None:
            return self.breach.key
        if self.previous is not None:
            return self.previous.key
        raise ValueError("a Change must carry a breach, a previous row, or both")

    @property
    def notified_rank(self) -> int:
        """Rank of the severity the user has already been told about."""
        if self.previous is None or self.previous.notified_severity is None:
            return NEVER_NOTIFIED_RANK
        return severity_rank(self.previous.notified_severity)

    @property
    def notifies(self) -> bool:
        """The whole dedup decision, in one comparison. See module docstring."""
        if self.breach is None:
            return False
        return severity_rank(self.breach.severity) > self.notified_rank

    @property
    def label(self) -> str:
        """The digest marker for this line.

        NEW when the user has never heard of this breach episode, ESCALATED
        when they were told about it at a lower severity. Only meaningful
        when `notifies` is true.
        """
        return "NEW" if self.notified_rank == NEVER_NOTIFIED_RANK else "ESCALATED"


@dataclass(frozen=True)
class Diff:
    """Every change for one snapshot, and whether it warrants a digest."""

    today: date
    changes: tuple[Change, ...]

    @property
    def current(self) -> tuple[Breach, ...]:
        """Today's breaches, in evaluation order. What the digest lists."""
        return tuple(c.breach for c in self.changes if c.breach is not None)

    @property
    def notifying(self) -> tuple[Change, ...]:
        return tuple(c for c in self.changes if c.notifies)

    @property
    def should_notify(self) -> bool:
        """False means send nothing at all — not an empty digest, nothing."""
        return bool(self.notifying)

    @property
    def markers(self) -> Mapping[tuple[str, str], str]:
        """(rule, subject) -> "NEW" | "ESCALATED", for the lines that qualify.

        Breaches absent from this mapping are persisting or de-escalated: they
        appear in the digest unmarked, and never cause one to be sent.
        """
        return {change.key: change.label for change in self.notifying}

    def by_transition(self, transition: Transition) -> tuple[Change, ...]:
        return tuple(c for c in self.changes if c.transition is transition)


def diff_breaches(
    *,
    today: date,
    breaches: Sequence[Breach],
    open_breaches: Sequence[OpenBreach],
) -> Diff:
    """Match today's breaches against the open rows, keyed (rule, subject)."""
    remaining = {row.key: row for row in open_breaches}
    if len(remaining) != len(open_breaches):
        # The partial unique index on rule_breaches makes this unreachable
        # from a healthy database. If it ever fires, dedup has silently been
        # keying on something non-unique and every decision below is suspect.
        raise ValueError("rule_breaches contains duplicate open (rule, subject) rows")

    changes: list[Change] = []
    seen: set[tuple[str, str]] = set()

    for breach in breaches:
        if breach.key in seen:
            raise ValueError(f"duplicate breach for {breach.key} in one evaluation")
        seen.add(breach.key)

        previous = remaining.pop(breach.key, None)
        changes.append(Change(_transition(breach, previous), breach, previous))

    # Whatever is left was open yesterday and did not recur today.
    for row in remaining.values():
        changes.append(Change(Transition.RESOLVED, None, row))

    return Diff(today=today, changes=tuple(changes))


def _transition(breach: Breach, previous: OpenBreach | None) -> Transition:
    """State change relative to the stored row's CURRENT severity.

    Compared against `previous.severity`, not `previous.notified_severity`,
    because this describes the portfolio rather than the conversation. The
    emit decision is separate — see `Change.notifies`.
    """
    if previous is None:
        return Transition.NEW

    now = severity_rank(breach.severity)
    before = severity_rank(previous.severity)
    if now > before:
        return Transition.ESCALATED
    if now < before:
        return Transition.DE_ESCALATED
    return Transition.PERSISTING


def clamped_notified_severity(change: Change) -> Severity | None:
    """`notified_severity` as it should stand after recording today's state.

    One rule: **the stamp never exceeds the current severity.**

    That leaves a persisting breach's stamp untouched (they are equal), leaves
    an escalation's stamp at the lower value until Telegram actually accepts
    the message, and lowers a de-escalation's stamp without sending anything.
    The last case is the one that matters: the user's picture of the breach is
    now WARN, so a later return to ACTION is news rather than a persisting
    ACTION, and alerts a second time.

    Raising the stamp is not this function's job — that happens only after a
    successful send, which is what makes a failed send retry tomorrow.
    """
    previous = change.previous
    if previous is None or previous.notified_severity is None:
        return None
    if change.breach is None:
        return previous.notified_severity
    if severity_rank(change.breach.severity) < severity_rank(previous.notified_severity):
        return change.breach.severity
    return previous.notified_severity
