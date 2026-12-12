"""Tavily web search + content extraction (``/search``, ``/extract``; sync httpx).

Env: ``TAVILY_API_KEY`` (optional), ``TAVILY_API_KEYS``, numbered ``TAVILY_API_KEY_1``
aliases, and ``TAVILY_BASE_URL``. Keys are tried in that order.
Keyed requests use ``Authorization: Bearer``; without a key the request is
keyless (``X-Tavily-Access-Mode: keyless``). Tavily is NOT in the zero-config
keyless ring — keyless access is opt-in by selecting Tavily in ``hermes tools``.
"""

from __future__ import annotations

import logging
import math
import re
import threading
import time
from hashlib import sha256
from pathlib import Path
from typing import Any

import httpx

from agent.redact import redact_sensitive_text
from agent.retry_utils import parse_retry_after_seconds
from agent.secret_scope import current_secret_scope_home
from agent.web_search_provider import get_profile_provider_env, get_provider_key_pool, provider_state_lock
from hermes_constants import get_hermes_home
from plugins.web._common import (
    SEARCH_LIMIT_CAP, BaseWebSearchProvider, document, http_status_detail, run_extract,
    run_search, search_ok, setup_schema, title_hit, use_keyless,
)
from utils import atomic_json_write, read_json_or_empty

logger = logging.getLogger(__name__)

_CLIENT_NAME = "hermes-agent"

_SEARCH_PAYLOAD = {"include_raw_content": False, "include_images": False}
_AUTH_OR_QUOTA_STATUSES = {401, 402, 403, 429}
_TRANSIENT_STATUSES = {408, 409, 425, 500, 502, 503, 504, 529}
_AUTH_OR_QUOTA_DETAIL = re.compile(
    r"\b(?:quota|rate[ _-]limit|too many requests|usage limit|credits|unauthorized|forbidden|invalid api key)\b",
    re.IGNORECASE,
)
_FINGERPRINT = re.compile(r"[a-f0-9]{16}")
_COOLDOWN_LOCK = threading.Lock()


def _tavily_headers(api_key: str) -> dict[str, str]:
    headers = {"X-Client-Name": _CLIENT_NAME}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    else:
        headers["X-Tavily-Access-Mode"] = "keyless"
    return headers


def _fingerprint(key: str) -> str:
    return sha256(key.encode("utf-8", errors="surrogatepass")).hexdigest()[:16]


def _state_path() -> Path:
    home = current_secret_scope_home() or get_hermes_home()
    return Path(home) / "rate_limits" / "tavily_keys.json"


def _cooldowns(path: Path, now: float) -> dict[str, dict[str, float]]:
    entries = read_json_or_empty(path).get("keys")
    if not isinstance(entries, dict):
        return {}
    active = {}
    for fingerprint, entry in entries.items():
        if not _FINGERPRINT.fullmatch(fingerprint) or not isinstance(entry, dict):
            continue
        try:
            until = float(entry.get("cooldown_until", 0))
            updated_at = float(entry.get("updated_at", 0))
        except (TypeError, ValueError, OverflowError):
            continue
        if until > now and math.isfinite(until) and math.isfinite(updated_at):
            active[fingerprint] = {"cooldown_until": until, "updated_at": updated_at}
    return active


def _record_cooldown(path: Path, fingerprint: str, retry_after: str | None) -> None:
    delay = parse_retry_after_seconds(retry_after)
    seconds = min(delay, 86_400.0) if delay and math.isfinite(delay) else 300.0
    try:
        with _COOLDOWN_LOCK, provider_state_lock(path):
            now = time.time()
            active = _cooldowns(path, now)
            until = max(now + seconds, active.get(fingerprint, {}).get("cooldown_until", 0))
            active[fingerprint] = {"cooldown_until": until, "updated_at": now}
            atomic_json_write(path, {"keys": active}, mode=0o600)
    except OSError:
        logger.warning("Could not save Tavily key cooldown for this profile")


def _available_keys(path: Path, keys: tuple[str, ...]) -> list[str]:
    now = time.time()
    active = _cooldowns(path, now)
    available = [key for key in keys if _fingerprint(key) not in active]
    if not available:
        next_retry = min(active[_fingerprint(key)]["cooldown_until"] for key in keys)
        raise ValueError(f"All configured Tavily API keys are cooling down after quota/auth failures; next retry in {math.ceil(next_retry - now)}s")
    return available


def _safe_error(detail: str, keys: tuple[str, ...]) -> str:
    if keys:
        pattern = "|".join(re.escape(key) for key in sorted(keys, key=len, reverse=True))
        detail = re.sub(pattern, "[redacted]", detail)
    return redact_sensitive_text(detail, force=True, redact_url_credentials=True)


def _post_tavily(url: str, payload: dict[str, Any], key: str) -> tuple[dict[str, Any], httpx.Response | None, str]:
    """Return parsed JSON or a retryable transport failure or HTTP error."""
    try:
        response = httpx.post(url, json=payload, timeout=60, headers=_tavily_headers(key))
    except httpx.RequestError:
        return {}, None, "Could not reach Tavily"
    if response.status_code >= 400:
        return {}, response, http_status_detail(response)
    try:
        return response.json(), None, ""
    except ValueError:
        return {}, None, "Could not parse Tavily response as JSON"


