"""Quality & accuracy tracking across sessions (v4 improvement #3).

Why: v1-v3 measured speed and failures, not whether the team's advice and builds were actually right.
Now `<DTV9_HOME>/quality.jsonl` records:
  * first-try build pass rate (built + tests passed + verify PASS with 0 fix loops);
  * fix loops needed;
  * per-member evidence citation rate (from evidence.audit_transcript);
  * per-member verified vs refuted claims (from `--fact-check` AND manual `dtv9 quality grade`).

Over time `member_scores()` computes a smoothed reliability score per member so the leader can see each
member's track record (`--quality-weights`) and reviewer selection prefers higher-accuracy members.
"""
from __future__ import annotations

import datetime as dt
import fcntl
import json
import time
import sys
from pathlib import Path

FILENAME = "quality.jsonl"


def _append(home: Path, record: dict) -> Path:
    path = Path(home) / FILENAME
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    line = json.dumps(record, sort_keys=True) + "\n"
    with open(lock_path, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(path, "a", encoding="utf-8") as f:
                f.write(line)
                f.flush()
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)
    return path


def load_records(home: Path) -> list[dict]:
    path = Path(home) / FILENAME
    if not path.is_file():
        return []
    out = []
    for ln in path.read_text(errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            d = json.loads(ln)
            if isinstance(d, dict):
                out.append(d)
        except ValueError:
            continue
    return out


def record_session_outcome(
    home: Path,
    *,
    session: str,
    project: str | None,
    effort: str = "full",
    builder: str | None = None,
    reviewer: str | None = None,
    participants: list[str] | None = None,
    built: bool | None = None,
    tests_ok: bool | None = None,
    verdict: str | None = None,
    fix_loops_used: int = 0,
    exit_code: int = 0,
    evidence: dict[str, dict] | None = None,
    factcheck: dict[str, dict[str, int]] | None = None,
    latency: dict[str, list[float]] | None = None,
) -> dict:
    """Append one completed session's quality record to `<home>/quality.jsonl`."""
    first_try: bool | None = None
    if built is not None:
        first_try = bool(
            built
            and fix_loops_used == 0
            and tests_ok is not False
            and (verdict is None or verdict == "PASS")
            and exit_code == 0
        )
    rec = {
        "kind": "session",
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
        "session": session,
        "project": project,
        "effort": effort,
        "builder": builder,
        "reviewer": reviewer,
        "participants": list(participants or []),
        "built": built,
        "tests_ok": tests_ok,
        "verdict": verdict,
        "fix_loops_used": int(fix_loops_used),
        "first_try_pass": first_try,
        "exit_code": int(exit_code),
        "evidence": evidence or {},
        "factcheck": factcheck or {},
    }
    lat = {m: [round(float(x), 2) for x in v if x is not None and float(x) >= 0]
           for m, v in (latency or {}).items()}
    lat = {m: v for m, v in lat.items() if v}
    if lat:
        rec["latency"] = lat                     # v5 D-503: seconds per member turn this session
    _append(home, rec)
    return rec


def record_claim_grade(
    home: Path,
    *,
    session: str,
    member: str,
    claims_true: int,
    claims_false: int,
    note: str = "",
) -> dict:
    """Record human/post-hoc verification of a member's claims in a session."""
    rec = {
        "kind": "claim_grade",
        "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
        "session": session,
        "member": member,
        "claims_true": max(0, int(claims_true)),
        "claims_false": max(0, int(claims_false)),
        "note": (note or "")[:240],
    }
    _append(home, rec)
    return rec


def record_call(home: Path, *, member: str, prompt_bytes: int, output_bytes: int, usage: dict | None = None,
                claude: bool = False, ok: bool = True, mode: str = "", round_no: int | None = None,
                secs: float | None = None, kind: str = "call") -> Path:
    """b2 §1a: one `kind=call` line per member call. Claude: the four usage ints kept separate (usage null when the
    envelope was missing/truncated). Others: est_tokens = (prompt+output bytes)//4, labelled [hypothesis].
    member_scores ignores this kind (it counts only session / claim_grade)."""
    rec = {"kind": kind, "ts": time.time(), "member": member, "prompt_bytes": int(prompt_bytes),
           "output_bytes": int(output_bytes), "ok": bool(ok), "mode": mode, "round": round_no}
    if secs is not None:
        rec["secs"] = round(float(secs), 2)
    if usage:                                   # 1b: measured usage from any member that reports it
        rec["usage"] = dict(usage)
    elif claude:
        rec["usage"] = None
    else:
        rec["est_tokens"] = (int(prompt_bytes) + int(output_bytes)) // 4
        rec["est_label"] = "[hypothesis] bytes/4"
    return _append(home, rec)


def record_skip(home: Path, *, member: str, reason: str, round_no: int | None = None) -> Path:
    """b2: `kind=skip` writer (the skip logic itself is 1b / b7)."""
    return _append(home, {"kind": "skip", "ts": time.time(), "member": member, "reason": str(reason)[:200],
                          "round": round_no})


def _smoothed_rate(hits: int, total: int, prior_hits: float = 1.5, prior_total: float = 3.0) -> float:
    return (hits + prior_hits) / (total + prior_total)


def member_scores(home: Path) -> dict[str, dict]:
    """Aggregate quality & accuracy statistics per member across all records in `quality.jsonl`."""
    records = load_records(home)
    by: dict[str, dict] = {}

    def slot(name: str) -> dict:
        return by.setdefault(name, {
            "sessions": 0,
            "builds": 0,
            "first_try_passes": 0,
            "fix_loops_total": 0,
            "reviews": 0,
            "claims_cited": 0,
            "claims_total": 0,
            "claims_true": 0,
            "claims_false": 0,
        })

    for r in records:
        kind = r.get("kind")
        if kind == "session":
            seen = set()
            for m in r.get("participants") or []:
                slot(m)["sessions"] += 1
                seen.add(m)
            b = r.get("builder")
            if b and r.get("built") is not None:
                sb = slot(b)
                if b not in seen:
                    sb["sessions"] += 1
                sb["builds"] += 1
                if r.get("first_try_pass"):
                    sb["first_try_passes"] += 1
                sb["fix_loops_total"] += int(r.get("fix_loops_used") or 0)
            rev = r.get("reviewer")
            if rev:
                slot(rev)["reviews"] += 1
            for m, ev in (r.get("evidence") or {}).items():
                if isinstance(ev, dict):
                    sm = slot(m)
                    sm["claims_cited"] += int(ev.get("cited_claims") or 0)
                    sm["claims_total"] += int(ev.get("total_claims") or 0)
            for m, fc in (r.get("factcheck") or {}).items():
                if isinstance(fc, dict):
                    sm = slot(m)
                    sm["claims_true"] += int(fc.get("verified") or 0)
                    sm["claims_false"] += int(fc.get("refuted") or 0)
        elif kind == "claim_grade":
            m = r.get("member")
            if m:
                sm = slot(m)
                sm["claims_true"] += int(r.get("claims_true") or 0)
                sm["claims_false"] += int(r.get("claims_false") or 0)

    out: dict[str, dict] = {}
    for m, d in sorted(by.items()):
        builds = d["builds"]
        ft_rate = round(d["first_try_passes"] / builds, 3) if builds else None
        avg_fix = round(d["fix_loops_total"] / builds, 2) if builds else None
        c_tot = d["claims_total"]
        cite_rate = round(d["claims_cited"] / c_tot, 3) if c_tot else None
        v_tot = d["claims_true"] + d["claims_false"]
        acc_rate = round(d["claims_true"] / v_tot, 3) if v_tot else None

        # Composite reliability score in [0, 1] using Beta priors so small samples don't dominate
        comp_parts = []
        weights = []
        if v_tot > 0:
            comp_parts.append(_smoothed_rate(d["claims_true"], v_tot, 2.0, 4.0))
            weights.append(0.50)
        if builds > 0:
            comp_parts.append(_smoothed_rate(d["first_try_passes"], builds, 1.5, 3.0))
            weights.append(0.30)
        if c_tot > 0:
            comp_parts.append(_smoothed_rate(d["claims_cited"], c_tot, 2.0, 4.0))
            weights.append(0.20)
        if weights:
            rel = round(sum(p * w for p, w in zip(comp_parts, weights)) / sum(weights), 3)
        else:
            rel = 0.5

        out[m] = {
            **d,
            "first_try_rate": ft_rate,
            "avg_fix_loops": avg_fix,
            "citation_rate": cite_rate,
            "claim_accuracy": acc_rate,
            "reliability": rel,
        }
    return out


def session_summary(home: Path) -> dict:
    """Aggregate build/session-level quality KPIs."""
    recs = [r for r in load_records(home) if r.get("kind") == "session"]
    builds = [r for r in recs if r.get("built") is not None]
    ft = sum(1 for r in builds if r.get("first_try_pass"))
    fixes = [int(r.get("fix_loops_used") or 0) for r in builds]
    return {
        "total_sessions": len(recs),
        "total_builds": len(builds),
        "first_try_passes": ft,
        "first_try_rate": round(ft / len(builds), 3) if builds else None,
        "avg_fix_loops": round(sum(fixes) / len(fixes), 2) if fixes else None,
    }


def _median(xs: list[float]) -> float:
    ys = sorted(xs)
    n = len(ys)
    return ys[n // 2] if n % 2 else (ys[n // 2 - 1] + ys[n // 2]) / 2.0


def latency_medians(home: Path, *, effort: str | None = None, window: int = 20) -> dict[str, dict]:
    """Rolling median seconds per member turn over the last `window` sessions (optionally one effort tier).
    Measurement only (D-503): nothing routes on this yet. Returns {member: {"median_s", "turns", "sessions"}}."""
    recs = [r for r in load_records(home) if r.get("kind") == "session" and isinstance(r.get("latency"), dict)
            and (effort is None or r.get("effort") == effort)]
    recs = recs[-max(1, int(window)):]
    per: dict[str, list[float]] = {}
    seen: dict[str, int] = {}
    for r in recs:
        for m, xs in r["latency"].items():
            vals = [float(x) for x in (xs or []) if isinstance(x, (int, float))]
            if vals:
                per.setdefault(m, []).extend(vals)
                seen[m] = seen.get(m, 0) + 1
    return {m: {"median_s": round(_median(v), 1), "turns": len(v), "sessions": seen[m]} for m, v in per.items()}


def reliability_map(home: Path) -> dict[str, float]:
    return {m: d["reliability"] for m, d in member_scores(home).items()}


def claim_weight(d: dict | None) -> float:
    """b6: vote weight from claim grades only (not the composite reliability).

    No graded claims -> 1.0 (same as one unweighted vote). Otherwise 2 * Beta-smoothed
    accuracy with the same 2/4 prior as member_scores' claim term, rounded to 3 decimals.
    Refuted claims strictly lower the weight; verified claims raise it.
    """
    d = d or {}
    true = int(d.get("claims_true") or 0)
    false = int(d.get("claims_false") or 0)
    tot = true + false
    if tot <= 0:
        return 1.0
    return round(2.0 * _smoothed_rate(true, tot, 2.0, 4.0), 3)


def vote_weight(name: str, scores: dict[str, dict], *, is_local: bool = False,
                leader_weight: float = 1.0) -> float:
    """b6: claim_weight, then a local cap. Local members never receive leader weight:
    they are capped at half the leader's claim weight (and never above 0.5 when the
    leader is ungraded at 1.0)."""
    w = claim_weight(scores.get(name) if scores else None)
    if is_local:
        cap = round(0.5 * float(leader_weight), 3)
        w = min(w, cap)
    return w


def weighted_choice_tally(votes: dict[str, str | None], choices: list[str],
                          weights: dict[str, float]) -> dict[str, float]:
    """Sum vote weights per choice. Missing members weigh 1.0. Rounded to 3 decimals."""
    tally = {ch: 0.0 for ch in choices}
    for member, choice in votes.items():
        if choice in tally:
            tally[choice] = round(tally[choice] + float(weights.get(member, 1.0)), 3)
    return tally


def quality_summary_prompt(scores: dict[str, dict], members: list[str], *,
                           local_members: list[str] | tuple[str, ...] = (),
                           leader_weight: float = 1.0) -> str:
    """Concise historical track-record block for leader/consensus prompts when quality_weights is enabled."""
    lines = []
    local_set = set(local_members or ())
    for m in members:
        d = scores.get(m)
        w = vote_weight(m, scores, is_local=(m in local_set), leader_weight=leader_weight)
        bits = []
        if d:
            v_tot = d["claims_true"] + d["claims_false"]
            if v_tot:
                bits.append(f"claim accuracy {100 * d['claim_accuracy']:.0f}% ({d['claims_true']}/{v_tot})")
            if d["builds"]:
                bits.append(f"first-try builds {100 * d['first_try_rate']:.0f}% ({d['first_try_passes']}/{d['builds']})")
            if d["claims_total"]:
                bits.append(f"evidence citations {100 * d['citation_rate']:.0f}%")
        local_note = " local-capped" if m in local_set else ""
        detail = (": " + ", ".join(bits)) if bits else ""
        rel = f"; reliability {d['reliability']:.2f}" if d else ""
        if d or m in local_set:
            lines.append(f"  - [{m}] vote weight {w:.3f}{local_note}{rel}{detail}")
    if not lines:
        return ""
    return ("Historical member track record (past sessions — still verify every claim on its merits, "
            "but weight repeated accuracy when breaking ties). Majority vote is not a truth test:\n"
            + "\n".join(lines))


def format_quality_table(home: Path) -> str:
    summary = session_summary(home)
    scores = member_scores(home)
    lines = []
    if summary["total_sessions"] == 0 and not scores:
        return "No quality records yet. Run dtv9 or record grades with `dtv9 quality grade`."
    ft_txt = (f"{100 * summary['first_try_rate']:.0f}% ({summary['first_try_passes']}/{summary['total_builds']})"
              if summary["first_try_rate"] is not None else "-")
    avg_txt = f"{summary['avg_fix_loops']:.2f}" if summary["avg_fix_loops"] is not None else "-"
    lines.append(f"Sessions recorded: {summary['total_sessions']}  ·  builds: {summary['total_builds']}  ·  "
                 f"first-try pass: {ft_txt}  ·  avg fix loops: {avg_txt}\n")
    lines.append(f"{'member':<16}{'sess':>5}{'builds':>7}{'1st-try':>9}{'cited':>8}{'verified':>11}{'score':>7}")
    for m, d in sorted(scores.items(), key=lambda kv: (-kv[1]["reliability"], kv[0])):
        ft = f"{100 * d['first_try_rate']:.0f}%" if d["first_try_rate"] is not None else "-"
        ci = f"{100 * d['citation_rate']:.0f}%" if d["citation_rate"] is not None else "-"
        vt = d["claims_true"] + d["claims_false"]
        ac = f"{100 * d['claim_accuracy']:.0f}% ({d['claims_true']}/{vt})" if vt else "-"
        lines.append(f"{m:<16}{d['sessions']:>5}{d['builds']:>7}{ft:>9}{ci:>8}{ac:>11}{d['reliability']:>7.2f}")
    lat = latency_medians(home)
    if lat:
        lines.append(f"\n{'member':<16}{'median s/turn':>14}{'turns':>7}   (last 20 sessions)")
        for m, d in sorted(lat.items(), key=lambda kv: (kv[1]["median_s"], kv[0])):
            lines.append(f"{m:<16}{d['median_s']:>14.1f}{d['turns']:>7}")
    return "\n".join(lines)


def quality_main(argv: list[str]) -> int:
    """`dtv9 quality [--home DIR] [--json]` or `dtv9 quality grade <session> <member> --true N --false M`."""
    import argparse
    from .config import home_dir

    if argv and argv[0] == "grade":
        ap = argparse.ArgumentParser(prog="dtv9 quality grade", description="grade a member's claims from a session")
        ap.add_argument("session", help="session stamp or filename (e.g. 20261216-230829)")
        ap.add_argument("member", help="member id (e.g. opus, gemini, sonnet)")
        ap.add_argument("--true", dest="claims_true", type=int, required=True, help="claims verified true")
        ap.add_argument("--false", dest="claims_false", type=int, required=True, help="claims found false")
        ap.add_argument("--note", default="", help="optional short note")
        ap.add_argument("--home", metavar="DIR")
        ap.add_argument("--json", action="store_true")
        args = ap.parse_args(argv[1:])
        home = home_dir(args.home)
        rec = record_claim_grade(home, session=args.session, member=args.member,
                                 claims_true=args.claims_true, claims_false=args.claims_false, note=args.note)
        if args.json:
            print(json.dumps(rec, indent=1))
        else:
            print(f"Recorded grade for {args.member} in {args.session}: "
                  f"{rec['claims_true']} true, {rec['claims_false']} false.")
        return 0

    ap = argparse.ArgumentParser(prog="dtv9 quality", description="show member accuracy and build quality scores")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    home = home_dir(args.home)
    if args.json:
        print(json.dumps({"summary": session_summary(home), "members": member_scores(home)}, indent=1))
        return 0
    print(format_quality_table(home))
    return 0
