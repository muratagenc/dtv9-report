"""dtv9 bench step 1c: adversarial filtering of candidate tasks (`dtv9 bench calibrate`) and freezing the kept ones
into a new tier (`dtv9 bench freeze`). Stdlib only.

calibrate: for every candidate task
  1. reference check (no AI): the untouched files must FAIL the verifier, the reference (dry/) must PASS and the
     seeded wrong answer (trap/) must FAIL. A task that breaks this is `bad_reference` and never runs an engine.
  2. run the single engine `tries` times (fresh workdir each time). Only VALID tries count: an invalid run (timeout,
     member error, engine missing) or a run whose reply/log mentions the candidate set or the repo (possible leak
     of gold answers / hidden tests) is recorded but not graded; it is retried at most `retries` extra times.
  3. decide (room decision 2026-12-30, not the brief's literal 1-of-2 rule, which keeps a task the engine solves
     90 % of the time with probability 19 %):  fails >= min_fails -> keep;  passes > tries - min_fails -> drop
     (can no longer reach min_fails);  otherwise (not enough valid tries) -> undetermined.
     `--tries 2 --min-fails 1` reproduces the brief's literal rule.
Every try is appended to <out>/calibration.jsonl when it finishes and <out>/calibration.json + keep.txt are rewritten
after every task, so a stop keeps partial data; a rerun resumes, reusing only tries whose task hash still matches.

Calibration runs are a SELECTION step, never a result: the kept tasks are hard *for this engine* by construction
(regression to the mean favours anything run later), so the single engine must be re-run fresh on the frozen tier
before any team comparison, and a second single member that did not filter should be reported too.
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Callable

from . import bench

CANDIDATES_DIR = bench.REPO_ROOT / "bench" / "candidates-v3"
LEAK_MARKERS = ("candidates-v3", "gold.json", "hidden_tests", "/hidden/", "/trap/", "/dry/")


def task_hash(task_dir: Path) -> str:
    """sha256 over every file of one task folder (relative path + content), __pycache__ ignored."""
    h = hashlib.sha256()
    for rel in bench.task_files(task_dir):
        h.update(rel.as_posix().encode() + b"\0" + (Path(task_dir) / rel).read_bytes() + b"\0")
    return h.hexdigest()


def candidate_dirs(candidates: Path) -> list[Path]:
    return [p.parent for p in sorted(Path(candidates).glob("*/task.json"))]


def reference_check(task_dir: Path) -> tuple[bool, str]:
    """(ok, why): untouched files fail, reference passes, seeded trap fails. No AI calls."""
    task_dir = Path(task_dir)
    task = bench.load_task(task_dir, "candidate")
    with tempfile.TemporaryDirectory(prefix="dtv9-cal-ref-") as td:
        for label, overlay, want in (("unfixed", None, False), ("reference", "dry", True), ("trap", "trap", False)):
            w = Path(td) / label
            w.mkdir()
            task.setup(w)
            if overlay:
                if not (task_dir / overlay).is_dir():
                    return False, f"{overlay}/ missing"
                bench._copy_tree(task_dir / overlay, w)
            ok, detail = task.verify(w, "")
            if ok != want:
                return False, f"{label} {'passed' if ok else 'failed'} the verifier ({detail})"
    return True, "unfixed fails, reference passes, trap fails"


def leak_hits(texts: list[str]) -> list[str]:
    """Markers of the candidate set / repo found in an engine's reply or logs (any hit makes the try invalid)."""
    root = str(bench.REPO_ROOT)
    hits = []
    for t in texts:
        for m in LEAK_MARKERS + (root,):
            if m in t and m not in hits:
                hits.append(m)
    return hits


def decide(passes: int, fails: int, tries: int, min_fails: int) -> str:
    if fails >= min_fails:
        return "keep"
    if passes > tries - min_fails:
        return "drop"
    return "undetermined"


def _read_logs(rdir: Path) -> list[str]:
    out = []
    for name in ("reply.txt", "stdout.txt"):   # stderr may hold tracebacks with repo paths
        p = rdir / name
        if p.is_file():
            out.append(p.read_text(errors="replace"))
    return out


def _load_tries(jsonl: Path) -> list[dict]:
    rows = []
    if jsonl.is_file():
        for line in jsonl.read_text().splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict):
                rows.append(r)
    return rows


def write_summary(out: Path, meta: dict, records: dict) -> dict:
    keep = sorted(t for t, r in records.items() if r["status"] == "keep")
    by_family: dict[str, dict] = {}
    for tid, r in records.items():
        f = by_family.setdefault(r.get("family", "?"), {"candidates": 0, "keep": 0})
        f["candidates"] += 1
        f["keep"] += int(r["status"] == "keep")
    counts = {}
    for r in records.values():
        counts[r["status"]] = counts.get(r["status"], 0) + 1
    summary = {**meta, "counts": counts, "by_family": by_family, "keep": keep, "tasks": records}
    (out / "calibration.json").write_text(json.dumps(summary, indent=1))
    (out / "keep.txt").write_text("".join(t + "\n" for t in keep))
    return summary


