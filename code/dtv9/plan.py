"""Typed Plan (design 1 §4, build step b1). Lives BESIDE `Room.last_plan` (the consensus text), never replaces it:
`--json consensus`, cli.py and the build/fix prompts keep reading the string.

b1 defined the shape and its sidecar round-trip (`state.json` key "plan"). b8 fills it from the consensus
(`parse_plan`) and adds the stall / budget re-plan rules (`record_result`, `replan_reason`, `apply_replan`). Rule 2: dtv9-specific (rounds, fix loops, call budget) ->
not sharedlib for now; a generic "step plan + stall counter" could move there later.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

STATUSES = ("open", "done", "failed")
STALL_LIMIT = 2          # a step that fails this many times in a row triggers a re-plan (design 1 §4)
BUDGET_FRACTION = 0.7    # calls_used >= 0.7 * call_budget triggers a re-plan; call_budget <= 0 = budget rule off
REPLAN_CAP = 1           # b8 brief: "re-plans once then stops" (design 1 said 2; see decisions.md D-b8-1)


def _int(v, default: int = 0) -> int:
    if isinstance(v, bool) or v is None:
        return default
    try:
        return int(v)
    except (TypeError, ValueError, OverflowError):
        return default


def _str(v, default: str = "") -> str:
    return v if isinstance(v, str) else default


@dataclass
class PlanStep:
    id: str
    text: str
    owner: str | None = None
    success_check: str = ""
    status: str = "open"
    stall_count: int = 0

    @classmethod
    def from_dict(cls, d) -> "PlanStep | None":
        if not isinstance(d, dict) or not isinstance(d.get("text"), str):
            return None
        status = d.get("status")
        owner = d.get("owner")
        return cls(id=str(d.get("id") or ""), text=d["text"],
                   owner=owner if isinstance(owner, str) else None,
                   success_check=_str(d.get("success_check")),
                   status=status if status in STATUSES else "open",
                   stall_count=max(0, _int(d.get("stall_count"))))


@dataclass
class Plan:
    steps: list[PlanStep] = field(default_factory=list)
    call_budget: int = 0
    calls_used: int = 0
    rounds_used: int = 0
    replan_count: int = 0

    def to_dict(self) -> dict:
        """JSON-safe dict. ALWAYS use this in snapshot(): StateStore.save uses default=str, which would silently
        store a dataclass as its repr text."""
        return asdict(self)

    @classmethod
    def from_dict(cls, d) -> "Plan | None":
        """None for anything that is not a dict (old sidecar, hand-edited garbage); unknown keys ignored."""
        if not isinstance(d, dict):
            return None
        raw = d.get("steps") if isinstance(d.get("steps"), list) else []
        steps = [s for s in (PlanStep.from_dict(x) for x in raw) if s]
        return cls(steps=steps, call_budget=_int(d.get("call_budget")), calls_used=_int(d.get("calls_used")),
                   rounds_used=_int(d.get("rounds_used")), replan_count=_int(d.get("replan_count")))

    # ---- b8: progress + re-plan rules. They never touch --rounds / --max-fix-loops / effort caps. ----
    def current_step(self) -> PlanStep:
        """First open step; a plan with no parsed steps gets one implicit step so stalls still count."""
        for st in self.steps:
            if st.status == "open":
                return st
        if not self.steps or all(st.status == "done" for st in self.steps):
            self.steps.append(PlanStep(id=f"s{len(self.steps) + 1}", text="(fix the failing build/tests/review)"))
        return next((st for st in self.steps if st.status == "open"), self.steps[-1])

    def record_result(self, ok: bool) -> PlanStep:
        st = self.current_step()
        if ok:
            st.status, st.stall_count = "done", 0
        else:
            st.stall_count += 1
        return st

    def replan_reason(self) -> str | None:
        st = next((s for s in self.steps if s.status == "open" and s.stall_count >= STALL_LIMIT), None)
        if st:
            return f"step {st.id or '?'} failed {st.stall_count} times"
        if self.call_budget > 0 and self.calls_used >= BUDGET_FRACTION * self.call_budget:
            return f"{self.calls_used}/{self.call_budget} calls used (>= {int(BUDGET_FRACTION * 100)}%)"
        return None

    def can_replan(self) -> bool:
        return self.replan_count < REPLAN_CAP

    def apply_replan(self, new: "Plan | None") -> None:
        """Swap in the new steps (or keep the old ones with stalls reset), keep the counters, count the re-plan."""
        if new is not None and new.steps:
            self.steps = new.steps
        for st in self.steps:
            st.stall_count = 0
            if st.status == "failed":
                st.status = "open"
        self.replan_count += 1


_PLAN_HEAD = re.compile(r"^\s*(?:#+\s*)?(?:\d+\.\s*)?\**\s*Plan\b", re.I)
_NEXT_HEAD = re.compile(r"^\s*(?:#+\s*\S|(?:\d+\.\s*)?\**\s*(?:Risks|Questions|Disputed|Established|Done so far)\b)",
                        re.I)        # the next consensus section (room.consensus() prompt order) ends the plan
_ITEM = re.compile(r"^\s*(?:\d+[.)]|[-*])\s+(.*\S)")


def parse_plan(text: str | None, keep: "Plan | None" = None) -> Plan:
    """Typed plan from the consensus text's **Plan** section (numbered / bulleted items). Counters (calls, rounds,
    re-plans, budget) are carried over from `keep` so a new consensus never resets them."""
    steps, inside = [], False
    for line in (text or "").splitlines():
        if not inside:
            inside = bool(_PLAN_HEAD.match(line))
            continue
        if _NEXT_HEAD.match(line):
            break
        m = _ITEM.match(line)
        if m and len(steps) < 30:
            steps.append(PlanStep(id=f"s{len(steps) + 1}", text=m.group(1)[:500]))
    k = keep or Plan()
    return Plan(steps=steps, call_budget=k.call_budget, calls_used=k.calls_used, rounds_used=k.rounds_used,
                replan_count=k.replan_count)
