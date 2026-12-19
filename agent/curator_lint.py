"""Deterministic skill linter, target picker, and post-slim regression gate.

Used by ``agent.curator`` in ``targeted_slim`` mode so Curator picks one
bloated or broken skill at a time (instead of blind whole-library umbrella
merging) and rolls back the snapshot if a pass drops scripts or introduces
new dead paths or syntax errors.
"""

from __future__ import annotations

import ast
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

L_TOTAL_CHARS = 200_000
L_REF_COUNT = 25
M_SKILL_CHARS = 8_000
M_TOTAL_CHARS = 50_000
M_REF_COUNT = 10

_ABS_PATH_RE = re.compile(
    r"(?:~|/home/[A-Za-z0-9._-]+)/\.hermes/(?:profiles/[A-Za-z0-9_-]+/)?(?:skills|scripts)/[^\s`'\"\)\],;>]+"
)
_REL_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_./:-])(?:references|scripts|templates|assets)/[A-Za-z0-9_./-]+\.(?:md|txt|sh|py|js|mjs|ts|ps1|yaml|yml|json)"
)
_PLACEHOLDER_TOKENS = ("*", "<", ">", "...", "{", "}", "$", "XXXX")
_CLUTTER_NAMES = ("__pycache__", ".omx")
_TEXT_SUFFIXES = (".md", ".txt")
_CODE_SUFFIXES = (".sh", ".py", ".js", ".mjs", ".ts", ".ps1")
_CLI_FLAG_RE = re.compile(r"--[a-z][a-z0-9-]+")


