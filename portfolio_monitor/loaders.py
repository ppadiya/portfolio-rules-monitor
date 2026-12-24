"""Plain-dict <-> model conversion.

One canonical dict shape is shared by the fixtures, the collector's output
and the saved-snapshot files used to re-run the evaluator by hand. Keeping a
single shape is what lets `monitor-fixtures.json` act as a true oracle rather
than a parallel format that drifts.

    {
      "snapshot_date": "2026-07-30",
      "account": {"nav": 262520.00, "cash": 47520.00},
      "positions": [
        {"symbol": "BOLT", "asset_class": "STK", "market_value": 52500.00},
        {"symbol": "KITE", "asset_class": "OPT", "market_value": 4500.00,
         "option": {"right": "CALL", "direction": "LONG", "strike": 90.0,
                    "expiry": "2027-01-15", "contracts": 2}}
      ],
      "exit_conditions": [
        {"symbol": "BOLT", "thesis": "...", "invalidation": "...",
         "review_by": "2026-08-31"}
      ]
    }

This module does no I/O beyond reading a file path you hand it, and performs
no network access.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from .models import (
    Account,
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
)


def _parse_date(value: str | date | None) -> date | None:
    if value is None or isinstance(value, date):
        return value
    return date.fromisoformat(value)


def _require_date(value: str | date) -> date:
    parsed = _parse_date(value)
    if parsed is None:  # pragma: no cover - defensive
        raise ValueError("expected a date, got None")
    return parsed


def option_from_dict(data: dict[str, Any]) -> OptionDetail:
    return OptionDetail(
        right=OptionRight(data["right"]),
        direction=OptionDirection(data["direction"]),
        strike=float(data["strike"]),
        contracts=int(data["contracts"]),
        expiry=_parse_date(data.get("expiry")),
        multiplier=int(data.get("multiplier", 100)),
    )


def position_from_dict(data: dict[str, Any]) -> Position:
    option = data.get("option")
    quantity = data.get("quantity")
    return Position(
        symbol=data["symbol"],
        asset_class=data["asset_class"],
        market_value=float(data["market_value"]),
        quantity=None if quantity is None else float(quantity),
        option=None if option is None else option_from_dict(option),
    )


def exit_condition_from_dict(data: dict[str, Any]) -> ExitCondition:
    return ExitCondition(
        symbol=data["symbol"],
        thesis=data.get("thesis"),
        invalidation=data.get("invalidation"),
        review_by=_parse_date(data.get("review_by")),
    )


def open_breach_from_dict(data: dict[str, Any]) -> OpenBreach:
    """One `rule_breaches` row with status = 'OPEN'.

    PostgREST may serialise a numeric column as a JSON number or a string
    depending on the value; float() accepts both rather than depending on
    which.
    """
    notified = data.get("notified_severity")
    return OpenBreach(
        id=int(data["id"]),
        rule=data["rule"],
        subject=data["subject"],
        severity=Severity(data["severity"]),
        observed=float(data["observed"]),
        threshold=float(data["threshold"]),
        first_seen=_require_date(data["first_seen"]),
        last_seen=_require_date(data["last_seen"]),
        last_notified_on=_parse_date(data.get("last_notified_on")),
        notified_severity=None if notified is None else Severity(notified),
    )


def snapshot_from_dict(data: dict[str, Any]) -> Snapshot:
    account = data["account"]
    return Snapshot(
        snapshot_date=_require_date(data["snapshot_date"]),
        account=Account(nav=float(account["nav"]), cash=float(account["cash"])),
        positions=tuple(position_from_dict(p) for p in data.get("positions", ())),
        exit_conditions=tuple(exit_condition_from_dict(e) for e in data.get("exit_conditions", ())),
    )


def rules_config_from_dict(
    thresholds: dict[str, Any],
    theme_caps: dict[str, float],
    theme_map: list[dict[str, Any]],
) -> RulesConfig:
    """Assemble a RulesConfig from the three reference-data groups.

    Mirrors the database layout: `thresholds` is the non-prefixed part of
    rules_config, `theme_caps` the `theme_cap.`-prefixed part, and
    `theme_map` the table of the same name.
    """
    return RulesConfig(
        r1_entry_cap=float(thresholds["r1_entry_cap"]),
        r1_warn=float(thresholds["r1_warn"]),
        r1_action=float(thresholds["r1_action"]),
        r2_warn=float(thresholds["r2_warn"]),
        r2_action=float(thresholds["r2_action"]),
        r3_grace_until=_require_date(thresholds["r3_grace_until"]),
        r4d_long_premium_cap=float(thresholds["r4d_long_premium_cap"]),
        r4d_duplicate_underlying_threshold=float(thresholds["r4d_duplicate_underlying_threshold"]),
        r5b_cash_floor=float(thresholds["r5b_cash_floor"]),
        theme_caps={theme: float(cap) for theme, cap in theme_caps.items()},
        theme_map=tuple(
            ThemeWeight(symbol=row["symbol"], theme=row["theme"], weight=float(row["weight"]))
            for row in theme_map
        ),
    )


def load_snapshot_file(path: str | Path) -> Snapshot:
    """Read a saved snapshot JSON file. Used by the manual evaluator run."""
    with open(path, encoding="utf-8") as handle:
        return snapshot_from_dict(json.load(handle))
