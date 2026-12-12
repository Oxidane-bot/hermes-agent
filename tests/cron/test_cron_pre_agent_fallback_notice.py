"""A cron job whose primary provider failed credential resolution and ran on a fallback entry must say
so in the delivered report (#74349): the cron agent has no status rail, so the pre-agent switch would
otherwise live only in the scheduler log. Drives the real ``run_job`` path with AIAgent and
``resolve_runtime_provider`` mocked."""
import json
from unittest.mock import patch

import pytest

from hermes_cli.auth import AuthError
from tests.cron.test_scheduler import _run_owned_job, close_storage_handles

_JOB = {"id": "fb-test", "name": "fb test", "prompt": "hello", "model": None, "provider": None,
        "provider_snapshot": None, "base_url": None}


def _run(tmp_path, *, response: str, primary_fails: bool, later_fallbacks=()):
    (tmp_path / "config.yaml").write_text(
        json.dumps({
            "model": {"default": "gpt-5.6-sol", "provider": "openai-codex"},
            "fallback_providers": [
                {"provider": "anthropic", "model": "fixture-rejected-model"},
                {"provider": "anthropic", "model": "claude-sonnet-5", "key_env": "CRON_TEST_FALLBACK_KEY"},
                *later_fallbacks,
            ],
        }),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("CRON_TEST_FALLBACK_KEY=fixture-key\n", encoding="utf-8")

    def _resolve(**kwargs):
        # The winning route needs both its own model and its profile-scoped key.
        if primary_fails and kwargs != {
            "requested": "anthropic", "target_model": "claude-sonnet-5", "explicit_api_key": "fixture-key",
        }:
            raise AuthError("expired")
        return {"api_key": "k", "base_url": "https://example.invalid/v1",
                "provider": kwargs.get("requested") or "openai-codex", "api_mode": "chat_completions"}

    with patch("cron.scheduler._hermes_home", tmp_path), \
         patch("cron.scheduler._get_hermes_home", return_value=tmp_path), \
         patch("cron.scheduler_delivery._resolve_origin", return_value=None), \
         patch("hermes_cli.env_loader.load_hermes_dotenv"), \
         patch("hermes_cli.env_loader.reset_secret_source_cache"), \
         patch("hermes_cli.runtime_provider.resolve_runtime_provider", side_effect=_resolve), \
         patch("tools.mcp.manager.discover_mcp_tools", return_value=[]), \
         patch("run_agent.AIAgent") as agent_cls:
        agent_cls.return_value.run_conversation.return_value = {"final_response": response}
        # Cron turns execute inside the gateway owner: drive the production owner bridge.
        success, _output, final, error = _run_owned_job(dict(_JOB), tmp_path)
    return success, final, error, agent_cls.call_args.kwargs


@pytest.mark.parametrize("later_fallbacks", [
    pytest.param([{"provider": "openrouter", "model": "fixture-later-model"}], id="later-rung"),
    pytest.param([], id="last-rung"),
])
def test_fallback_run_keeps_only_later_rungs_and_reports_the_switch(tmp_path, later_fallbacks):
    success, final, error, agent_kwargs = _run(
        tmp_path, response="Morning brief: all green.", primary_fails=True, later_fallbacks=later_fallbacks,
    )
    assert (success, error) == (True, None)
    assert agent_kwargs["provider"] == "anthropic" and agent_kwargs["model"] == "claude-sonnet-5"
    assert "_fallback_notice" not in agent_kwargs
    first, _, rest = final.partition("\n\n")
    assert "openai-codex/gpt-5.6-sol" in first and "anthropic/claude-sonnet-5" in first
    assert rest == "Morning brief: all green."
    assert agent_kwargs["fallback_model"] == later_fallbacks


def test_primary_run_and_silent_fallback_run_are_untouched(tmp_path):
    _s, final, _e, _k = _run(tmp_path, response="Morning brief: all green.", primary_fails=False)
    assert final == "Morning brief: all green."
    # [SILENT] keeps its whole-response contract so the delivery stays suppressed.
    _s, final, _e, _k = _run(tmp_path, response="[SILENT]", primary_fails=True)
    assert final == "[SILENT]"
