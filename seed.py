"""Fill a demo database with an invented portfolio, then run the daily check.

    python seed.py --dry-run      # no network: print the breaches and digest
    python seed.py                # write the demo data, print the digest
    python seed.py --telegram     # same, but send the digest to Telegram
    python seed.py --export PATH  # no network: write the dashboard's data file

It writes 30 days of history for 15 fictional holdings. Every day but the last
is inside the rules. On the last day two rules break:

    Rule 1  BOLT        16.4% of NAV  (WARN above 15%)
    Rule 2  Healthcare  16.0% of NAV  (ACTION above its 15% cap)

The final day goes through the same evaluator, dedup and notifier as a live
run. Only the IBKR download is replaced.

Re-running starts again from scratch, so this script DELETES the snapshot,
breach, exit-condition and theme-map rows first. It refuses to touch a database
holding snapshots it did not write itself.
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import os
import sys
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from portfolio_monitor.config import SupabaseSettings
from portfolio_monitor.dedup import diff_breaches
from portfolio_monitor.digest import format_digest
from portfolio_monitor.evaluator import evaluate
from portfolio_monitor.loaders import rules_config_from_dict, snapshot_from_dict
from portfolio_monitor.models import RulesConfig, Snapshot
from portfolio_monitor.notifier import Notifier
from portfolio_monitor.supabase_store import SupabaseStore
from portfolio_monitor.telegram import TelegramClient

SOURCE = "demo-seed"
DAYS = 30
CASH = 41_600.0
CASH_BEFORE = 88_000.0  # spent on the last day, which is what breaks the two rules


@dataclass(frozen=True)
class Holding:
    symbol: str
    start: float  # market value on the first day
    end: float  # market value on the last day
    quantity: int
    themes: tuple[tuple[str, float], ...]
    thesis: str
    invalidation: str


TECH, HEALTH, BROAD = "Technology", "Healthcare", "Broad Index"
EX_US, INDUSTRIALS, EMERGING = "Ex-US Developed", "Industrials", "Emerging Markets"
FINANCIALS, STAPLES = "Financials", "Consumer Staples"

# All tickers and companies are fictional. End values plus CASH total $600,000.
HOLDINGS: tuple[Holding, ...] = (
    Holding("ALPN", 29_200, 30_000, 400, ((EX_US, 1.0),), "Alpine rail", "Close below $60 weekly"),
    Holding("BAKR", 39_500, 40_000, 800, ((STAPLES, 1.0),), "Bakery chain", "Margin below 8%"),
    Holding("BOLT", 76_000, 98_400, 820, ((TECH, 1.0),), "Fastener robots", "Growth below 15%"),
    Holding("CRAG", 21_600, 22_000, 550, ((INDUSTRIALS, 1.0),), "Quarry tools", "Backlog falls two quarters"),
    Holding("DELT", 40_000, 60_000, 500, ((HEALTH, 1.0),), "Clinic software", "Churn above 5%"),
    Holding("EMBR", 13_800, 14_000, 350, ((FINANCIALS, 1.0),), "Card network", "Volume falls YoY"),
    Holding("FERN", 24_000, 36_000, 300, ((HEALTH, 1.0),), "Plant medicine", "Trial misses endpoint"),
    Holding("GALE", 29_700, 30_000, 250, ((INDUSTRIALS, 1.0),), "Wind turbines", "Close below $95 weekly"),
    Holding("HALO", 21_000, 22_000, 200, ((TECH, 1.0),), "Lighting chips", "Margin below 40%"),
    Holding("JIB", 35_400, 35_000, 1_000, ((EMERGING, 1.0),), "Port operator", "Volume falls two quarters"),
    Holding("KITE", 19_100, 20_000, 160, ((TECH, 1.0),), "Drone mapping", "Growth below 20%"),
    Holding("LYNX", 27_600, 28_000, 700, ((FINANCIALS, 1.0),), "Small-shop lending", "Defaults above 4%"),
    Holding("MAXG", 39_000, 40_000, 100, ((TECH, 0.5), (BROAD, 0.5)), "Growth index", "Fee above 0.30%"),
    Holding("NORD", 44_300, 45_000, 900, ((EX_US, 1.0),), "Nordic utilities", "Dividend cut"),
    Holding("WIDE", 37_500, 38_000, 380, ((BROAD, 1.0),), "Whole-market index", "Fee above 0.10%"),
)  # fmt: skip


def theme_rows() -> list[dict[str, Any]]:
    return [
        {"symbol": h.symbol, "theme": theme, "weight": weight}
        for h in HOLDINGS
        for theme, weight in h.themes
    ]


def exit_rows(as_of: date) -> list[dict[str, Any]]:
    review = (as_of + timedelta(days=180)).isoformat()
    return [
        {
            "symbol": h.symbol,
            "thesis": f"{h.thesis} (fictional company)",
            "invalidation": h.invalidation,
            "review_by": review,
        }
        for h in HOLDINGS
    ]


def statements(as_of: date) -> list[dict[str, Any]]:
    """One statement per day, oldest first, in the shape flex_parser returns."""
    result = []
    for index in range(DAYS):
        # Values drift slowly with a small wobble. On the last day cash is spent
        # on more BOLT, DELT and FERN, which pushes two rules over their limits.
        last = index == DAYS - 1
        progress = 1.0 if last else 0.2 * index / (DAYS - 2)
        wobble = 1.0 if last else 1 + 0.006 * math.sin(index * 0.9)
        cash = CASH if last else CASH_BEFORE
        positions = [
            {
                "symbol": h.symbol,
                "asset_class": "STK",
                "market_value": round((h.start + (h.end - h.start) * progress) * wobble, 2),
                "quantity": h.quantity,
            }
            for h in HOLDINGS
        ]
        gross = round(sum(p["market_value"] for p in positions), 2)
        result.append(
            {
                "snapshot_date": (as_of - timedelta(days=DAYS - 1 - index)).isoformat(),
                "account": {"nav": round(gross + cash, 2), "cash": cash},
                "gross_position_value": gross,
                "positions": positions,
                "source": SOURCE,
            }
        )
    return result


def to_snapshot(statement: dict[str, Any], as_of: date) -> Snapshot:
    return snapshot_from_dict({**statement, "exit_conditions": exit_rows(as_of)})


def offline_config() -> RulesConfig:
    """The thresholds from monitor-fixtures.json, with the demo theme map."""
    path = Path(__file__).with_name("monitor-fixtures.json")
    data = json.loads(path.read_text(encoding="utf-8"))
    return rules_config_from_dict(data["rules_config"], data["theme_caps"], theme_rows())


class DemoStore(SupabaseStore):
    """The real store, plus the bulk reset a demo needs."""

    def refuse_unless_demo(self) -> None:
        """Stop before deleting anything this script did not write."""
        foreign = self._get(
            "account_snapshot",
            {"select": "snapshot_date", "source": f"neq.{SOURCE}", "limit": "1"},
        )
        if foreign:
            raise RuntimeError("this database holds real snapshots; refusing to overwrite it")

        if self._get("account_snapshot", {"select": "snapshot_date", "limit": "1"}):
            return  # a previous seed
        for table in ("positions_snapshot", "rule_breaches", "exit_conditions"):
            if self._get(table, {"select": "*", "limit": "1"}):
                raise RuntimeError(f"{table} has rows but no demo snapshot; refusing to continue")

    def reset(self) -> None:
        # account_snapshot goes last. Its rows mark this as a demo database, so
        # a reset that fails halfway can still be re-run.
        self._delete("rule_breaches", {"id": "gte.0"})
        self._delete("exit_conditions", {"symbol": "neq."})
        self._delete("theme_map", {"symbol": "neq."})
        self._delete("positions_snapshot", {"snapshot_date": "gte.1900-01-01"})
        self._delete("account_snapshot", {"snapshot_date": "gte.1900-01-01"})


class PrintedDigest:
    """Stands in for TelegramClient when --telegram is not given."""

    def send(self, text: str) -> None:
        print(text)


def seed(store: DemoStore, telegram: Any, as_of: date) -> int:
    """Write the demo data, run the check on the last day, return open breaches."""
    store.refuse_unless_demo()
    store.reset()
    for statement in statements(as_of):
        store.save_snapshot(statement)
    store._insert("theme_map", theme_rows())  # one request: MAXG's halves must arrive together
    store._insert("exit_conditions", exit_rows(as_of))

    snapshot = store.load_snapshot(as_of.isoformat())
    Notifier(store=store, telegram=telegram).run(snapshot, store.load_rules_config())
    return len(store.load_open_breaches())


def dry_run(as_of: date) -> int:
    config = offline_config()
    snapshot = to_snapshot(statements(as_of)[-1], as_of)
    breaches = evaluate(snapshot, config)
    diff = diff_breaches(today=as_of, breaches=breaches, open_breaches=())
    print(format_digest(snapshot, diff, config))
    return len(breaches)


class MemoryBreaches:
    """Just enough of the store for the notifier to run without a database."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def load_open_breaches(self) -> tuple[()]:
        return ()  # an export always starts from an empty table

    def insert_open_breach(self, row: dict[str, Any]) -> int:
        self.rows.append({"id": len(self.rows) + 1, "resolved_on": None, **row})
        return len(self.rows)

    def update_breach(self, breach_id: int, fields: dict[str, Any]) -> None:
        self.rows[breach_id - 1].update(fields)


