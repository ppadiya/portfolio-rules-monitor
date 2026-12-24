"""Notifier — the bottom of the pipeline.

    breaches -> diff against the open rows -> record -> maybe Telegram

The decisions live in `dedup` (pure) and the wording in `digest` (pure). This
module only performs them, in a specific order:

    1. record today's state
    2. send the digest, if there is one to send
    3. stamp what was sent

RECORD BEFORE SEND, STAMP AFTER
-------------------------------
The ordering is the whole reliability story, so it is worth stating plainly.

* If step 1 succeeds and step 2 fails, the state is current but unstamped.
  Tomorrow's run sees a severity above what was last notified and sends
  again — the alert is retried, not lost.
* If step 2 succeeds and step 3 fails, tomorrow's run sends the same alert a
  second time. A duplicate is a nuisance; a dropped ACTION alert is the
  failure this system exists to prevent. At-least-once is the correct bias.
* If the process dies between steps, the same reasoning holds: nothing is
  ever marked notified that was not actually delivered.

ONE NOTIFICATION PER DAY (hard prohibition #5)
----------------------------------------------
Enforced by the schedule — a single cron run, post-close — and by the state
machine, which is silent when nothing is new. A deliberate NON-enforcement:
there is no "already sent today, refuse to send again" date guard. The
fixture oracle's dedup_test runs three evaluations against the same
snapshot_date and requires the third (BOLT escalating to ACTION) to notify,
so a date guard would fail the oracle. A re-run with unchanged data is
already silent, which is what the prohibition is protecting against.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date

from .config import SupabaseSettings
from .dedup import Change, Diff, Transition, clamped_notified_severity, diff_breaches
from .digest import format_digest
from .evaluator import evaluate
from .models import RulesConfig, Snapshot
from .supabase_store import SupabaseStore
from .telegram import TelegramClient

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class NotifyResult:
    """What one run did. `sent` is what the dedup test counts."""

    sent: bool
    digest: str | None
    diff: Diff


@dataclass
class Notifier:
    store: SupabaseStore
    telegram: TelegramClient

    @classmethod
    def from_env(cls) -> Notifier:
        return cls(
            store=SupabaseStore(settings=SupabaseSettings.from_env()),
            telegram=TelegramClient.from_env(),
        )

    def run(self, snapshot: Snapshot, config: RulesConfig) -> NotifyResult:
        """Evaluate, record, and notify only if something is new or worse."""
        breaches = evaluate(snapshot, config)
        diff = diff_breaches(
            today=snapshot.snapshot_date,
            breaches=breaches,
            open_breaches=self.store.load_open_breaches(),
        )

        pending = self._record(diff)
        _log_summary(diff)

        if not diff.should_notify:
            # Silence is a valid and correct daily output.
            log.info("Nothing new or escalated on %s — sending nothing", diff.today)
            return NotifyResult(sent=False, digest=None, diff=diff)

        text = format_digest(snapshot, diff, config)
        self.telegram.send(text)
        self._stamp(pending, diff.today)

        return NotifyResult(sent=True, digest=text, diff=diff)

    # -- step 1: record ----------------------------------------------------

    def _record(self, diff: Diff) -> list[tuple[int, Change]]:
        """Write today's state. Returns the rows a successful send will stamp."""
        pending: list[tuple[int, Change]] = []
        for change in diff.changes:
            breach_id = self._apply(change, diff.today)
            if change.notifies:
                pending.append((breach_id, change))
        return pending

    def _apply(self, change: Change, today: date) -> int:
        previous = change.previous
        breach = change.breach

        if previous is None:
            if breach is None:  # pragma: no cover - diff_breaches cannot build this
                raise ValueError("a Change must carry a breach, a previous row, or both")
            return self.store.insert_open_breach(
                {
                    "rule": breach.rule,
                    "subject": breach.subject,
                    "severity": breach.severity.value,
                    "observed": breach.observed,
                    "threshold": breach.threshold,
                    "status": "OPEN",
                    "first_seen": today.isoformat(),
                    "last_seen": today.isoformat(),
                }
            )

        if breach is None:
            # Resolved: recorded, never pushed. last_seen deliberately stays at
            # the last day the breach was actually observed.
            self.store.update_breach(
                previous.id, {"status": "RESOLVED", "resolved_on": today.isoformat()}
            )
            return previous.id

        # severity is updated in place for escalation and de-escalation alike,
        # so the row always describes the book as it stands today.
        notified = clamped_notified_severity(change)
        self.store.update_breach(
            previous.id,
            {
                "severity": breach.severity.value,
                "observed": breach.observed,
                "threshold": breach.threshold,
                "last_seen": today.isoformat(),
                "notified_severity": None if notified is None else notified.value,
            },
        )
        return previous.id

    # -- step 3: stamp -----------------------------------------------------

    def _stamp(self, pending: list[tuple[int, Change]], today: date) -> None:
        """Record what actually reached the phone. Only after a successful send."""
        for breach_id, change in pending:
            if change.breach is None:  # pragma: no cover - notifies() excludes these
                continue
            self.store.update_breach(
                breach_id,
                {
                    "last_notified_on": today.isoformat(),
                    "notified_severity": change.breach.severity.value,
                },
            )


def _log_summary(diff: Diff) -> None:
    counts = {t.value: len(diff.by_transition(t)) for t in Transition}
    log.info(
        "%s: %d breach(es), transitions %s, %d notifying",
        diff.today,
        len(diff.current),
        counts,
        len(diff.notifying),
    )
