"""b7 (design2 §1b + A3, §1c): adaptive skip / early stop and `--effort auto` escalation. Pure decisions.

§1b is opt-in (`adaptive: False`). With it off, the dtv4 `--early-stop` flag behaves exactly as before
(drop-in rule); with it on, a stop needs every guard below on top of the leader's CONVERGED: YES.

A3 (binding): skip and early stop need a check that actually RAN in the round being judged
(`room.findings_round == k`, set only after a fact-check reply was parsed). fact_check off, a failed checker or
an empty check -> no skip, no stop. Agreement in prose is never evidence.
"""
from __future__ import annotations

import re

from . import evidence

DISSENT_RE = re.compile(r"(?im)\b(?:DISSENT|I\s+disagree|CONVERGED:\s*NO)\b")
CONVERGED_RE = re.compile(r"(?im)^\s*\**\s*CONVERGED:\s*YES\b")
_OPEN = ("OPEN", "DISPUTED")


def check_ran(room, k: int) -> bool:
    """A3: the fact-check of round k parsed AND the resolver touched >= 1 claim in round k."""
    return room.findings_round == k and any(r.get("checked_round") == k for r in room.findings)


def _replies(room, k: int) -> list[dict]:
    return [e for e in room.transcript if e.get("round") == k and not e.get("human") and e.get("kind") == "msg"
            and e.get("speaker") in room.agents]


def dissenters(room, k: int) -> set[str]:
    return {e["speaker"] for e in _replies(room, k) if DISSENT_RE.search(e.get("text") or "")}


def open_rows(room) -> list[dict]:
    return [r for r in room.findings if r.get("status") in _OPEN]


def new_rows(room, k: int, by: str | None = None) -> list[dict]:
    """Rows first raised in round k that are not settled VERIFIED (a REFUTED new finding still counts)."""
    return [r for r in room.findings if r.get("round") == k and r.get("status") != "VERIFIED"
            and (by is None or r.get("raised_by") == by)]


def refuted_now(room, k: int) -> list[dict]:
    return [r for r in room.findings if r.get("status") == "REFUTED" and r.get("checked_round") == k]


def should_stop(room, k: int, *, leader: str | None) -> tuple[bool, str]:
    """§1b early stop after round k. All must hold, else (False, why)."""
    if k < 2:
        return False, "round 1 never stops"
    if not check_ran(room, k):
        return False, "A3: no check ran this round"
    lead_txt = next((e.get("text") or "" for e in reversed(_replies(room, k)) if e.get("speaker") == leader), "")
    if not CONVERGED_RE.search(lead_txt):
        return False, "leader did not write CONVERGED: YES"
    if dissenters(room, k):
        return False, f"dissent: {', '.join(sorted(dissenters(room, k)))}"
    if open_rows(room):
        return False, f"{len(open_rows(room))} open finding(s)"
    if refuted_now(room, k):
        return False, "a claim was REFUTED this round"
    if new_rows(room, k) or new_rows(room, k - 1):
        return False, "new finding in the last 2 rounds"
    outside = {e["speaker"] for e in _replies(room, k) if not room.is_local(e["speaker"])}
    if len(outside) < 2:
        return False, "fewer than 2 non-local members spoke"
    return True, "all §1b guards hold"


def skip_plan(room, k: int, names: list[str], *, leader: str | None) -> dict[str, str]:
    """Members that may sit out round k+1, -> {name: reason}. Empty unless every §1b skip guard holds."""
    if k < 1 or not check_ran(room, k) or open_rows(room) or refuted_now(room, k):
        return {}
    spoke = {e["speaker"] for e in _replies(room, k)}
    dis = dissenters(room, k)
    out: dict[str, str] = {}
    for n in names:
        if n == leader or n not in spoke or n in dis or new_rows(room, k, by=n):
            continue
        rest = [m for m in names if m != n and m not in out and not room.is_local(m)]
        if not rest:                     # at least one other non-local member still speaks
            continue
        out[n] = f"adaptive: no new finding and no dissent from {n} in round {k}; check ran"
    # never everyone: keep at least one non-local critic besides the leader if there was one
    critics = [n for n in names if n != leader and not room.is_local(n)]
    if critics and all(n in out for n in critics):
        out.pop(critics[0], None)
    return out


# -- §1c: deterministic escalate-to-full for `--effort auto` ------------------------------------------------------
def escalate_reasons(room, *, grounded_min: float) -> list[str]:
    """No AI call. Triggers: DISPUTED (two members disagree on a checkable claim) / REFUTED finding, verify FAIL,
    low audit grounded_ratio ([hypothesis] threshold, config `effort_escalate_grounded`)."""
    why = []
    st = {r.get("status") for r in room.findings}
    if "DISPUTED" in st:
        why.append("a finding is DISPUTED")
    if "REFUTED" in st:
        why.append("a claim was REFUTED")
    if str(room.outcomes.get("verdict") or "").upper() == "FAIL":
        why.append("verify FAIL")
    reps = evidence.audit_transcript(room.transcript, room.agents).values()
    total = sum(r.total_claims for r in reps)
    if total:
        ratio = sum(r.cited_claims for r in reps) / total
        if ratio < grounded_min:
            why.append(f"grounded_ratio {ratio:.2f} < {grounded_min}")
    return why