def calibrate(candidates: Path, engine: str, out: Path, *, tries: int = 3, min_fails: int = 2, retries: int = 1,
              runner: Callable | None = None, config: Path | None = None, timeout: float = 3600,
              only: set[str] | None = None, log: Callable[[str], None] | None = None) -> dict:
    """Run the filter (see module doc). `runner(engine, task, workdir, home) -> TaskRun` is for tests (fake
    engines); None = the real live runner via bench.run_benchmark."""
    candidates, out = Path(candidates), Path(out)
    if tries < 1 or not 1 <= min_fails <= tries:
        raise ValueError("need tries >= 1 and 1 <= min_fails <= tries")
    out.mkdir(parents=True, exist_ok=True)
    jsonl = out / "calibration.jsonl"
    meta = {"engine": engine, "tries": tries, "min_fails": min_fails, "retries": retries,
            "candidates": str(candidates), "rule": "keep if fails >= min_fails over valid tries; "
            "invalid/leaky tries are not graded", "note": "selection only: never report these runs as results"}
    previous = _load_tries(jsonl)
    records: dict[str, dict] = {}
    say = log or (lambda s: None)
    for tdir in candidate_dirs(candidates):
        spec = json.loads((tdir / "task.json").read_text())
        tid = spec["id"]
        if only and tid not in only:
            continue
        th = task_hash(tdir)
        rec = {"family": spec.get("family", tid.split("_", 1)[0]), "kind": spec.get("kind"), "task_sha256": th,
               "passes": 0, "fails": 0, "invalid": 0, "tries": []}
        records[tid] = rec
        ok, why = reference_check(tdir)
        rec["reference"] = why
        if not ok:
            rec["status"] = "bad_reference"
            say(f"{tid}: BAD REFERENCE ({why})")
            write_summary(out, meta, records)
            continue
        done = [r for r in previous if r.get("task_id") == tid and r.get("task_sha256") == th
                and r.get("engine") == engine]
        attempt = 0
        task = bench.load_task(tdir, "candidate")
        while True:
            graded = [r for r in done if r["valid"]]
            rec["passes"] = sum(1 for r in graded if r["correct"])
            rec["fails"] = sum(1 for r in graded if not r["correct"])
            rec["invalid"] = sum(1 for r in done if not r["valid"])
            status = decide(rec["passes"], rec["fails"], tries, min_fails)
            if status != "undetermined" or len(graded) >= tries or len(done) >= tries + retries:
                break
            attempt = len(done)
            rdir = out / "runs" / f"{bench._safe(tid)}-t{attempt}"
            if rdir.exists():
                shutil.rmtree(rdir)
            crash = ""
            run, logs = None, []
            try:     # an engine/infra crash is an invalid try, never a model failure (Ctrl-C still stops the run)
                if runner is not None:
                    work, home = rdir / "work", rdir / "home"
                    work.mkdir(parents=True)
                    home.mkdir(parents=True)
                    if config:
                        shutil.copy2(config, home / "config.json")
                    task.setup(work)
                    run = runner(engine, task, work, home)
                    logs = _read_logs(rdir)
                else:
                    res = bench.run_benchmark([engine], [task], mode="live", out=rdir, config=config,
                                              timeout=timeout)
                    run = bench.TaskRun(**res["runs"][0]) if res.get("runs") else None
                    logs = [t for d in sorted((rdir / "runs").glob("*")) for t in _read_logs(d)]
            except Exception as e:   # noqa: BLE001 - recorded, not graded
                crash = f"engine crashed: {type(e).__name__}: {e}"[:300]
                run = None
            hits = leak_hits(logs)
            valid = run is not None and run.status == "ok" and not hits
            reason = (crash or ("no run" if run is None else run.invalid_reason)
                      or (f"leak markers: {hits}" if hits else ""))
            row = {"task_id": tid, "task_sha256": th, "engine": engine, "try": attempt, "valid": valid,
                   "correct": bool(run and run.correct) if valid else None, "reason": reason,
                   "detail": run.detail if run else "", "wall_s": run.wall_s if run else 0.0}
            with jsonl.open("a") as fh:
                fh.write(json.dumps(row) + "\n")
            done.append(row)
        rec["status"] = status
        rec["tries"] = [{k: r[k] for k in ("try", "valid", "correct", "reason", "detail")} for r in done]
        say(f"{tid}: {status} (pass {rec['passes']}, fail {rec['fails']}, invalid {rec['invalid']})")
        write_summary(out, meta, records)
    return write_summary(out, meta, records)


