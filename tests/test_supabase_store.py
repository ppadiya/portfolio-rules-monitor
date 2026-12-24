"""Supabase store tests. All transport mocked."""

from __future__ import annotations

import pytest

from portfolio_monitor.config import SupabaseSettings
from portfolio_monitor.supabase_store import ExitConditionsSync, SupabaseError, SupabaseStore

KEY = "service-role-key-abc"
SETTINGS = SupabaseSettings(url="https://example.supabase.co", service_role_key=KEY)


class FakeResponse:
    def __init__(self, payload=None, status_code: int = 200) -> None:
        self._payload = payload if payload is not None else []
        self.status_code = status_code
        self.ok = 200 <= status_code < 300

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self, *responses) -> None:
        self._responses = list(responses)
        self.calls: list[dict] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        self.calls.append(
            {
                "method": method,
                "url": url,
                "params": dict(params or {}),
                "json": json,
                "headers": dict(headers or {}),
            }
        )
        if not self._responses:
            raise AssertionError("more requests were made than the test scripted")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


CONFIG_ROWS = [
    {"key": "r1_entry_cap", "num_value": 0.10, "text_value": None},
    {"key": "r1_warn", "num_value": 0.15, "text_value": None},
    {"key": "r1_action", "num_value": 0.20, "text_value": None},
    {"key": "r2_warn", "num_value": 0.30, "text_value": None},
    {"key": "r2_action", "num_value": 0.35, "text_value": None},
    {"key": "r3_grace_until", "num_value": None, "text_value": "2026-08-31"},  # gitleaks:allow (rule-threshold name, not a secret)
    {"key": "r4d_long_premium_cap", "num_value": 0.02, "text_value": None},  # gitleaks:allow (rule-threshold name, not a secret)
    {"key": "r4d_duplicate_underlying_threshold", "num_value": 0.05, "text_value": None},
    {"key": "r5b_cash_floor", "num_value": 0.05, "text_value": None},
    {"key": "theme_cap.Technology", "num_value": 0.35, "text_value": None},
    {"key": "theme_cap.Industrials", "num_value": 0.15, "text_value": None},
]
THEME_ROWS = [
    {"symbol": "BOLT", "theme": "Technology", "weight": 1.0},
    {"symbol": "MAXG", "theme": "Technology", "weight": 0.5},
]

STATEMENT = {
    "snapshot_date": "2026-07-30",
    "account": {"nav": 262520.00, "cash": 47520.00},
    "gross_position_value": 115_000.00,
    "positions": [
        {"symbol": "BOLT", "asset_class": "STK", "market_value": 52500.00, "quantity": 100.0},
        {
            "symbol": "LYNX",
            "asset_class": "OPT",
            "market_value": -500.0,
            "quantity": -5.0,
            "option": {
                "right": "PUT",
                "direction": "SHORT",
                "strike": 20.0,
                "contracts": 5,
                "expiry": "2026-09-18",
                "multiplier": 100,
            },
        },
    ],
}


def test_every_request_carries_both_postgrest_headers() -> None:
    """PostgREST needs apikey AND Authorization. One alone returns 401."""
    session = FakeSession(FakeResponse(CONFIG_ROWS), FakeResponse(THEME_ROWS))
    SupabaseStore(settings=SETTINGS, session=session).load_rules_config()

    assert session.calls
    for call in session.calls:
        assert call["headers"]["apikey"] == KEY
        assert call["headers"]["Authorization"] == f"Bearer {KEY}"


def test_theme_cap_prefix_is_split_out_of_the_config_rows() -> None:
    session = FakeSession(FakeResponse(CONFIG_ROWS), FakeResponse(THEME_ROWS))
    config = SupabaseStore(settings=SETTINGS, session=session).load_rules_config()

    assert config.theme_caps == {"Technology": 0.35, "Industrials": 0.15}
    assert config.r1_action == 0.20
    assert config.r3_grace_until.isoformat() == "2026-08-31"
    assert len(config.theme_map) == 2


def test_empty_theme_map_is_refused() -> None:
    session = FakeSession(FakeResponse(CONFIG_ROWS), FakeResponse([]))
    with pytest.raises(SupabaseError, match="theme_map is empty"):
        SupabaseStore(settings=SETTINGS, session=session).load_rules_config()


def test_save_snapshot_upserts_account_then_replaces_positions() -> None:
    session = FakeSession(FakeResponse(), FakeResponse(), FakeResponse())
    SupabaseStore(settings=SETTINGS, session=session).save_snapshot(STATEMENT)

    account, delete, insert = session.calls

    assert account["method"] == "POST"
    assert account["url"].endswith("/account_snapshot")
    assert account["params"]["on_conflict"] == "snapshot_date"
    assert "merge-duplicates" in account["headers"]["Prefer"]
    assert account["json"][0]["nav"] == 262520.00

    # Delete-then-insert, so a position closed since the last run for this
    # date disappears instead of lingering for the evaluator to count.
    assert delete["method"] == "DELETE"
    assert delete["params"] == {"snapshot_date": "eq.2026-07-30"}

    assert insert["method"] == "POST"
    assert insert["url"].endswith("/positions_snapshot")


