"""Behavior-contract tests for deterministic skill linting and targeted_slim gates."""

from __future__ import annotations

from pathlib import Path

from agent.curator_lint import (
    build_targeted_slim_prompt,
    check_slim_gate,
    lint_skill,
    pick_slim_target,
)


def _write_skill(root: Path, rel: str, body: str, *, scripts: dict[str, str] | None = None, refs: dict[str, str] | None = None) -> Path:
    d = root / rel
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(body, encoding="utf-8")
    for name, code in (scripts or {}).items():
        p = d / "scripts" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(code, encoding="utf-8")
    for name, text in (refs or {}).items():
        p = d / "references" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    return d


def test_pick_slim_target_prefers_hard_issues_and_skips_pinned_cron_and_healthy(tmp_path: Path):
    _write_skill(tmp_path, "small/ok", "---\nname: ok\ndescription: Small healthy skill\n---\nShort body.\n")
    _write_skill(tmp_path, "big/bloat", "---\nname: bloat\ndescription: Bloated skill\n---\n" + ("x" * 10_000))
    _write_skill(tmp_path, "ops/broken", "---\nname: broken\ndescription: Broken path\n---\nRun scripts/missing.sh\n")
    _write_skill(tmp_path, "ops/pinned", "---\nname: pinned\ndescription: Pinned broken\n---\nRun scripts/missing.sh\n")
    _write_skill(tmp_path, "ops/cronned", "---\nname: cronned\ndescription: Cron broken\n---\nRun scripts/missing.sh\n")

    target = pick_slim_target(tmp_path, pinned_names={"pinned"}, cron_names={"cronned"})
    assert target is not None
    assert target.name == "broken"
    assert target.dead_rel == ("scripts/missing.sh",)

    target2 = pick_slim_target(tmp_path, skip_names={"broken"}, pinned_names={"pinned"}, cron_names={"cronned"})
    assert target2 is not None
    assert target2.name == "bloat"
    assert target2.tier == "M"


def test_check_slim_gate_rejects_dropped_scripts_new_dead_links_and_syntax_errors(tmp_path: Path):
    d = _write_skill(
        tmp_path,
        "media/demo",
        "---\nname: demo\ndescription: Demo skill\n---\n" + ("a" * 9_000),
        scripts={"helper.py": "print('ok')\n"},
    )
    before = lint_skill(d, tmp_path)

    # Dropping a script must fail the gate.
    (d / "scripts" / "helper.py").unlink()
    after_drop = lint_skill(d, tmp_path)
    ok, reasons = check_slim_gate(before, after_drop)
    assert not ok
    assert any("dropped scripts" in r for r in reasons)

    # Restoring the script and introducing a dead relative link + syntax error must fail.
    (d / "scripts" / "helper.py").write_text("def broken(:\n", encoding="utf-8")
    (d / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill\n---\nSee references/gone.md\n", encoding="utf-8")
    after_bad = lint_skill(d, tmp_path)
    ok2, reasons2 = check_slim_gate(before, after_bad)
    assert not ok2
    assert any("new dead_rel" in r for r in reasons2)
    assert any("new syntax_errors" in r for r in reasons2)

    # Valid relocation with script preserved and details moved to references/ must pass.
    (d / "scripts" / "helper.py").write_text("print('ok')\n", encoding="utf-8")
    (d / "references").mkdir(exist_ok=True)
    (d / "references" / "details.md").write_text("a" * 8_500 + "\n", encoding="utf-8")
    (d / "SKILL.md").write_text("---\nname: demo\ndescription: Demo skill\n---\nSee references/details.md\n", encoding="utf-8")
    after_ok = lint_skill(d, tmp_path)
    ok3, reasons3 = check_slim_gate(before, after_ok)
    assert ok3, reasons3
    assert "demo" in build_targeted_slim_prompt(before)


def test_check_slim_gate_rejects_silent_content_and_flag_loss(tmp_path: Path):
    body = "---\nname: tool\ndescription: CLI tool\n---\n" + "Run --alpha --beta --gamma --delta.\n" + ("x" * 9_000)
    d = _write_skill(tmp_path, "dev/tool", body)
    before = lint_skill(d, tmp_path)

    # Deleting bulk text + flags instead of relocating to references/ must fail.
    (d / "SKILL.md").write_text("---\nname: tool\ndescription: CLI tool\n---\nShort summary.\n", encoding="utf-8")
    after_deleted = lint_skill(d, tmp_path)
    ok, reasons = check_slim_gate(before, after_deleted)
    assert not ok
    assert any("possible content loss" in r for r in reasons)
    assert any("lost CLI flags" in r for r in reasons)

    # Relocating the bulk text + flags into references/ keeps total >= 85% and all flags -> passes.
    (d / "references").mkdir(exist_ok=True)
    (d / "references" / "cli.md").write_text("Run --alpha --beta --gamma --delta.\n" + ("x" * 8_500), encoding="utf-8")
    (d / "SKILL.md").write_text("---\nname: tool\ndescription: CLI tool\n---\nSee references/cli.md\n", encoding="utf-8")
    after_moved = lint_skill(d, tmp_path)
    ok2, reasons2 = check_slim_gate(before, after_moved)
    assert ok2, reasons2


def test_lint_skill_allows_repo_relative_path_when_repo_root_given(tmp_path: Path):
    skills_root = tmp_path / "skills"
    repo_root = tmp_path / "repo"
    (repo_root / "scripts").mkdir(parents=True)
    (repo_root / "scripts" / "run_tests.sh").write_text("#!/bin/sh\n", encoding="utf-8")
    d = _write_skill(skills_root, "dev/fork", "---\nname: fork\ndescription: Fork skill\n---\nRun scripts/run_tests.sh\n")

    assert lint_skill(d, skills_root, repo_root=repo_root).dead_rel == ()
    assert lint_skill(d, skills_root).dead_rel == ("scripts/run_tests.sh",)
