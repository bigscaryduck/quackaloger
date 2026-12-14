"""Optional AI helpers, behind a provider-agnostic interface.

A provider turns a prompt plus a Pydantic schema into a validated instance of that
schema. Verticals decide what to ask (see ``Vertical.ai_guess``); providers only know
how to talk to one vendor. Only text we build ourselves is ever sent (file names,
tags, durations). Audio never leaves the machine.

Adding a provider: implement :class:`AIProvider`, then add it to ``PROVIDERS``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

T = TypeVar("T", bound=BaseModel)


class AIError(Exception):
    """A provider call failed. ``str(exc)`` is safe to show in the UI."""


@dataclass
class ModelOption:
    id: str
    label: str
    note: str = ""


class AIProvider(Protocol):
    id: str
    label: str
    model: str

    def extract(self, system: str, prompt: str, schema: type[T]) -> T:
        """Ask the model and return a validated ``schema`` instance, or raise AIError."""
        ...


@dataclass
class ProviderSpec:
    id: str
    label: str
    key_env: str              # environment variable used when no key is saved in Settings
    key_url: str              # where to create a key
    models: list[ModelOption]
    default_model: str

    def build(self, api_key: str, model: str) -> AIProvider:
        if self.id == "claude":
            from quackaloger.ai.claude import ClaudeProvider

            return ClaudeProvider(api_key=api_key, model=model)
        raise AIError(f"Unknown AI provider {self.id!r}")


PROVIDERS: dict[str, ProviderSpec] = {
    "claude": ProviderSpec(
        id="claude", label="Claude (Anthropic)", key_env="ANTHROPIC_API_KEY",
        key_url="https://platform.claude.com/settings/keys",
        models=[
            ModelOption("claude-opus-5-5", "Claude Opus 5.5", "Most accurate. About 2 US cents a book."),
            ModelOption("claude-sonnet-5-5", "Claude Sonnet 5.5", "Cheaper, still very good."),
            ModelOption("claude-haiku-5-5", "Claude Haiku 5.5", "Cheapest by far. Fine for tidy file names."),
        ],
        default_model="claude-opus-5-5",
    ),
}

#: Set in tests to swap in a fake provider.
_override: AIProvider | None = None


def spec(prefs: dict[str, Any]) -> ProviderSpec:
    return PROVIDERS.get(str(prefs.get("ai_provider") or ""), PROVIDERS["claude"])


def api_key(prefs: dict[str, Any]) -> tuple[str, str]:
    """Return (key, where it came from): "settings", "env" or ""."""
    saved = str(prefs.get("ai_api_key") or "").strip()
    if saved:
        return saved, "settings"
    env = os.environ.get(spec(prefs).key_env, "").strip()
    return (env, "env") if env else ("", "")


def configured(prefs: dict[str, Any]) -> bool:
    return _override is not None or bool(api_key(prefs)[0])


def get_provider(prefs: dict[str, Any]) -> AIProvider | None:
    """The provider to use, or None when no key is set."""
    if _override is not None:
        return _override
    key, _ = api_key(prefs)
    if not key:
        return None
    s = spec(prefs)
    model = str(prefs.get("ai_model") or s.default_model)
    if model not in {m.id for m in s.models}:
        model = s.default_model
    return s.build(key, model)


def mask(key: str) -> str:
    return f"…{key[-4:]}" if len(key) > 8 else "set"


def take_quota(session: Any, prefs: dict[str, Any]) -> bool:
    """Count one call against today's limit. False when the limit is reached."""
    from quackaloger.core import prefs as prefs_mod

    limit = int(prefs.get("ai_daily_limit") or 0)
    today = date.today().isoformat()
    used = dict(prefs.get("ai_usage") or {})
    count = int(used.get("count", 0)) if used.get("day") == today else 0
    if limit and count >= limit:
        return False
    prefs_mod.set_many(session, {"ai_usage": {"day": today, "count": count + 1}})
    prefs["ai_usage"] = {"day": today, "count": count + 1}
    return True


def used_today(prefs: dict[str, Any]) -> int:
    used = prefs.get("ai_usage") or {}
    return int(used.get("count", 0)) if used.get("day") == date.today().isoformat() else 0