def test_option_columns_are_null_for_stock_rows() -> None:
    """The positions_snapshot shape constraint rejects anything else."""
    session = FakeSession(FakeResponse(), FakeResponse(), FakeResponse())
    SupabaseStore(settings=SETTINGS, session=session).save_snapshot(STATEMENT)

    rows = {row["symbol"]: row for row in session.calls[2]["json"]}

    stock = rows["BOLT"]
    assert stock["option_right"] is None
    assert stock["option_direction"] is None
    assert stock["option_strike"] is None
    assert stock["option_expiry"] is None
    assert stock["option_contracts"] is None

    option = rows["LYNX"]
    assert option["option_right"] == "PUT"
    assert option["option_direction"] == "SHORT"
    assert option["option_strike"] == 20.0
    assert option["option_contracts"] == 5


def test_a_position_free_snapshot_skips_the_insert() -> None:
    empty = STATEMENT | {"positions": []}
    session = FakeSession(FakeResponse(), FakeResponse())
    SupabaseStore(settings=SETTINGS, session=session).save_snapshot(empty)

    assert [call["method"] for call in session.calls] == ["POST", "DELETE"]


def test_http_failure_raises_with_the_status_only() -> None:
    session = FakeSession(FakeResponse(status_code=401))
    with pytest.raises(SupabaseError, match="HTTP 401") as exc:
        SupabaseStore(settings=SETTINGS, session=session).load_rules_config()

    assert KEY not in str(exc.value)


def test_sync_theme_map_deletes_only_unheld_symbols() -> None:
    mapped = [{"symbol": "BOLT"}, {"symbol": "MAXG"}, {"symbol": "GALE"}]
    session = FakeSession(FakeResponse(mapped), FakeResponse())
    store = SupabaseStore(settings=SETTINGS, session=session)

    removed = store.sync_theme_map({"GALE", "KITE"})

    assert removed == ("BOLT", "MAXG")
    get_call, delete_call = session.calls
    assert get_call["method"] == "GET"
    assert delete_call["method"] == "DELETE"
    assert delete_call["url"].endswith("/theme_map")
    assert delete_call["params"]["symbol"] == "in.(BOLT,MAXG)"


def test_sync_theme_map_is_a_noop_when_nothing_is_orphaned() -> None:
    mapped = [{"symbol": "GALE"}]
    session = FakeSession(FakeResponse(mapped))
    store = SupabaseStore(settings=SETTINGS, session=session)

    assert store.sync_theme_map({"GALE"}) == ()
    assert len(session.calls) == 1  # the GET only — no DELETE issued


def test_sync_theme_map_refuses_an_empty_held_set(caplog) -> None:
    """An empty positions list could be a real full liquidation or a
    truncated Flex statement. Either way, this must not wipe every row."""
    session = FakeSession()
    store = SupabaseStore(settings=SETTINGS, session=session)

    assert store.sync_theme_map(set()) == ()
    assert session.calls == []  # no GET, no DELETE — never even asked
    assert "skipping" in caplog.text


def test_sync_exit_conditions_removes_orphans_and_adds_blanks_for_new_holdings() -> None:
    documented = [{"symbol": "BOLT"}, {"symbol": "GALE"}]
    session = FakeSession(FakeResponse(documented), FakeResponse(), FakeResponse())
    store = SupabaseStore(settings=SETTINGS, session=session)

    result = store.sync_exit_conditions({"GALE", "KITE"})

    assert result == ExitConditionsSync(removed=("BOLT",), added=("KITE",))
    get_call, delete_call, insert_call = session.calls
    assert get_call["method"] == "GET"

    assert delete_call["method"] == "DELETE"
    assert delete_call["url"].endswith("/exit_conditions")
    assert delete_call["params"]["symbol"] == "in.(BOLT)"

    assert insert_call["method"] == "POST"
    assert insert_call["url"].endswith("/exit_conditions")
    assert insert_call["json"] == [{"symbol": "KITE"}]


def test_sync_exit_conditions_is_a_noop_when_fully_covered() -> None:
    documented = [{"symbol": "GALE"}]
    session = FakeSession(FakeResponse(documented))
    store = SupabaseStore(settings=SETTINGS, session=session)

    assert store.sync_exit_conditions({"GALE"}) == ExitConditionsSync((), ())
    assert len(session.calls) == 1  # the GET only — no DELETE, no POST


def test_sync_exit_conditions_refuses_an_empty_held_set(caplog) -> None:
    session = FakeSession()
    store = SupabaseStore(settings=SETTINGS, session=session)

    assert store.sync_exit_conditions(set()) == ExitConditionsSync((), ())
    assert session.calls == []
    assert "skipping" in caplog.text


def test_transport_failure_does_not_leak_the_service_role_key(caplog) -> None:
    import requests

    session = FakeSession(requests.ConnectionError(f"failed with apikey={KEY}"))
    with pytest.raises(SupabaseError) as exc:
        SupabaseStore(settings=SETTINGS, session=session).load_rules_config()

    assert KEY not in str(exc.value)
    assert KEY not in caplog.text
    assert exc.value.__cause__ is None
