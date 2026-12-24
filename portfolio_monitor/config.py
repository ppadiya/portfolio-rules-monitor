"""Environment configuration.

Every secret is read from the environment. Nothing here has a default: a
missing credential raises at startup rather than silently falling back to a
guessable value and failing somewhere less obvious.
"""

from __future__ import annotations

import os
from dataclasses import dataclass


def require_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise RuntimeError(f"{name} environment variable is required")
    return value


@dataclass(frozen=True)
class FlexSettings:
    token: str
    query_id: str

    @classmethod
    def from_env(cls) -> FlexSettings:
        return cls(
            token=require_env("IBKR_FLEX_TOKEN"),
            query_id=require_env("IBKR_FLEX_QUERY_ID"),
        )


@dataclass(frozen=True)
class TelegramSettings:
    bot_token: str
    chat_id: str

    @classmethod
    def from_env(cls) -> TelegramSettings:
        return cls(
            # Telegram carries the token in the URL path, so it is subject to
            # the same never-log-a-URL rule as the Flex token.
            bot_token=require_env("TELEGRAM_BOT_TOKEN"),
            chat_id=require_env("TELEGRAM_CHAT_ID"),
        )


@dataclass(frozen=True)
class SupabaseSettings:
    url: str
    service_role_key: str

    @classmethod
    def from_env(cls) -> SupabaseSettings:
        return cls(
            url=require_env("SUPABASE_URL"),
            # Service role bypasses RLS, so this must never reach client code.
            # It is used only here, server-side, on the VM.
            service_role_key=require_env("SUPABASE_SERVICE_ROLE_KEY"),
        )
