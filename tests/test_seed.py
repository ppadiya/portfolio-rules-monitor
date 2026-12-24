"""The demo seed: exactly two breaches, only on the last day, demo databases only."""

from __future__ import annotations

import json
from datetime import date
from typing import Any

import pytest

import seed
from portfolio_monitor.config import SupabaseSettings
from portfolio_monitor.evaluator import evaluate

AS_OF = date(2026, 12, 24)


def test_the_last_day_breaches_exactly_two_rules() -> None:
    snapshot = seed.to_snapshot(seed.statements(AS_OF)[-1], AS_OF)
    breaches = evaluate(snapshot, seed.offline_config())
    assert [(b.rule, b.subject, b.severity.value) for b in breaches] == [
        ("1", "BOLT", "WARN"),
        ("2", "Healthcare", "ACTION"),
    ]


def test_every_earlier_day_is_clear() -> None:
    config = seed.offline_config()
    for statement in seed.statements(AS_OF)[:-1]:
        assert evaluate(seed.to_snapshot(statement, AS_OF), config) == []


def test_the_export_has_two_notified_breaches(tmp_path) -> None:
    path = tmp_path / "demo.json"
    assert seed.export(path, AS_OF) == 2
    tables = json.loads(path.read_text(encoding="utf-8"))
    assert [r["notified_severity"] for r in tables["rule_breaches"]] == ["WARN", "ACTION"]
    assert len(tables["positions_snapshot"]) == 15


def test_the_book_adds_up() -> None:
    last = seed.statements(AS_OF)[-1]
    assert len(last["positions"]) == 15
    assert last["account"]["nav"] == 600_000.0
    assert last["snapshot_date"] == AS_OF.isoformat()


class RecordingStore(seed.DemoStore):
    """Answers reads from canned tables and records every delete."""

    def __init__(self, tables: dict[str, list[dict[str, Any]]]) -> None:
        super().__init__(settings=SupabaseSettings(url="https://x.invalid", service_role_key="k"))
        self.tables = tables
        self.deleted: list[str] = []

    def _get(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        rows = self.tables.get(table, [])
        if params.get("source", "").startswith("neq."):
            rows = [r for r in rows if r["source"] != params["source"][4:]]
        return rows

    def _delete(self, table: str, filters: dict[str, str]) -> None:
        self.deleted.append(table)


@pytest.mark.parametrize(
    "tables",
    [
        {"account_snapshot": [{"source": "flex"}]},
        {"account_snapshot": [{"source": seed.SOURCE}, {"source": "flex"}]},
        {"rule_breaches": [{"id": 1}]},
        {"exit_conditions": [{"symbol": "BOLT"}]},
    ],
)
def test_a_database_with_other_data_is_never_touched(tables) -> None:
    store = RecordingStore(tables)
    with pytest.raises(RuntimeError, match="refusing"):
        seed.seed(store, seed.PrintedDigest(), AS_OF)
    assert store.deleted == []
