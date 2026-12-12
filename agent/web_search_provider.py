"""Web Search Provider ABC.

The single plugin-facing surface every web provider (brave-free, ddgs, searxng,
exa, parallel, tavily, keenable, firecrawl) implements; registered via
``PluginContext.register_web_search_provider()`` and selected by
``web.search_backend`` / ``web.extract_backend`` / ``web.backend``.

Response shapes (legacy contract, the tool wrapper does not translate)::

    search:  {"success": True, "data": {"web": [{"title", "url", "description", "position"}, ...]}}
    extract: {"success": True, "data": [{"url", "title", "content", "raw_content", "metadata"}, ...]}
    failure: {"success": False, "error": str}
"""

from __future__ import annotations

import abc
import json
import os
import re
import threading
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from agent.provider_base import ProviderBase


def get_provider_env(name: str) -> str:
    """Config-aware env lookup (``os.environ`` first, then ``~/.hermes/.env``) so
    credentials set through the config layer are visible in gateway sessions /
    delegate children / subprocess runs. Stripped value, or ``""`` when unset.

    Falls back to a bare ``os.getenv`` when the config module is unavailable (stripped installs, early
    import contexts). See #40190. Never when a profile secret scope is bound: a scoped miss means the
    served profile has no key, and ``os.environ`` holds the LAUNCH profile's — a routed profile without
    an Exa/Parallel key must be refused, not search on another profile's key.
    """
    try:
        from hermes_cli.config import get_env_value

        val = get_env_value(name)
    except Exception as exc:
        try:
            from agent.secret_scope import UnscopedSecretError
        except ImportError:
            UnscopedSecretError = ()  # type: ignore[assignment,misc]
        if isinstance(exc, UnscopedSecretError):
            raise
        val = None
    scope_bound, multiplex_active = _secret_scope_state()
    if val is None and multiplex_active and not scope_bound:
        from agent.secret_scope import UnscopedSecretError

        raise UnscopedSecretError(name, f"get_provider_env({name!r}) called with no active profile scope")
    if val is None and not scope_bound:
        val = os.getenv(name, "")
    return (val or "").strip()


def _secret_scope_state() -> tuple[bool, bool]:
    try:
        from agent.secret_scope import current_secret_scope, is_multiplex_active
    except Exception:
        return False, False
    return current_secret_scope() is not None, is_multiplex_active()


@dataclass(frozen=True)
class ProviderKeyPool:
    keys: tuple[str, ...] = field(repr=False)
    uses_pool: bool = False

    def summary(self) -> str:
        """Report pool presence without displaying any part of a credential."""
        if not self.keys or not self.uses_pool:
            return ""
        count = len(self.keys)
        return f"set (pool: {count} {'key' if count == 1 else 'keys'})"


def _routed_provider_env() -> Mapping[str, str] | None:
    from agent.secret_scope import (
        build_profile_secret_scope, current_secret_scope, is_multiplex_active,
        override_names_routed_home, serves_routed_profile,
    )
    from hermes_constants import get_hermes_home

    if not serves_routed_profile():
        return None
    scope = current_secret_scope()
    if scope is not None:
        return scope
    if not is_multiplex_active() and override_names_routed_home():
        return build_profile_secret_scope(get_hermes_home())
    # The normal reader handles a launch body and refuses an unscoped multiplex read.
    return None


def get_profile_provider_env(name: str) -> str:
    """Read an env value from the routed profile or the regular provider resolver."""
    routed = _routed_provider_env()
    return routed.get(name, "").strip() if routed is not None else get_provider_env(name)


def is_numbered_provider_key(name: str, key_env: str) -> bool:
    prefix = f"{key_env}_"
    number = name.removeprefix(prefix)
    return name.startswith(prefix) and number.isascii() and number.isdecimal()


def _split_provider_keys(raw: str) -> list[str]:
    if raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [item.strip() for item in parsed if isinstance(item, str) and item.strip()]
    return [item for item in re.split(r"[\s,;]+", raw) if item]


def get_provider_key_pool(key_env: str) -> ProviderKeyPool:
    """Resolve a primary key, its plural alias and numbered aliases in that order."""
    from agent.secret_scope import current_secret_scope, is_multiplex_active
    from hermes_cli.config import load_env

    routed = _routed_provider_env()
    if routed is not None:
        names = routed.keys()

        def read(name: str) -> str:
            return routed.get(name, "").strip()
    else:
        names = load_env().keys() | (current_secret_scope() or {}).keys()
        if not is_multiplex_active():
            names = names | os.environ.keys()
        read = get_provider_env

    # Compare normalized decimal strings to support high suffixes without an integer conversion limit.
    def number_order(name: str) -> tuple[int, str, str]:
        digits = name.rsplit("_", 1)[1].lstrip("0")
        return len(digits), digits, name

    primary = _split_provider_keys(read(key_env))
    numbered = sorted((name for name in names if is_numbered_provider_key(name, key_env)), key=number_order)
    aliases = [key for name in (f"{key_env}S", *numbered)
               for key in _split_provider_keys(read(name))]
    keys = tuple(dict.fromkeys((*primary, *aliases)))
    return ProviderKeyPool(keys, bool(aliases) or len(keys) > 1)


@contextmanager
def provider_state_lock(path: Path) -> Iterator[None]:
    """Serialize a provider's state-file update with other processes serving the same home."""
    # Use the same POSIX/Windows advisory lock as auth.json and .env.
    from hermes_cli.auth import _file_lock

    with _file_lock(path.with_suffix(".lock"), threading.local(), 5.0, "Timed out locking web provider state"):
        yield


class WebSearchProvider(ProviderBase):
    """Abstract base class for a web search/extract backend: implement :meth:`is_available`
    and at least one of :meth:`search` / :meth:`extract`; the ``supports_*`` flags route each capability."""

    @abc.abstractmethod
    def is_available(self) -> bool:
        """True when this provider can service calls. Cheap check only (env var, importable
        dep, instance URL) — NO network; runs at tool registration and on every ``hermes tools`` paint."""

    def supports_search(self) -> bool:
        """True if this provider implements :meth:`search`."""
        return True

    def is_keyless_available(self) -> bool:
        """True when this provider can serve calls WITHOUT credentials (public anonymous
        free tiers such as Exa / Parallel MCP); used only when NO provider is configured or
        keyed. Must never make :meth:`is_available` True, or the legacy preference walk would
        route keyed users onto a higher-priority backend's free tier. Cheap, no network."""
        return False

    def supports_extract(self) -> bool:
        """True if this provider implements :meth:`extract` (sync or ``async def`` —
        the dispatcher awaits coroutine functions)."""
        return False

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        """Execute a web search. Callers gate on :meth:`supports_search`."""
        raise NotImplementedError(
            f"{self.name} does not support search (override supports_search)"
        )

    def extract(self, urls: list[str], **kwargs: Any) -> Any:
        """Extract content from URLs (callers gate on :meth:`supports_extract`); may be ``async def``.
        Returns ``[{"url", "title", "content", "raw_content", "metadata"?, "error"?}, ...]`` (``error``
        only on per-URL failure). Ignore unknown ``kwargs`` (``format``, ``include_raw``, ``max_chars``)."""
        raise NotImplementedError(
            f"{self.name} does not support extract (override supports_extract)"
        )
