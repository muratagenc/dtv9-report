"""Read-only summary of session logs (no AI calls, no reply bodies printed). Same text format as v1's metrics.py,
so it reads v1, dtv2 AND dtv9 logs.   dtv9 metrics [--home DIR] [--json] [log.md ...]
(default: every log in <dtv9 home>/sessions)

New in v3 (decisions.md D3-15): `--json` adds per-session phase durations (seconds summed per heading kind:
msg/consensus/build/verify/failed...), round efficiency (blind-round wall time, late members), the .md size and
reply bytes, and - for dtv9 sessions with a .state.json sidecar - prompt/output bytes per member (useful under the
Starlink data cap). The default text output is unchanged.

Note: v3's limits.PERMANENT_RE no longer counts "no such file or directory" as permanent, so for old v1 logs
`failures by cause` may show a few fewer "permanent" (and more "other") than dtv2 metrics did.

Per member: turns, failed, interrupted, median / p90 seconds. Per session: turns, failures, slowest turn.
New in v2: failures are split by cause (limit / slow link / permanent / other) from the log bodies.
"""
from __future__ import annotations

import json
import re
import statistics
import sys
from pathlib import Path

from .limits import is_limit_error, is_permanent_error, slow_link_error

HEAD = re.compile(r"^### (\S+) — .*?\[([a-z0-9_-]+)\] — (\S+)(?: \(([0-9.]+)s\))?\s*$")
ANY_HEAD = re.compile(r"^### ")
ROUND = re.compile(r"^round (\d+): blind wall ([0-9.]+)s, late=\[(.*)\]\s*$")
NON_MEMBER_KINDS = {"system", "test", "undo", "limit", "round"}
NON_MEMBERS = {"system", "Lead", "test-runner"}


def parse(text: str) -> list[dict]:
    out, cur = [], None
    for line in text.splitlines():
        m = HEAD.match(line)
        if m and m.group(1) not in NON_MEMBERS and m.group(2) not in NON_MEMBER_KINDS:
            cur = {"member": m.group(1), "kind": m.group(2), "ts": m.group(3),
                   "secs": float(m.group(4)) if m.group(4) else None, "body": []}
            out.append(cur)
        elif ANY_HEAD.match(line):
            cur = None
        elif cur is not None and cur["kind"] in ("failed", "interrupted") and len(cur["body"]) < 40:
            cur["body"].append(line)
    for t in out:
        t["cause"] = cause("\n".join(t.pop("body"))) if t["kind"] == "failed" else None
    return out


def cause(text: str) -> str:
    if is_limit_error(text):
        return "limit"
    if slow_link_error(text):
        return "slow-link"
    if is_permanent_error(text):
        return "permanent"
    return "other"


def p90(xs: list[float]) -> float:
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(0.9 * (len(xs) - 1))))]


def summarize(turns: list[dict]) -> dict:
    by: dict[str, dict] = {}
    for t in turns:
        d = by.setdefault(t["member"], {"turns": 0, "failed": 0, "interrupted": 0, "secs": []})
        d["turns"] += 1
        if t["kind"] in ("failed", "interrupted"):
            d[t["kind"]] += 1
        elif t["secs"] is not None:
            d["secs"].append(t["secs"])
    for d in by.values():
        s = d.pop("secs")
        d["timed"] = len(s)
        d["median"] = round(statistics.median(s), 1) if s else None
        d["p90"] = round(p90(s), 1) if s else None
    return by