@dataclass(frozen=True)
class SkillLintResult:
    """Deterministic health snapshot for one skill directory."""

    skill_dir: Path
    rel_name: str
    name: str
    tier: Literal["S", "M", "L"]
    skill_chars: int
    ref_count: int
    ref_chars: int
    total_chars: int
    script_files: tuple[str, ...]
    dead_abs: tuple[str, ...]
    dead_rel: tuple[str, ...]
    syntax_errors: tuple[str, ...]
    clutter: tuple[str, ...]
    cli_flags: frozenset[str] = frozenset()

    @property
    def hard_issue_count(self) -> int:
        return len(self.dead_abs) + len(self.dead_rel) + len(self.syntax_errors)

    @property
    def needs_slim(self) -> bool:
        return self.hard_issue_count > 0 or self.tier == "L" or self.skill_chars > M_SKILL_CHARS

    @property
    def priority_score(self) -> int:
        # Hard breakages outrank bloat; L-tier outranks M-tier SKILL.md bloat.
        tier_bonus = {"L": 100, "M": 30, "S": 0}[self.tier]
        return self.hard_issue_count * 1000 + tier_bonus + (self.skill_chars // 1000)


def _skill_name(skill_text: str, fallback: str) -> str:
    if not skill_text.startswith("---\n"):
        return fallback
    end = skill_text.find("\n---", 4)
    if end == -1:
        return fallback
    for line in skill_text[4:end].splitlines():
        if line.startswith("name:"):
            val = line.split(":", 1)[1].strip().strip("\"'")
            if val:
                return val
    return fallback


def _classify(skill_chars: int, total_chars: int, ref_count: int) -> Literal["S", "M", "L"]:
    if total_chars > L_TOTAL_CHARS or ref_count > L_REF_COUNT:
        return "L"
    if skill_chars > M_SKILL_CHARS or total_chars >= M_TOTAL_CHARS or ref_count >= M_REF_COUNT:
        return "M"
    return "S"


def _is_placeholder(path_str: str) -> bool:
    return any(tok in path_str for tok in _PLACEHOLDER_TOKENS)


def _find_clutter(skill_dir: Path) -> tuple[str, ...]:
    hits: list[str] = []
    for p in skill_dir.rglob("*"):
        rel = p.relative_to(skill_dir)
        if p.name in _CLUTTER_NAMES or p.name.startswith("poc-"):
            hits.append(str(rel))
            continue
        if any(part in _CLUTTER_NAMES or part.startswith("poc-") for part in rel.parts[:-1]):
            continue
        if p.is_file() and (".bak" in p.name or p.suffix == ".pyc"):
            hits.append(str(rel))
    return tuple(sorted(hits))


def _scan_scripts(skill_dir: Path) -> tuple[tuple[str, ...], tuple[str, ...]]:
    scripts_dir = skill_dir / "scripts"
    if not scripts_dir.exists():
        return (), ()
    files = sorted(
        p for p in scripts_dir.rglob("*")
        if p.is_file() and "__pycache__" not in p.parts and ".bak" not in p.name and p.suffix != ".pyc"
    )
    rel_files: list[str] = []
    errors: list[str] = []
    for f in files:
        rel = str(f.relative_to(skill_dir))
        rel_files.append(rel)
        if f.suffix == ".sh":
            proc = subprocess.run(["bash", "-n", str(f)], capture_output=True, text=True, check=False, timeout=10)
            if proc.returncode != 0:
                msg = (proc.stderr or proc.stdout).strip().splitlines()
                errors.append(f"{rel}: {msg[0] if msg else 'syntax error'}")
        elif f.suffix == ".py":
            try:
                ast.parse(f.read_text(encoding="utf-8", errors="ignore"), filename=rel)
            except SyntaxError as exc:
                errors.append(f"{rel}:{exc.lineno}: {exc.msg}")
    return tuple(rel_files), tuple(errors)


def lint_skill(skill_dir: Path, skills_root: Path, *, repo_root: Optional[Path] = None) -> SkillLintResult:
    """Lint one skill directory without mutating anything."""
    skill_md = skill_dir / "SKILL.md"
    skill_txt = skill_md.read_text(encoding="utf-8", errors="ignore") if skill_md.exists() else ""
    rel_name = str(skill_dir.relative_to(skills_root))
    name = _skill_name(skill_txt, skill_dir.name)

    refs_dir = skill_dir / "references"
    ref_files = (
        sorted(p for p in refs_dir.rglob("*") if p.is_file() and p.suffix in _TEXT_SUFFIXES and ".bak" not in p.name)
        if refs_dir.exists() else []
    )
    ref_texts = {p: p.read_text(encoding="utf-8", errors="ignore") for p in ref_files}
    skill_chars = len(skill_txt)
    ref_chars = sum(len(t) for t in ref_texts.values())
    total_chars = skill_chars + ref_chars

    dead_abs: set[str] = set()
    dead_rel: set[str] = set()
    for raw in _ABS_PATH_RE.findall(skill_txt):
        cleaned = raw.rstrip(".,;:)")
        if _is_placeholder(cleaned) or cleaned.endswith("/"):
            continue
        if not Path(os.path.expanduser(cleaned)).exists():
            dead_abs.add(cleaned)
    for raw in _REL_PATH_RE.findall(skill_txt):
        cleaned = raw.rstrip(".,;:)")
        if _is_placeholder(cleaned) or (skill_dir / cleaned).exists():
            continue
        if repo_root is not None and (repo_root / cleaned).exists():
            continue
        dead_rel.add(cleaned)
    for rp, rtxt in ref_texts.items():
        for raw in _ABS_PATH_RE.findall(rtxt):
            cleaned = raw.rstrip(".,;:)")
            if _is_placeholder(cleaned) or not cleaned.endswith(_CODE_SUFFIXES):
                continue
            if not Path(os.path.expanduser(cleaned)).exists():
                dead_abs.add(f"{rp.relative_to(skill_dir)} -> {cleaned}")

    script_files, syntax_errors = _scan_scripts(skill_dir)
    all_flags = frozenset(_CLI_FLAG_RE.findall(skill_txt + "\n" + "\n".join(ref_texts.values())))
    return SkillLintResult(
        skill_dir=skill_dir,
        rel_name=rel_name,
        name=name,
        tier=_classify(skill_chars, total_chars, len(ref_files)),
        skill_chars=skill_chars,
        ref_count=len(ref_files),
        ref_chars=ref_chars,
        total_chars=total_chars,
        script_files=script_files,
        dead_abs=tuple(sorted(dead_abs)),
        dead_rel=tuple(sorted(dead_rel)),
        syntax_errors=syntax_errors,
        clutter=_find_clutter(skill_dir),
        cli_flags=all_flags,
    )


def pick_slim_target(
    skills_root: Path,
    *,
    skip_names: Optional[set[str]] = None,
    pinned_names: Optional[set[str]] = None,
    cron_names: Optional[set[str]] = None,
    repo_root: Optional[Path] = None,
) -> Optional[SkillLintResult]:
    """Return the single highest-priority skill needing targeted slimming or repair."""
    blocked = set(skip_names or ()) | set(pinned_names or ()) | set(cron_names or ())
    candidates: list[SkillLintResult] = []
    if not skills_root.exists():
        return None
    for skill_md in sorted(skills_root.rglob("SKILL.md")):
        rel = skill_md.relative_to(skills_root)
        if any(part.startswith(".") for part in rel.parts) or ".bak" in skill_md.name:
            continue
        res = lint_skill(skill_md.parent, skills_root, repo_root=repo_root)
        if res.name in blocked or res.rel_name in blocked:
            continue
        if res.needs_slim:
            candidates.append(res)
    if not candidates:
        return None
    candidates.sort(key=lambda r: (-r.priority_score, -r.total_chars, r.rel_name))
    return candidates[0]


def check_slim_gate(before: SkillLintResult, after: SkillLintResult) -> tuple[bool, list[str]]:
    """Deterministic post-run gate: reject dropped scripts, new breakages, or bloat."""
    reasons: list[str] = []
    dropped_scripts = sorted(set(before.script_files) - set(after.script_files))
    if dropped_scripts:
        reasons.append(f"dropped scripts: {', '.join(dropped_scripts)}")
    new_dead_abs = sorted(set(after.dead_abs) - set(before.dead_abs))
    if new_dead_abs:
        reasons.append(f"new dead_abs: {', '.join(new_dead_abs[:5])}")
    new_dead_rel = sorted(set(after.dead_rel) - set(before.dead_rel))
    if new_dead_rel:
        reasons.append(f"new dead_rel: {', '.join(new_dead_rel[:5])}")
    new_syntax = sorted(set(after.syntax_errors) - set(before.syntax_errors))
    if new_syntax:
        reasons.append(f"new syntax_errors: {', '.join(new_syntax[:3])}")
    if after.total_chars > int(before.total_chars * 1.05) and after.hard_issue_count >= before.hard_issue_count:
        reasons.append(f"total chars grew ({before.total_chars} -> {after.total_chars}) without fixing hard issues")
    # Catch silent content loss when SKILL.md shrinks sharply without relocating detail into references/.
    skill_drop = before.skill_chars - after.skill_chars
    if skill_drop >= 4_000 and after.total_chars < int(before.total_chars * 0.85):
        pct = (after.total_chars / before.total_chars * 100.0) if before.total_chars else 0.0
        reasons.append(
            f"possible content loss: SKILL.md shrank {skill_drop}ch while total shrank "
            f"{before.total_chars} -> {after.total_chars} ({pct:.0f}%)"
        )
    lost_flags = sorted(before.cli_flags - after.cli_flags)
    if skill_drop >= 2_000 and len(lost_flags) > 2:
        reasons.append(f"lost CLI flags: {', '.join(lost_flags[:8])}")
    return not reasons, reasons


def build_targeted_slim_prompt(target: SkillLintResult) -> str:
    """Focused single-skill slimming/repair prompt for Curator's ``targeted_slim`` mode."""
    issues: list[str] = []
    if target.dead_abs:
        issues.append(f"- dead absolute paths: {list(target.dead_abs)}")
    if target.dead_rel:
        issues.append(f"- dead relative paths: {list(target.dead_rel)}")
    if target.syntax_errors:
        issues.append(f"- script syntax errors: {list(target.syntax_errors)}")
    issue_block = "\n".join(issues) if issues else "- none (slimming pass only)"
    return (
        f"You are running a SINGLE-SKILL targeted slimming pass on `{target.name}` ({target.rel_name}).\n"
        f"Current metrics: tier={target.tier}, SKILL.md={target.skill_chars} chars, "
        f"refs={target.ref_count} ({target.ref_chars} chars), total={target.total_chars} chars, "
        f"scripts={len(target.script_files)}.\n"
        f"Detected issues:\n{issue_block}\n\n"
        "Rules (enforced by a post-run deterministic gate that rolls back violations):\n"
        f"1. Modify ONLY `{target.name}`. Do NOT touch, rename, or archive any other skill.\n"
        "2. Do NOT delete, rename, or drop any file under `scripts/`.\n"
        "3. Do NOT introduce any broken `references/...`, `scripts/...`, `templates/...`, or `~/.hermes/...` path.\n"
        "4. If `SKILL.md` is bloated (>8k chars), keep only crisp core instructions, routing pointers, and "
        "invariants in `SKILL.md`; RELOCATE verbose examples, long tables, setup guides, and historical notes into "
        "`references/<topic>.md` linked from `SKILL.md`, preserving every `--flag`, actionable command, path, and fact. "
        "Total chars across SKILL.md + references/ must stay >= 85% of the original — do NOT silently delete unique content.\n"
        "5. If `skill_manage` blocks writing a new `references/` file (security scanner, e.g. `curl ... | python` "
        "doc lines), rewrite piped examples to save to a temp file first, or stop and leave that section in "
        "`SKILL.md` — never delete content or loop retrying a blocked write.\n"
        "6. If `references/` has broken paths, fix them without losing real operational details.\n"
        "7. Report concisely what moved/shrunk, with before/after intent."
    )


__all__ = [
    "L_REF_COUNT",
    "L_TOTAL_CHARS",
    "M_REF_COUNT",
    "M_SKILL_CHARS",
    "M_TOTAL_CHARS",
    "SkillLintResult",
    "build_targeted_slim_prompt",
    "check_slim_gate",
    "lint_skill",
    "pick_slim_target",
]
