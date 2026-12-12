"""Masking of credential-shaped config values before ``hermes config`` prints them (moved out of
``hermes_cli.config``, which re-exports ``redact_config_value`` for its callers)."""

from __future__ import annotations

import re
from typing import Any

_ENV_PLACEHOLDER_RE = re.compile(r"^\$\{[A-Za-z_][A-Za-z0-9_]*\}$")


def _maskable_secret_text(value: Any) -> str:
    """Display text of a scalar that must be masked under a secret key, or ``""``. YAML and
    ``config set`` coerce an all-digit value (e.g. a numeric password) to ``int``, so numbers
    count too. Which keys are secret is decided by ``_is_secret_config_key``, not here."""
    if isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return value if isinstance(value, str) else ""


def redact_config_entry(key: Any, value: Any, _depth: int = 0) -> Any:
    """Mask a credential according to its key, including legacy pool lists."""
    from agent.redact import mask_secret
    from hermes_cli.config_credential_values import _is_secret_config_key, is_tavily_pool_alias

    if isinstance(key, str) and _is_secret_config_key(key):
        text = _maskable_secret_text(value)
        if text and _ENV_PLACEHOLDER_RE.fullmatch(text):
            return value
        if value and is_tavily_pool_alias(key.rsplit(".", 1)[-1]):
            return "***"
        if text:
            return mask_secret(text)
    return redact_config_value(value, _depth)


def redact_config_value(value: Any, _depth: int = 0) -> Any:
    """Copy a configuration value with credential-shaped keys masked."""
    if _depth > 20:  # bound recursion for pathological/cyclic configs
        return value
    if isinstance(value, dict):
        return {key: redact_config_entry(key, item, _depth + 1) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_config_value(v, _depth + 1) for v in value]
    return value

