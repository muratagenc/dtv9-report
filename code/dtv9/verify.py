"""Closed-loop verification helpers (decisions.md D3-14): verdict parsing, the per-project fix-loop opt-out,
and the guard against a fix loop "passing" by editing the tests.

  * parse_verdict: only the LAST line-anchored `VERDICT: PASS|FAIL` in the verifier's own reply counts
    (a quoted "VERDICT: PASS" in the middle of a sentence does not). No verdict -> None (strict mode = FAIL).
  * opted_out: `<!-- dtv9: no-auto-fix -->` (or a bare `dtv9: no-auto-fix` line) in the project's OWN
    .debating.md, read IN FULL every time (never cut at house_rules_chars), outside fenced code blocks.
    If .debating.md exists but can't be read, fail closed: no automatic fixing.
  * test_edits: files under tests/ or test/, test_*.py, *_test.py, conftest.py that a fix loop modified or
    deleted (or a conftest.py it added). A loop that did so can't count as a pass unless --allow-test-edits.
    Applies to fix loops only: the first --build legitimately writes tests.
"""
from __future__ import annotations

import re
from pathlib import Path, PurePath

VERDICT_RE = re.compile(r"(?im)^[ \t>*_`#-]*VERDICT:\s*\**\s*(PASS|FAIL)\b")
OPT_OUT_RE = re.compile(r"(?i)^\s*(?:<!--\s*)?dtv9:\s*no-auto-fix(?:\s*-->)?\s*$")
FENCE_RE = re.compile(r"^\s*(```|~~~)")
OPT_OUT_MARKER = "<!-- dtv9: no-auto-fix -->"


def parse_verdict(text: str | None) -> str | None:
    found = VERDICT_RE.findall(text or "")
    return found[-1].upper() if found else None


def opted_out(project: Path | None) -> tuple[bool, str]:
    """(True, why) if automatic fix loops must not run in this project."""
    if project is None:
        return False, ""
    f = Path(project) / ".debating.md"
    if not f.exists():
        return False, ""
    try:
        text = f.read_text(errors="replace")
    except OSError as e:
        return True, f"{f} could not be read ({e}); failing closed: no automatic fix loop"
    fenced = False
    for line in text.splitlines():
        if FENCE_RE.match(line):
            fenced = not fenced
            continue
        if not fenced and OPT_OUT_RE.match(line):
            return True, f"{f.name} contains {OPT_OUT_MARKER}: this project opted out of automatic fix loops"
    return False, ""


def is_test_file(rel: str) -> bool:
    p = PurePath(rel)
    return (bool(p.parts) and p.parts[0] in ("tests", "test")) or p.name.startswith("test_") \
        or p.name.endswith("_test.py") or p.name == "conftest.py"


def test_edits(before: dict, after: dict) -> list[str]:
    """Test files a fix loop modified, deleted, or (conftest.py only) added. Inputs: Room.file_state() dicts."""
    out = []
    for k in sorted(set(before) | set(after)):
        if not is_test_file(k):
            continue
        if k in before and k not in after:
            out.append(f"deleted {k}")
        elif k in before and before[k] != after[k]:
            out.append(f"modified {k}")
        elif k not in before and PurePath(k).name == "conftest.py":
            out.append(f"added {k}")
    return out


def fix_prompt(loop: int, max_loops: int, test_out: str | None, review: str | None) -> str:
    parts = [f"FIX LOOP {loop}/{max_loops}: the previous build did not pass. Fix the cause; do not weaken, skip or "
             "delete tests to make them pass (a fix loop that edits test files does not count as a pass)."]
    if test_out:
        parts.append("Test output (tail):\n```\n" + test_out[-6000:] + "\n```")
    if review:
        parts.append("Independent reviewer's findings:\n" + review[-6000:])
    return "\n\n".join(parts)
