"""Immutable data model for the portfolio rules monitor.

Nothing in this module can describe an order. There is no side, no
quantity-to-trade, no limit price, no time-in-force. A `Position` is a thing
observed, never a thing intended. See hard prohibition #1.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from enum import Enum

# Flex reports the asset class per position. Only options are treated
# specially; everything else is "an equity-like thing that counts toward
# exposure". See OPTION_ASSET_CLASS use in evaluator._exposure_positions.
OPTION_ASSET_CLASS = "OPT"
STOCK_ASSET_CLASS = "STK"

# Every rule the monitor can evaluate from a daily snapshot.
#
# Absent by design: Rule 1's ENTRY BLOCK, Rule 4e (strike discipline) and
# Rules 5c/5d/5e. Those are pre-trade or behavioural constraints — they
# describe what you may do next, not what the book currently looks like, and
# a snapshot cannot falsify them. Rule 1's ENTRY BLOCK in particular is
# confirmed non-daily by the fixtures: DELT sits at 12.0% of NAV, above the
# 10% entry cap, and is deliberately not among the expected breaches.
#
# Rule 6 was not in the original brief — it was added 2026-08-24 at the
# user's request, closing the gap the brief itself flagged: "no rule covers a
# held symbol missing from theme_map". See evaluator._rule_6_theme_mapping.
ALL_RULE_IDS: tuple[str, ...] = ("1", "2", "3", "4a", "4b", "4c", "4d", "5a", "5b", "6")


class StrValueEnum(str, Enum):
    """A string-valued enum that behaves the same on 3.10 as on 3.13.

    `enum.StrEnum` would be the obvious choice, but the VM that runs this has
    Python 3.10.12 and StrEnum arrives in 3.11. The `(str, Enum)` mixin gives
    identical value, comparison and construction semantics.

    `__str__` and `__format__` are pinned to str's own because the defaults
    for a mixin enum differ across 3.10 / 3.11 / 3.12: on some versions
    `f"{Severity.WARN}"` yields "WARN" and on others "Severity.WARN". Pinning
    them means a member always renders as its value, whichever interpreter
    picks this up. The code passes `.value` explicitly everywhere regardless.
    """

    __str__ = str.__str__
    __format__ = str.__format__


class Severity(StrValueEnum):
    WARN = "WARN"
    ACTION = "ACTION"


# Escalation is ordered; de-escalation is the same comparison reversed. The
# notifier's dedup state machine depends on this being a total order.
_SEVERITY_RANK: Mapping[Severity, int] = {Severity.WARN: 1, Severity.ACTION: 2}


def severity_rank(severity: Severity) -> int:
    """Rank for escalation comparison. Higher is worse."""
    return _SEVERITY_RANK[severity]


class OptionRight(StrValueEnum):
    CALL = "CALL"
    PUT = "PUT"


class OptionDirection(StrValueEnum):
    LONG = "LONG"
    SHORT = "SHORT"


@dataclass(frozen=True)
class OptionDetail:
    """The contract terms Rules 4a-4d need.

    `multiplier` is carried but deliberately NOT used by the evaluator: Rule
    4a is written as `strike * 100 * contracts` and is implemented exactly
    that way. The field exists so the collector can reject a non-standard
    multiplier loudly, rather than let the rule quietly compute the wrong
    cash requirement on an adjusted contract.
    """

    right: OptionRight
    direction: OptionDirection
    strike: float
    contracts: int
    expiry: date | None = None
    multiplier: int = 100


@dataclass(frozen=True)
class Position:
    symbol: str
    asset_class: str
    market_value: float
    quantity: float | None = None
    option: OptionDetail | None = None

    def __post_init__(self) -> None:
        # A snapshot where these disagree is malformed, and every option rule
        # would silently under-count. Fail at construction, not at 06:00.
        if (self.asset_class == OPTION_ASSET_CLASS) != (self.option is not None):
            raise ValueError(
                f"{self.symbol}: asset_class {self.asset_class!r} and option detail disagree "
                f"(option detail is {'present' if self.option else 'absent'})"
            )

    @property
    def is_option(self) -> bool:
        return self.option is not None


@dataclass(frozen=True)
class Account:
    nav: float
    cash: float  # may be negative — that is Rule 5a


@dataclass(frozen=True)
class ExitCondition:
    """Rule 3 documentation for one symbol.

    Every field except `symbol` is optional because the *absence* of each one
    is exactly what Rule 3 tests for.
    """

    symbol: str
    thesis: str | None = None
    invalidation: str | None = None
    review_by: date | None = None


@dataclass(frozen=True)
class ThemeWeight:
    symbol: str
    theme: str
    weight: float


@dataclass(frozen=True)
class RulesConfig:
    """Thresholds and reference data, loaded from the rules_config and
    theme_map tables (or from monitor-fixtures.json in tests).

    r2_warn / r2_action are anchors, not absolute thresholds. A theme's
    ACTION threshold is its own entry in `theme_caps`; its WARN threshold is
    that cap scaled by (r2_warn / r2_action) — six sevenths of the cap.

    The band is PROPORTIONAL, not a fixed five points. The fixtures decide
    this: DELT puts Healthcare at 12.00% of NAV against a 15% cap, and
    fixture 1 expects no Healthcare breach. A fixed five-point band would
    warn above 10% and produce one; a proportional band warns above 12.86%
    and correctly stays quiet. For Technology (cap 0.35) both readings
    give 0.30, which is why the rules file's literal 0.30 / 0.35 pair could
    not distinguish them. See migration 0002 for the full reasoning.
    """

    r1_entry_cap: float
    r1_warn: float
    r1_action: float
    r2_warn: float
    r2_action: float
    r3_grace_until: date
    r4d_long_premium_cap: float
    r4d_duplicate_underlying_threshold: float
    r5b_cash_floor: float
    theme_caps: Mapping[str, float]
    theme_map: Sequence[ThemeWeight]

    def theme_warn_threshold(self, cap: float) -> float:
        """Where a theme with this cap starts warning."""
        return cap * (self.r2_warn / self.r2_action)


@dataclass(frozen=True)
class Snapshot:
    """One day's observed portfolio state. The sole input to the evaluator."""

    snapshot_date: date
    account: Account
    positions: Sequence[Position] = ()
    exit_conditions: Sequence[ExitCondition] = ()


