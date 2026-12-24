"""Portfolio rules monitor — a read-only daily rule checker for an IBKR account.

This package observes and reports. It cannot place, modify or cancel an
order: no order-placement API is imported anywhere in it, and
`tests/test_no_order_apis.py` fails the build if one ever is.
"""

from __future__ import annotations

from .dedup import Change, Diff, Transition, diff_breaches
from .digest import format_digest
from .evaluator import clear_rules, evaluate
from .models import (
    ALL_RULE_IDS,
    Account,
    Breach,
    ExitCondition,
    OpenBreach,
    OptionDetail,
    OptionDirection,
    OptionRight,
    Position,
    RulesConfig,
    Severity,
    Snapshot,
    ThemeWeight,
    severity_rank,
)

__all__ = [
    "ALL_RULE_IDS",
    "Account",
    "Breach",
    "Change",
    "Diff",
    "ExitCondition",
    "OpenBreach",
    "OptionDetail",
    "OptionDirection",
    "OptionRight",
    "Position",
    "RulesConfig",
    "Severity",
    "Snapshot",
    "ThemeWeight",
    "Transition",
    "clear_rules",
    "diff_breaches",
    "evaluate",
    "format_digest",
    "severity_rank",
]
