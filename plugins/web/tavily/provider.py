"""Tavily web search + content extraction (``/search``, ``/extract``; sync httpx).

Env: ``TAVILY_API_KEY`` (https://app.tavily.com/home, optional), ``TAVILY_BASE_URL``.
Keyed requests use ``Authorization: Bearer``; without a key the request is
keyless (``X-Tavily-Access-Mode: keyless``). Tavily is NOT in the zero-config
keyless ring — keyless access is opt-in by selecting Tavily in ``hermes tools``.

Multi-key pool: ``TAVILY_API_KEYS`` (comma/JSON list) and numbered
``TAVILY_API_KEY_<n>`` vars extend ``TAVILY_API_KEY`` into a deduped pool with
per-key cooldown on quota/auth failures.
"""

from __future__ import annotations

import json
import logging
import math
import os
import re
import threading
import time
from datetime import timezone
from email.utils import parsedate_to_datetime
from hashlib import sha256
from typing import Any, Dict, List, Mapping, Optional

import httpx

from plugins.web._common import (
    SEARCH_LIMIT_CAP, BaseWebSearchProvider, document, extract_fail, http_status_detail, provider_env, run_extract,
    run_search, search_fail, search_ok, setup_schema, title_hit, use_keyless,
)

logger = logging.getLogger(__name__)

_DEFAULT_TAVILY_COOLDOWN_SECONDS = 300.0
_MAX_TAVILY_RETRY_AFTER_SECONDS = 86_400.0
_CONFIG_NUMBERED_TAVILY_KEY_LIMIT = 20
_TAVILY_TRANSIENT_HTTP_STATUSES = {408, 409, 425, 500, 502, 503, 504, 529}
_TAVILY_QUOTA_HTTP_STATUSES = {401, 402, 403, 429}
_TAVILY_STATE_LOCK = threading.Lock()


def _split_tavily_api_keys(raw: str) -> List[str]:
    """Split one env var value into one or more Tavily keys."""
    stripped = (raw or "").strip()
    if not stripped:
        return []
    if stripped.startswith("["):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, list):
            return [str(part).strip() for part in parsed if str(part).strip()]
    return [part.strip() for part in re.split(r"[\s,;]+", stripped) if part.strip()]


def _get_tavily_api_keys() -> List[str]:
    """Return Tavily keys in stable first-seen order with duplicates removed."""
    from agent.web_search_provider import get_provider_env

    raw_values: List[str] = []
    for name in ("TAVILY_API_KEY", "TAVILY_API_KEYS"):
        value = get_provider_env(name)
        if value:
            raw_values.append(value)

    for index in range(1, _CONFIG_NUMBERED_TAVILY_KEY_LIMIT + 1):
        value = get_provider_env(f"TAVILY_API_KEY_{index}")
        if value:
            raw_values.append(value)

    numbered: List[tuple[int, str]] = []
    for name, value in os.environ.items():
        match = re.fullmatch(r"TAVILY_API_KEY_(\d+)", name)
        if match and value.strip():
            numbered.append((int(match.group(1)), value))
    raw_values.extend(value for _, value in sorted(numbered))

    keys: List[str] = []
    seen: set[str] = set()
    for raw in raw_values:
        for key in _split_tavily_api_keys(raw):
            if key not in seen:
                keys.append(key)
                seen.add(key)
    return keys


def _has_tavily_pool_source() -> bool:
    from agent.web_search_provider import get_provider_env

    if get_provider_env("TAVILY_API_KEYS"):
        return True
    for index in range(1, _CONFIG_NUMBERED_TAVILY_KEY_LIMIT + 1):
        if get_provider_env(f"TAVILY_API_KEY_{index}"):
            return True
    return any(re.fullmatch(r"TAVILY_API_KEY_(\d+)", name) for name in os.environ)


def tavily_key_pool_summary() -> Optional[str]:
    """Return a non-secret user-facing summary for Tavily key pools."""
    keys = _get_tavily_api_keys()
    if not keys or not (_has_tavily_pool_source() or len(keys) > 1):
        return None
    suffix = "key" if len(keys) == 1 else "keys"
    return f"set (pool: {len(keys)} {suffix})"


def _tavily_key_fingerprint(api_key: str) -> str:
    """Stable irreversible key identifier used for persistence and logs."""
    return sha256(api_key.encode("utf-8")).hexdigest()[:16]


def _tavily_state_path() -> str:
    from hermes_constants import get_hermes_home

    return str(get_hermes_home() / "rate_limits" / "tavily_keys.json")


