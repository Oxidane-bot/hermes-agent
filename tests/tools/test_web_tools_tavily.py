"""Tests for Tavily web backend integration.

Coverage:
  _tavily_request() — keyed Bearer vs keyless header, attribution, error bodies.
  _normalize_tavily_search_results() — search response normalization.
  _normalize_tavily_documents() — extract response normalization, failed_results.
  web_search_tool / web_extract_tool — Tavily dispatch paths.
  auto-detect ranking — keyed paid-band; keyless only when Tavily is selected.
"""

import json
import math
import os
import asyncio
import pytest
from email.utils import formatdate
from unittest.mock import patch, MagicMock

from tests.tools.conftest import register_all_web_providers


def _ok_response(payload=None):
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = payload if payload is not None else {"results": []}
    mock_response.text = json.dumps(mock_response.json.return_value)
    return mock_response
@pytest.fixture
def tavily_home(tmp_path, monkeypatch):
    """Isolate Tavily cooldown state and key env vars."""
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    keys = [
        "TAVILY_API_KEY",
        "TAVILY_API_KEYS",
    ]
    keys.extend(
        name
        for name in list(os.environ)
        if name.startswith("TAVILY_API_KEY_") and name.removeprefix("TAVILY_API_KEY_").isdigit()
    )
    for key in keys:
        monkeypatch.delenv(key, raising=False)
    return hermes_home


def _http_status_response(status_code, *, headers=None, body=None):
    """Build a response object that raises an HTTPStatusError."""
    import httpx

    response = MagicMock()
    response.status_code = status_code
    response.headers = headers or {}
    response.json.return_value = body or {}
    response.raise_for_status.side_effect = httpx.HTTPStatusError(
        f"{status_code} error",
        request=httpx.Request("POST", "https://api.tavily.com/search"),
        response=response,
    )
    return response


class TestTavilyKeyPool:
    """Test multi-key parsing and provider availability."""

    def test_parses_delimited_json_and_numbered_keys_with_ordered_dedup(
        self, tavily_home, monkeypatch
    ):
        import hermes_cli.config as config
        from plugins.web.tavily.provider import _get_tavily_api_keys

        monkeypatch.setenv("TAVILY_API_KEY_2", "env-two")
        monkeypatch.setenv("TAVILY_API_KEY_10", "env-ten")
        monkeypatch.setattr(
            config,
            "get_env_value",
            lambda name: {
                "TAVILY_API_KEY": " key-a ; key-b\nkey-a ",
                "TAVILY_API_KEYS": '["key-c", "key-b", "key-d"]',
            }.get(name),
        )

        assert _get_tavily_api_keys() == [
            "key-a",
            "key-b",
            "key-c",
            "key-d",
            "env-two",
            "env-ten",
        ]

    def test_discovers_config_aware_numbered_key_without_process_env(
        self, tavily_home, monkeypatch
    ):
        import hermes_cli.config as config
        from plugins.web.tavily.provider import _get_tavily_api_keys

        sentinel = "config-numbered-only"
        monkeypatch.setattr(
            config,
            "get_env_value",
            lambda name: {"TAVILY_API_KEY_1": sentinel}.get(name),
        )

        assert _get_tavily_api_keys() == [sentinel]

    def test_provider_available_with_plural_key_source_only(
        self, tavily_home, monkeypatch
    ):
        import hermes_cli.config as config
        from plugins.web.tavily.provider import TavilyWebSearchProvider

        monkeypatch.setattr(
            config,
            "get_env_value",
            lambda name: {"TAVILY_API_KEYS": '["pool-a", "pool-b"]'}.get(name),
        )

        assert TavilyWebSearchProvider().is_available() is True


