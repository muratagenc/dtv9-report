"""Task-matched effort tiers (v4 improvement #6).

Why: a small one-file fix doesn't need 8 members and 3 rounds, while a big design/strategy decision
(like tradebot4 or dtv9) benefits from the full team. Spending effort proportional to task size saves
Claude credits and cuts turnaround time without weakening cross-company checks.

Tiers:
  * small  : 2-3 members (leader + red-team/fact-checker + 1 non-Claude critic when available), 1 round.
  * medium : 4-5 members (leader + red-team + test/fact + up to 2 non-Claude critics), 2 rounds.
  * full   : every active member, requested rounds (default: 100% v1/v2/v3 parity).
  * auto   : deterministic brief classifier -> small | medium | full, with logged reasoning.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field

from .runner import account_of

VALID_TIERS = ("small", "medium", "full", "auto")

_SMALL_RE = re.compile(
    r"\b(?:typo|rename|one-?line|small fix|minor fix|quick fix|tweak|docstring|comment|"
    r"bump version|single file|formatting|whitespace|lint fix|readme typo)\b", re.I)
_FULL_RE = re.compile(
    r"\b(?:architecture|redesign|rewrite|from scratch|whole project|full audit|strategy|"
    r"migration|multi-?module|security audit|security vulnerability|tradebot\d*|dtv\d+|"
    r"major upgrade|v[234]\b|overhaul|new system|build a new|refactor|concurrency|"
    r"race condition|deadlock|distributed|database schema|end-to-end|memory leak)\b", re.I)
_FENCE_RE = re.compile(r"(?ms)^```[^\n]*\n.*?^```[ \t]*$")
_FILE_REF_RE = re.compile(r"\b[\w./-]+\.(?:py|js|ts|tsx|go|rs|java|c|cpp|sh|md|json|yaml|yml|toml)\b")
_STEP_LIST_RE = re.compile(r"(?m)^\s*(?:\d+[.)]|[-*])\s+\S")


@dataclass(frozen=True)
class EffortPlan:
    requested: str
    tier: str                      # resolved: small | medium | full
    rounds: int
    members: list[str]
    dropped: list[str] = field(default_factory=list)
    reason: str = ""

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def classify_task(brief: str, *, build: bool = False) -> tuple[str, str]:
    """Deterministic heuristic mapping a brief to ('small'|'medium'|'full', reason)."""
    text = (brief or "").strip()
    prose = _FENCE_RE.sub("", text).strip() or text
    n = len(prose)
    full_hits = _FULL_RE.findall(prose)
    small_hits = _SMALL_RE.findall(prose)
    file_refs = set(_FILE_REF_RE.findall(prose))
    list_items = len(_STEP_LIST_RE.findall(prose))

    if full_hits or n >= 1500 or len(file_refs) >= 5 or list_items >= 6:
        why = (
            f"brief has high-scope keyword ({full_hits[0]})" if full_hits
            else f"broad scope ({len(file_refs)} files referenced)" if len(file_refs) >= 5
            else f"multi-part specification ({list_items} items)" if list_items >= 6
            else f"detailed brief ({n} chars >= 1500)"
        )
        return "full", why
    if small_hits and n < 500 and len(file_refs) <= 1 and list_items <= 2:
        return "small", f"short localized task ({n} chars, keyword '{small_hits[0]}')"
    if n < 240 and not build and len(file_refs) <= 1 and list_items <= 2:
        return "small", f"short question ({n} chars, talk-only)"
    return "medium", f"moderate scope ({n} chars)"


def _is_claude(name: str, a: dict) -> bool:
    return account_of(name, a) == "claude" or account_of(name, a).startswith("claude-")


def _pick_subset(cfg: dict, active: list[str], *, target: int, leader: str | None,
                 can_build_fn=None, need_build: bool = False,
                 quality_order: dict[str, float] | None = None) -> list[str]:
    """Select up to `target` members from `active`, always keeping the leader (and a builder if needed),
    prioritizing role diversity (red team, fact/test checker) and at least one non-Claude critic."""
    if len(active) <= target:
        return list(active)
    agents = cfg.get("agents") or {}
    chosen: list[str] = []

    def add(m: str | None) -> None:
        if m and m in active and m not in chosen and len(chosen) < target:
            chosen.append(m)

    # 1. Leader first (and a hands-on builder if building and leader can't build)
    add(leader)
    if need_build and can_build_fn and not any(can_build_fn(m) for m in chosen):
        builders = [m for m in active if can_build_fn(m)]
        if quality_order:
            builders.sort(key=lambda m: (-quality_order.get(m, 0.5), active.index(m)))
        if builders:
            add(builders[0])

    # 2. At least one non-Claude outside critic (keeps cross-company checking intact!)
    non_claude = [m for m in active if m not in chosen and not _is_claude(m, agents.get(m, {}))
                  and not agents.get(m, {}).get("background")]
    if quality_order:
        non_claude.sort(key=lambda m: (-quality_order.get(m, 0.5), active.index(m)))
    if non_claude:
        add(non_claude[0])

    # 3. Prioritize key specialized roles (RED TEAM, FACT/CHECKER, TEST-FIRST, RESEARCH)
    def role_priority(m: str) -> tuple[int, float, int]:
        role = (agents.get(m, {}).get("role") or "").upper()
        if "RED TEAM" in role:
            pr = 0
        elif "FACT" in role or "CHECKER" in role:
            pr = 1
        elif "TEST" in role:
            pr = 2
        elif "OUTSIDE CRITIC" in role:
            pr = 3
        elif "RESEARCH" in role or "DESIGN" in role:
            pr = 4
        else:
            pr = 5
        q = -(quality_order.get(m, 0.5) if quality_order else 0.5)
        return (pr, q, active.index(m))

    rest = [m for m in active if m not in chosen and not agents.get(m, {}).get("background")]
    rest.sort(key=role_priority)
    for m in rest:
        add(m)

    # Preserve original active ordering so round order is predictable
    chosen_set = set(chosen)
    return [m for m in active if m in chosen_set]


def select_effort(tier: str | None, brief: str, cfg: dict, active: list[str], *,
                  leader: str | None = None, requested_rounds: int = 1, rounds_explicit: bool = False,
                  build: bool = False, can_build_fn=None,
                  quality_order: dict[str, float] | None = None) -> EffortPlan:
    req = (tier or cfg.get("effort") or "full").strip().lower()
    if req not in VALID_TIERS:
        req = "full"
    if req == "auto":
        resolved, reason = classify_task(brief, build=build)
    else:
        resolved, reason = req, f"explicit --effort {req}"

    if resolved == "full":
        return EffortPlan(requested=req, tier="full", rounds=max(1, requested_rounds),
                          members=list(active), dropped=[], reason=reason)

    if resolved == "small":
        target_members = 3
        rounds = max(1, requested_rounds) if rounds_explicit else 1
    else:  # medium
        target_members = 5
        rounds = max(1, requested_rounds) if rounds_explicit else max(2, requested_rounds)

    kept = _pick_subset(cfg, active, target=target_members, leader=leader,
                        can_build_fn=can_build_fn, need_build=build, quality_order=quality_order)
    dropped = [m for m in active if m not in kept]
    return EffortPlan(requested=req, tier=resolved, rounds=rounds, members=kept, dropped=dropped, reason=reason)
