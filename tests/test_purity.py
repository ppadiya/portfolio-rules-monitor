"""The evaluator is a pure function, enforced structurally and behaviourally.

State in, breaches out: no network, no database, no clock. This is what makes
the fixtures usable as tests and what makes a breach reproducible months later
from a stored snapshot.
"""

from __future__ import annotations

import ast
from datetime import date
from pathlib import Path

import pytest

from portfolio_monitor import evaluate
from portfolio_monitor.models import Account, Position, Snapshot

EVALUATOR_PATH = Path(__file__).resolve().parent.parent / "portfolio_monitor" / "evaluator.py"

FORBIDDEN_IMPORTS = frozenset(
    {
        "requests",
        "httpx",
        "urllib",
        "urllib3",
        "http",
        "socket",
        "supabase",
        "psycopg",
        "psycopg2",
        "sqlite3",
        "sqlalchemy",
        "os",
        "subprocess",
        "random",
    }
)

# Clock reads. The evaluator must use snapshot.snapshot_date instead.
FORBIDDEN_CLOCK_CALLS = frozenset({"today", "now", "utcnow", "time", "monotonic"})


def _evaluator_tree() -> ast.AST:
    return ast.parse(EVALUATOR_PATH.read_text(encoding="utf-8"))


def test_evaluator_imports_nothing_impure() -> None:
    found: set[str] = set()
    for node in ast.walk(_evaluator_tree()):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            found.add(node.module.split(".")[0])

    offending = found & FORBIDDEN_IMPORTS
    assert not offending, f"evaluator imports impure modules: {sorted(offending)}"


def test_evaluator_never_reads_the_clock() -> None:
    offending: set[str] = set()
    for node in ast.walk(_evaluator_tree()):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr in FORBIDDEN_CLOCK_CALLS:
                offending.add(func.attr)
            elif isinstance(func, ast.Name) and func.id in FORBIDDEN_CLOCK_CALLS:
                offending.add(func.id)

    assert not offending, (
        f"evaluator reads the clock ({sorted(offending)}); use snapshot.snapshot_date"
    )


def test_repeated_evaluation_is_identical(fixtures_by_name, config) -> None:
    from .conftest import build_snapshot

    snapshot = build_snapshot(fixtures_by_name["stressed_book"])
    assert evaluate(snapshot, config) == evaluate(snapshot, config)


def test_evaluation_does_not_mutate_the_snapshot(fixtures_by_name, config) -> None:
    from .conftest import build_snapshot

    snapshot = build_snapshot(fixtures_by_name["stressed_book"])
    before = (
        snapshot.snapshot_date,
        snapshot.account,
        tuple(snapshot.positions),
        tuple(snapshot.exit_conditions),
    )

    evaluate(snapshot, config)

    assert (
        snapshot.snapshot_date,
        snapshot.account,
        tuple(snapshot.positions),
        tuple(snapshot.exit_conditions),
    ) == before


def test_snapshot_date_drives_time_not_the_system_clock(config) -> None:
    """Rule 3's severity must follow the snapshot date, not today's date.

    Re-evaluating an old snapshot must reproduce the old verdict. If the
    evaluator called date.today(), a 2026-07-30 snapshot replayed in 2027
    would wrongly escalate to ACTION.
    """
    account = Account(nav=100_000.0, cash=50_000.0)
    positions = (Position("GALE", "STK", 5_000.0),)

    historical = Snapshot(date(2026, 7, 30), account, positions)
    future = Snapshot(date(2099, 1, 1), account, positions)

    historical_severity = {b.rule: b.severity for b in evaluate(historical, config)}["3"]
    future_severity = {b.rule: b.severity for b in evaluate(future, config)}["3"]

    assert historical_severity.value == "WARN"
    assert future_severity.value == "ACTION"


def test_models_are_immutable() -> None:
    from dataclasses import FrozenInstanceError

    position = Position("GALE", "STK", 1.0)
    with pytest.raises(FrozenInstanceError):
        position.market_value = 2.0  # type: ignore[misc]
