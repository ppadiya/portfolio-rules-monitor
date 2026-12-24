"""Supabase (PostgREST) access.

PostgREST needs BOTH an `apikey` header and an `Authorization: Bearer`
header. Sending only one returns 401 with a message that does not say which
is missing, so both are set in one place and never assembled per call.

The service role key bypasses RLS. It is used here because this process runs
on the VM, server-side, and needs to write snapshot tables that deny anon
entirely. It must never reach client-side code.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import requests

from .config import SupabaseSettings
from .loaders import (
    exit_condition_from_dict,
    open_breach_from_dict,
    rules_config_from_dict,
    snapshot_from_dict,
)
from .models import OPTION_ASSET_CLASS, ExitCondition, OpenBreach, RulesConfig, Snapshot

log = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS = 30
THEME_CAP_PREFIX = "theme_cap."

POSITION_COLUMNS = (
    "symbol,asset_class,market_value,quantity,"
    "option_right,option_direction,option_strike,option_expiry,option_contracts"
)

BREACH_COLUMNS = (
    "id,rule,subject,severity,observed,threshold,"
    "first_seen,last_seen,last_notified_on,notified_severity"
)


class SupabaseError(RuntimeError):
    """A PostgREST call failed. Carries a status code, never a URL or key."""


@dataclass(frozen=True)
class ExitConditionsSync:
    """What `SupabaseStore.sync_exit_conditions` changed, for the caller to log."""

    removed: tuple[str, ...]
    added: tuple[str, ...]


@dataclass
class SupabaseStore:
    settings: SupabaseSettings
    session: requests.Session | None = None

    @property
    def _rest_url(self) -> str:
        return f"{self.settings.url.rstrip('/')}/rest/v1"

    @property
    def _headers(self) -> dict[str, str]:
        key = self.settings.service_role_key
        return {
            "apikey": key,
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        }

    # -- reference data ----------------------------------------------------

    def load_rules_config(self) -> RulesConfig:
        """Assemble RulesConfig from rules_config and theme_map."""
        rows = self._get("rules_config", {"select": "key,num_value,text_value"})
        theme_map = self._get("theme_map", {"select": "symbol,theme,weight"})

        thresholds: dict[str, Any] = {}
        theme_caps: dict[str, float] = {}
        for row in rows:
            key = row["key"]
            value = row["num_value"] if row["num_value"] is not None else row["text_value"]
            if key.startswith(THEME_CAP_PREFIX):
                theme_caps[key[len(THEME_CAP_PREFIX) :]] = float(value)
            else:
                thresholds[key] = value

        if not theme_map:
            raise SupabaseError("theme_map is empty — Rule 2 cannot be evaluated")

        return rules_config_from_dict(
            thresholds=thresholds, theme_caps=theme_caps, theme_map=theme_map
        )

    def load_exit_conditions(self) -> tuple[ExitCondition, ...]:
        rows = self._get("exit_conditions", {"select": "symbol,thesis,invalidation,review_by"})
        return tuple(exit_condition_from_dict(row) for row in rows)

    def sync_theme_map(self, held_symbols: set[str]) -> tuple[str, ...]:
        """Remove theme_map rows for symbols no longer held. Returns what was
        removed, for the caller to log.

        Auto-run, no confirmation: deleting the *label* for a fully-closed
        position is reversible and does not touch the position itself, unlike
        inserting one for a new position, which requires guessing a theme
        bucket. A new, unmapped holding is deliberately NOT auto-inserted here
        — Rule 6 already surfaces it in the digest so a wrong guess never
        silently corrupts Rule 2's exposure math.

        `held_symbols` empty is refused rather than acted on: an empty
        Snapshot.positions is a legitimate state (a fully liquidated account,
        see the boundary_book fixture) but is also what a
        truncated or partially-failed Flex statement would look like, and
        this method cannot tell the two apart. Either way, wiping every
        theme_map row is not a decision to make unattended.
        """
        if not held_symbols:
            log.warning("sync_theme_map: no held symbols, skipping (refusing to wipe theme_map)")
            return ()

        rows = self._get("theme_map", {"select": "symbol"})
        mapped_symbols = {row["symbol"] for row in rows}
        orphaned = tuple(sorted(mapped_symbols - held_symbols))

        if orphaned:
            self._delete("theme_map", {"symbol": f"in.({','.join(orphaned)})"})
            log.info("sync_theme_map: removed rows no longer held: %s", ", ".join(orphaned))

        return orphaned

    def sync_exit_conditions(self, held_symbols: set[str]) -> ExitConditionsSync:
        """Remove exit_conditions rows for symbols no longer held, and add a
        blank row (symbol only, thesis/invalidation/review_by all NULL) for
        every held symbol that has none yet.

        Unlike theme_map, both directions are safe to automate: an inserted
        row does not guess anything — Rule 3 already treats "no row" and "row
        with invalidation IS NULL" identically as a breach (see
        evaluator._rule_3_written_invalidation), so a blank row changes
        nothing about whether Rule 3 fires. It exists purely so the symbol is
        already there, PK spelled correctly, waiting for the user to fill in
        thesis/invalidation/review_by by hand — which is the part that
        genuinely needs a human.

        Removing a row on exit is a real, if accepted, tradeoff: this table
        holds actual written trading thesis, and there is no history table —
        deletion is permanent, unlike theme_map's classification labels which
        cost nothing to redo from scratch. The user chose automatic removal
        anyway (2026-08-24) specifically because a stale row for a sold
        position is misleading to read, not because the text is disposable.

        Same empty-`held_symbols` refusal as sync_theme_map, for the same
        reason: cannot distinguish a real full liquidation from a truncated
        Flex statement, and either reading empties the table.
        """
        if not held_symbols:
            log.warning(
                "sync_exit_conditions: no held symbols, skipping (refusing to wipe exit_conditions)"
            )
            return ExitConditionsSync((), ())

        rows = self._get("exit_conditions", {"select": "symbol"})
        documented_symbols = {row["symbol"] for row in rows}

        orphaned = tuple(sorted(documented_symbols - held_symbols))
        if orphaned:
            self._delete("exit_conditions", {"symbol": f"in.({','.join(orphaned)})"})
            log.info("sync_exit_conditions: removed rows no longer held: %s", ", ".join(orphaned))

        added = tuple(sorted(held_symbols - documented_symbols))
        if added:
            self._insert("exit_conditions", [{"symbol": symbol} for symbol in added])
            log.info("sync_exit_conditions: added blank rows for: %s", ", ".join(added))

        return ExitConditionsSync(removed=orphaned, added=added)

    # -- snapshot writes ---------------------------------------------------

    def save_snapshot(self, statement: dict[str, Any]) -> None:
        """Persist one day's account and position rows.

        Idempotent: re-running for the same date replaces that date's rows
        rather than accumulating duplicates or failing on the primary key.
        """
        snapshot_date = statement["snapshot_date"]
        account = statement["account"]

        self._upsert(
            "account_snapshot",
            [
                {
                    "snapshot_date": snapshot_date,
                    "nav": account["nav"],
                    "cash": account["cash"],
                    "gross_position_value": statement["gross_position_value"],
                    "source": statement.get("source", "flex"),
                }
            ],
            on_conflict="snapshot_date",
        )

        # Delete-then-insert rather than upsert: a position closed since the
        # last run for this date must disappear, and an upsert would leave the
        # stale row behind for the evaluator to count.
        self._delete("positions_snapshot", {"snapshot_date": f"eq.{snapshot_date}"})

        rows = [_position_row(snapshot_date, position) for position in statement["positions"]]
        if rows:
            self._insert("positions_snapshot", rows)

        log.info(
            "Saved snapshot for %s: %d positions, NAV %.2f",
            snapshot_date,
            len(rows),
            account["nav"],
        )

    # -- replay ------------------------------------------------------------

    def load_snapshot(self, snapshot_date: str) -> Snapshot:
        """Rebuild a stored day so the evaluator can be re-run against it.

        The inverse of `save_snapshot`, and the reason the canonical dict shape
        is shared by the parser, the fixtures and the tables: a day collected
        six months ago replays through exactly the same code path as a live
        one, which is what makes a rule change checkable against real history
        rather than against a hypothetical.

        Read-only. `exit_conditions` come from their current state, not from
        the snapshot date, because the table has no history — a replay tells
        you what Rule 3 says *today* about that day's positions.
        """
        accounts = self._get(
            "account_snapshot",
            {"select": "nav,cash", "snapshot_date": f"eq.{snapshot_date}"},
        )
        if not accounts:
            raise SupabaseError(f"no account_snapshot row for {snapshot_date}")

        rows = self._get(
            "positions_snapshot",
            {"select": POSITION_COLUMNS, "snapshot_date": f"eq.{snapshot_date}"},
        )

        return snapshot_from_dict(
            {
                "snapshot_date": snapshot_date,
                "account": {"nav": accounts[0]["nav"], "cash": accounts[0]["cash"]},
                "positions": [_position_from_row(row) for row in rows],
                "exit_conditions": self._get(
                    "exit_conditions", {"select": "symbol,thesis,invalidation,review_by"}
                ),
            }
        )

    # -- breach state ------------------------------------------------------

    def load_open_breaches(self) -> tuple[OpenBreach, ...]:
        """Every breach still open. The dedup layer's view of yesterday."""
        rows = self._get("rule_breaches", {"select": BREACH_COLUMNS, "status": "eq.OPEN"})
        return tuple(open_breach_from_dict(row) for row in rows)

    def insert_open_breach(self, row: dict[str, Any]) -> int:
        """Open a new breach and return its id.

        `return=representation` rather than the usual minimal, because the id
        is needed to stamp the row once Telegram has accepted the digest.
        """
        response = self._request(
            "POST",
            "rule_breaches",
            json=[row],
            extra_headers={"Prefer": "return=representation"},
        )
        return int(response.json()[0]["id"])

    def update_breach(self, breach_id: int, fields: dict[str, Any]) -> None:
        """Patch one breach row by id.

        `updated_at` is stamped from this process rather than the database
        because PostgREST sends values, not expressions — there is no way to
        pass `now()` through it. The column is an audit trail, so a second of
        clock skew against the database is immaterial.
        """
        self._request(
            "PATCH",
            "rule_breaches",
            params={"id": f"eq.{breach_id}"},
            # datetime.UTC is 3.11+; timezone.utc is the 3.10 spelling.
            json=fields | {"updated_at": datetime.now(timezone.utc).isoformat()},
            extra_headers={"Prefer": "return=minimal"},
        )

    # -- transport ---------------------------------------------------------

    def _request(
        self,
        method: str,
        table: str,
        *,
        params: dict[str, str] | None = None,
        json: Any = None,
        extra_headers: dict[str, str] | None = None,
    ) -> requests.Response:
        session = self.session or requests
        headers = self._headers | (extra_headers or {})

        try:
            response = session.request(
                method,
                f"{self._rest_url}/{table}",
                params=params,
                json=json,
                headers=headers,
                timeout=REQUEST_TIMEOUT_SECONDS,
            )
        except requests.RequestException as exc:
            # The exception text can carry the URL; the key is in a header, but
            # log defensively and drop the original.
            log.error("Supabase %s %s transport error: %s", method, table, type(exc).__name__)
            raise SupabaseError(
                f"{method} {table} transport error ({type(exc).__name__})"
            ) from None

        if not response.ok:
            log.error("Supabase %s %s returned HTTP %d", method, table, response.status_code)
            raise SupabaseError(f"{method} {table} returned HTTP {response.status_code}")

        return response

    def _get(self, table: str, params: dict[str, str]) -> list[dict[str, Any]]:
        return self._request("GET", table, params=params).json()

    def _insert(self, table: str, rows: list[dict[str, Any]]) -> None:
        self._request("POST", table, json=rows, extra_headers={"Prefer": "return=minimal"})

    def _upsert(self, table: str, rows: list[dict[str, Any]], *, on_conflict: str) -> None:
        self._request(
            "POST",
            table,
            params={"on_conflict": on_conflict},
            json=rows,
            extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
        )

    def _delete(self, table: str, filters: dict[str, str]) -> None:
        self._request("DELETE", table, params=filters, extra_headers={"Prefer": "return=minimal"})