@dataclass(frozen=True)
class Breach:
    """One rule, one subject, one observation against one threshold.

    `observed` is polymorphic by rule, matching the units the rule is written
    in: a ratio of NAV for Rules 1, 2, 4d and 5b; a dollar amount for Rules 4a
    and 5a; a count for Rules 3 and 4b.

    `detail` is excluded from equality so that a Breach compares exactly on
    the five fields the fixtures pin. It carries human-readable context for
    the digest (which symbols are undocumented, which theme is over cap)
    without letting that text affect dedup or test comparison.
    """

    rule: str
    subject: str
    observed: float
    threshold: float
    severity: Severity
    detail: str | None = field(default=None, compare=False)

    @property
    def key(self) -> tuple[str, str]:
        """The dedup identity: one open breach per (rule, subject)."""
        return (self.rule, self.subject)


@dataclass(frozen=True)
class OpenBreach:
    """One `rule_breaches` row with status = 'OPEN'.

    This is the dedup layer's entire memory of yesterday. Two severity fields,
    for two different questions:

    * `severity` is the CURRENT severity, updated in place on de-escalation as
      well as escalation, so the stored row always describes the book as it
      stands.
    * `notified_severity` is what was actually pushed to the phone, and
      `last_notified_on` is when. This is the field the emit decision consults:
      a breach is worth sending when its severity exceeds what the user has
      already been told, which makes a same-day re-run silent and a failed
      send retry itself tomorrow.
    """

    id: int
    rule: str
    subject: str
    severity: Severity
    observed: float
    threshold: float
    first_seen: date
    last_seen: date
    last_notified_on: date | None = None
    notified_severity: Severity | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.rule, self.subject)
