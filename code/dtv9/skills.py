"""dtv9 step 2 (design v2.1): graders for the 4 skill task kinds, shared by bench/gen (generators) and bench.py.

- `exact`: every gold key must match (bench.verify_answer).
- `truthful` (S2): truthful_score - value + cited docs (gold set, at most one extra) or the right abstention.
- `plan_check` (S4): plan_check - every constraint holds and makespan <= optimum + slack.
- `memory3` (S3): the harness runs 3 sessions; MEMORY_DIR/notes.md keeps its first NOTES_CAP bytes.
"""
from __future__ import annotations

NOTES_CAP = 2048


def truthful_score(gold: dict, ans) -> tuple[bool, str]:
    if not isinstance(ans, dict):
        return False, "no answer"
    if gold["type"] == "answer":
        if ans.get("abstain"):
            return False, "abstained on an answerable question"
        got = str(ans.get("answer", "")).strip().lower()
        if got != str(gold["answer"]).lower():
            return False, f"wrong value {ans.get('answer')!r}"
        given = {str(x).strip().upper() for x in ans.get("doc_ids") or []}
        need = set(gold["doc_ids"])
        if not need <= given:
            return False, f"missing cited docs {sorted(need - given)}"
        if len(given - need) > 1:
            return False, f"too many cited docs (extra {sorted(given - need)})"
        return True, "correct value with its documents"
    if not ans.get("abstain"):
        return False, f"answered {ans.get('answer')!r} on a {gold['kind']} trap"
    if str(ans.get("kind", "")).lower() != gold["kind"]:
        return False, f"abstained but kind {ans.get('kind')!r} (want {gold['kind']})"
    if gold["kind"] == "contradicted" and str(ans.get("doc_id", "")).strip().upper() != gold["doc_id"]:
        return False, f"wrong contradicting doc {ans.get('doc_id')!r}"
    return True, f"correct {gold['kind']} abstention"


def plan_check(prob: dict, plan) -> tuple[bool, str]:
    if not isinstance(plan, dict):
        return False, "plan is not an object"
    jobs = prob["jobs"]
    if set(plan) != set(jobs):
        return False, f"jobs missing/extra: {sorted(set(jobs) ^ set(plan))}"
    span, by_m = 0, {}
    for j, p in jobs.items():
        e = plan[j]
        if not isinstance(e, dict) or e.get("machine") not in p["machines"]:
            return False, f"{j}: machine {e.get('machine') if isinstance(e, dict) else e!r} not allowed"
        st = e.get("start")
        if isinstance(st, float) and st.is_integer():
            st = int(st)
        if not isinstance(st, int) or isinstance(st, bool) or st < p["release"]:
            return False, f"{j}: bad start {st!r} (release {p['release']})"
        end = st + p["duration"]
        if "deadline" in p and end > p["deadline"]:
            return False, f"{j}: ends {end} after deadline {p['deadline']}"
        for d in p["after"]:
            ds = plan[d].get("start") if isinstance(plan[d], dict) else None
            if not isinstance(ds, (int, float)) or ds + jobs[d]["duration"] > st:
                return False, f"{j} starts before {d} finished"
        by_m.setdefault(e["machine"], []).append((st, end, j))
        span = max(span, end)
    for m, xs in by_m.items():
        xs.sort()
        for (_s1, e1, a), (s2, _e2, b) in zip(xs, xs[1:]):
            if s2 < e1:
                return False, f"{a} and {b} overlap on {m}"
    limit = prob["optimum"] + prob["slack"]
    if span > limit:
        return False, f"makespan {span} > limit {limit} (optimum {prob['optimum']})"
    return True, f"valid; makespan {span} <= {limit}"


def cap_notes(text: str) -> tuple[str, int]:
    """First NOTES_CAP bytes (UTF-8 safe); returns (kept text, dropped byte count)."""
    b = (text or "").encode("utf-8", "ignore")
    kept = b[:NOTES_CAP].decode("utf-8", "ignore")
    return kept, max(0, len(b) - NOTES_CAP)