def _load_tavily_key_state() -> Dict[str, Any]:
    try:
        with open(_tavily_state_path(), encoding="utf-8") as fh:
            state = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_tavily_key_state(state: Dict[str, Any]) -> None:
    from utils import atomic_json_write

    atomic_json_write(_tavily_state_path(), state)


def _cleanup_tavily_key_state(
    state: Dict[str, Any], *, now: Optional[float] = None
) -> Dict[str, Any]:
    """Drop expired or malformed entries and keep only hashed cooldown state."""
    now = time.time() if now is None else now
    entries = state.get("keys")
    if not isinstance(entries, dict):
        return {}

    cleaned: Dict[str, Dict[str, float]] = {}
    for fingerprint, entry in entries.items():
        if not isinstance(fingerprint, str) or not isinstance(entry, dict):
            continue
        try:
            cooldown_until = float(entry.get("cooldown_until") or 0)
            updated_at = float(entry.get("updated_at") or 0)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(cooldown_until) or not math.isfinite(updated_at):
            continue
        if cooldown_until <= now:
            continue
        cleaned[fingerprint] = {
            "cooldown_until": cooldown_until,
            "updated_at": updated_at,
        }
    return {"keys": cleaned} if cleaned else {}


def _parse_retry_after_seconds(headers: Optional[Mapping[str, str]]) -> Optional[float]:
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).lower() != "retry-after":
            continue
        raw = str(value).strip()
        try:
            seconds = float(raw)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(raw)
            except (TypeError, ValueError, IndexError, OverflowError):
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            seconds = parsed.timestamp() - time.time()
        if not math.isfinite(seconds) or seconds <= 0:
            return None
        return min(seconds, _MAX_TAVILY_RETRY_AFTER_SECONDS)
    return None


def _http_status_from_exception(exc: BaseException) -> Optional[int]:
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    return status_code if isinstance(status_code, int) else None


def _http_headers_from_exception(exc: BaseException) -> Optional[Mapping[str, str]]:
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    return headers if isinstance(headers, Mapping) else None


