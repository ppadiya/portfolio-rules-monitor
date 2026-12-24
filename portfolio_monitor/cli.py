"""Command line entry point. This is what the systemd timer runs.

    python -m portfolio_monitor                      the daily run
    python -m portfolio_monitor --replay 2026-07-27  re-evaluate a stored day
    python -m portfolio_monitor --snapshot f.json    evaluate a snapshot file

The daily run is collect -> sync theme_map -> sync exit_conditions -> evaluate
-> notify, wired against one Supabase store so the reference data is read
once. It exits 0 on success and non-zero on any failure, and on failure it
also alerts by Telegram — because systemd is the only scheduler and a timer
does not watch its own output.

The theme_map sync only ever removes rows for symbols no longer held; it
never inserts one for a new symbol, so it never has to guess a theme. See
SupabaseStore.sync_theme_map.

The exit_conditions sync does both: removes rows for symbols no longer held,
and inserts a blank row (symbol only) for a newly held one, so it is there
ready for the user to fill in thesis/invalidation/review_by by hand. Rule 3
treats "no row" and "row with a NULL invalidation" identically, so the insert
never changes what Rule 3 reports — see SupabaseStore.sync_exit_conditions.

`--replay` and `--snapshot` are the read-only paths. Both evaluate a portfolio
state against the *current* thresholds and print the digest that would have
been sent, without writing anything, sending anything, or touching the dedup
state. `--replay` pulls a day back out of Supabase; `--snapshot` reads a file
in the canonical shape (a `monitor-fixtures.json` entry works as-is). Between
them they answer "if I change this threshold, what would have fired?" against
real history rather than a hypothetical.

Neither raises a failure alert — a hand-run preview that fails is not an
incident.

Nothing here can place an order, and there is no flag that changes that.
"""

from __future__ import annotations

import argparse
import logging
import sys

from .collector import Collector
from .config import FlexSettings, SupabaseSettings
from .dedup import diff_breaches
from .digest import format_digest
from .evaluator import evaluate
from .flex_client import FlexClient
from .loaders import load_snapshot_file
from .models import Snapshot
from .notifier import Notifier
from .supabase_store import SupabaseStore
from .telegram import TelegramClient

log = logging.getLogger("portfolio_monitor")

LOG_FORMAT = "%(asctime)s %(levelname)-7s %(name)s: %(message)s"

EXIT_OK = 0
EXIT_FAILED = 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="portfolio_monitor",
        description="Read-only daily check of the IBKR portfolio against the written rules.",
    )
    parser.add_argument(
        "--snapshot",
        metavar="PATH",
        help=(
            "evaluate a saved snapshot JSON file and print the digest "
            "instead of collecting; writes nothing, sends nothing"
        ),
    )
    parser.add_argument(
        "--replay",
        metavar="YYYY-MM-DD",
        help=(
            "re-evaluate a day already stored in Supabase and print the "
            "digest; writes nothing, sends nothing"
        ),
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="log at DEBUG rather than INFO",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format=LOG_FORMAT,
        stream=sys.stderr,
    )

    read_only = bool(args.snapshot or args.replay)

    try:
        if args.snapshot:
            print(preview(load_snapshot_file(args.snapshot)))
            return EXIT_OK
        if args.replay:
            print(preview(_stored_snapshot(args.replay)))
            return EXIT_OK
        return run_daily()
    except Exception as exc:
        # The message, never the object: an exception's repr can carry a URL
        # with a credential in it. Every client in this package already
        # redacts, but this is the last gate before the text reaches a log.
        log.error("Run failed: %s: %s", type(exc).__name__, exc)
        if not read_only:
            alert_failure(exc)
        return EXIT_FAILED


def alert_failure(exc: BaseException) -> None:
    """Tell the phone that the monitor itself broke.

    The systemd timer is the only thing scheduling this, and a timer does not
    watch its own output. Without this, a failing monitor is a silent monitor —
    and the brief's own reasoning applies to the tool as much as to the
    portfolio: one that quietly stops working is worse than none at all.

    Best effort, and deliberately swallowing. If the alert cannot be sent —
    typically because the Telegram credentials are the very thing that failed —
    the run has already failed and the non-zero exit code carries that.
    Raising from inside the failure handler would replace a useful error with a
    confusing one.

    This is not a second daily notification in the sense prohibition #5
    forbids: it reports on the monitor, never on the portfolio, and it is only
    ever sent on a run that produced no digest.
    """
    try:
        TelegramClient.from_env().send(
            "Portfolio monitor FAILED - no digest was sent.\n\n"
            f"{type(exc).__name__}: {exc}\n\n"
            "Check: journalctl -u portfolio-monitor -n 50"
        )
        log.info("Failure alert sent")
    except Exception as alert_exc:
        log.error("Could not send the failure alert: %s", type(alert_exc).__name__)


def run_daily() -> int:
    """Collect today's statement, evaluate it, notify if anything is new."""
    store = SupabaseStore(settings=SupabaseSettings.from_env())
    flex_settings = FlexSettings.from_env()

    collector = Collector(
        flex=FlexClient(token=flex_settings.token, query_id=flex_settings.query_id),
        store=store,
    )
    notifier = Notifier(store=store, telegram=TelegramClient.from_env())

    snapshot = collector.collect()

    held_symbols = {p.symbol for p in snapshot.positions if not p.is_option}

    removed_themes = store.sync_theme_map(held_symbols)
    if removed_themes:
        log.info("theme_map synced: removed %s", ", ".join(removed_themes))

    exit_sync = store.sync_exit_conditions(held_symbols)
    if exit_sync.removed:
        log.info("exit_conditions synced: removed %s", ", ".join(exit_sync.removed))
    if exit_sync.added:
        log.info("exit_conditions synced: added blank rows for %s", ", ".join(exit_sync.added))
        # No need to re-read snapshot.exit_conditions here: Rule 3 treats "no
        # row" and "row with invalidation IS NULL" identically, so an added
        # blank row changes nothing about this run's breach output.

    config = store.load_rules_config()
    result = notifier.run(snapshot, config)

    if result.sent:
        log.info("Digest sent for %s", snapshot.snapshot_date)
    else:
        log.info("No digest for %s — nothing new or escalated", snapshot.snapshot_date)

    return EXIT_OK


def _stored_snapshot(snapshot_date: str) -> Snapshot:
    return SupabaseStore(settings=SupabaseSettings.from_env()).load_snapshot(snapshot_date)


def preview(snapshot: Snapshot) -> str:
    """Render the digest a snapshot would produce. Read-only.

    The diff is taken against the real open breaches, so the NEW / ESCALATED
    markers are honest rather than assuming a blank slate — but nothing is
    written back and no message is sent. Re-running this never changes what
    tomorrow's real run will do.
    """
    store = SupabaseStore(settings=SupabaseSettings.from_env())
    config = store.load_rules_config()

    breaches = evaluate(snapshot, config)
    diff = diff_breaches(
        today=snapshot.snapshot_date,
        breaches=breaches,
        open_breaches=store.load_open_breaches(),
    )

    if not diff.should_notify:
        return "(no digest — nothing here is new or escalated against the currently open breaches)"
    return format_digest(snapshot, diff, config)
