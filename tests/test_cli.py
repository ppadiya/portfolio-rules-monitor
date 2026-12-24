"""The command line the systemd timer invokes.

Nothing here reaches a network: the tests drive `main` with the environment
deliberately empty, or with the pipeline monkeypatched.
"""

from __future__ import annotations

import json

import pytest

from portfolio_monitor import cli
from portfolio_monitor.models import Severity, StrValueEnum

CREDENTIAL_VARS = (
    "IBKR_FLEX_TOKEN",
    "IBKR_FLEX_QUERY_ID",
    "SUPABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_CHAT_ID",
)


@pytest.fixture
def no_credentials(monkeypatch):
    for name in CREDENTIAL_VARS:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def sent(monkeypatch) -> list[str]:
    """Capture failure alerts instead of sending them."""
    captured: list[str] = []
    monkeypatch.setattr(cli, "alert_failure", lambda exc: captured.append(str(exc)))
    return captured


def test_a_missing_credential_exits_non_zero(no_credentials, sent, caplog) -> None:
    """The timer's only interface. A silent success would be far worse."""
    assert cli.main([]) == cli.EXIT_FAILED
    assert "SUPABASE_URL" in caplog.text


def test_a_failure_logs_the_message_not_the_exception_object(no_credentials, sent, caplog) -> None:
    assert cli.main([]) == cli.EXIT_FAILED
    assert "RuntimeError" in caplog.text
    assert "Traceback" not in caplog.text


def test_a_successful_run_exits_zero(monkeypatch) -> None:
    monkeypatch.setattr(cli, "run_daily", lambda: cli.EXIT_OK)
    assert cli.main([]) == cli.EXIT_OK


def test_the_snapshot_flag_reads_the_file_and_prints_the_digest(
    monkeypatch, capsys, tmp_path, fixtures_by_name
) -> None:
    """A monitor-fixtures.json entry is itself a valid snapshot file."""
    saved = tmp_path / "snapshot.json"
    saved.write_text(json.dumps(fixtures_by_name["boundary_book"]), encoding="utf-8")

    monkeypatch.setattr(cli, "preview", lambda snap: f"digest for {snap.snapshot_date}")
    assert cli.main(["--snapshot", str(saved)]) == cli.EXIT_OK

    assert "digest for 2026-07-30" in capsys.readouterr().out


def test_the_replay_flag_loads_the_day_from_the_database(monkeypatch, capsys) -> None:
    from datetime import date

    from portfolio_monitor.models import Account, Snapshot

    asked: list[str] = []

    def fake_stored(day: str) -> Snapshot:
        asked.append(day)
        return Snapshot(date.fromisoformat(day), Account(nav=100_000.0, cash=5_000.0))

    monkeypatch.setattr(cli, "_stored_snapshot", fake_stored)
    monkeypatch.setattr(cli, "preview", lambda snap: f"digest for {snap.snapshot_date}")

    assert cli.main(["--replay", "2026-07-27"]) == cli.EXIT_OK
    assert asked == ["2026-07-27"]
    assert "digest for 2026-07-27" in capsys.readouterr().out


def test_a_failed_replay_does_not_alert(no_credentials, sent) -> None:
    """Read-only paths are not incidents, so they must stay quiet."""
    assert cli.main(["--replay", "2026-07-27"]) == cli.EXIT_FAILED
    assert sent == []


def test_there_is_no_flag_that_could_transmit_anything() -> None:
    """Hard prohibition #1 at the interface. No --execute, no --trade, no
    --dry-run that could later be flipped."""
    help_text = cli.build_parser().format_help().lower()

    for forbidden in ("order", "trade", "buy", "sell", "execute", "dry-run", "live"):
        assert forbidden not in help_text


# ---------------------------------------------------------------------------
# theme_map sync — runs between collect and evaluate, see cli module docstring
# ---------------------------------------------------------------------------


