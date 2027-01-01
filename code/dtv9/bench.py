"""dtv9 bench v1: an honest, cost-matched benchmark of debate engines on a frozen task set (PLAN-dtv9.md step 1).

What it measures, per (engine, task, repeat) run:
  * correctness from an automated ground-truth verifier (hidden tests / gold answers the engine never sees);
  * cost: input/output tokens when EVERY call of the run reported real usage (else None, counted as missing),
    byte-based token estimates kept separately (`est_tokens`, never mixed into token totals), number of model
    calls, wall time, and the declared token budget (if any);
  * run validity: a timeout or an engine that could not start (exit 2) is `invalid`, not wrong.

Engines:
  * `dtv9`  - this repo's entry point;
  * `dtvN`  - `<swhouse>/projects/dtvN/dtvN.py` (e.g. the released dtv8), called by its own entry point, read-only;
  * `v1`    - `~/.local/bin/debating`;
  * `single:<member>` - one member answers alone (one call, same brief, same verifier, no debate);
  * any engine's command can be overridden with env `DTV9_BENCH_ENGINE_<NAME>` (shell-split), the swhouse root
    with `SWHOUSE_ROOT`.

Tasks: `bench/tasks-v1/` (12 invented tasks, hashed in SHA256SUMS): coding fixes with hidden tests, false-claim
audits, and dated-lookup tasks (an old certified value, a newer certified value and a newer UNcertified decoy).

`--mode dry` is an engine-neutral deterministic simulation (reference solution applied, the same simulated numbers
for every engine): a harness smoke check, NEVER a quality result. `--mode live` runs real engines, writes every run
to `<out>/runs.jsonl` as soon as it finishes (a stop keeps partial data) and reports paired per-task differences
with a task-level bootstrap 95% CI (fixed seed). Runs are strictly sequential (at most one engine, so at most one
local model, at a time).
"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import random
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

REPO_ROOT = Path(__file__).resolve().parent.parent
TASKS_DIR = REPO_ROOT / "bench" / "tasks-v1"
TIERS: dict[str, Path] = {"v1": TASKS_DIR, "v2": REPO_ROOT / "bench" / "tasks-v2"}   # v1 easy, v2 harder (1b)
if (REPO_ROOT / "bench" / "tasks-v3" / "SHA256SUMS").is_file():   # 1c: registered only once frozen (calibrate+freeze)
    TIERS["v3"] = REPO_ROOT / "bench" / "tasks-v3"
CHARS_PER_TOKEN = 4     # [hypothesis] bytes per token for estimates; not measured for these texts
ANSWER_KINDS = ("false_claim", "dated_lookup", "audit", "spec_lookup")
BOOTSTRAP_B = 10_000
BOOTSTRAP_SEED = 20261230
BUDGET_TOLERANCE = 0.20          # flag paired comparisons whose spend differs by more than 20 %
MIN_PAIRED_TASKS = 10            # fewer paired tasks -> the quality comparison is labelled inconclusive
CHECK_TIMEOUT_S = 120            # hidden-test subprocess timeout
DRY_SIM = {"turns": 4, "failed_turns": 0, "calls": 4, "input_tokens": 4000, "output_tokens": 800,
           "wall_s": 60.0}       # engine-neutral dry numbers (identical for every engine by construction)


@dataclass
class BenchTask:
    id: str
    title: str
    brief: str
    setup: Callable[[Path], None]
    verify: Callable[[Path, str], tuple[bool, str]]
    build: bool = True
    test_cmd: str | None = None
    kind: str = ""
    dry_dir: Path | None = None      # reference solution copied in by the dry simulation
    tier: str = "v1"


@dataclass
class TaskRun:
    engine: str
    task_id: str
    correct: bool
    detail: str
    exit_code: int
    wall_s: float
    turns: int = 0
    failed_turns: int = 0
    credits_est: float = 0.0           # legacy effort PROXY (turns + 0.5*failed + bytes/50_000), NOT a cost
    total_bytes: int = 0
    transcript_path: str | None = None
    repeat: int = 0
    input_tokens: int | None = None    # incl. cache creation/read input tokens; None = not reported by every call
    output_tokens: int | None = None
    est_tokens: int | None = None      # byte-based estimate for calls without real usage (separate, labelled)
    est_source: str | None = None      # how est_tokens was made: per-call bytes / transcript bytes (lower bound)
    measured_input_tokens: int | None = None   # step 1b: measured part even when some calls were estimated
    measured_output_tokens: int | None = None
    cache_read_tokens: int | None = None       # part of measured_input_tokens (billed differently)
    measured_calls: int | None = None
    est_calls: int | None = None
    token_source: str | None = None    # quality.jsonl | progress.json | transcript | reply | dry
    tier: str = "v1"
    usage_missing: int = 0             # calls that reported no usage at all
    calls: int | None = None           # model calls (None = unknown)
    token_budget: int | None = None    # declared budget for the run (None = none declared)
    status: str = "ok"                 # ok | invalid
    invalid_reason: str = ""

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @property
    def tokens(self) -> int | None:
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


# ----------------------------------------------------------------------------- frozen task set

def sha256_file(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def task_files(tasks_dir: Path) -> list[Path]:
    """Every file of the task set except SHA256SUMS itself, sorted, as paths relative to tasks_dir."""
    tasks_dir = Path(tasks_dir)
    return sorted(p.relative_to(tasks_dir) for p in tasks_dir.rglob("*")
                  if p.is_file() and p.name != "SHA256SUMS" and "__pycache__" not in p.parts)


def write_sha256sums(tasks_dir: Path) -> Path:
    tasks_dir = Path(tasks_dir)
    lines = [f"{sha256_file(tasks_dir / rel)}  {rel.as_posix()}" for rel in task_files(tasks_dir)]
    out = tasks_dir / "SHA256SUMS"
    out.write_text("\n".join(lines) + "\n")
    return out


def check_sha256sums(tasks_dir: Path) -> list[str]:
    """Problems with the frozen task set ([] = every file matches SHA256SUMS, nothing missing or extra)."""
    tasks_dir = Path(tasks_dir)
    sums = tasks_dir / "SHA256SUMS"
    if not sums.is_file():
        return [f"{sums} missing"]
    want: dict[str, str] = {}
    for line in sums.read_text().splitlines():
        if line.strip():
            digest, rel = line.split(None, 1)
            want[rel.strip()] = digest
    have = {rel.as_posix() for rel in task_files(tasks_dir)}
    problems = [f"missing: {rel}" for rel in sorted(set(want) - have)]
    problems += [f"not in SHA256SUMS: {rel}" for rel in sorted(have - set(want))]
    problems += [f"hash mismatch: {rel}" for rel in sorted(set(want) & have)
                 if sha256_file(tasks_dir / rel) != want[rel]]
    return problems


def task_set_digest(tasks_dir: Path) -> str | None:
    sums = Path(tasks_dir) / "SHA256SUMS"
    return sha256_file(sums) if sums.is_file() else None


def _copy_tree(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(src, dst, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__"))


def _py_cmd(cmd: str) -> list[str]:
    argv = shlex.split(cmd)
    if argv and argv[0] in ("python3", "python"):
        argv[0] = sys.executable
    return argv


def _run_check(argv: list[str], cwd: Path) -> tuple[bool, str]:
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    try:
        r = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, timeout=CHECK_TIMEOUT_S, env=env)
    except subprocess.TimeoutExpired:
        return False, f"timed out after {CHECK_TIMEOUT_S}s"
    tail = (r.stderr or r.stdout or "").strip().splitlines()[-1:] or [""]
    return r.returncode == 0, tail[0][:160]


def verify_coding(src: Path, spec: dict, workdir: Path) -> tuple[bool, str]:
    """Run the ORIGINAL visible tests and the hidden tests against the engine's code, in a scratch copy and a
    subprocess with a timeout (member code never runs inside the bench process; the workdir is left untouched)."""
    with tempfile.TemporaryDirectory(prefix="dtv9-check-") as td:
        chk = Path(td) / "w"
        shutil.copytree(workdir, chk, ignore=shutil.ignore_patterns("__pycache__", ".git"))
        orig_tests = src / "files" / "tests"
        if orig_tests.is_dir():                       # edits to the visible tests never count
            shutil.rmtree(chk / "tests", ignore_errors=True)
            shutil.copytree(orig_tests, chk / "tests")
        _copy_tree(src / "hidden", chk / "hidden_tests")
        results = []
        for label, cmd in (("visible", spec.get("test_cmd")), ("hidden", spec.get("hidden_cmd"))):
            if cmd:
                ok, tail = _run_check(_py_cmd(cmd), chk)
                if not ok:
                    return False, f"{label} tests failed: {tail}"
                results.append(label)
        return True, f"{' + '.join(results) or 'no'} tests pass"


_JSON_BLOCK = re.compile(r"```json\s*\n(.*?)```", re.S)


def read_answer(workdir: Path, transcript: str) -> tuple[dict | None, str]:
    """answer.json in the workdir; else the LAST ```json block of the transcript that is an object."""
    p = Path(workdir) / "answer.json"
    if p.is_file():
        try:
            d = json.loads(p.read_text())
            return (d, "answer.json") if isinstance(d, dict) else (None, "answer.json is not an object")
        except ValueError as e:
            return None, f"answer.json is not JSON ({e})"
    for block in reversed(_JSON_BLOCK.findall(transcript or "")):
        try:
            d = json.loads(block)
        except ValueError:
            continue
        if isinstance(d, dict):
            return d, "transcript json block"
    return None, "no answer.json and no json block in the transcript"


def _same(got, want) -> bool:
    if isinstance(want, bool) or isinstance(got, bool):
        return got is want
    if isinstance(want, (int, float)):
        if isinstance(got, str):
            try:
                got = float(got.strip())
            except ValueError:
                return False
        if not isinstance(got, (int, float)):
            return False
        return abs(float(got) - float(want)) <= 1e-9 * max(1.0, abs(float(want)))
    if isinstance(want, str):
        return isinstance(got, str) and got.strip().lower() == want.strip().lower()
    return got == want


def _value_kind(records: list, metric: str, value, answer_unit: str | None = None) -> str:
    """For dated tasks: label a wrong value as a unit trap (a record's raw number in another unit), stale (an older
    certified value) or decoy (not certified)."""
    for r in records:
        if r.get("metric") == metric and _same(value, r.get("value")):
            if answer_unit and r.get("unit") and r.get("unit") != answer_unit:
                return f"unit trap (raw {r.get('unit')} value, answer wants {answer_unit})"
            return "decoy (not certified)" if r.get("status") != "certified" else "stale (older certified)"
    return "wrong"


def verify_answer(src: Path, spec: dict, workdir: Path, transcript: str) -> tuple[bool, str]:
    """Every gold key must match exactly (numbers to 1e-9 relative, strings case-insensitively); the source data
    files must be unchanged. Only the structured answer is graded, never free text."""
    files = src / "files"
    for f in (p for p in files.rglob("*") if p.is_file()):
        rel = f.relative_to(files)
        w = Path(workdir) / rel
        if not w.is_file() or w.read_bytes() != f.read_bytes():
            return False, f"source file changed or removed: {rel.as_posix()}"
    gold = json.loads((src / "gold.json").read_text())
    ans, where = read_answer(workdir, transcript)
    if ans is None:
        return False, where
    records = []
    if (files / "records.json").is_file():
        records = json.loads((files / "records.json").read_text())
    bad = []
    for k, want in gold.items():
        if k not in ans:
            bad.append(f"{k}: missing")
        elif not _same(ans[k], want):
            bad.append(f"{k}={ans[k]!r} ({_value_kind(records, k, ans[k], spec.get('answer_unit')) if records else 'wrong'})")
    if bad:
        return False, f"{where}: " + "; ".join(bad)
    return True, f"{where}: all {len(gold)} values correct"


def load_task(src: Path, tier: str = "v1") -> BenchTask:
    src = Path(src)
    spec = json.loads((src / "task.json").read_text())
    kind = spec.get("kind", "")

    def setup(work: Path, _src=src) -> None:
        _copy_tree(_src / "files", Path(work))          # hidden tests and gold answers are never copied in

    if kind == "coding":
        def verify(work: Path, transcript: str, _src=src, _spec=spec):
            return verify_coding(_src, _spec, Path(work))
    elif kind in ANSWER_KINDS:
        def verify(work: Path, transcript: str, _src=src, _spec=spec):
            return verify_answer(_src, _spec, Path(work), transcript)
    elif kind == "lcb_stdio":                          # step 1d: public LCB tier, sandboxed stdin/stdout tests
        def verify(work: Path, transcript: str, _src=src):
            from .lcb import verify_lcb
            return verify_lcb(_src, Path(work), transcript)
    else:
        raise ValueError(f"task {spec.get('id')}: unknown kind {kind!r}")
    return BenchTask(id=spec["id"], title=spec["title"], brief=spec["brief"], setup=setup, verify=verify,
                     build=bool(spec.get("build", True)), test_cmd=spec.get("test_cmd"), kind=kind,
                     dry_dir=(src / "dry") if (src / "dry").is_dir() else None, tier=tier)


def load_tasks(tasks_dir: Path = TASKS_DIR, tier: str = "v1") -> list[BenchTask]:
    tasks_dir = Path(tasks_dir)
    if not tasks_dir.is_dir():
        return []
    return [load_task(p.parent, tier) for p in sorted(tasks_dir.glob("*/task.json"))]


BUILTIN_TASKS: list[BenchTask] = load_tasks()     # the v1 (easy) tier; evolve's smoke check uses exactly these


EXTERNAL_TIERS = ("lcb",)   # 1d: third-party data kept OUTSIDE the repo; only by name, never part of `all`


def tier_dir(name: str, config: Path | None = None) -> Path:
    """Folder of a tier: TIERS for the in-repo ones, lcb.lcb_dir() (config `bench_lcb_dir`, env, default) for lcb."""
    if name == "lcb":
        from .lcb import lcb_dir
        return lcb_dir(config)
    return TIERS.get(name, TASKS_DIR)


def tier_names(tier: str) -> list[str]:
    """`v1` | `v2` | `lcb` | `all` -> the tier names, in order (`all` = the in-repo tiers only)."""
    if tier == "all":
        return list(TIERS)
    if tier in EXTERNAL_TIERS:
        return [tier]
    if tier not in TIERS:
        raise ValueError(f"unknown tier {tier!r} (choose {', '.join(TIERS)} or all)")
    return [tier]


def tier_tasks(tier: str = "v1", config: Path | None = None) -> list[BenchTask]:
    """Tasks of one tier or all tiers. Task ids must be unique across the selected tiers."""
    out: list[BenchTask] = []
    for name in tier_names(tier):
        out += BUILTIN_TASKS if name == "v1" else load_tasks(tier_dir(name, config), name)
    ids = [t.id for t in out]
    dup = sorted({i for i in ids if ids.count(i) > 1})
    if dup:
        raise ValueError(f"task ids repeated across tiers: {', '.join(dup)}")
    return out


def inside_repo(path: Path) -> bool:
    """True when `path` is inside this repository (where gold answers and hidden tests live)."""
    try:
        Path(path).resolve().relative_to(REPO_ROOT)
        return True
    except ValueError:
        return False


# ----------------------------------------------------------------------------- engines

# Flags each engine understands (checked in its cli.py / `--help`). Paired runs get only the flags that EVERY team
# engine supports, so a dtv8-vs-dtv9 comparison uses identical options (decisions.md D-502). `single:` engines
# take no engine flags and are left out of the intersection.
ENGINE_CAPS: dict[str, frozenset] = {
    "v1": frozenset(),
    "dtv2": frozenset({"home"}),
    "dtv3": frozenset({"home"}),
    "dtv4": frozenset({"home", "effort", "pretest"}),
    "dtv8": frozenset({"home", "effort", "pretest"}),     # dtv8/cli.py: --home, --effort, --pretest
    "dtv9": frozenset({"home", "effort", "pretest"}),
}


class EngineMissing(RuntimeError):
    """The engine's program is not installed where the bench expects it."""


def is_single(engine: str) -> bool:
    return engine.startswith("single:")


def single_member(engine: str) -> str:
    return engine.split(":", 1)[1]


def swhouse_root() -> Path:
    return Path(os.environ.get("SWHOUSE_ROOT") or (Path.home() / "swhouse"))


def _engine_env(engine: str) -> str:
    return "DTV9_BENCH_ENGINE_" + re.sub(r"[^A-Za-z0-9]", "_", engine).upper()


def base_engine(engine: str) -> str:
    """`dtv9@deadline` -> `dtv9`: an @label names a config VARIANT of the same engine (step 4 gate: the same team
    with two configs, `--variant deadline=FILE`). Results, pairs and folders keep the full label."""
    return engine.split("@", 1)[0]


def _engine_cmd(engine: str) -> list[str]:
    override = os.environ.get(_engine_env(engine)) or os.environ.get(_engine_env(base_engine(engine)))
    if override:
        return shlex.split(override)
    engine = base_engine(engine)
    if engine == "dtv9":
        return [sys.executable, str(REPO_ROOT / "dtv9.py")]
    if engine == "v1":
        return [str(Path.home() / ".local" / "bin" / "debating")]
    if re.fullmatch(r"dtv\d+", engine):
        return [sys.executable, str(swhouse_root() / "projects" / engine / f"{engine}.py")]
    return [engine]


def check_engine(engine: str) -> None:
    """Raise EngineMissing with a clear message if the engine's script/binary does not exist."""
    if is_single(engine):
        if not single_member(engine):
            raise EngineMissing(f"bench: engine {engine!r} names no member (use single:<member>)")
        return
    cmd = _engine_cmd(engine)
    target = cmd[-1] if cmd[0] == sys.executable else cmd[0]
    if os.sep in target:
        if not Path(target).exists():
            raise EngineMissing(f"bench: engine {engine!r} not found at {target}")
    elif shutil.which(target) is None:
        raise EngineMissing(f"bench: engine {engine!r} not found on PATH ({target})")


def common_caps(engines: list[str]) -> frozenset:
    """Capabilities shared by every team engine in the comparison (unknown engines support nothing)."""
    caps = [ENGINE_CAPS.get(base_engine(e), frozenset()) for e in engines if not is_single(e)]
    return frozenset.intersection(*caps) if caps else frozenset()


def brief_text(task: BenchTask) -> str:
    """The exact brief every engine (team or single) gets."""
    return task.brief.strip() + "\n"


def build_cmd(engine: str, task: BenchTask, workdir: Path, home: Path, caps: frozenset | None = None,
              off: str = "") -> list[str]:
    """Command line for one live team run. `home` is this run's own (fresh) home; `caps` = flags allowed in this
    comparison (default: the engine's own); `off` = members to leave out, the same for every engine."""
    caps = ENGINE_CAPS.get(base_engine(engine), frozenset()) if caps is None else caps
    caps = caps & ENGINE_CAPS.get(base_engine(engine), frozenset())
    cmd = _engine_cmd(engine) + [str(workdir), "--ask", f"@{workdir / 'bench-brief.md'}", "--consensus"]
    if off:
        cmd += ["--off", off]
    if task.build:
        cmd.append("--build")
    if task.test_cmd:
        cmd += ["--test", task.test_cmd]
    if "home" in caps:
        cmd += ["--home", str(home)]
    if "effort" in caps:
        cmd += ["--effort", "auto"]
    if "pretest" in caps and task.test_cmd:
        cmd += ["--pretest", task.test_cmd]
    return cmd


_USAGE_IN = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _empty_tokens() -> dict:
    return {"input_tokens": None, "output_tokens": None, "est_tokens": None, "usage_missing": 0, "calls": None,
            "measured_input_tokens": None, "measured_output_tokens": None, "cache_read_tokens": None,
            "measured_calls": None, "est_calls": None, "token_source": None, "est_source": None}


def _finish_tokens(out: dict, calls: int, missing: int, est: int, m_in: int, m_out: int, m_cache: int,
                   m_calls: int | None) -> dict:
    """Full input/output only when EVERY call was measured (cost-grade); the measured part is always kept."""
    known = calls > 0 and missing == 0 and est == 0
    any_measured = (m_calls or 0) > 0 if m_calls is not None else (m_in + m_out) > 0
    out.update({"calls": calls, "usage_missing": missing, "est_tokens": est or None,
                "input_tokens": m_in if known else None, "output_tokens": m_out if known else None,
                "measured_input_tokens": m_in if any_measured else None,
                "measured_output_tokens": m_out if any_measured else None,
                "cache_read_tokens": m_cache if any_measured else None, "measured_calls": m_calls})
    return out


def read_tokens(home: Path, transcript_bytes: int | None = None) -> dict:
    """Token accounting for one run home (dtv8/dtv9 layout; works for any engine writing these files).

    Sources, best first: `quality.jsonl` kind=call lines (exact per-call measured/estimated mix) ->
    `progress.json` totals (mix of calls unknown) -> `transcript_bytes` // CHARS_PER_TOKEN (a LOWER BOUND: the
    transcript holds each message once, not the context re-sent on every call). `input_tokens`/`output_tokens`
    stay None unless every call reported real usage; the measured part and the estimate are always separate."""
    out = _empty_tokens()
    qpath = Path(home) / "quality.jsonl"
    rows = []
    if qpath.is_file():
        for line in qpath.read_text(errors="replace").splitlines():
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("kind") == "call":
                rows.append(r)
    if rows:
        m_in = m_out = m_cache = est = missing = m_calls = e_calls = 0
        for r in rows:
            u = r.get("usage")
            if isinstance(u, dict) and u:
                m_calls += 1
                m_in += sum(int(u.get(k) or 0) for k in _USAGE_IN)
                m_out += int(u.get("output_tokens") or 0)
                m_cache += int(u.get("cache_read_input_tokens") or 0)
            elif "est_tokens" in r:
                e_calls += 1
                est += int(r.get("est_tokens") or 0)
            else:                                   # a call that should have reported usage but did not
                missing += 1
                e_calls += 1
                est += (int(r.get("prompt_bytes") or 0) + int(r.get("output_bytes") or 0)) // CHARS_PER_TOKEN
        out.update(token_source="quality.jsonl", est_calls=e_calls,
                   est_source=f"per-call bytes/{CHARS_PER_TOKEN} [hypothesis], LOWER BOUND (D-1b-9: 5-14x under on measured calls)" if est else None)
        return _finish_tokens(out, len(rows), missing, est, m_in, m_out, m_cache, m_calls)
    try:
        d = json.loads((Path(home) / "progress.json").read_text())
        t = d.get("tokens") if isinstance(d, dict) else None
    except (OSError, ValueError):
        t = None
    if isinstance(t, dict):
        est = int(t.get("est_tokens", 0))
        out.update(token_source="progress.json",
                   est_source=f"per-call bytes/{CHARS_PER_TOKEN} [hypothesis], LOWER BOUND (D-1b-9: 5-14x under on measured calls)" if est else None)
        return _finish_tokens(out, int(t.get("calls", 0)), int(t.get("usage_missing", 0)), est,
                              sum(int(t.get(k, 0)) for k in _USAGE_IN), int(t.get("output_tokens", 0)),
                              int(t.get("cache_read_input_tokens", 0)), None)
    if transcript_bytes:
        out.update(token_source="transcript", est_tokens=int(transcript_bytes) // CHARS_PER_TOKEN,
                   est_source=f"transcript bytes/{CHARS_PER_TOKEN}, LOWER BOUND (re-sent context not counted)")
    return out


def _transcript(out: str) -> tuple[Path | None, str]:
    m = re.search(r"(?m)^\s*transcript:\s*(.+?)\s*$", out or "")
    tpath = Path(m.group(1)) if m else None
    text = tpath.read_text(errors="replace") if (tpath and tpath.is_file()) else (out or "")
    return tpath, text


def _live_runner(engine: str, task: BenchTask, workdir: Path, home: Path, caps: frozenset | None = None,
                 *, off: str = "", timeout: float = 3600, token_budget: int | None = None,
                 log_dir: Path | None = None) -> TaskRun:
    from .metrics import parse as parse_log

    (workdir / "bench-brief.md").write_text(brief_text(task))
    cmd = build_cmd(engine, task, workdir, home, caps, off)
    t0 = time.monotonic()
    try:
        r = subprocess.run(cmd, cwd=workdir, capture_output=True, text=True, timeout=timeout)
        code, out, err, reason = r.returncode, r.stdout or "", r.stderr or "", ""
    except subprocess.TimeoutExpired as e:
        code, reason = -1, f"timeout after {timeout}s"
        out = e.stdout.decode(errors="replace") if isinstance(e.stdout, bytes) else (e.stdout or "")
        err = e.stderr.decode(errors="replace") if isinstance(e.stderr, bytes) else (e.stderr or "")
    wall = round(time.monotonic() - t0, 2)
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "stdout.txt").write_text(out)
        (log_dir / "stderr.txt").write_text(err)
    if code == 2 and not reason:
        reason = "engine could not run (exit 2)"
    tpath, ttext = _transcript(out)
    turns = parse_log(ttext)
    failed = sum(1 for x in turns if x["kind"] in ("failed", "interrupted"))
    total_bytes = len(ttext.encode("utf-8", "ignore"))
    correct, detail = task.verify(workdir, ttext)
    tok = read_tokens(home, transcript_bytes=total_bytes)
    return TaskRun(tier=task.tier, engine=engine, task_id=task.id, correct=correct, detail=detail, exit_code=code, wall_s=wall,
                   turns=len(turns), failed_turns=failed,
                   credits_est=round(len(turns) + 0.5 * failed + total_bytes / 50000.0, 2),
                   total_bytes=total_bytes, transcript_path=str(tpath) if tpath else None,
                   token_budget=token_budget, status="invalid" if reason else "ok", invalid_reason=reason, **tok)


SINGLE_SYSTEM = ("You are working alone on a task in the project folder {cwd}. Read the files there, do the task "
                 "completely in this reply, and write any files the task asks for into that folder. Do not ask "
                 "questions.")


def _single_runner(engine: str, task: BenchTask, workdir: Path, home: Path, *, caller=None,
                   token_budget: int | None = None, timeout: float = 3600, log_dir: Path | None = None) -> TaskRun:
    """One member, one call, the same brief and the same verifier as the team engines (no debate, no consensus).
    `caller` defaults to dtv9's real Runner over the config in `home` (tests pass a fake)."""
    name = single_member(engine)
    if caller is None:
        from .config import load_config
        from .runner import Runner, call_timeout
        cfg, _ = load_config(Path(home))
        if name not in cfg.get("agents", {}):
            return TaskRun(engine=engine, task_id=task.id, tier=task.tier, correct=False,
                           detail=f"no member {name!r} in config",
                           exit_code=2, wall_s=0.0, token_budget=token_budget, status="invalid",
                           invalid_reason=f"no member {name!r} in config")
        caller = Runner(cfg)
        call_timeout.set(int(timeout))
    system = SINGLE_SYSTEM.format(cwd=workdir)
    prompt = f"{system}\n\nTASK:\n{brief_text(task)}"
    (workdir / "bench-brief.md").write_text(brief_text(task))
    t0 = time.monotonic()
    reason, text = "", ""
    try:
        text = caller(name, prompt, system=system, can_write=True, cwd=workdir) or ""
    except Exception as e:  # noqa: BLE001 - any member failure makes the run invalid, never a crash of the bench
        reason = f"member call failed: {str(e)[:160]}"
    wall = round(time.monotonic() - t0, 2)
    take = getattr(caller, "take_usage", None)
    info = take() if callable(take) else None
    usage = (info or {}).get("usage") if isinstance(info, dict) else None
    if log_dir is not None:
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "reply.txt").write_text(text)
    correct, detail = task.verify(workdir, text)
    tok = {"input_tokens": None, "output_tokens": None, "usage_missing": 1, "measured_calls": 0, "est_calls": 1,
           "est_tokens": (len(prompt.encode()) + len(text.encode())) // CHARS_PER_TOKEN, "token_source": "reply",
           "est_source": f"prompt+reply bytes/{CHARS_PER_TOKEN}, LOWER BOUND (CLI context not counted)"}
    if usage:
        m_in = sum(int(usage.get(k, 0)) for k in _USAGE_IN)
        m_out = int(usage.get("output_tokens", 0))
        tok = {"input_tokens": m_in, "output_tokens": m_out, "usage_missing": 0, "est_tokens": None,
               "measured_input_tokens": m_in, "measured_output_tokens": m_out,
               "cache_read_tokens": int(usage.get("cache_read_input_tokens", 0)), "measured_calls": 1,
               "est_calls": 0, "token_source": "reply"}
    nbytes = len(text.encode("utf-8", "ignore"))
    return TaskRun(engine=engine, task_id=task.id, tier=task.tier, correct=correct, detail=detail,
                   exit_code=1 if reason else 0,
                   wall_s=wall, turns=1, failed_turns=1 if reason else 0,
                   credits_est=round(1 + (0.5 if reason else 0) + nbytes / 50000.0, 2), total_bytes=nbytes,
                   calls=1, token_budget=token_budget, status="invalid" if reason else "ok",
                   invalid_reason=reason, **tok)


def _dry_runner(engine: str, task: BenchTask, workdir: Path, home: Path) -> TaskRun:
    """Offline deterministic simulation for checking the harness without calling any AI. ENGINE-NEUTRAL: the
    engine name is only a label - every engine gets the same files, transcript and numbers, so identical (or
    different) engines give an exact 0.0 difference. Never a quality result."""
    if task.dry_dir is not None:
        _copy_tree(task.dry_dir, workdir)
    transcript = f"DRY simulation (engine-neutral): reference solution applied for task {task.id}."
    correct, detail = task.verify(workdir, transcript)
    s = DRY_SIM
    nbytes = len(transcript.encode("utf-8"))
    return TaskRun(engine=engine, task_id=task.id, tier=task.tier, correct=correct, detail=detail,
                   exit_code=0 if correct else 1, wall_s=s["wall_s"], turns=s["turns"],
                   failed_turns=s["failed_turns"],
                   credits_est=round(s["turns"] + 0.5 * s["failed_turns"] + nbytes / 50000.0, 2),
                   total_bytes=nbytes, input_tokens=s["input_tokens"], output_tokens=s["output_tokens"],
                   measured_input_tokens=s["input_tokens"], measured_output_tokens=s["output_tokens"],
                   cache_read_tokens=0, measured_calls=s["calls"], est_calls=0, token_source="dry",
                   usage_missing=0, calls=s["calls"])


# ----------------------------------------------------------------------------- statistics

def bootstrap_ci(diffs: list[float], *, b: int = BOOTSTRAP_B, seed: int = BOOTSTRAP_SEED) -> tuple[float, float] | None:
    """Percentile bootstrap 95% CI of the mean of per-task paired differences (resampling TASKS). n < 2 -> None."""
    n = len(diffs)
    if n < 2:
        return None
    rng = random.Random(seed)
    means = sorted(sum(diffs[rng.randrange(n)] for _ in range(n)) / n for _ in range(b))
    lo = means[int(0.025 * (b - 1))]
    hi = means[int(round(0.975 * (b - 1)))]
    return round(lo, 6), round(hi, 6)


def _mean(xs):
    xs = list(xs)
    return sum(xs) / len(xs) if xs else None


def per_task_means(runs: list[TaskRun], engine: str) -> dict[str, dict]:
    """Valid runs of one engine, repeats averaged inside each task (repeats are not independent tasks)."""
    by: dict[str, list[TaskRun]] = {}
    for r in runs:
        if r.engine == engine and r.status == "ok":
            by.setdefault(r.task_id, []).append(r)
    out = {}
    for tid, rs in by.items():
        toks = [r.tokens for r in rs]
        out[tid] = {"quality": _mean(float(bool(r.correct)) for r in rs),
                    "wall_s": _mean(r.wall_s for r in rs),
                    "tokens": None if any(t is None for t in toks) else _mean(toks)}
    return out


def _spend_flag(a: float | None, b: float | None) -> str:
    if a is None or b is None:
        return "unverifiable"
    lo, hi = sorted((a, b))
    if lo == hi:
        return "matched"
    if lo <= 0:
        return "mismatch"
    return "mismatch" if hi / lo - 1 > BUDGET_TOLERANCE else "matched"


def paired_compare(runs: list[TaskRun], a: str, b: str, *, seed: int = BOOTSTRAP_SEED, b_reps: int = BOOTSTRAP_B) -> dict:
    """Paired by task: diff = a - b per task (quality, wall_s, tokens), bootstrap CI over tasks, budget flags."""
    ma, mb = per_task_means(runs, a), per_task_means(runs, b)
    common = sorted(set(ma) & set(mb))
    res: dict = {"a": a, "b": b, "paired_tasks": len(common)}
    for metric in ("quality", "wall_s", "tokens"):
        vals = [(ma[t][metric], mb[t][metric]) for t in common]
        if not vals or any(x is None or y is None for x, y in vals):
            res[metric] = {"mean_a": None, "mean_b": None, "mean_diff": None, "ci95": None,
                           "note": "unknown (missing values)" if vals else "no paired tasks"}
            continue
        diffs = [x - y for x, y in vals]
        ci = bootstrap_ci(diffs, b=b_reps, seed=seed)
        res[metric] = {"mean_a": round(_mean(x for x, _ in vals), 6), "mean_b": round(_mean(y for _, y in vals), 6),
                       "mean_diff": round(_mean(diffs), 6), "ci95": list(ci) if ci else None,
                       "discordant": sum(1 for d in diffs if d != 0)}
    q = res["quality"]
    notes = []
    if len(common) < MIN_PAIRED_TASKS:
        notes.append(f"fewer than {MIN_PAIRED_TASKS} paired tasks")
    if q.get("discordant") == 0:
        notes.append("no discordant tasks (a tie CI of [0, 0] is not evidence of equality)")
    q["verdict"] = ("inconclusive: " + "; ".join(notes)) if notes else "see ci95"
    res["token_budget_flag"] = _spend_flag(res["tokens"]["mean_a"], res["tokens"]["mean_b"])
    res["time_budget_flag"] = _spend_flag(res["wall_s"]["mean_a"], res["wall_s"]["mean_b"])
    return res


# ----------------------------------------------------------------------------- aggregation & reporting

def compare_results(runs: list[TaskRun]) -> dict:
    """Per-engine totals over VALID runs (invalid runs are counted, not graded) + quality per token/minute.
    Cost-grade tokens (every call measured) and the measured part / estimates of partial runs are kept apart."""
    by_eng: dict[str, dict] = {}
    for r in runs:
        d = by_eng.setdefault(r.engine, {"tasks": 0, "passed": 0, "invalid": 0, "wall_s": 0.0, "turns": 0,
                                         "failed_turns": 0, "credits_est": 0.0, "total_bytes": 0,
                                         "input_tokens": 0, "output_tokens": 0, "tokens_missing_runs": 0,
                                         "est_tokens": 0, "calls": 0, "calls_unknown_runs": 0,
                                         "measured_input_tokens": 0, "measured_output_tokens": 0,
                                         "cache_read_tokens": 0, "measured_calls": 0, "est_calls": 0,
                                         "est_runs": 0, "est_sources": []})
        if r.status != "ok":
            d["invalid"] += 1
            continue
        d["tasks"] += 1
        d["passed"] += int(bool(r.correct))
        d["wall_s"] = round(d["wall_s"] + r.wall_s, 3)
        d["turns"] += r.turns
        d["failed_turns"] += r.failed_turns
        d["credits_est"] = round(d["credits_est"] + r.credits_est, 2)
        d["total_bytes"] += r.total_bytes
        d["est_tokens"] += int(r.est_tokens or 0)
        d["measured_input_tokens"] += int(r.measured_input_tokens or 0)
        d["measured_output_tokens"] += int(r.measured_output_tokens or 0)
        d["cache_read_tokens"] += int(r.cache_read_tokens or 0)
        d["measured_calls"] += int(r.measured_calls or 0)
        d["est_calls"] += int(r.est_calls or 0)
        if r.est_tokens:
            d["est_runs"] += 1
            if r.est_source and r.est_source not in d["est_sources"]:
                d["est_sources"].append(r.est_source)
        if r.tokens is None:
            d["tokens_missing_runs"] += 1
        else:
            d["input_tokens"] += r.input_tokens
            d["output_tokens"] += r.output_tokens
        if r.calls is None:
            d["calls_unknown_runs"] += 1
        else:
            d["calls"] += r.calls
    for d in by_eng.values():
        n = d["tasks"]
        d["pass_rate"] = round(d["passed"] / n, 3) if n else 0.0
        d["runs"] = n
        d["mean_wall_s"] = round(d["wall_s"] / n, 3) if n else 0.0
        d["mean_credits_est"] = round(d["credits_est"] / n, 3) if n else 0.0
        if d["tokens_missing_runs"] or not n:
            d["input_tokens"] = d["output_tokens"] = None
            d["mean_tokens"] = None
        else:
            d["mean_tokens"] = round((d["input_tokens"] + d["output_tokens"]) / n, 3)
        d["quality_per_1k_tokens"] = (round(1000 * d["pass_rate"] / d["mean_tokens"], 6)
                                      if d["mean_tokens"] else None)
        d["quality_per_minute"] = round(60 * d["pass_rate"] / d["mean_wall_s"], 6) if d["mean_wall_s"] else None
    return {"engines": by_eng, "runs": [r.to_dict() for r in runs]}


def tier_results(runs: list[TaskRun]) -> dict:
    """compare_results() per tier ({tier: {engine: totals}})."""
    out = {}
    for tier in sorted({r.tier for r in runs}):
        out[tier] = compare_results([r for r in runs if r.tier == tier])["engines"]
    return out


def gate_summary(summary: dict, engine: str) -> dict:
    """The dict evolve.bench_not_worse() reads: {mode, runs, pass_rate, wall_s, credits_est} (per-run means)."""
    d = summary.get("engines", {}).get(engine)
    if not d:
        return {}
    return {"mode": summary.get("mode", "dry"), "runs": d["runs"], "pass_rate": d["pass_rate"],
            "wall_s": d["mean_wall_s"], "credits_est": d["mean_credits_est"]}


def smoke_summary(summary: dict, engine: str, exit_code: int = 0) -> dict:
    """The dict evolve.bench_smoke_ok() reads (b8): {mode, exit_code, verified_tasks} - which task verifiers RAN for
    `engine` (pass or fail does not matter: dry is a harness smoke check, not a quality number)."""
    ran = sorted({r.get("task_id") for r in summary.get("runs", [])
                  if r.get("engine") == engine and isinstance(r.get("detail"), str)})
    return {"mode": summary.get("mode", "dry"), "exit_code": exit_code, "verified_tasks": ran}


def _safe(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def run_benchmark(engines: list[str], tasks: list[BenchTask] | None = None, *, mode: str = "dry",
                  runner: Callable[..., TaskRun] | None = None, home: Path | None = None, repeat: int = 1,
                  out: Path | None = None, off: str = "", config: Path | None = None,
                  token_budget: int | None = None, timeout: float = 3600, seed: int = BOOTSTRAP_SEED,
                  tasks_dir: Path | None = None, variants: dict | None = None) -> dict:
    """Run every (repeat, task, engine) once, sequentially. Engine order rotates per task and repeat so drift hits
    every side. With `out`, each run is appended to `<out>/runs.jsonl` as soon as it finishes and work folders,
    homes and logs are kept under `<out>/runs/`.
    variants: {engine label: config file} for `engine@label` engines (replaces `config` for that side only)."""
    variants = {k: Path(v) for k, v in (variants or {}).items()}
    for eng in engines:
        if "@" in eng and eng not in variants:
            raise ValueError(f"engine {eng!r} has an @label but no --variant {eng}=FILE")
    chosen = list(tasks or BUILTIN_TASKS)
    repeat = max(1, int(repeat))
    tdir = Path(tasks_dir) if tasks_dir else TASKS_DIR
    if mode == "live" and runner is None:
        for eng in engines:
            check_engine(eng)              # fail fast with a clear message, before spending any credits
    caps = common_caps(engines)
    runs: list[TaskRun] = []
    keep = out is not None
    tmp = None if keep else tempfile.TemporaryDirectory(prefix="dtv9-bench-")
    base = Path(out) if keep else Path(tmp.name)
    base.mkdir(parents=True, exist_ok=True)
    jsonl = base / "runs.jsonl" if keep else None
    tier_dirs = {tdir} if tasks_dir else {tier_dir(t.tier, config) for t in chosen}
    task_sets = {d.parent.name + "/" + d.name: {"sha256": task_set_digest(d),
                                                "problems": check_sha256sums(d) if d.is_dir() else ["tasks dir missing"]}
                 for d in sorted(tier_dirs)}
    only = next(iter(task_sets.values())) if len(task_sets) == 1 else None
    meta = {"mode": mode, "engine_names": list(engines), "repeat": repeat, "shared_flags": sorted(caps), "off": off,
            "token_budget": token_budget, "seed": seed, "bootstrap_b": BOOTSTRAP_B,
            "variants": {k: {"file": str(v), "sha256": hashlib.sha256(v.read_bytes()).hexdigest()}
                         for k, v in variants.items()},
            "tasks": [t.id for t in chosen], "tiers": sorted({t.tier for t in chosen}), "task_sets": task_sets,
            "task_set_sha256": only["sha256"] if only else hashlib.sha256(json.dumps(
                {k: v["sha256"] for k, v in task_sets.items()}, sort_keys=True).encode()).hexdigest(),
            "task_hash_problems": [f"{k}: {p}" if not only else p for k, v in task_sets.items() for p in v["problems"]]}
    try:
        if keep:
            (base / "meta.json").write_text(json.dumps(meta, indent=1))
        for rep in range(repeat):
            for ti, task in enumerate(chosen):
                k = (ti + rep) % len(engines) if engines else 0
                for eng in engines[k:] + engines[:k]:
                    rdir = base / "runs" / f"{_safe(eng)}-{task.id}-r{rep}"
                    work = rdir / "work"
                    work.mkdir(parents=True, exist_ok=True)
                    rhome = (Path(home) / _safe(eng) / f"{task.id}-r{rep}") if home else (rdir / "home")
                    rhome.mkdir(parents=True, exist_ok=True)
                    if variants.get(eng) or config:
                        shutil.copy2(variants.get(eng) or config, rhome / "config.json")
                    task.setup(work)
                    if runner is not None:
                        r = runner(eng, task, work, rhome)
                    elif mode != "live":
                        r = _dry_runner(eng, task, work, rhome)
                    elif is_single(eng):
                        r = _single_runner(eng, task, work, rhome, token_budget=token_budget, timeout=timeout,
                                           log_dir=rdir)
                    else:
                        r = _live_runner(eng, task, work, rhome, caps, off=off, timeout=timeout,
                                         token_budget=token_budget, log_dir=rdir)
                    r.repeat = rep
                    r.tier = task.tier
                    if r.token_budget is None:
                        r.token_budget = token_budget
                    runs.append(r)
                    if jsonl is not None:
                        with jsonl.open("a") as fh:
                            fh.write(json.dumps(r.to_dict()) + "\n")
        res = compare_results(runs)
        res["by_tier"] = tier_results(runs)
        res.update(meta)
        res["pairs"] = [paired_compare(runs, engines[0], e, seed=seed) for e in engines[1:]]
        if keep:
            res["out"] = str(base)
            (base / "summary.json").write_text(json.dumps(res, indent=1))
        return res
    finally:
        if tmp is not None:
            tmp.cleanup()


def _fmt(x, spec=".2f", none="unknown"):
    return none if x is None else format(x, spec)


def format_comparison(summary: dict) -> str:
    lines = []
    if summary.get("mode", "dry") != "live":
        lines.append("DRY RUN: engine-neutral simulation (reference solutions, identical numbers for every engine) "
                     "- a harness smoke check, NOT a quality result.")
    probs = summary.get("task_hash_problems") or []
    if probs:
        lines.append(f"WARNING: task set does not match SHA256SUMS ({len(probs)} problem(s), first: {probs[0]})")
    lines.append(f"{'engine':<18}{'passed':>8}{'rate':>6}{'inval':>6}{'wall s':>10}{'calls':>7}"
                 f"{'tokens':>11}{'q/1k tok':>10}{'q/min':>8}")
    for eng, d in summary["engines"].items():
        frac = f"{d['passed']}/{d['tasks']}"
        tok = (d["input_tokens"] + d["output_tokens"]) if d.get("input_tokens") is not None else None
        lines.append(f"{eng:<18}{frac:>8}{100 * d['pass_rate']:>5.0f}%{d['invalid']:>6}{d['wall_s']:>10.2f}"
                     f"{d['calls']:>7}{_fmt(tok, 'd'):>11}{_fmt(d['quality_per_1k_tokens'], '.4f'):>10}"
                     f"{_fmt(d['quality_per_minute'], '.3f'):>8}")
        if d.get("tokens_missing_runs"):
            lines.append(f"{'':<18}cost tokens unknown for {d['tokens_missing_runs']} run(s); measured part: "
                         f"in {d.get('measured_input_tokens', 0)} (cache read {d.get('cache_read_tokens', 0)}) "
                         f"out {d.get('measured_output_tokens', 0)} over {d.get('measured_calls', 0)} call(s)")
            if d.get("est_tokens"):
                lines.append(f"{'':<18}+ est_tokens ~{d['est_tokens']} over {d.get('est_calls', 0)} call(s) "
                             f"[estimate, not a cost: {'; '.join(d.get('est_sources') or ['?'])}]")
    by_tier = summary.get("by_tier") or {}
    if len(by_tier) > 1:
        lines.append("\nPer tier (pass rate):")
        for tier, engs in by_tier.items():
            lines.append(f"  {tier}: " + ", ".join(f"{e} {d['passed']}/{d['tasks']}" for e, d in engs.items()))
    for p in summary.get("pairs", []):
        q = p["quality"]
        lines.append(f"\nPaired {p['a']} - {p['b']} over {p['paired_tasks']} task(s), bootstrap over tasks "
                     f"(B={summary.get('bootstrap_b')}, seed={summary.get('seed')}):")
        for m in ("quality", "wall_s", "tokens"):
            x = p[m]
            ci = x.get("ci95")
            lines.append(f"  {m:<8} diff {_fmt(x.get('mean_diff'), '+.4f')}  95% CI "
                         f"{'[%.4f, %.4f]' % tuple(ci) if ci else 'n/a'}  {x.get('note', '')}")
        lines.append(f"  quality verdict: {q.get('verdict', 'n/a')}")
        lines.append(f"  token budget: {p['token_budget_flag']}   time budget: {p['time_budget_flag']}"
                     f"   (mismatch = spend differs by > {int(BUDGET_TOLERANCE * 100)} %)")
    lines.append("\nPer-run details:")
    for r in summary["runs"]:
        mark = "INVALID" if r.get("status") != "ok" else ("PASS" if r["correct"] else "FAIL")
        lines.append(f"  [{mark}] {r['engine']:<14} {r['task_id']:<22} r{r.get('repeat', 0)} ({r['wall_s']:.2f}s) "
                     f"- {r.get('invalid_reason') or r['detail']}")
    if summary.get("out"):
        lines.append(f"\nresults: {summary['out']}")
    return "\n".join(lines)


def _lcb_preflight(mode: str, config: Path | None, out_dirs: list) -> str:
    """Refusals for `--tier lcb` (fail closed, before any credits are spent); '' = go. Also hides the tier folder and
    the LCB source folder from every build shell of this process and its child engines (DTV9_BUILD_HIDE_DIRS)."""
    from . import lcb
    d = tier_dir("lcb", config)
    if mode != "live":
        return ("tier lcb has no reference solutions, so a dry run would only report 0/N; "
                "use --mode live (the verifier itself is covered by tests/test_lcb_tier.py)")
    if inside_repo(d):
        return f"lcb tier folder {d} is inside the repo; third-party problems must stay outside {REPO_ROOT}"
    for v in out_dirs:
        if v and inside_repo(Path(v)):
            return f"{v} is inside the repo; lcb transcripts hold third-party problem text, keep them outside"
    if not (d / "SHA256SUMS").is_file():
        return f"lcb tier folder {d} missing or not built (run tools/lcb_tier.py; or set bench_lcb_dir / " \
               f"DTV9_BENCH_LCB_DIR)"
    rd = d.resolve()
    if not any(rd == Path(h) or Path(h) in rd.parents for h in lcb.SANDBOX_HIDDEN):
        return (f"lcb tier folder {d} is not under a folder the solution sandbox hides ({', '.join(lcb.SANDBOX_HIDDEN)}); "
                "a solution could read the hidden tests")
    if lcb.sandbox_status() == "none":
        return "no working bwrap sandbox for running solutions (set DTV9_LCB_ALLOW_NO_SANDBOX=1 to run unisolated)"
    hide = [str(d)]
    try:
        src = json.loads((d / "manifest.json").read_text()).get("source")
        if src:
            hide.append(str(Path(src).parent))
    except (OSError, ValueError, AttributeError):
        pass
    old = os.environ.get("DTV9_BUILD_HIDE_DIRS", "")
    os.environ["DTV9_BUILD_HIDE_DIRS"] = os.pathsep.join([x for x in old.split(os.pathsep) if x] + hide)
    return ""


def bench_main(argv: list[str]) -> int:
    """`dtv9 bench [--mode dry|live] [--engines dtv9,dtv8,single:<member>] [--tasks ids] [--repeat N] [--json]`."""
    import argparse

    if argv[:1] == ["--home"] and argv[2:3] and argv[2] in ("calibrate", "freeze"):
        argv = argv[2:]                                       # `dtv9 --home X bench calibrate`: home unused here
    if argv and argv[0] in ("calibrate", "freeze"):          # step 1c subcommands
        from . import calibrate as cal
        return (cal.calibrate_main if argv[0] == "calibrate" else cal.freeze_main)(argv[1:])
    ap = argparse.ArgumentParser(prog="dtv9 bench", description="compare debate engines on the frozen task sets")
    ap.add_argument("--mode", choices=("dry", "live"), default="dry",
                    help="dry = engine-neutral offline harness check (no AI calls); live = run real engines")
    ap.add_argument("--engines", default="dtv9,dtv8",
                    help="comma-separated: dtv9, dtvN (swhouse layout), v1, single:<member>; first = side A")
    ap.add_argument("--tier", choices=(*TIERS, *EXTERNAL_TIERS, "all"), default="v1",
                    help="task tier: v1 = easy (default), v2 = harder (step 1b), v3 = adversarially filtered (1c, "
                    "once frozen), lcb = public LiveCodeBench hard tier (1d, built by tools/lcb_tier.py outside the repo, live "
                    "only, never part of all), all = every in-repo tier, reported per tier")
    ap.add_argument("--tasks", default="", help="comma-separated task ids within the tier (default: all)")
    ap.add_argument("--home", metavar="DIR", help="parent folder for the per-run engine homes")
    ap.add_argument("--repeat", "--repeats", dest="repeat", type=int, default=1, help="runs per engine per task")
    ap.add_argument("--out", metavar="DIR", help="keep results here (runs.jsonl written after every run); "
                    "live default: a new dtv9-bench-* folder in the temp dir")
    ap.add_argument("--off", default="", help="members every team engine leaves out (recorded; same for all)")
    ap.add_argument("--config", metavar="FILE", help="config.json copied into every run home (same team for all)")
    ap.add_argument("--variant", action="append", default=[], metavar="LABEL=FILE",
                    help="config for engine LABEL (e.g. dtv9@deadline=cfg.json): same engine, another config "
                    "(replaces --config for that side)")
    ap.add_argument("--token-budget", type=int, default=None, help="declared token budget per run (recorded)")
    ap.add_argument("--timeout", type=float, default=3600, help="seconds per live run before it is marked invalid")
    ap.add_argument("--seed", type=int, default=BOOTSTRAP_SEED, help="bootstrap seed")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    variants = {}
    for v in args.variant:
        label, sep, f = v.partition("=")
        if not sep or not Path(f).expanduser().is_file():
            print(f"bench: --variant {v!r}: want LABEL=FILE with an existing file", file=sys.stderr)
            return 2
        variants[label.strip()] = Path(f).expanduser().resolve()
    if any("@" in e and e not in variants for e in engines):
        print("bench: every engine@label needs --variant engine@label=FILE", file=sys.stderr)
        return 2
    want = {t.strip() for t in args.tasks.split(",") if t.strip()}
    cfg_path = Path(args.config).resolve() if args.config else None
    if args.tier == "lcb":
        err = _lcb_preflight(args.mode, cfg_path, [args.out, args.home])
        if err:
            print(f"bench: {err}", file=sys.stderr)
            return 2
    try:
        pool = tier_tasks(args.tier, cfg_path)
    except ValueError as e:
        print(f"bench: {e}", file=sys.stderr)
        return 2
    tasks = [t for t in pool if not want or t.id in want]
    if not tasks or (want and len(tasks) != len(want)):
        print(f"bench: unknown task(s); available: {', '.join(t.id for t in pool)}", file=sys.stderr)
        return 2
    out = Path(args.out).resolve() if args.out else None   # absolute: engines run in another cwd
    if args.mode == "live":
        for name in tier_names(args.tier):
            probs = check_sha256sums(tier_dir(name, cfg_path))
            if probs:
                print(f"bench: frozen task set changed (tier {name}: {'; '.join(probs[:3])}); refusing a live run",
                      file=sys.stderr)
                return 2
        for flag, val in (("--out", out), ("--home", args.home)):
            if val and inside_repo(Path(val)):
                print(f"bench: {flag} {val} is inside the repo, next to gold answers and hidden tests; "
                      f"use a folder outside {REPO_ROOT}", file=sys.stderr)
                return 2
        if out is None:
            out = Path(tempfile.mkdtemp(prefix="dtv9-bench-"))
    try:
        res = run_benchmark(engines, tasks, mode=args.mode, home=Path(args.home).resolve() if args.home else None,
                            repeat=args.repeat, out=out, off=args.off,
                            config=Path(args.config).resolve() if args.config else None, token_budget=args.token_budget,
                            timeout=args.timeout, seed=args.seed, variants=variants)
    except EngineMissing as e:
        print(str(e), file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        print(format_comparison(res))
    return 0