def _position_from_row(row: dict[str, Any]) -> dict[str, Any]:
    """`positions_snapshot` row -> the canonical position dict.

    The inverse of `_position_row`. The option block is present exactly when
    `asset_class` is OPT, which is the same invariant the table's
    `positions_snapshot_option_shape` constraint and `Position.__post_init__`
    both enforce — so a row that violates it fails loudly here too.
    """
    position: dict[str, Any] = {
        "symbol": row["symbol"],
        "asset_class": row["asset_class"],
        "market_value": row["market_value"],
        "quantity": row.get("quantity"),
    }
    if row["asset_class"] == OPTION_ASSET_CLASS:
        position["option"] = {
            "right": row["option_right"],
            "direction": row["option_direction"],
            "strike": row["option_strike"],
            "contracts": row["option_contracts"],
            "expiry": row.get("option_expiry"),
        }
    return position


def _position_row(snapshot_date: str, position: dict[str, Any]) -> dict[str, Any]:
    option = position.get("option")
    return {
        "snapshot_date": snapshot_date,
        "symbol": position["symbol"],
        "asset_class": position["asset_class"],
        "market_value": position["market_value"],
        "quantity": position.get("quantity"),
        "option_right": None if option is None else option["right"],
        "option_direction": None if option is None else option["direction"],
        "option_strike": None if option is None else option["strike"],
        "option_expiry": None if option is None else option.get("expiry"),
        "option_contracts": None if option is None else option["contracts"],
    }
