"""In-memory stand-ins for the two services the notifier talks to.

The breach store mirrors the real table closely enough to be worth trusting,
including the partial unique index — a dedup bug that writes two OPEN rows for
one (rule, subject) would pass against a naive dict and fail in production at
06:00, which is precisely the failure these tests exist to catch.
"""

from __future__ import annotations

from typing import Any

from portfolio_monitor.loaders import open_breach_from_dict
from portfolio_monitor.models import OpenBreach

NULLABLE_COLUMNS = ("resolved_on", "last_notified_on", "notified_severity")


class InMemoryBreachStore:
    """Stands in for `rule_breaches`."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self._next_id = 1

    # -- the SupabaseStore surface the notifier uses -----------------------

    def load_open_breaches(self) -> tuple[OpenBreach, ...]:
        return tuple(open_breach_from_dict(row) for row in self.rows if row["status"] == "OPEN")

    def insert_open_breach(self, row: dict[str, Any]) -> int:
        key = (row["rule"], row["subject"])
        if key in {(r["rule"], r["subject"]) for r in self.rows if r["status"] == "OPEN"}:
            raise AssertionError(
                f"rule_breaches_one_open_per_subject violated: {key} is already open"
            )

        record = dict(row)
        record["id"] = self._next_id
        self._next_id += 1
        for column in NULLABLE_COLUMNS:
            record.setdefault(column, None)

        self.rows.append(record)
        return record["id"]

    def update_breach(self, breach_id: int, fields: dict[str, Any]) -> None:
        for row in self.rows:
            if row["id"] == breach_id:
                row.update(fields)
                return
        raise AssertionError(f"no rule_breaches row with id {breach_id}")

    # -- assertions ---------------------------------------------------------

    def row(self, rule: str, subject: str) -> dict[str, Any]:
        """The most recent row for a (rule, subject), open or resolved."""
        matches = [r for r in self.rows if r["rule"] == rule and r["subject"] == subject]
        if not matches:
            raise AssertionError(f"no rule_breaches row for ({rule}, {subject})")
        return matches[-1]


class FakeTelegram:
    """Records digests. Optionally fails, to exercise the retry path."""

    def __init__(self, *, fail_times: int = 0) -> None:
        self.sent: list[str] = []
        self.attempts = 0
        self._fail_times = fail_times

    def send(self, text: str) -> None:
        self.attempts += 1
        if self.attempts <= self._fail_times:
            raise RuntimeError("Telegram is down")
        self.sent.append(text)