def _tavily_request(
    endpoint: str, payload: dict[str, Any], *, api_keys: tuple[str, ...] | None = None, keyless: bool = False,
) -> dict[str, Any]:
    """POST to Tavily using the first available key, or use the anonymous endpoint mode."""
    if api_keys is None:
        api_keys = get_provider_key_pool("TAVILY_API_KEY").keys
    base_url = get_profile_provider_env("TAVILY_BASE_URL") or "https://api.tavily.com"
    url = f"{base_url.rstrip('/')}/{endpoint.lstrip('/')}"
    try:
        target = httpx.URL(url)
    except httpx.InvalidURL:
        raise ValueError("Tavily requires a valid HTTP or HTTPS base URL") from None
    if target.scheme not in ("http", "https") or not target.host:
        raise ValueError("Tavily requires a valid HTTP or HTTPS base URL")
    path = _state_path()
    candidates = [""] if keyless or not api_keys else _available_keys(path, api_keys)
    for index, key in enumerate(candidates, 1):
        data, response, detail = _post_tavily(url, payload, key)
        if not detail:
            return data
        status = response.status_code if response is not None else None
        cooldown = bool(key) and (status in _AUTH_OR_QUOTA_STATUSES or bool(_AUTH_OR_QUOTA_DETAIL.search(detail)))
        if cooldown:
            _record_cooldown(path, _fingerprint(key), response.headers.get("Retry-After") if response is not None else None)
        if index < len(candidates) and (cooldown or status is None or status in _TRANSIENT_STATUSES):
            logger.info("Tavily request failed for one key; trying the next configured key")
            continue
        raise ValueError(_safe_error(detail, api_keys))
    raise ValueError("No Tavily API key available")


def _normalize_tavily_search_results(response: dict[str, Any]) -> dict[str, Any]:
    return search_ok([
        title_hit(r.get("title", ""), r.get("url", ""), r.get("content", ""), i + 1)
        for i, r in enumerate(response.get("results", []))
    ])


def _normalize_tavily_documents(response: dict[str, Any], keys: tuple[str, ...] = ()) -> list[dict[str, Any]]:
    """Map ``/extract`` to documents without attributing missing URLs to a request."""
    documents = [
        document(r.get("url", ""), r.get("title", ""), r.get("raw_content", "") or r.get("content", ""))
        for r in response.get("results", [])
    ]
    documents += [
        _failed_document(f.get("url", ""), _safe_error(str(f.get("error", "extraction failed")), keys))
        for f in response.get("failed_results", [])
    ]
    documents += [_failed_document(str(u), "extraction failed") for u in response.get("failed_urls", [])]
    return documents


def _failed_document(url: str, error: str) -> dict[str, Any]:
    return {"url": url, "title": "", "content": "", "raw_content": "", "error": error, "metadata": {"sourceURL": url}}


def _missing_key_error(action: str) -> str:
    return f"TAVILY_API_KEY is not set. Get a key at https://app.tavily.com/home or select Tavily in `hermes tools` for opt-in keyless {action}."


def _auth(action: str) -> tuple[tuple[str, ...], bool]:
    keys = get_provider_key_pool("TAVILY_API_KEY").keys
    keyless = use_keyless("tavily", keys[0] if keys else "")
    if not keyless and not keys:
        raise ValueError(_missing_key_error(action))
    return keys, keyless


class TavilyWebSearchProvider(BaseWebSearchProvider):
    """Tavily search + extract provider (keyed, or opt-in keyless)."""

    NAME = "tavily"
    DISPLAY_NAME = "Tavily"
    KEY_ENV = "TAVILY_API_KEY"
    EXTRACT = True
    KEYLESS = True

    def is_available(self) -> bool:
        return bool(get_provider_key_pool(self.KEY_ENV).keys)

    def search(self, query: str, limit: int = 5) -> dict[str, Any]:
        def _body() -> dict[str, Any]:
            keys, keyless = _auth("search")
            payload = {"query": query, "max_results": min(limit, SEARCH_LIMIT_CAP), **_SEARCH_PAYLOAD}
            return _normalize_tavily_search_results(_tavily_request("search", payload, api_keys=keys, keyless=keyless))

        return run_search("Tavily", logger, _body)

    def extract(self, urls: list[str], **kwargs: Any) -> list[dict[str, Any]]:
        def _body() -> list[dict[str, Any]]:
            keys, keyless = _auth("extract")
            raw = _tavily_request("extract", {"urls": urls, "include_images": False}, api_keys=keys, keyless=keyless)
            return _normalize_tavily_documents(raw, keys)

        return run_extract("Tavily", logger, urls, _body)

    def get_setup_schema(self) -> dict[str, Any]:
        return setup_schema(
            "Tavily", "free · key optional",
            "Search + extract. Opt-in keyless. Supports TAVILY_API_KEY, TAVILY_API_KEYS, and numbered keys.",
            "TAVILY_API_KEY", "Tavily API key (optional — keyless works when Tavily is selected)", "https://app.tavily.com/home",
        )