def _response_body_indicates_quota_or_auth(exc: BaseException) -> bool:
    response = getattr(exc, "response", None)
    if response is None:
        return False

    text = ""
    try:
        parsed = response.json()
    except Exception:  # noqa: BLE001
        parsed = None
    if parsed is not None:
        try:
            text = json.dumps(parsed, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(parsed)
    else:
        body = getattr(response, "text", None)
        if isinstance(body, str):
            text = body

    lowered = text.lower()
    return any(
        token in lowered
        for token in (
            "quota",
            "rate limit",
            "rate_limit",
            "too many requests",
            "usage limit",
            "credits",
            "unauthorized",
            "forbidden",
            "invalid api key",
        )
    )


def _is_tavily_quota_or_auth_failure(exc: BaseException) -> bool:
    status_code = _http_status_from_exception(exc)
    if status_code in _TAVILY_QUOTA_HTTP_STATUSES:
        return True
    if _response_body_indicates_quota_or_auth(exc):
        return True
    lowered = str(exc).lower()
    return any(
        token in lowered
        for token in (
            "quota",
            "rate limit",
            "rate_limit",
            "too many requests",
            "usage limit",
            "credits",
            "unauthorized",
            "forbidden",
        )
    )


def _is_tavily_retryable_without_cooldown(exc: BaseException) -> bool:
    status_code = _http_status_from_exception(exc)
    if status_code is None:
        return True
    return status_code in _TAVILY_TRANSIENT_HTTP_STATUSES


def _cooldown_remaining_for_key(
    api_key: str, *, now: Optional[float] = None
) -> float:
    now = time.time() if now is None else now
    fingerprint = _tavily_key_fingerprint(api_key)
    with _TAVILY_STATE_LOCK:
        state = _cleanup_tavily_key_state(_load_tavily_key_state(), now=now)
    entry = (state.get("keys") or {}).get(fingerprint) or {}
    try:
        cooldown_until = float(entry.get("cooldown_until") or 0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(cooldown_until):
        return 0.0
    return max(0.0, cooldown_until - now)


def _available_tavily_api_keys(keys: List[str]) -> List[str]:
    """Return keys that are not currently cooling down."""
    now = time.time()
    return [key for key in keys if _cooldown_remaining_for_key(key, now=now) <= 0]


def _record_tavily_key_cooldown(
    api_key: str, *, headers: Optional[Mapping[str, str]] = None
) -> float:
    """Persist cooldown state using only a key fingerprint and timestamps."""
    now = time.time()
    cooldown_seconds = _parse_retry_after_seconds(headers)
    if cooldown_seconds is None:
        cooldown_seconds = _DEFAULT_TAVILY_COOLDOWN_SECONDS

    with _TAVILY_STATE_LOCK:
        state = _cleanup_tavily_key_state(_load_tavily_key_state(), now=now)
        keys_state = state.setdefault("keys", {})
        keys_state[_tavily_key_fingerprint(api_key)] = {
            "cooldown_until": now + cooldown_seconds,
            "updated_at": now,
        }
        _save_tavily_key_state(state)

    return cooldown_seconds

_CLIENT_NAME = "hermes-agent"

_SEARCH_PAYLOAD = {"include_raw_content": False, "include_images": False}


def _tavily_headers(api_key: str) -> Dict[str, str]:
    headers = {"X-Client-Name": _CLIENT_NAME}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
    return headers

def _tavily_request(endpoint: str, payload: Dict[str, Any], *, api_key: Optional[str] = None) -> Dict[str, Any]:
    """POST to Tavily and return parsed JSON. ``api_key=None`` uses the key pool
    (``TAVILY_API_KEY`` + ``TAVILY_API_KEYS`` + numbered vars) with per-key cooldown
    and failover on quota/auth errors; pass ``""`` to force the keyless header even
    when a key exists (``web.provider_tier.tavily: free``). Non-2xx raises ValueError
    with the body so Tavily's rate-limit/upgrade text reaches the model."""
    base_url = provider_env("TAVILY_BASE_URL") or "https://api.tavily.com"
    url = f"{base_url}/{endpoint.lstrip('/')}"

    if api_key is not None:
        logger.info("Tavily %s request to %s", endpoint, url)
        response = httpx.post(url, json=payload, timeout=60, headers=_tavily_headers(api_key))
        if response.status_code >= 400:
            raise ValueError(http_status_detail(response))
        return response.json()

    api_keys = _get_tavily_api_keys()
    if not api_keys:
        raise ValueError(
            "TAVILY_API_KEY environment variable not set. "
            "Get your API key at https://app.tavily.com/home"
        )

    available_keys = _available_tavily_api_keys(api_keys)
    if not available_keys:
        next_retry = min(
            (_cooldown_remaining_for_key(key) for key in api_keys),
            default=0.0,
        )
        raise ValueError(
            "All configured Tavily API keys are cooling down after recent "
            f"quota/auth failures; next retry in {int(next_retry)}s"
        )

    logger.info("Tavily %s request to %s (pool of %d key(s))", endpoint, url, len(available_keys))

    last_error: Optional[BaseException] = None
    for index, key in enumerate(available_keys, start=1):
        try:
            response = httpx.post(url, json=payload, timeout=60, headers=_tavily_headers(key))
            if response.status_code >= 400:
                raise ValueError(http_status_detail(response))
            return response.json()
        except Exception as exc:  # noqa: BLE001
            last_error = exc
            fingerprint = _tavily_key_fingerprint(key)
            remaining = len(available_keys) - index
            if _is_tavily_quota_or_auth_failure(exc):
                cooldown = _record_tavily_key_cooldown(
                    key,
                    headers=_http_headers_from_exception(exc),
                )
                logger.warning(
                    "Tavily key %s unavailable; cooling down for %.0fs%s",
                    fingerprint,
                    cooldown,
                    f" and trying {remaining} more key(s)" if remaining else "",
                )
                if remaining:
                    continue
            elif _is_tavily_retryable_without_cooldown(exc) and remaining:
                logger.warning(
                    "Tavily key %s hit transient error; trying %d more key(s)",
                    fingerprint,
                    remaining,
                )
                continue
            raise

    if last_error is not None:
        raise last_error
    raise ValueError("No Tavily API key available")


def _normalize_tavily_search_results(response: Dict[str, Any]) -> Dict[str, Any]:
    return search_ok([
        title_hit(r.get("title", ""), r.get("url", ""), r.get("content", ""), i + 1)
        for i, r in enumerate(response.get("results", []))
    ])


def _normalize_tavily_documents(response: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Map ``/extract`` to documents without attributing missing URLs to a request."""
    documents = [
        document(r.get("url", ""), r.get("title", ""), r.get("raw_content", "") or r.get("content", ""))
        for r in response.get("results", [])
    ]
    documents += [_failed_document(f.get("url", ""), f.get("error", "extraction failed")) for f in response.get("failed_results", [])]
    documents += [_failed_document(str(u), "extraction failed") for u in response.get("failed_urls", [])]
    return documents


def _failed_document(url: str, error: str) -> Dict[str, Any]:
    return {"url": url, "title": "", "content": "", "raw_content": "", "error": error, "metadata": {"sourceURL": url}}


def _missing_key_error(action: str) -> str:
    return f"TAVILY_API_KEY is not set. Get a key at https://app.tavily.com/home or select Tavily in `hermes tools` for opt-in keyless {action}."


def _auth(action: str) -> tuple[Optional[str], Optional[str], str]:
    """``(request_key, missing_key_error, log_prefix)``: request key is ``""`` when forcing
    keyless, ``None`` when neither key nor keyless applies (``missing_key_error`` set)."""
    api_key = provider_env("TAVILY_API_KEY")
    force_keyless = use_keyless("tavily", api_key)
    if not force_keyless and not api_key:
        return None, _missing_key_error(action), ""
    return "" if force_keyless else api_key, None, "keyless " if force_keyless else ""


class TavilyWebSearchProvider(BaseWebSearchProvider):
    """Tavily search + extract provider (keyed, or opt-in keyless)."""

    NAME = "tavily"
    DISPLAY_NAME = "Tavily"
    KEY_ENV = "TAVILY_API_KEY"
    EXTRACT = True
    KEYLESS = True

    def is_available(self) -> bool:
        """True when a key pool exists, or keyless opt-in applies."""
        if _get_tavily_api_keys():
            return True
        return super().is_available() if hasattr(super(), "is_available") else bool(provider_env("TAVILY_API_KEY")) or use_keyless("tavily", None)

    def search(self, query: str, limit: int = 5) -> Dict[str, Any]:
        def _body() -> Dict[str, Any]:
            key, missing, prefix = _auth("search")
            if missing:
                return search_fail(missing)
            logger.info("Tavily %ssearch: '%s' (limit=%d)", prefix, query, limit)
            payload = {"query": query, "max_results": min(limit, SEARCH_LIMIT_CAP), **_SEARCH_PAYLOAD}
            return _normalize_tavily_search_results(_tavily_request("search", payload, api_key=key))

        return run_search("Tavily", logger, _body)

    def extract(self, urls: List[str], **kwargs: Any) -> List[Dict[str, Any]]:
        def _body() -> List[Dict[str, Any]]:
            key, missing, prefix = _auth("extract")
            if missing:
                return extract_fail(urls, missing)
            logger.info("Tavily %sextract: %d URL(s)", prefix, len(urls))
            raw = _tavily_request("extract", {"urls": urls, "include_images": False}, api_key=key)
            return _normalize_tavily_documents(raw)

        return run_extract("Tavily", logger, urls, _body)

    def get_setup_schema(self) -> Dict[str, Any]:
        schema = setup_schema(
            "Tavily", "free · key optional", "Search + extract. Opt-in keyless; set TAVILY_API_KEY for higher limits.",
            "TAVILY_API_KEY", "Tavily API key (optional — keyless works when Tavily is selected)", "https://app.tavily.com/home",
        )
        schema.setdefault("env_vars", []).extend([
            {
                "key": "TAVILY_API_KEYS",
                "prompt": "Optional Tavily API key pool (comma-separated or JSON list)",
                "url": "https://app.tavily.com/home",
            },
            {
                "key": "TAVILY_API_KEY_1",
                "prompt": "Optional numbered Tavily API key pool entry",
                "url": "https://app.tavily.com/home",
            },
        ])
        return schema


# ---- BEGIN PLUGIN-COMPAT (revert-scheduled; see COMPAT_MANIFEST.md) ----
# Names external plugins imported from this module before the Sep 2026 decomposition.
# Internal code MUST NOT use these (scripts/check_compat_pointers.py fails CI if it does).
# The whole block is removed by reverting the commit that added it.


_PLUGIN_COMPAT_LAZY = {
    'WebSearchProvider': ('agent.web_search_provider', 'WebSearchProvider'),
}


def __getattr__(name):  # PEP 562 — lazy so no import cycles
    target = _PLUGIN_COMPAT_LAZY.get(name)
    if target is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    import importlib
    from hermes_cli.plugin_compat import warn_once
    warn_once(__name__, name, *target)
    return getattr(importlib.import_module(target[0]), target[1])
# ---- END PLUGIN-COMPAT ----