class TestTavilyRetryAfterCooldown:
    """Retry-After handling must keep persisted cooldown JSON finite."""

    def test_infinite_retry_after_falls_back_to_default_finite_state(
        self, tavily_home, monkeypatch
    ):
        from plugins.web.tavily import provider

        now = 1_700_000_000.0
        monkeypatch.setattr(provider.time, "time", lambda: now)

        cooldown = provider._record_tavily_key_cooldown(
            "limited-key",
            headers={"Retry-After": "Infinity"},
        )

        assert cooldown == provider._DEFAULT_TAVILY_COOLDOWN_SECONDS
        with open(provider._tavily_state_path(), encoding="utf-8") as fh:
            raw_state = fh.read()
        assert "Infinity" not in raw_state
        entry = next(iter(json.loads(raw_state)["keys"].values()))
        assert math.isfinite(entry["cooldown_until"])
        assert entry["cooldown_until"] == now + provider._DEFAULT_TAVILY_COOLDOWN_SECONDS

    def test_excessive_retry_after_is_capped_to_one_day(
        self, tavily_home, monkeypatch
    ):
        from plugins.web.tavily import provider

        now = 1_700_000_000.0
        monkeypatch.setattr(provider.time, "time", lambda: now)

        cooldown = provider._record_tavily_key_cooldown(
            "limited-key",
            headers={"Retry-After": "999999999999"},
        )

        assert cooldown == 86_400.0
        with open(provider._tavily_state_path(), encoding="utf-8") as fh:
            entry = next(iter(json.load(fh)["keys"].values()))
        assert entry["cooldown_until"] == now + 86_400.0
        assert math.isfinite(entry["cooldown_until"])

    def test_http_date_retry_after_is_parsed(self, tavily_home, monkeypatch):
        from plugins.web.tavily import provider

        now = 1_700_000_000.0
        monkeypatch.setattr(provider.time, "time", lambda: now)
        retry_at = formatdate(now + 120, usegmt=True)

        cooldown = provider._record_tavily_key_cooldown(
            "limited-key",
            headers={"Retry-After": retry_at},
        )

        assert cooldown == 120.0
        with open(provider._tavily_state_path(), encoding="utf-8") as fh:
            entry = next(iter(json.load(fh)["keys"].values()))
        assert entry["cooldown_until"] == now + 120.0

    def test_rejected_cooldown_env_knob_is_ignored(self, tavily_home, monkeypatch):
        from plugins.web.tavily import provider

        now = 1_700_000_000.0
        monkeypatch.setattr(provider.time, "time", lambda: now)
        monkeypatch.setenv("TAVILY_KEY_COOLDOWN_SECONDS", "60")

        cooldown = provider._record_tavily_key_cooldown("limited-key", headers={})

        assert cooldown == provider._DEFAULT_TAVILY_COOLDOWN_SECONDS


# ─── _tavily_request ─────────────────────────────────────────────────────────

