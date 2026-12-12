"""Hyphen-segmented Tavily keys are masked; a placeholder without a long final body is not (#156299)."""

import pytest

from agent.redact import redact_sensitive_text


@pytest.mark.parametrize("file_read", [False, True])
def test_segmented_tavily_key_redacted_in_bare_text(file_read):
    # Issued keys are tvly-<4>-<5>-<42>: the body hits a hyphen before 10 contiguous characters.
    key = "tvly-abcd-efghi-A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0Qz"
    result = redact_sensitive_text(f"the key is {key} in prose", force=True, file_read=file_read)
    assert key not in result and "efghi-A1b2C3d4" not in result, result
    assert redact_sensitive_text("tvly-your-key-here", force=True, file_read=file_read) == "tvly-your-key-here"


@pytest.mark.parametrize("assignment", [
    'TAVILY_API_KEY=first-value ; second-value',
    'TAVILY_API_KEYS=["first-value", "second-value"]',
    'export TAVILY_API_KEY_900=\'["first-value",\n"second-value"]\'',
])
def test_tavily_env_assignment_masks_the_whole_pool(assignment):
    result = redact_sensitive_text(f"{assignment}\nKEEP=visible", force=True, file_read=True, secret_file=True)
    assert "first-value" not in result and "second-value" not in result
    assert "KEEP=visible" in result
