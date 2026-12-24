"""Fixture loading for the test suite.

monitor-fixtures.json is the oracle. It is read as data and never edited to
make a test pass — if the evaluator disagrees with it, the evaluator is wrong.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from portfolio_monitor.loaders import rules_config_from_dict, snapshot_from_dict
from portfolio_monitor.models import RulesConfig, Snapshot

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = REPO_ROOT / "monitor-fixtures.json"

# The fixtures' `observed` values are quoted to 4 decimal places, so
# fixture 2's BOLT 0.19998476 appears as 0.2000. A tolerance of 1e-4 allows for
# that rounding and is still two orders of magnitude tighter than any
# threshold in the rules.
#
# Severity is NOT compared this way. It is decided on the unrounded ratio
# with a strict >, which is what keeps fixture 2's BOLT at WARN.
OBSERVED_TOLERANCE = 1e-4


@pytest.fixture(scope="session")
def fixture_data() -> dict[str, Any]:
    with open(FIXTURE_PATH, encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="session")
def config(fixture_data: dict[str, Any]) -> RulesConfig:
    return rules_config_from_dict(
        thresholds=fixture_data["rules_config"],
        theme_caps=fixture_data["theme_caps"],
        theme_map=fixture_data["theme_map"],
    )


@pytest.fixture(scope="session")
def fixtures_by_name(fixture_data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in fixture_data["fixtures"]}


def build_snapshot(fixture: dict[str, Any]) -> Snapshot:
    """Fixture entry -> Snapshot.

    The fixture entries carry `name`, `_note` and `expected_*` keys alongside
    the snapshot data; snapshot_from_dict reads only the keys it needs.
    """
    return snapshot_from_dict(fixture)