def freeze(keep: list[str], to: Path, *, candidates: Path = CANDIDATES_DIR, calibration: Path | None = None) -> Path:
    """Copy the kept candidates to `to`, write calibration provenance + SHA256SUMS. Refuses: an existing non-empty
    `to`; unknown ids; with a calibration file, any id not marked `keep` there or whose files changed since."""
    to, candidates = Path(to), Path(candidates)
    keep = sorted(dict.fromkeys(k.strip() for k in keep if k.strip()))
    if not keep:
        raise ValueError("empty keep list")
    if to.exists() and any(to.iterdir()):
        raise ValueError(f"{to} exists and is not empty (a frozen tier is never overwritten)")
    cal = json.loads(Path(calibration).read_text()) if calibration else None
    for tid in keep:
        if "/" in tid or tid.startswith(".") or not (candidates / tid / "task.json").is_file():
            raise ValueError(f"unknown candidate {tid!r}")
        if cal is not None:
            r = cal.get("tasks", {}).get(tid)
            if not r or r.get("status") != "keep":
                raise ValueError(f"{tid}: not kept by the calibration ({(r or {}).get('status', 'no record')})")
            if r.get("task_sha256") != task_hash(candidates / tid):
                raise ValueError(f"{tid}: files changed since calibration")
    to.mkdir(parents=True, exist_ok=True)
    for tid in keep:
        shutil.copytree(candidates / tid, to / tid, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    prov = {"kept": keep, "from": str(candidates.name),
            "calibration": ({k: cal.get(k) for k in ("engine", "tries", "min_fails", "retries", "rule", "counts",
                                                     "by_family")} | {"tasks": {t: cal["tasks"][t] for t in keep}})
            if cal else None,
            "note": "tasks selected as hard for the calibration engine; re-run it fresh before comparing"}
    (to / "calibration.json").write_text(json.dumps(prov, indent=1) + "\n")
    bench.write_sha256sums(to)
    return to


def _parse_keep(arg: str) -> tuple[list[str], Path | None]:
    p = Path(arg)
    if p.is_file():
        cal = p.parent / "calibration.json"
        return p.read_text().split(), (cal if cal.is_file() else None)
    return [x for x in arg.split(",") if x.strip()], None


def calibrate_main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="dtv9 bench calibrate", description="adversarial filtering of candidate tasks")
    ap.add_argument("--candidates", default=str(CANDIDATES_DIR))
    ap.add_argument("--engine", required=True, help="single:<member> (the engine the tier is filtered against)")
    ap.add_argument("--tries", type=int, default=3)
    ap.add_argument("--min-fails", type=int, default=2, help="valid failed tries needed to keep a task")
    ap.add_argument("--retries", type=int, default=1, help="extra tries allowed to replace invalid ones")
    ap.add_argument("--tasks", default="", help="comma-separated candidate ids (default: all)")
    ap.add_argument("--config", metavar="FILE", help="config.json copied into every run home")
    ap.add_argument("--timeout", type=float, default=3600)
    ap.add_argument("--out", required=True, metavar="DIR", help="results folder OUTSIDE the repo")
    a = ap.parse_args(argv)
    if bench.inside_repo(Path(a.out)):
        print(f"calibrate: --out {a.out} is inside the repo (next to gold answers); use a folder outside "
              f"{bench.REPO_ROOT}", file=sys.stderr)
        return 2
    try:
        bench.check_engine(a.engine)
        s = calibrate(Path(a.candidates), a.engine, Path(a.out).resolve(), tries=a.tries, min_fails=a.min_fails,
                      retries=a.retries, config=Path(a.config).resolve() if a.config else None, timeout=a.timeout,
                      only={t for t in a.tasks.split(",") if t.strip()} or None, log=print)
    except (ValueError, bench.EngineMissing) as e:
        print(f"calibrate: {e}", file=sys.stderr)
        return 2
    print(f"calibrate: {s['counts']}  keep list: {Path(a.out) / 'keep.txt'}")
    return 0


def freeze_main(argv: list[str]) -> int:
    import argparse
    ap = argparse.ArgumentParser(prog="dtv9 bench freeze", description="freeze kept candidates as a new tier")
    ap.add_argument("--keep", required=True, help="keep.txt from calibrate (its calibration.json is checked) "
                    "or comma-separated ids")
    ap.add_argument("--to", required=True)
    ap.add_argument("--candidates", default=str(CANDIDATES_DIR))
    ap.add_argument("--calibration", help="calibration.json (default: next to --keep file)")
    ap.add_argument("--no-calibration", action="store_true", help="allow freezing without a calibration record")
    a = ap.parse_args(argv)
    ids, cal = _parse_keep(a.keep)
    cal = Path(a.calibration) if a.calibration else cal
    if cal is None and not a.no_calibration:
        print("freeze: no calibration.json found (pass --calibration or --no-calibration)", file=sys.stderr)
        return 2
    try:
        to = freeze(ids, Path(a.to), candidates=Path(a.candidates), calibration=cal)
    except ValueError as e:
        print(f"freeze: {e}", file=sys.stderr)
        return 2
    print(f"froze {len(ids)} task(s) into {to} (SHA256SUMS written)")
    return 0