def test_run_daily_syncs_theme_map_and_exit_conditions_with_held_stocks_only(
    monkeypatch,
) -> None:
    from datetime import date

    from portfolio_monitor.models import (
        Account,
        OptionDetail,
        OptionDirection,
        OptionRight,
        Position,
        Snapshot,
    )
    from portfolio_monitor.supabase_store import ExitConditionsSync

    env = {
        "IBKR_FLEX_TOKEN": "t",
        "IBKR_FLEX_QUERY_ID": "q",
        "SUPABASE_URL": "https://example.supabase.co",
        "SUPABASE_SERVICE_ROLE_KEY": "k",
        "TELEGRAM_BOT_TOKEN": "b",
        "TELEGRAM_CHAT_ID": "c",
    }
    for name, value in env.items():
        monkeypatch.setenv(name, value)

    put = OptionDetail(
        right=OptionRight.PUT, direction=OptionDirection.SHORT, strike=10.0, contracts=1
    )
    snapshot = Snapshot(
        date(2026, 8, 1),
        Account(nav=100_000.0, cash=50_000.0),
        positions=(Position("GALE", "STK", 5_000.0), Position("LYNX", "OPT", 500.0, option=put)),
    )
    theme_held_seen: list[set[str]] = []
    exit_held_seen: list[set[str]] = []
    order: list[str] = []

    class FakeCollector:
        def __init__(self, flex, store) -> None:
            pass

        def collect(self):
            order.append("collect")
            return snapshot

    class FakeStore:
        def __init__(self, settings) -> None:
            pass

        def sync_theme_map(self, held_symbols):
            order.append("sync_theme_map")
            theme_held_seen.append(held_symbols)
            return ()

        def sync_exit_conditions(self, held_symbols):
            order.append("sync_exit_conditions")
            exit_held_seen.append(held_symbols)
            return ExitConditionsSync(removed=(), added=("GALE",))

        def load_rules_config(self):
            order.append("load_rules_config")
            return "config"

    class FakeResult:
        sent = False

    class FakeNotifier:
        def __init__(self, store, telegram) -> None:
            pass

        def run(self, snap, config):
            order.append("notify")
            assert snap is snapshot
            assert config == "config"
            return FakeResult()

    monkeypatch.setattr(cli, "Collector", FakeCollector)
    monkeypatch.setattr(cli, "SupabaseStore", FakeStore)
    monkeypatch.setattr(cli, "Notifier", FakeNotifier)

    assert cli.run_daily() == cli.EXIT_OK
    assert theme_held_seen == [{"GALE"}]  # the option's symbol is excluded
    assert exit_held_seen == [{"GALE"}]
    assert order == [
        "collect",
        "sync_theme_map",
        "sync_exit_conditions",
        "load_rules_config",
        "notify",
    ]


# ---------------------------------------------------------------------------
# Failure alerting — systemd does not watch its own output
# ---------------------------------------------------------------------------


def test_a_failed_run_alerts(no_credentials, sent) -> None:
    assert cli.main([]) == cli.EXIT_FAILED
    assert len(sent) == 1
    assert "SUPABASE_URL" in sent[0]


def test_a_failed_preview_does_not_alert(no_credentials, sent, tmp_path) -> None:
    """A hand-run preview that fails is not an incident."""
    missing = tmp_path / "nope.json"
    assert cli.main(["--snapshot", str(missing)]) == cli.EXIT_FAILED
    assert sent == []


def test_an_alert_that_itself_fails_does_not_mask_the_real_error(
    monkeypatch, no_credentials, caplog
) -> None:
    """The exit code still has to carry the failure."""

    class Exploding:
        @classmethod
        def from_env(cls):
            raise RuntimeError("telegram config is broken too")

    monkeypatch.setattr(cli, "TelegramClient", Exploding)

    assert cli.main([]) == cli.EXIT_FAILED
    assert "Could not send the failure alert" in caplog.text


def test_the_alert_names_the_journal_command(monkeypatch, no_credentials) -> None:
    messages: list[str] = []

    class Capturing:
        @classmethod
        def from_env(cls):
            return cls()

        def send(self, text: str) -> None:
            messages.append(text)

    monkeypatch.setattr(cli, "TelegramClient", Capturing)
    cli.main([])

    assert len(messages) == 1
    assert "journalctl -u portfolio-monitor" in messages[0]
    assert "FAILED" in messages[0]


# ---------------------------------------------------------------------------
# The 3.10 backport
# ---------------------------------------------------------------------------


def test_string_enums_render_as_their_value() -> None:
    """StrValueEnum stands in for 3.11's StrEnum. The mixin's default __str__
    differs across 3.10/3.11/3.12, so both are pinned to str's."""
    assert str(Severity.WARN) == "WARN"
    assert f"{Severity.ACTION}" == "ACTION"
    assert Severity.WARN == "WARN"
    assert Severity("ACTION") is Severity.ACTION
    assert issubclass(Severity, StrValueEnum)


def test_string_enums_serialise_as_plain_strings() -> None:
    """They reach PostgREST as JSON; a "Severity.WARN" would fail the check
    constraint on rule_breaches.severity."""
    assert json.dumps({"severity": Severity.ACTION}) == '{"severity": "ACTION"}'