def rounds(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        m = ROUND.match(line)
        if m:
            out.append({"round": int(m.group(1)), "wall": float(m.group(2)),
                        "late": [x.strip(" '\"") for x in m.group(3).split(",") if x.strip()]})
    return out


ALL_HEAD = re.compile(r"^### (\S+) — .*?\[([a-z0-9_-]+)\] — (\S+)(?: \(([0-9.]+)s\))?\s*$")


def phases(text: str) -> dict[str, float]:
    """Seconds per heading kind (every timed heading, members and system alike)."""
    out: dict[str, float] = {}
    for line in text.splitlines():
        m = ALL_HEAD.match(line)
        if m and m.group(4):
            out[m.group(2)] = round(out.get(m.group(2), 0.0) + float(m.group(4)), 1)
    return out


def reply_bytes(text: str) -> int:
    """Bytes of member reply bodies (msg/consensus/build/verify) in the log."""
    total, cur = 0, False
    for line in text.splitlines():
        m = HEAD.match(line)
        if m:
            cur = m.group(1) not in NON_MEMBERS and m.group(2) in ("msg", "consensus", "build", "verify")
        elif ANY_HEAD.match(line):
            cur = False
        elif cur:
            total += len(line.encode("utf-8")) + 1
    return total


def session_json(f: Path) -> dict:
    text = f.read_text(errors="replace")
    t = parse(text)
    timed = [x["secs"] for x in t if x["secs"] is not None and x["kind"] not in ("failed", "interrupted")]
    rs = rounds(text)
    d = {"session": f.name, "turns": len(t), "failed": sum(x["kind"] in ("failed", "interrupted") for x in t),
         "timed": len(timed), "max_s": max(timed) if timed else 0.0, "phase_seconds": phases(text),
         "rounds": rs, "md_bytes": f.stat().st_size, "reply_bytes": reply_bytes(text),
         "members": summarize(t)}
    side = f.with_name(f.stem + ".state.json")
    if side.is_file():
        try:
            st = json.loads(side.read_text())
            d["state"] = {"phase": st.get("phase"), "rounds_completed": st.get("round_no"),
                          "fix_loops": st.get("fix_loop_no"), "result": st.get("result"),
                          "bytes": st.get("stats") or {}}
        except (OSError, ValueError):
            d["state"] = None
    return d


def main(paths: list[str], sessions_dir: Path | None = None, as_json: bool = False) -> int:
    files = [Path(p) for p in paths] or (sorted(sessions_dir.glob("*.md")) if sessions_dir and sessions_dir.is_dir() else [])
    missing = [str(f) for f in files if not f.is_file()]
    if missing:
        print(f"metrics: file not found: {', '.join(missing)}", file=sys.stderr)
        return 1
    if as_json:
        sessions = [session_json(f) for f in files]
        allturns = [x for f in files for x in parse(f.read_text(errors="replace"))]
        agg_phase: dict[str, float] = {}
        for s_ in sessions:
            for k, v in s_["phase_seconds"].items():
                agg_phase[k] = round(agg_phase.get(k, 0.0) + v, 1)
        walls = [r["wall"] for s_ in sessions for r in s_["rounds"]]
        agg = {
            "sessions": len(sessions), "members": summarize(allturns), "phase_seconds": agg_phase,
            "md_bytes": sum(s_["md_bytes"] for s_ in sessions),
            "reply_bytes": sum(s_["reply_bytes"] for s_ in sessions),
            "blind_rounds": len(walls), "blind_wall_median": statistics.median(walls) if walls else None,
            "failures_by_cause": _causes(allturns),
        }
        if sessions_dir is not None and (sessions_dir.parent / "quality.jsonl").is_file():
            from . import quality
            agg["quality"] = quality.session_summary(sessions_dir.parent)
        print(json.dumps({"sessions": sessions, "aggregate": agg}, indent=1))
        return 0
    allturns, allrounds = [], []
    print(f"{'session':<22}{'turns':>6}{'failed':>7}{'timed':>6}{'max s':>8}")
    for f in files:
        text = f.read_text(errors="replace")
        t = parse(text)
        allrounds += rounds(text)
        allturns += t
        timed = [x["secs"] for x in t if x["secs"] is not None and x["kind"] not in ("failed", "interrupted")]
        nf = sum(x["kind"] in ("failed", "interrupted") for x in t)
        print(f"{f.name:<22}{len(t):>6}{nf:>7}{len(timed):>6}{(max(timed) if timed else 0):>8.1f}")
    print(f"\n{'member':<16}{'turns':>6}{'failed':>7}{'intr':>5}{'timed':>6}{'median s':>9}{'p90 s':>7}"
          "   (p90 marked * = just the maximum: 5 or fewer timed turns)")
    for name, d in sorted(summarize(allturns).items()):
        med = "-" if d["median"] is None else d["median"]
        p = "-" if d["p90"] is None else f"{d['p90']}{'*' if d['timed'] <= 5 else ''}"
        print(f"{name:<16}{d['turns']:>6}{d['failed']:>7}{d['interrupted']:>5}{d['timed']:>6}{med:>9}{p:>7}")
    causes = _causes(allturns)
    if causes:
        print("\nfailures by cause: " + ", ".join(f"{k} {v}" for k, v in sorted(causes.items())))
    if allrounds:
        w = sorted(r["wall"] for r in allrounds)
        nl = sum(bool(r["late"]) for r in allrounds)
        print(f"\nindependent rounds: {len(w)}, wall median {statistics.median(w):.1f}s, "
              f"range {w[0]:.1f}-{w[-1]:.1f}s, rounds with a late member: {nl}")
    else:
        print("\nindependent rounds: none logged")
    return 0


def _causes(turns: list[dict]) -> dict[str, int]:
    causes: dict[str, int] = {}
    for t in turns:
        if t.get("cause"):
            causes[t["cause"]] = causes.get(t["cause"], 0) + 1
    return causes
