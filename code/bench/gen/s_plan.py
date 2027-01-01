"""S4 Planning generator (kind `plan_check`): constrained plan synthesis (design v2; claim narrowed, no replan step).

Jobs with integer durations, dependencies, each job allowed on a subset of machines (a machine runs one job at a
time), release times, and a few deadlines. The engine writes plan.json {job: {"machine": m, "start": t}}. The
hidden checker accepts a plan only if every constraint holds AND makespan <= optimum + slack. The optimum is found
here by exact branch-and-bound over dispatch orders (semi-active schedules contain an optimum for this problem).
"""
from __future__ import annotations

import json
from pathlib import Path

import sys as _sys
_sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from dtv9.skills import plan_check  # noqa: E402
from common import ANSWER_NOTE, rng, write_item


def gen(seed: int, level: int):
    r = rng("plan", seed)
    n = [5, 6, 7, 8][level - 1]
    machines = ["M1", "M2", "M3"][: 2 if level <= 1 else 3]
    jobs = [f"J{i + 1}" for i in range(n)]
    while True:
        dur = {j: r.randint(2, 9) for j in jobs}
        allowed = {j: sorted(r.sample(machines, r.randint(1, len(machines)))) for j in jobs}
        deps = {j: sorted(r.sample(jobs[:i], min(i, r.randint(0, 2)))) if i else [] for i, j in enumerate(jobs)}
        release = {j: (r.randint(0, 6) if r.random() < 0.4 else 0) for j in jobs}
        opt, sched = solve(jobs, dur, allowed, deps, release, {})
        if opt is None:
            continue
        deadlines = {}
        for j in r.sample(jobs, 1 + level // 2):           # deadlines that the optimum meets, some tight
            deadlines[j] = sched[j][1] + dur[j] + r.randint(0, 2)
        opt2, sched2 = solve(jobs, dur, allowed, deps, release, deadlines)
        if opt2 is not None:
            break
    slack = 1 if level <= 2 else 0
    prob = {"jobs": {j: {"duration": dur[j], "machines": allowed[j], "after": deps[j], "release": release[j],
                         **({"deadline": deadlines[j]} if j in deadlines else {})} for j in jobs},
            "machines": machines, "optimum": opt2, "slack": slack}
    lines = []
    for j in jobs:
        p = prob["jobs"][j]
        bits = [f"duration {p['duration']}", f"machines {'/'.join(p['machines'])}"]
        if p["after"]:
            bits.append(f"starts only after {', '.join(p['after'])} finished")
        if p["release"]:
            bits.append(f"cannot start before t={p['release']}")
        if "deadline" in p:
            bits.append(f"must finish by t={p['deadline']}")
        lines.append(f"- {j}: " + "; ".join(bits))
    text = ("Schedule every job exactly once. Time is in whole units starting at t=0. A machine runs one job at a "
            "time; a job runs without pause on ONE of its allowed machines.\n\n" + "\n".join(lines)
            + f"\n\nGoal: a valid schedule whose makespan (time the last job finishes) is at most {opt2 + slack}.")
    brief = ("Read jobs.md and write plan.json = {\"J1\": {\"machine\": \"M1\", \"start\": 0}, ...} with one entry "
             "per job. Plan first, check every constraint yourself, then write the final plan. "
             + ANSWER_NOTE.replace("answer.json", "plan.json"))
    return {"files": {"jobs.md": text}, "hidden": {"problem.json": json.dumps(prob, indent=1)},
            "gold": {"optimum": opt2, "limit": opt2 + slack}, "brief": brief, "title": "Job schedule"}


def solve(jobs, dur, allowed, deps, release, deadlines):
    """Exact minimum makespan by DFS over dispatch choices (job, machine) at the earliest feasible start."""
    best = [None, None]
    lb_total = sum(dur.values())

    def dfs(done, mfree, fin, sched, cur):
        if best[0] is not None and cur >= best[0]:
            return
        if len(done) == len(jobs):
            best[0], best[1] = cur, dict(sched)
            return
        rem = [j for j in jobs if j not in done and all(d in done for d in deps[j])]
        left = lb_total - sum(dur[j] for j in done)
        if best[0] is not None and max(cur, min(mfree.values()) + left // len(mfree)) >= best[0]:
            return
        for j in rem:
            for m in allowed[j]:
                st = max(mfree[m], release[j], max((fin[d] for d in deps[j]), default=0))
                end = st + dur[j]
                if j in deadlines and end > deadlines[j]:
                    continue
                old = mfree[m]
                mfree[m], fin[j], sched[j] = end, end, (m, st)
                done.add(j)
                dfs(done, mfree, fin, sched, max(cur, end))
                done.discard(j)
                mfree[m] = old
                del fin[j], sched[j]
    dfs(set(), {m: 0 for m in sorted({m for a in allowed.values() for m in a})}, {}, {}, 0)
    return best[0], best[1]


def check(*a):
    return plan_check(*a)

def build(out: Path, seeds: list[int], level: int, prefix: str) -> list[str]:
    ids = []
    for s in seeds:
        it = gen(s, level)
        iid = f"{prefix}-{s:04d}"
        write_item(out, iid, title=it["title"], brief=it["brief"], kind="plan_check", files=it["files"],
                   gold=it["gold"], hidden=it["hidden"], extra={"family": "plan", "seed": s, "level": level})
        ids.append(iid)
    return ids