class TestTavilyRequest:
    """Test suite for the _tavily_request helper."""

    def test_keyless_when_no_api_key(self):
        """No TAVILY_API_KEY → keyless header, no Authorization, no body key."""
        mock_response = _ok_response()

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAVILY_API_KEY", None)
            with patch("plugins.web.tavily.provider.httpx.post", return_value=mock_response) as mock_post:
                from plugins.web.tavily.provider import _tavily_request
                _tavily_request("search", {"query": "test"})

                mock_post.assert_called_once()
                headers = mock_post.call_args.kwargs["headers"]
                payload = mock_post.call_args.kwargs["json"]
                assert headers["X-Client-Name"] == "hermes-agent"
                assert headers["X-Tavily-Access-Mode"] == "keyless"
                assert "Authorization" not in headers
                assert "api_key" not in payload
                assert payload["query"] == "test"
                assert "api.tavily.com/search" in mock_post.call_args.args[0]

    def test_keyed_uses_bearer_not_body(self):
        """TAVILY_API_KEY → Bearer auth, attribution, no body api_key."""
        mock_response = _ok_response()
    def test_raises_without_api_key(self, tavily_home):
        """No TAVILY_API_KEY → ValueError with guidance."""
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAVILY_API_KEY", None)
            os.environ.pop("TAVILY_API_KEYS", None)
            from tools.web_tools import _tavily_request
            with pytest.raises(ValueError, match="TAVILY_API_KEY"):
                _tavily_request("search", {"query": "test"})

    def test_posts_with_api_key_in_body(self, tavily_home):
        """api_key is injected into the JSON payload."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"results": []}
        mock_response.raise_for_status = MagicMock()

        with patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-test-key"}):
            with patch("plugins.web.tavily.provider.httpx.post", return_value=mock_response) as mock_post:
                from plugins.web.tavily.provider import _tavily_request
                _tavily_request("search", {"query": "hello"})

                mock_post.assert_called_once()
                headers = mock_post.call_args.kwargs["headers"]
                payload = mock_post.call_args.kwargs["json"]
                assert headers == {
                    "X-Client-Name": "hermes-agent",
                    "Authorization": "Bearer tvly-test-key",
                }
                assert "X-Tavily-Access-Mode" not in headers
                assert "api_key" not in payload
                assert payload["query"] == "hello"
                assert "api.tavily.com/search" in mock_post.call_args.args[0]

    def test_http_error_surfaces_response_body(self):
        """Non-2xx responses raise ValueError with Tavily's response body."""
    def test_accepts_plural_key_pool(self, tavily_home):
        """TAVILY_API_KEYS should be treated as a valid multi-key source."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"results": []}
        mock_response.raise_for_status = MagicMock()

        with patch.dict(os.environ, {"TAVILY_API_KEYS": "tvly-a,tvly-b"}):
            with patch("tools.web_tools.httpx.post", return_value=mock_response) as mock_post:
                from tools.web_tools import _tavily_request

                result = _tavily_request("search", {"query": "hello"})

        assert result == {"results": []}
        assert mock_post.call_args.kwargs["json"]["api_key"] == "tvly-a"

    def test_falls_through_on_401_to_next_key(self, tavily_home):
        """A 401 on one key should fall through to the next configured key."""
        bad = _http_status_response(401, body={"detail": "unauthorized"})
        good = MagicMock()
        good.json.return_value = {"results": [{"title": "ok"}]}
        good.raise_for_status = MagicMock()

        with patch.dict(os.environ, {"TAVILY_API_KEYS": "bad-key,good-key"}):
            with patch("tools.web_tools.httpx.post", side_effect=[bad, good]) as mock_post:
                from tools.web_tools import _tavily_request

                result = _tavily_request("search", {"query": "hello"})

        assert result["results"][0]["title"] == "ok"
        assert mock_post.call_count == 2
        assert mock_post.call_args_list[0].kwargs["json"]["api_key"] == "bad-key"
        assert mock_post.call_args_list[1].kwargs["json"]["api_key"] == "good-key"

    def test_falls_through_on_429_and_persists_hashed_cooldown(
        self, tavily_home
    ):
        from plugins.web.tavily.provider import _tavily_state_path

        limited = _http_status_response(
            429,
            headers={"Retry-After": "120"},
            body={"detail": "rate limit exceeded"},
        )
        good = MagicMock()
        good.json.return_value = {"results": [{"title": "ok"}]}
        good.raise_for_status = MagicMock()

        with patch.dict(os.environ, {"TAVILY_API_KEYS": "limited-key,good-key"}):
            with patch("tools.web_tools.httpx.post", side_effect=[limited, good]):
                from tools.web_tools import _tavily_request

                result = _tavily_request("search", {"query": "hello"})

        assert result["results"][0]["title"] == "ok"
        with open(_tavily_state_path(), encoding="utf-8") as fh:
            raw_state = fh.read()
        assert "limited-key" not in raw_state
        assert "good-key" not in raw_state
        state = json.loads(raw_state)
        assert isinstance(state.get("keys"), dict)
        assert len(state["keys"]) == 1
        fingerprint, entry = next(iter(state["keys"].items()))
        assert fingerprint != "limited-key"
        assert set(entry) == {"cooldown_until", "updated_at"}
        assert entry["cooldown_until"] > entry["updated_at"]

    def test_skips_cooled_key_on_later_request(self, tavily_home):
        """Persisted cooldown should skip the bad key on the next request."""
        from plugins.web.tavily.provider import _tavily_state_path

        limited = _http_status_response(
            429,
            headers={"Retry-After": "300"},
            body={"detail": "quota exceeded"},
        )
        good = MagicMock()
        good.json.return_value = {"results": [{"title": "ok"}]}
        good.raise_for_status = MagicMock()

        with patch.dict(os.environ, {"TAVILY_API_KEYS": "limited-key,good-key"}):
            with patch("tools.web_tools.httpx.post", side_effect=[limited, good]):
                from tools.web_tools import _tavily_request

                _tavily_request("search", {"query": "hello"})

        assert os.path.exists(_tavily_state_path())
        fresh = MagicMock()
        fresh.json.return_value = {"results": [{"title": "next"}]}
        fresh.raise_for_status = MagicMock()
        with patch.dict(os.environ, {"TAVILY_API_KEYS": "limited-key,good-key"}):
            with patch("tools.web_tools.httpx.post", return_value=fresh) as mock_post:
                from tools.web_tools import _tavily_request

                result = _tavily_request("search", {"query": "second"})

        assert result["results"][0]["title"] == "next"
        mock_post.assert_called_once()
        assert mock_post.call_args.kwargs["json"]["api_key"] == "good-key"

    def test_transient_error_tries_next_key_without_persisting_cooldown(
        self, tavily_home
    ):
        from plugins.web.tavily.provider import _tavily_state_path
        import httpx as _httpx

        good = MagicMock()
        good.json.return_value = {"results": [{"title": "ok"}]}
        good.raise_for_status = MagicMock()

        with patch.dict(os.environ, {"TAVILY_API_KEYS": "flaky-key,good-key"}):
            with patch(
                "tools.web_tools.httpx.post",
                side_effect=[_httpx.ConnectTimeout("timed out"), good],
            ) as mock_post:
                from tools.web_tools import _tavily_request

                result = _tavily_request("search", {"query": "hello"})

        assert result["results"][0]["title"] == "ok"
        assert mock_post.call_count == 2
        assert not os.path.exists(_tavily_state_path())

    def test_raises_on_http_error(self, tavily_home):
        """Non-2xx responses propagate as httpx.HTTPStatusError."""
        import httpx as _httpx
        mock_response = MagicMock()
        mock_response.status_code = 429
        mock_response.text = "Rate limit hit. Sign up for a free API key at https://app.tavily.com"
        mock_response.json.return_value = {}

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAVILY_API_KEY", None)
            with patch("plugins.web.tavily.provider.httpx.post", return_value=mock_response):
                from plugins.web.tavily.provider import _tavily_request
                with pytest.raises(ValueError, match="Rate limit hit"):
                    _tavily_request("search", {"query": "test"})


# ─── _normalize_tavily_search_results ─────────────────────────────────────────

class TestNormalizeTavilySearchResults:
    """Test search result normalization."""

    def test_basic_normalization(self):
        from plugins.web.tavily.provider import _normalize_tavily_search_results
        raw = {
            "results": [
                {"title": "Python Docs", "url": "https://docs.python.org", "content": "Official docs", "score": 0.9},
                {"title": "Tutorial", "url": "https://example.com", "content": "A tutorial", "score": 0.8},
            ]
        }
        result = _normalize_tavily_search_results(raw)
        assert result["success"] is True
        web = result["data"]["web"]
        assert len(web) == 2
        assert web[0]["title"] == "Python Docs"
        assert web[0]["url"] == "https://docs.python.org"
        assert web[0]["description"] == "Official docs"
        assert web[0]["position"] == 1
        assert web[1]["position"] == 2


    def test_missing_fields(self):
        from plugins.web.tavily.provider import _normalize_tavily_search_results
        result = _normalize_tavily_search_results({"results": [{}]})
        web = result["data"]["web"]
        assert web[0]["title"] == ""
        assert web[0]["url"] == ""
        assert web[0]["description"] == ""


# ─── _normalize_tavily_documents ──────────────────────────────────────────────

class TestNormalizeTavilyDocuments:
    """Test extract document normalization."""

    def test_basic_document(self):
        from plugins.web.tavily.provider import _normalize_tavily_documents
        raw = {
            "results": [{
                "url": "https://example.com",
                "title": "Example",
                "raw_content": "Full page content here",
            }]
        }
        docs = _normalize_tavily_documents(raw)
        assert len(docs) == 1
        assert docs[0]["url"] == "https://example.com"
        assert docs[0]["title"] == "Example"
        assert docs[0]["content"] == "Full page content here"
        assert docs[0]["raw_content"] == "Full page content here"
        assert docs[0]["metadata"]["sourceURL"] == "https://example.com"


    def test_missing_result_url_is_not_attributed_to_requested_url(self):
        from plugins.web.tavily.provider import _normalize_tavily_documents
        raw = {"results": [{"content": "data"}]}
        docs = _normalize_tavily_documents(raw)
        assert docs[0]["url"] == ""


class TestWebExtractCacheAttribution:
    """Only cache content under the URL reported by the extract provider."""

    def test_partial_result_caches_under_its_own_requested_url(self):
        from tools import web_tools_extract as wte

        class _PartialProvider:
            name = "tavily"

            async def extract(self, urls, format=None):
                return [
                    {"url": "https://unrequested.example/page", "raw_content": "foreign page"},
                    {"url": urls[1], "raw_content": "second page", "title": "Second"},
                ]

        urls = ["https://example.com/first", "https://example.com/second"]
        with patch("tools.web_result_cache.extract_cache_put") as cache_put:
            asyncio.run(wte._dispatch_extract(_PartialProvider(), urls, None))

        cache_put.assert_called_once_with(
            "https://example.com/second", "second page", "Second", format=None, provider="tavily"
        )

    def test_redirected_page_caches_under_requested_source_url(self):
        """Keenable/Firecrawl report the post-redirect address in ``url`` and the requested URL in
        ``metadata.sourceURL``; the cache key must stay the requested URL, never the redirect target.
        The first requested page is omitted, so positional pairing would file the redirected page
        under the wrong requested URL."""
        from tools import web_tools_extract as wte

        class _RedirectProvider:
            name = "keenable"

            async def extract(self, urls, format=None):
                return [{"url": "https://www.example.com/moved", "raw_content": "moved page", "title": "Moved",
                         "metadata": {"sourceURL": urls[1]}}]

        urls = ["https://example.com/failed", "https://example.com/old"]
        with patch("tools.web_result_cache.extract_cache_put") as cache_put:
            asyncio.run(wte._dispatch_extract(_RedirectProvider(), urls, None))

        cache_put.assert_called_once_with(
            "https://example.com/old", "moved page", "Moved", format=None, provider="keenable"
        )


# ─── availability / auto-detect ───────────────────────────────────────────────

class TestTavilyAvailability:
    """Keyed Tavily stays in the paid band; keyless only when selected."""

    def test_is_available_without_key(self):
        from plugins.web.tavily.provider import TavilyWebSearchProvider
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAVILY_API_KEY", None)
            assert TavilyWebSearchProvider().is_available() is False

    def test_is_backend_available_without_key(self):
        from tools.web_tools import _is_backend_available
        with patch("tools.web_tools._load_web_config", return_value={}), \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAVILY_API_KEY", None)
            assert _is_backend_available("tavily") is False

    def test_is_backend_available_when_configured_without_key(self):
        from tools.web_tools import _is_backend_available
        with patch("tools.web_tools._load_web_config", return_value={"backend": "tavily"}), \
             patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TAVILY_API_KEY", None)
            assert _is_backend_available("tavily") is True

    def test_keyless_does_not_preempt_managed_firecrawl(self):
        """No TAVILY_API_KEY + Nous gateway ready → firecrawl, not keyless tavily."""
        from tools.web_tools import _get_backend
        with patch("tools.web_tools._load_web_config", return_value={}), \
             patch("tools.web_tools._is_tool_gateway_ready", return_value=True), \
             patch("tools.web_tools._ddgs_package_importable", return_value=False):
            os.environ.pop("TAVILY_API_KEY", None)
            assert _get_backend() == "firecrawl"

    def test_keyless_does_not_preempt_ddgs(self):
        from tools.web_tools import _get_backend
        with patch("tools.web_tools._load_web_config", return_value={}), \
             patch("tools.web_tools._is_tool_gateway_ready", return_value=False), \
             patch("tools.web_tools._ddgs_package_importable", return_value=True):
            os.environ.pop("TAVILY_API_KEY", None)
            assert _get_backend() == "ddgs"

    def test_no_keys_defaults_to_firecrawl(self):
        """Keyless tier disabled: zero-credential resolve hits the legacy
        firecrawl sentinel. (With the tier on — the default — it resolves
        to the Exa/Parallel keyless split; see test_web_keyless_fallback.py.)
        """
        from tools.web_tools import _get_backend
        with patch("tools.web_tools._load_web_config", return_value={}), \
             patch("tools.web_tools._is_tool_gateway_ready", return_value=False), \
             patch("tools.web_tools._ddgs_package_importable", return_value=False), \
             patch("tools.web_tools._list_registered_web_providers", return_value=[]), \
             patch("agent.web_search_registry._keyless_tier_enabled", return_value=False):
            os.environ.pop("TAVILY_API_KEY", None)
            assert _get_backend() == "firecrawl"

    def test_explicit_search_backend_tavily_without_key(self):
        """web.search_backend=tavily sticks even with no TAVILY_API_KEY."""
        from tools.web_tools import _get_search_backend
        with patch("tools.web_tools._load_web_config",
                   return_value={"backend": "firecrawl", "search_backend": "tavily"}), \
             patch("tools.web_tools._is_tool_gateway_ready", return_value=True):
            os.environ.pop("TAVILY_API_KEY", None)
            assert _get_search_backend() == "tavily"

    def test_check_web_api_key_when_tavily_configured_without_key(self):
        from tools.web_tools import check_web_api_key
        with patch("tools.web_tools._load_web_config", return_value={"backend": "tavily"}), \
             patch("tools.web_tools._is_tool_gateway_ready", return_value=False), \
             patch("tools.web_tools.check_firecrawl_api_key", return_value=False), \
             patch("tools.web_tools._ddgs_package_importable", return_value=False), \
             patch("agent.web_search_registry.get_active_search_provider", return_value=None), \
             patch("agent.web_search_registry.get_active_extract_provider", return_value=None):
            os.environ.pop("TAVILY_API_KEY", None)
            assert check_web_api_key() is True


# ─── web_search_tool (Tavily dispatch) ────────────────────────────────────────

class TestWebSearchTavily:
    """Test web_search_tool dispatch to Tavily."""

    _register_providers = staticmethod(register_all_web_providers)

    @pytest.fixture(autouse=True)
    def _populate_web_registry(self):
        self._register_providers()
        yield
        from agent.web_search_registry import _reset_for_tests
        _reset_for_tests()

    def test_search_dispatches_to_tavily(self):
        mock_response = _ok_response({
            "results": [{"title": "Result", "url": "https://r.com", "content": "desc", "score": 0.9}]
        })

        with patch("tools.web_tools._get_backend", return_value="tavily"), \
             patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-test"}), \
             patch("plugins.web.tavily.provider.httpx.post", return_value=mock_response), \
             patch("tools.interrupt.is_interrupted", return_value=False):
            from tools.web_tools import web_search_tool
            result = json.loads(web_search_tool("test query", limit=3))
            assert result["success"] is True
            assert len(result["data"]["web"]) == 1
            assert result["data"]["web"][0]["title"] == "Result"

    def test_search_keyless_dispatch(self):
        """Opt-in keyless Tavily hits Tavily's own endpoint, not the ring."""
        mock_response = _ok_response({
            "results": [{"title": "Result", "url": "https://r.com", "content": "desc"}]
        })

        with patch("tools.web_tools._get_backend", return_value="tavily"), \
             patch("plugins.web.tavily.provider.httpx.post", return_value=mock_response) as mock_post, \
             patch("tools.interrupt.is_interrupted", return_value=False):
            os.environ.pop("TAVILY_API_KEY", None)
            from tools.web_tools import web_search_tool
            result = json.loads(web_search_tool("test query"))
            assert result["success"] is True
            headers = mock_post.call_args.kwargs["headers"]
            assert headers["X-Tavily-Access-Mode"] == "keyless"
            assert headers["X-Client-Name"] == "hermes-agent"
            assert "Authorization" not in headers
            assert "api.tavily.com/search" in mock_post.call_args.args[0]

    def test_search_dispatches_with_plural_keys(self):
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [{"title": "Result", "url": "https://r.com", "content": "desc", "score": 0.9}]
        }
        mock_response.raise_for_status = MagicMock()

        with patch("tools.web_tools._get_backend", return_value="tavily"), \
             patch.dict(os.environ, {"TAVILY_API_KEYS": "tvly-a,tvly-b"}), \
             patch("tools.web_tools.httpx.post", return_value=mock_response), \
             patch("tools.interrupt.is_interrupted", return_value=False):
            from tools.web_tools import web_search_tool
            result = json.loads(web_search_tool("test query", limit=3))
            assert result["success"] is True
            assert len(result["data"]["web"]) == 1
            assert result["data"]["web"][0]["title"] == "Result"