def export(path: Path, as_of: date) -> int:
    """Write the demo tables as JSON, in the shape the dashboard reads."""
    history = statements(as_of)
    breaches = MemoryBreaches()
    Notifier(store=breaches, telegram=PrintedDigest()).run(
        to_snapshot(history[-1], as_of), offline_config()
    )
    data = json.loads(Path(__file__).with_name("monitor-fixtures.json").read_text(encoding="utf-8"))
    tables = {
        "account_snapshot": [
            {
                "snapshot_date": s["snapshot_date"],
                **s["account"],
                "gross_position_value": s["gross_position_value"],
                "source": SOURCE,
            }
            for s in history
        ],
        "positions_snapshot": [
            {"snapshot_date": history[-1]["snapshot_date"], **p} for p in history[-1]["positions"]
        ],
        "rule_breaches": breaches.rows,
        "theme_map": theme_rows(),
        "exit_conditions": exit_rows(as_of),
        "rules_config": [  # the caps are the only limits the dashboard reads
            {"key": f"theme_cap.{theme}", "num_value": cap}
            for theme, cap in data["theme_caps"].items()
        ],
    }
    path.write_text(json.dumps(tables, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(breaches.rows)


def load_env_file(path: Path) -> None:
    """Read KEY=value lines, without overriding variables already set."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        key, separator, value = line.partition("=")
        if separator and not key.lstrip().startswith("#"):
            os.environ.setdefault(key.strip(), value.strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Seed the demo database with fictional data.")
    parser.add_argument("--dry-run", action="store_true", help="no network; print the digest")
    parser.add_argument("--telegram", action="store_true", help="send the digest to Telegram")
    parser.add_argument("--export", type=Path, metavar="PATH", help="write the dashboard data file")
    parser.add_argument("--date", type=date.fromisoformat, default=None, metavar="YYYY-MM-DD")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")  # the digest has emoji; Windows defaults differ
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    as_of = args.date or date.today()

    if args.dry_run:
        count = dry_run(as_of)
    elif args.export:
        count = export(args.export, as_of)
    else:
        load_env_file(Path(__file__).with_name(".env"))
        telegram = TelegramClient.from_env() if args.telegram else PrintedDigest()
        count = seed(DemoStore(settings=SupabaseSettings.from_env()), telegram, as_of)

    print(f"\n{count} open breaches (expected 2)")
    return 0 if count == 2 else 1


if __name__ == "__main__":
    raise SystemExit(main())
