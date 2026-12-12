"""`hermes debug` must not report a shell-only API key as plainly "set".

The dump reads ``os.getenv`` — the invoking terminal's environment — but the
managed backends (launchd / systemd / the desktop-spawned ``serve`` process)
load credentials from ``~/.hermes/.env``, not the login shell. A key exported
in the shell but absent from ``.env`` is invisible to the backend, yet the dump
used to print a bare "set", sending support down a phantom "the key is
configured" path (the real cause behind gated tools like ``web_search`` going
missing on Desktop). The dump now flags that mismatch.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest


def _api_key_line(out: str, label: str) -> str:
    for line in out.splitlines():
        if line.strip().startswith(f"{label} "):
            return line
    raise AssertionError(f"no '{label}' api_keys line in dump output:\n{out}")


def test_dump_flags_shell_only_key_not_in_dotenv(monkeypatch, capsys, tmp_path):
    from hermes_cli import dump
    from hermes_cli.config import get_hermes_home

    monkeypatch.setattr(dump, "get_project_root", lambda: tmp_path / "noproject")

    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    # .env has some OTHER key but NOT firecrawl.
    (home / ".env").write_text("OPENROUTER_API_KEY=sk-or-xxxx\n")
    # firecrawl is exported in the (test) shell only.
    monkeypatch.setenv("FIRECRAWL_API_KEY", "fc-shell-only")

    dump.run_dump(SimpleNamespace(show_keys=False))

    line = _api_key_line(capsys.readouterr().out, "firecrawl")
    assert "set" in line
    assert "shell only" in line
    assert ".env" in line


def test_dump_leaves_unset_key_untouched(monkeypatch, capsys, tmp_path):
    from hermes_cli import dump
    from hermes_cli.config import get_hermes_home

    monkeypatch.setattr(dump, "get_project_root", lambda: tmp_path / "noproject")
    monkeypatch.delenv("KEENABLE_API_KEY", raising=False)
    monkeypatch.delenv("TAVILY_API_KEY", raising=False)

    home = get_hermes_home()
    home.mkdir(parents=True, exist_ok=True)
    (home / ".env").write_text("OPENROUTER_API_KEY=sk-or-xxxx\n")

    dump.run_dump(SimpleNamespace(show_keys=False))

    line = _api_key_line(capsys.readouterr().out, "keenable")
    assert "not set" in line
    assert "shell only" not in line


@pytest.mark.parametrize("in_dotenv", [False, True])
def test_tavily_pool_diagnostics_report_only_the_count(monkeypatch, capsys, tmp_path, in_dotenv):
    from hermes_cli import config_show, dump, status_auth

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    secret = "TAVILY_POOL_VALUE_MUST_STAY_PRIVATE"
    alias = "TAVILY_API_KEY_51"
    if in_dotenv:
        (tmp_path / ".env").write_text(f"{alias}={secret}\n")
    else:
        monkeypatch.setenv(alias, secret)

    dump_line = _api_key_line("\n".join(dump._api_key_lines(show_keys=True)), "tavily")
    assert "set (pool: 1 key)" in dump_line
    assert ("shell only" in dump_line) is not in_dotenv
    assert secret not in dump_line

    config_show.show_config()
    status_auth._render_api_keys(None)
    rows = [line for line in capsys.readouterr().out.splitlines() if "Tavily" in line]
    assert len(rows) == 2
    assert all("set (pool: 1 key)" in row and secret not in row for row in rows)