# ─── web_extract_tool (Tavily dispatch) ───────────────────────────────────────

class TestWebExtractTavily:
    """Test web_extract_tool dispatch to Tavily."""

    _register_providers = staticmethod(register_all_web_providers)

    @pytest.fixture(autouse=True)
    def _populate_web_registry(self):
        self._register_providers()
        yield
        from agent.web_search_registry import _reset_for_tests
        _reset_for_tests()

    def test_extract_dispatches_to_tavily(self):
        mock_response = _ok_response({
            "results": [{"url": "https://example.com", "raw_content": "Extracted content", "title": "Page"}]
        })

        async def _allow_ssrf(_url: str) -> bool:
            return True

        async def _fake_to_thread(fn, *args, **kwargs):
            return fn(*args, **kwargs)

        with patch("tools.web_tools._get_extract_backend", return_value="tavily"), \
             patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-test"}), \
             patch("plugins.web.tavily.provider.httpx.post", return_value=mock_response), \
             patch("tools.web_tools.async_is_safe_url", _allow_ssrf), \
             patch("tools.web_tools.asyncio.to_thread", side_effect=_fake_to_thread):
            from tools.web_tools import web_extract_tool
            result = json.loads(asyncio.get_event_loop().run_until_complete(
                web_extract_tool(["https://example.com"])
            ))
            assert "results" in result
            assert len(result["results"]) == 1
            assert result["results"][0]["url"] == "https://example.com"
            assert "Extracted content" in result["results"][0]["content"]
