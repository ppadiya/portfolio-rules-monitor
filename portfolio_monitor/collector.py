"""Collector — the top of the pipeline.

    Flex XML -> normalised dict -> Supabase snapshot tables -> Snapshot

Deliberately thin. The interesting behaviour lives in flex_client (polling,
error XML), flex_parser (pure XML handling) and supabase_store (transport);
this module only wires them together in order.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace

from .config import FlexSettings, SupabaseSettings
from .flex_client import FlexClient
from .flex_parser import parse_statement
from .loaders import snapshot_from_dict
from .models import Snapshot
from .supabase_store import SupabaseStore

log = logging.getLogger(__name__)


@dataclass
class Collector:
    flex: FlexClient
    store: SupabaseStore

    @classmethod
    def from_env(cls) -> Collector:
        flex_settings = FlexSettings.from_env()
        return cls(
            flex=FlexClient(token=flex_settings.token, query_id=flex_settings.query_id),
            store=SupabaseStore(settings=SupabaseSettings.from_env()),
        )

    def collect(self) -> Snapshot:
        """Fetch today's statement, persist it, and return it for evaluation.

        The returned Snapshot carries exit_conditions read from the database,
        because Rule 3 is evaluated against documentation the statement knows
        nothing about.
        """
        xml_text = self.flex.fetch_statement()
        statement = parse_statement(xml_text)

        self.store.save_snapshot(statement)

        snapshot = snapshot_from_dict(statement)
        exit_conditions = self.store.load_exit_conditions()

        log.info(
            "Collected %s: NAV %.2f, cash %.2f, %d positions, %d documented",
            snapshot.snapshot_date,
            snapshot.account.nav,
            snapshot.account.cash,
            len(snapshot.positions),
            len(exit_conditions),
        )

        return replace(snapshot, exit_conditions=exit_conditions)
