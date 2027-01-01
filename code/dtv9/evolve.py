"""Weekly Hardware & Software Self-Evolution Engine (`dtv9 evolve`).

Acts as a principal HW + SW engineer for the debate team itself:
  1. Detects hardware moves/upgrades (CPU cores/ISA, RAM, GPU/VRAM, NPU, TPU, ML frameworks) via `hardware.py`.
  2. Tracks a weekly cadence (default every 7 days) + hardware-upgrade triggers in `<DTV9_HOME>/evolution_state.json`.
  3. Performs an automated engineering audit before every evolution cycle:
       * Hardware profile + diff vs previous PC + concrete HW tuning recommendations;
       * Model roster scan (upgrades, new free models, replaced/removed retired models via `models.py`);
       * AST code structure & complexity audit of the current codebase (module sizes, large functions, hotspots);
       * Historical quality & performance metrics (`quality.py`, `metrics.py`).
  4. Prepares a brand-new sibling folder (`dtv9`, `dtv9`, ..., NEVER overwriting the running version!) with
     `prev_ref/`, `hw_profile.json`, `.debating.md`, and `brief-dtv<N>.md`, then runs the debate team itself
     (rounds -> fact-check -> consensus -> build -> strict verify -> unit tests) + benchmark comparison!
  5. Manages a single tagged weekly user crontab entry (`dtv9 evolve schedule install|remove|status`).
"""
from __future__ import annotations

import ast
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import bench, hardware, models, progress, quality
from .config import atomic_write, load_config, save_config
from .proc import run_group

STATE_FILE = "evolution_state.json"
CRON_TAG = "# dtv9-weekly-evolve"
DEFAULT_INTERVAL_DAYS = 7


@dataclass
class EvolutionCheck:
    due: bool
    reasons: list[str] = field(default_factory=list)
    days_since_last: float | None = None
    interval_days: int = DEFAULT_INTERVAL_DAYS
    hw_profile: dict = field(default_factory=dict)
    hw_diff: dict = field(default_factory=dict)
    model_changes: list[dict] = field(default_factory=list)
    next_version: str = "dtv9"
    next_dir: str = ""

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


RELEASE_FILE = "RELEASED"
MIN_BENCH_PAIRS = 3          # paired live runs per engine before "not worse" means anything
BENCH_WALL_SLACK = 1.10      # dtv9 may be at most 10% slower than the previous version


def bench_not_worse(new: dict, old: dict) -> tuple[bool, list[str]]:
    """Non-inferiority check on bench summaries {runs, pass_rate, wall_s, credits_est}. Dry-run numbers never count."""
    why = []
    for label, b in (("new", new), ("old", old)):
        if not b or b.get("mode") != "live":
            why.append(f"{label} bench is not a live run")
        elif int(b.get("runs", 0)) < MIN_BENCH_PAIRS:
            why.append(f"{label} bench has {b.get('runs', 0)} runs (< {MIN_BENCH_PAIRS})")
    if why:
        return False, why
    if new["pass_rate"] < old["pass_rate"]:
        why.append(f"pass_rate {new['pass_rate']} < {old['pass_rate']}")
    if new["wall_s"] > BENCH_WALL_SLACK * old["wall_s"]:
        why.append(f"wall_s {new['wall_s']} > {BENCH_WALL_SLACK}x {old['wall_s']}")
    if new["credits_est"] > old["credits_est"]:
        why.append(f"credits_est {new['credits_est']} > {old['credits_est']}")
    return not why, why


def bench_smoke_ok(smoke: dict | None) -> tuple[bool, list[str]]:
    """b8 / design2 §0 (the owner 2026-12-26 23:24 "skip benchmark"): the bench part of the RELEASED gate is a SMOKE
    check only: `bench --mode dry` exited 0 AND every built-in task's harness verifier ran. Dry pass_rate / wall_s /
    credits_est are simulated and are deliberately NOT compared (they are not evidence of a gain)."""
    from .bench import BUILTIN_TASKS
    if not isinstance(smoke, dict) or not smoke:
        return False, ["no dry bench smoke result"]
    why = []
    if smoke.get("mode") != "dry":
        why.append(f"bench smoke mode is {smoke.get('mode')!r}, not 'dry'")
    if smoke.get("exit_code") != 0:
        why.append(f"bench --mode dry exit code {smoke.get('exit_code')!r}, not 0")
    missing = sorted({t.id for t in BUILTIN_TASKS} - set(smoke.get("verified_tasks") or ()))
    if missing:
        why.append(f"bench verifier did not run for: {', '.join(missing)}")
    return not why, why


def can_release(*, tests_ok: bool, review_verdict: str, bench_smoke: dict | None = None,
                bench_new: dict | None = None, bench_old: dict | None = None,
                numbers: list[dict] | None = None, open_claims: list[dict] | None = None,
                artifact_failures: list[dict] | None = None) -> tuple[bool, list[str]]:
    """The single RELEASED gate (.debating.md, b8): all tests pass AND strict review PASS AND dry bench smoke OK.
    A live bench (bench_new/bench_old) is optional and informational: it is recorded, never required, never blocks.
    Step 2 (#i6/#i32): declared numbers (NUMBERS.json in the target, or `numbers=`) must pass numbers.check_records;
    `open_claims` (fact-check rows still OPEN/DISPUTED that the release relies on) block with their reasons.
    Step 3 (#i44): `artifact_failures` from artifacts.check_artifacts block with field + reason."""
    from . import numbers as _numbers
    why = [] if tests_ok else ["unit tests did not all pass"]
    if (review_verdict or "").strip().upper() != "PASS":
        why.append(f"strict review verdict is {review_verdict!r}, not PASS")
    why += bench_smoke_ok(bench_smoke)[1]
    if numbers:
        why += [f"declared number: {w}" for w in _numbers.check_records(numbers)[1]]
    for r in open_claims or []:
        why.append(f"unsettled claim [{r.get('status')}]: {str(r.get('claim'))[:120]} ({r.get('reason') or 'no reason'})")
    for f in artifact_failures or []:
        why.append(f"artifact {f.get('field')}: {f.get('reason')}")
    return not why, why


def load_declared_numbers(target_dir: Path) -> list[dict] | None:
    """<target>/NUMBERS.json (a list of number records) if present; a malformed file is itself a blocker."""
    p = Path(target_dir) / "NUMBERS.json"
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [{"name": "NUMBERS.json", "value": None, "source": "", "date": "", "unit": "",
                 "_error": str(e)[:120]}]
    return data if isinstance(data, list) else [{"name": "NUMBERS.json", "value": None}]


def load_artifact_failures(target_dir: Path, home: Path | None = None) -> list[dict] | None:
    """Step 3: None if the target has no ARTIFACTS.json (opt-in); otherwise the failure list (maybe empty).
    A missing ledger or a malformed schema is itself a failure — never the open_claims 'no session -> []' path."""
    from .artifacts import SCHEMA_FILE, check_artifacts
    from .config import home_dir
    if not (Path(target_dir) / SCHEMA_FILE).is_file():
        return None
    ok, failures = check_artifacts(Path(target_dir), home=Path(home) if home else home_dir())
    real = [f for f in failures if not f.get("warning")]
    return [] if ok else real


def write_released(target_dir: Path, **evidence) -> tuple[bool, list[str]]:
    """Write <target>/RELEASED (with the evidence) only if can_release() says so; otherwise never touch it.
    Step 2: the target's NUMBERS.json (declared numbers) is checked even if the caller did not pass `numbers`.
    Step 3: ARTIFACTS.json is checked the same way."""
    home = evidence.pop("home", None)
    if evidence.get("numbers") is None:
        declared = load_declared_numbers(target_dir)
        if declared is not None:
            evidence["numbers"] = declared
    if evidence.get("artifact_failures") is None:
        loaded = load_artifact_failures(target_dir, home=home)
        if loaded is not None:
            evidence["artifact_failures"] = loaded
    ok, why = can_release(**evidence)
    if ok:
        info = {}
        if evidence.get("bench_new") is not None:
            info["live_bench_not_worse"] = bench_not_worse(evidence.get("bench_new"), evidence.get("bench_old"))[0]
        (Path(target_dir) / RELEASE_FILE).write_text(json.dumps(
            {"released_at": dt.datetime.now().isoformat(timespec="seconds"), "bench_mode": "dry-smoke",
             **info, **evidence}, indent=2) + "\n")
    return ok, why


def run_unit_tests(target_dir: Path, timeout: int = 1800) -> bool:
    """Re-run the child's fake-member suite ourselves; never trust a self-reported pass."""
    try:
        r = subprocess.run(["python3", "-m", "unittest", "discover", "-s", "tests"], cwd=target_dir,
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def open_claims_for(home: Path, target_dir: Path) -> list[dict]:
    """Step 2 (#i32): OPEN/DISPUTED fact-check rows of the NEWEST session (in <home>/sessions) that ran on
    `target_dir` - the run that built it. Read from the session sidecar the room persisted (findings.rows), so the
    gate sees the resolver's statuses, not what a member said. No session for the target -> []."""
    try:
        want = Path(target_dir).resolve()
    except OSError:
        return []
    for p in sorted((Path(home) / "sessions").glob("*.state.json"), reverse=True):
        try:
            st = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        proj = st.get("project_realpath")
        if not proj or Path(proj).resolve() != want:
            continue
        rows = ((st.get("findings") or {}).get("rows")) or []
        return [{"status": r.get("status"), "claim": r.get("claim"), "reason": r.get("reason")}
                for r in rows if isinstance(r, dict) and r.get("status") in ("OPEN", "DISPUTED")]
    return []


def verify_release(target_dir: Path, tests_runner=run_unit_tests, *,
                   open_claims: list[dict] | None = None,
                   artifact_failures: list[dict] | None = None,
                   home: Path | None = None) -> tuple[bool, str]:
    """A child counts as released only if it wrote RELEASED and its tests pass when evolve re-runs them.
    A RELEASED file whose tests fail is renamed RELEASED.revoked so sharedlib.team never picks it up.
    Step 2: the build run's OPEN/DISPUTED fact-check claims (open_claims_for) also revoke it, with their reasons
    (the child's own write_released call cannot see them, so this is the mechanical build-end gate).
    Step 3: declared artifacts that fail the ledger bind also revoke it."""
    f = Path(target_dir) / RELEASE_FILE
    if not f.exists():
        return False, "no RELEASED file (built, not released)"
    if open_claims:
        os.replace(f, f.with_name(RELEASE_FILE + ".revoked"))
        first = open_claims[0]
        return False, (f"RELEASED revoked: {len(open_claims)} fact-check claim(s) not settled by code "
                       f"(first: [{first.get('status')}] {str(first.get('claim'))[:100]} - "
                       f"{first.get('reason') or 'no reason'})")
    fails = artifact_failures if artifact_failures is not None else load_artifact_failures(target_dir, home=home)
    if fails:
        os.replace(f, f.with_name(RELEASE_FILE + ".revoked"))
        first = fails[0]
        return False, (f"RELEASED revoked: {len(fails)} artifact field(s) failed the ledger bind "
                       f"(first: {first.get('field')}: {first.get('reason')})")
    if not tests_runner(Path(target_dir)):
        os.replace(f, f.with_name(RELEASE_FILE + ".revoked"))
        return False, "RELEASED revoked: unit tests fail on re-run"
    return True, "released"


def load_state(home: Path) -> dict:
    p = Path(home) / STATE_FILE
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(home: Path, state: dict) -> Path:
    p = Path(home) / STATE_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    atomic_write(p, json.dumps(state, indent=2, sort_keys=True))
    return p


def current_project_root() -> Path:
    return Path(__file__).resolve().parent.parent


def next_dtv_version(projects_root: Path) -> tuple[str, Path]:
    """Find the next unused `dtv<N>` folder name (e.g. `dtv9`) inside `projects_root`."""
    projects_root = Path(projects_root)
    max_n = 6
    if projects_root.is_dir():
        for p in projects_root.iterdir():
            m = re.fullmatch(r"dtv(\d+)", p.name)
            if m:
                max_n = max(max_n, int(m.group(1)))
    name = f"dtv{max_n + 1}"
    return name, projects_root / name


def audit_codebase(pkg_dir: Path) -> dict:
    """AST-based software engineering audit of module sizes, large functions, and complexity hotspots."""
    pkg_dir = Path(pkg_dir)
    modules = []
    hotspots = []
    total_lines = 0
    for py in sorted(pkg_dir.glob("*.py")):
        src = py.read_text(errors="replace")
        lines = src.splitlines()
        nlines = len(lines)
        total_lines += nlines
        funcs = 0
        try:
            tree = ast.parse(src, filename=str(py))
        except SyntaxError:
            modules.append({"file": py.name, "lines": nlines, "functions": 0})
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                funcs += 1
                span = (getattr(node, "end_lineno", node.lineno) - node.lineno) + 1
                branches = sum(
                    1 for sub in ast.walk(node)
                    if isinstance(sub, (ast.If, ast.For, ast.While, ast.ExceptHandler, ast.With, ast.BoolOp))
                )
                if span >= 60 or branches >= 15:
                    hotspots.append({
                        "file": py.name,
                        "function": node.name,
                        "line": node.lineno,
                        "lines": span,
                        "branches": branches,
                    })
        modules.append({"file": py.name, "lines": nlines, "functions": funcs})
    modules.sort(key=lambda m: -m["lines"])
    hotspots.sort(key=lambda h: -(h["branches"] * 2 + h["lines"]))
    return {
        "module_count": len(modules),
        "total_lines": total_lines,
        "largest_modules": modules[:6],
        "complexity_hotspots": hotspots[:8],
    }


def check_evolution(
    home: Path,
    cfg: dict | None = None,
    *,
    projects_root: Path | None = None,
    hw: hardware.HardwareProfile | None = None,
    discoverer: Callable[[str, dict], list[str]] | None = None,
    now: Callable[[], float] = time.time,
) -> EvolutionCheck:
    """Evaluate whether a self-upgrade is due (weekly schedule OR hardware upgrade)."""
    home = Path(home)
    if cfg is None:
        cfg, _ = load_config(home)
    state = load_state(home)
    prof = hw or hardware.detect_hardware()
    diff = hardware.compare_hardware(state.get("hardware_profile"), prof)
    interval = max(1, int(cfg.get("evolve_interval_days", DEFAULT_INTERVAL_DAYS)))
    cur_ts = now()
    last_ts = state.get("last_evolve_ts")
    days_since = round((cur_ts - float(last_ts)) / 86400.0, 2) if last_ts else None

    reasons: list[str] = []
    if diff.upgraded:
        reasons.append("hardware upgraded: " + "; ".join(diff.changes))
    elif diff.changed and state.get("hardware_profile"):
        reasons.append("hardware changed: " + "; ".join(diff.changes or [f"{diff.prev_tier} -> {diff.curr_tier}"]))
    if days_since is None:
        reasons.append("no previous self-evolution recorded yet")
    elif days_since >= interval:
        reasons.append(f"weekly schedule reached ({days_since:.1f} days >= {interval} days)")

    model_changes = models.scan_upgrades(cfg, hw=prof, discoverer=discoverer, include_disabled=True)
    if model_changes:
        reasons.append(f"{len(model_changes)} model roster update(s) available")

    proj_root = Path(projects_root) if projects_root else current_project_root().parent
    nxt_name, nxt_dir = next_dtv_version(proj_root)
    due = bool(diff.upgraded or days_since is None or (days_since is not None and days_since >= interval))
    return EvolutionCheck(
        due=due,
        reasons=reasons,
        days_since_last=days_since,
        interval_days=interval,
        hw_profile=prof.to_dict(),
        hw_diff=diff.to_dict(),
        model_changes=[u.to_dict() for u in model_changes],
        next_version=nxt_name,
        next_dir=str(nxt_dir),
    )


def build_evolution_brief(
    target_name: str,
    src_root: Path,
    prof: hardware.HardwareProfile,
    diff: hardware.HardwareDiff,
    code_audit: dict,
    model_changes: list[dict],
    quality_sum: dict,
) -> str:
    """Generate the HW/SW engineer brief instructing the team to build the optimal `dtv<N>`."""
    rec = hardware.recommend_hw_tuning(prof)
    hw_block = hardware.format_hardware(prof, diff)
    arch_bullets = "\n".join(f"  - {idea}" for idea in rec["architecture_ideas"])
    hotspots = "\n".join(
        f"  - `{h['file']}:{h['line']}` `{h['function']}()` ({h['lines']} lines, {h['branches']} branches)"
        for h in code_audit.get("complexity_hotspots", [])
    ) or "  - none above threshold"
    largest = ", ".join(f"`{m['file']}` ({m['lines']}L)" for m in code_audit.get("largest_modules", []))
    model_lines = "\n".join(
        f"  - [{m['action']}] `{m['member']}`: `{m['current'] or '(new)'}` -> `{m['candidate'] or '(disable)'}` ({m['reason']})"
        for m in model_changes
    ) or "  - all configured models currently up to date"
    ft = quality_sum.get("first_try_rate")
    ft_txt = f"{100 * ft:.0f}% ({quality_sum.get('first_try_passes')}/{quality_sum.get('total_builds')})" if ft is not None else "no builds recorded yet"

    return f"""# Weekly HW/SW Engineer Self-Evolution Brief: Build `{target_name}`

Act as a principal **Hardware + Software Systems Engineer**. Audit the current codebase in `prev_ref/`
(copied read-only from `{src_root}`) and engineer the optimal next-generation **`{target_name}`** inside this
separate folder — leaving all older `dtv*` versions and live `debating` 100% untouched.

## 1. Current Hardware Profile & Upgrade Context
```
{hw_block}
```
Installed Python/ML frameworks: `{json.dumps(prof.frameworks)}`

Hardware-matched architecture recommendations:
{arch_bullets}

## 2. AI Model Roster Changes Detected
{model_lines}

## 3. Codebase Structure & Quality Audit (`prev_ref/`)
- Modules: {code_audit['module_count']} files, {code_audit['total_lines']} lines total. Largest: {largest}
- Complexity hotspots to simplify/modularize:
{hotspots}
- Recent quality baseline: {quality_sum.get('total_sessions', 0)} sessions, first-try build pass rate: {ft_txt}, avg fix loops: {quality_sum.get('avg_fix_loops')}

## 4. Engineering Goals for `{target_name}`
1. **Hardware optimality:** Adapt concurrency, local/hybrid inference (CPU/GPU/NPU/TPU), memory/context limits,
   and optional accelerator-backed tooling (local critic, embeddings, semantic dedup, reranking) to match the
   detected hardware tier (`{prof.tier}`) while keeping graceful CPU-only fallback.
2. **Model lifecycle & free-model utilization:** Carry forward and improve automatic model upgrades, free-model
   discovery, and safe retirement/replacement of unavailable models (`models.py`).
3. **Code structure, algorithms & frameworks:** Refactor complexity hotspots above, improve debate/verification
   algorithms (claim verification, transcript compression, convergence speed, credit efficiency), and evaluate
   whether any newly available framework on this hardware unlocks measurable gains.
4. **Strict non-breaking compatibility:** Preserve 100% drop-in CLI parity (`debating`/`dtv2`/`dtv3`/`dtv9` flags,
   exit codes `0`/`1`/`2`, `transcript: <path>`), `sharedlib/hub.py` + `metrics` transcript compatibility,
   isolated `~/.config/{target_name}/` state, and every safety invariant in `.debating.md`.
5. **Proof by tests & benchmark:** Every new feature must have deterministic unit tests (fake members only,
   zero real AI/network calls) in `tests/` passing 100% (`python3 -m unittest discover -s tests -v`), and
   `{target_name} bench --mode dry` must exit 0 as a harness smoke check (dry numbers are simulated: never
   compare them to the previous version).

## Workflow
- **Rounds 1-2:** Stay READ-ONLY; audit `prev_ref/`, verify hardware/code hotspots, resolve disputes with evidence.
- **Consensus + Build + Verify + Test:** Build complete runnable `{target_name}/` + `{target_name}.py` + `tests/`
  + plain-language `README.md` + `decisions.md`, leaving `prev_ref/` untouched.
"""


def prepare_evolution_workspace(
    target_name: str,
    target_dir: Path,
    src_root: Path,
    prof: hardware.HardwareProfile,
    diff: hardware.HardwareDiff,
    model_changes: list[dict],
    quality_sum: dict,
) -> Path:
    """Create `<projects_root>/dtv<N+1>/` with `prev_ref/`, `hw_profile.json`, `.debating.md`, and brief."""
    target_dir = Path(target_dir)
    prev_ref = target_dir / "prev_ref"
    pkg_name = src_root.name if (src_root / src_root.name).is_dir() else "dtv9"
    (prev_ref / pkg_name).mkdir(parents=True, exist_ok=True)
    (prev_ref / "tests").mkdir(parents=True, exist_ok=True)
    (target_dir / "tests").mkdir(parents=True, exist_ok=True)

    for fn in (f"{pkg_name}.py", "README.md", "decisions.md", ".debating.md"):
        src_f = src_root / fn
        if src_f.is_file():
            dst_name = "prev_rules.md" if fn == ".debating.md" else fn
            shutil.copy2(src_f, prev_ref / dst_name)
    for py in (src_root / pkg_name).glob("*.py"):
        shutil.copy2(py, prev_ref / pkg_name / py.name)
    if (src_root / "tests").is_dir():
        for py in (src_root / "tests").glob("*.py"):
            shutil.copy2(py, prev_ref / "tests" / py.name)

    code_audit = audit_codebase(src_root / pkg_name)
    (target_dir / "hw_profile.json").write_text(json.dumps({
        "profile": prof.to_dict(),
        "diff": diff.to_dict(),
        "tuning": hardware.recommend_hw_tuning(prof),
        "code_audit": code_audit,
    }, indent=2))

    rules = f"""# House rules: building `{target_name}` (weekly HW/SW self-evolution)

- **Never touch older versions or live tools:** Do NOT edit `prev_ref/`, `{src_root}`, `debating_agents/`, `dtv2/`, `dtv3/`, `dtv9/`, `~/.local/bin/debating`, `~/.config/debating/`, `claude_cli/`, or `sharedlib/`.
- **Never copy or print secrets** (`keys.env`, `keys.txt`, `.env`, SSH/GPG keys).
- **No `git init`** inside `{target_dir}`.
- **Isolated state:** Default home `~/.config/{target_name}/` (overridable via `--home` / `${target_name.upper()}_HOME`), seeding read-only from the previous version's config.
- **Drop-in compatibility:** Preserve all CLI flags, exit codes `0`/`1`/`2`, `transcript: <path>`, `YYYYMMDD-HHMMSS.md` session files, `[consensus]` heading, and zero new heading kinds.
- **Verification:** `python3 -m compileall -q {target_name} {target_name}.py tests` and `python3 -m unittest discover -s tests -v` (fake members only) must pass 100%.
- **RELEASED file:** sharedlib.team only uses a version that has `RELEASED`. Write `{target_name}/RELEASED` ONLY when all tests pass, the strict review says PASS, and `{target_name} bench --mode dry` exits 0 with every task verifier run (smoke check only; a live bench is optional, never required, and dry numbers are not worse/better evidence). Use `evolve.write_released()`; keep this rule in any `.debating.md` you generate for later versions.
"""
    (target_dir / ".debating.md").write_text(rules)
    brief = build_evolution_brief(target_name, src_root, prof, diff, code_audit, model_changes, quality_sum)
    brief_path = target_dir / f"brief-{target_name}.md"
    brief_path.write_text(brief)
    return brief_path


def run_evolution(
    home: Path,
    *,
    projects_root: Path | None = None,
    src_root: Path | None = None,
    force: bool = False,
    dry_run: bool = False,
    apply_models: bool = True,
    apply_hw_tuning: bool = True,
    notify: bool = False,
    hw: hardware.HardwareProfile | None = None,
    discoverer: Callable[[str, dict], list[str]] | None = None,
    puller: Callable[[str], tuple[bool, str]] | None = None,
    builder_runner: Callable[[Path, Path], int] | None = None,
    tests_runner: Callable[[Path], bool] = run_unit_tests,
    now: Callable[[], float] = time.time,
) -> dict:
    """Execute one HW/SW self-evolution cycle.
    In `dry_run=True`, prepares the sibling `dtv<N+1>` workspace + brief and applies optional config updates
    without launching AI debate calls."""
    home = Path(home)
    cfg, _ = load_config(home)
    src = Path(src_root) if src_root else current_project_root()
    proj_root = Path(projects_root) if projects_root else src.parent
    prof = hw or hardware.detect_hardware()
    chk = check_evolution(home, cfg, projects_root=proj_root, hw=prof, discoverer=discoverer, now=now)

    # Always apply safe model updates, HW-fitting local model loading, and hardware config tuning when requested
    applied_models: list[dict] = []
    local_pull_res: dict | None = None
    model_backup: str | None = None
    if apply_models:
        cands, bak = models.upgrade_models(home, cfg, apply=True, hw=prof, discoverer=discoverer)
        applied_models = [u.to_dict() for u in cands if u.applied]
        model_backup = str(bak) if bak else None
        if not dry_run and bool(cfg.get("auto_pull_local_models", True)) and (puller is not None or builder_runner is None):
            local_pull_res = models.pull_local_models(
                home, cfg, hw=prof, apply=True,
                max_pulls=int(cfg.get("max_auto_local_pulls", 2)),
                discoverer=discoverer,
                puller=puller,
            )

    hw_changes: list[str] = []
    if apply_hw_tuning:
        disk_path = home / "config.json"
        disk_cfg = json.loads(disk_path.read_text()) if disk_path.is_file() else dict(cfg)
        hw_changes = hardware.apply_hw_tuning_to_config(disk_cfg, prof)
        if hw_changes:
            if disk_path.is_file():
                atomic_write(disk_path.with_name(f"config.json.bak-hw-{dt.datetime.now():%Y%m%d-%H%M%S}"),
                             disk_path.read_text())
            save_config(home, disk_cfg)

    state = load_state(home)
    if not chk.due and not force:
        state["hardware_profile"] = prof.to_dict()
        state["last_check_ts"] = now()
        save_state(home, state)
        return {
            "evolved": False,
            "reason": f"not due yet ({chk.days_since_last:.1f}/{chk.interval_days} days, no HW upgrade)",
            "check": chk.to_dict(),
            "applied_models": applied_models,
            "hw_tuning_changes": hw_changes,
        }

    target_name, target_dir = next_dtv_version(proj_root)
    qsum = quality.session_summary(home)
    diff = hardware.compare_hardware(state.get("hardware_profile"), prof)
    brief_path = prepare_evolution_workspace(
        target_name, target_dir, src, prof, diff, chk.model_changes, qsum,
    )

    exit_code = 0
    if not dry_run:
        if builder_runner is not None:
            exit_code = int(builder_runner(target_dir, brief_path))
        else:
            entry = src / f"{src.name}.py"
            if not entry.is_file():
                entry = src / "dtv9.py"
            cmd = [
                sys.executable, str(entry), str(target_dir),
                "--ask", f"@{brief_path}",
                "--rounds", "2",
                "--fact-check",
                "--consensus",
                "--build",
                "--verify-strict",
                "--max-fix-loops", "2",
                "--test", "python3 -m unittest discover -s tests -v",
                "--off", "qwen,fable",
                "--wait-on-limit",
                "--home", str(home),
            ]
            if notify:
                cmd.append("--notify")
            env = {k: v for k, v in os.environ.items() if not k.startswith("ANTIGRAVITY_")}
            r = run_group(cmd, cwd=target_dir, timeout=7200, env=env)
            exit_code = r.returncode

    rec = {
        "timestamp": dt.datetime.fromtimestamp(now()).isoformat(timespec="seconds"),
        "target_version": target_name,
        "target_dir": str(target_dir),
        "brief_path": str(brief_path),
        "dry_run": dry_run,
        "exit_code": exit_code,
        "reasons": chk.reasons,
        "hw_tier": prof.tier,
        "hw_fingerprint": prof.fingerprint,
        "applied_models": applied_models,
        "hw_tuning_changes": hw_changes,
    }
    state["hardware_profile"] = prof.to_dict()
    state["last_check_ts"] = now()
    if not dry_run and exit_code == 0:
        state["last_evolve_ts"] = now()
        state["built_version"] = target_name
        released, rel_note = verify_release(target_dir, tests_runner, open_claims=open_claims_for(home, target_dir),
                                            home=home)
        rec["released"], rec["release_note"] = released, rel_note
        if released:                                   # RELEASED rule: built != released
            state["latest_version"] = target_name
    elif dry_run and "last_evolve_ts" not in state:
        # Leave last_evolve_ts unset on dry-run so the real run still fires
        pass
    history = list(state.get("history") or [])
    history.append(rec)
    state["history"] = history[-20:]
    save_state(home, state)

    if notify and not dry_run:
        from .api import DebateResult
        progress.notify_done(
            home, f"evolve->{target_name}",
            DebateResult(ok=exit_code == 0, exit_code=exit_code,
                         error=None if exit_code == 0 else f"evolution exited {exit_code}"),
            0.0,
        )
    return {
        "evolved": True,
        "dry_run": dry_run,
        "exit_code": exit_code,
        "target_version": target_name,
        "target_dir": str(target_dir),
        "brief_path": str(brief_path),
        "applied_models": applied_models,
        "local_models_loaded": (local_pull_res or {}).get("loaded", []),
        "model_backup": model_backup,
        "hw_tuning_changes": hw_changes,
        "hw_profile": prof.to_dict(),
        "hw_diff": diff.to_dict(),
    }


def startup_check_note(home: Path, cfg: dict, *, hw: hardware.HardwareProfile | None = None,
                       now: Callable[[], float] = time.time) -> str | None:
    """Fast (<5ms, zero network) startup check: records baseline HW on first run and alerts if HW upgraded
    or weekly evolution is due. Never blocks or fails a normal debate."""
    if not cfg.get("auto_evolve_check", True):
        return None
    home = Path(home)
    state = load_state(home)
    # Lightweight check (skip external GPU/PCI subprocesses if we only want fast boot? No: detect_hardware is ~20ms
    # and catches GPU/NPU/TPU additions immediately when moved to a new PC!)
    prof = hw or hardware.detect_hardware()
    prev = state.get("hardware_profile")
    if not prev:
        state["hardware_profile"] = prof.to_dict()
        state.setdefault("last_evolve_ts", now())
        save_state(home, state)
        return None
    diff = hardware.compare_hardware(prev, prof)
    if diff.upgraded:
        return (f"New hardware detected ({'; '.join(diff.changes)}). "
                "Run `dtv9 evolve run` to tune settings and build a hardware-optimized next version.")
    interval = max(1, int(cfg.get("evolve_interval_days", DEFAULT_INTERVAL_DAYS)))
    last_ts = state.get("last_evolve_ts")
    if last_ts and (now() - float(last_ts)) >= interval * 86400.0:
        days = (now() - float(last_ts)) / 86400.0
        return f"Weekly HW/SW self-upgrade is due ({days:.0f} days since last run): run `dtv9 evolve run`."
    return None


# ----------------------------------------------------------------------------- weekly crontab scheduler

def cron_line(home: Path, *, schedule: str = "0 3 * * 0", src_root: Path | None = None) -> str:
    root = Path(src_root) if src_root else current_project_root()
    entry = root / "dtv9.py"
    log = Path(home) / "logs" / "evolve-cron.log"
    return (f"{schedule} mkdir -p {log.parent} && {sys.executable} {entry} evolve run --notify "
            f"--home {home} >> {log} 2>&1 {CRON_TAG}")


def manage_schedule(
    action: str,
    home: Path,
    *,
    schedule: str = "0 3 * * 0",
    read_cron: Callable[[], str] | None = None,
    write_cron: Callable[[str], None] | None = None,
) -> dict:
    """Install, remove, or inspect the single tagged weekly crontab entry without touching any other cron jobs."""
    def _read() -> str:
        if read_cron is not None:
            return read_cron()
        r = subprocess.run(["crontab", "-l"], capture_output=True, text=True, timeout=15)
        return r.stdout if r.returncode == 0 else ""

    def _write(txt: str) -> None:
        if write_cron is not None:
            write_cron(txt)
            return
        r = subprocess.run(["crontab", "-"], input=txt, capture_output=True, text=True, timeout=15)
        if r.returncode != 0:
            raise RuntimeError(r.stderr.strip() or f"crontab failed (exit {r.returncode})")

    existing = _read()
    lines = existing.splitlines()
    current = [ln for ln in lines if CRON_TAG in ln]

    if action == "status":
        return {"installed": bool(current), "entries": current}
    kept = [ln for ln in lines if CRON_TAG not in ln]
    if action == "remove":
        _write(("\n".join(kept).rstrip() + "\n") if kept else "")
        return {"installed": False, "removed": len(current)}
    if action == "install":
        line = cron_line(home, schedule=schedule)
        kept.append(line)
        _write("\n".join(kept).rstrip() + "\n")
        return {"installed": True, "entry": line}
    raise ValueError(f"unknown schedule action: {action}")


def evolve_main(argv: list[str]) -> int:
    """`dtv9 evolve [check|run|schedule [install|remove|status]] [--home DIR] [--force] [--dry-run] [--json]`."""
    import argparse
    from .config import home_dir

    if argv and argv[0] == "schedule":
        ap = argparse.ArgumentParser(prog="dtv9 evolve schedule", description="manage weekly self-evolution cron job")
        ap.add_argument("action", nargs="?", choices=("status", "install", "remove"), default="status")
        ap.add_argument("--cron", default="0 3 * * 0", help="5-field cron schedule (default: Sunday 03:00)")
        ap.add_argument("--home", metavar="DIR")
        ap.add_argument("--json", action="store_true")
        args = ap.parse_args(argv[1:])
        home = home_dir(args.home)
        res = manage_schedule(args.action, home, schedule=args.cron)
        if args.json:
            print(json.dumps(res, indent=1))
        elif args.action == "status":
            print("Weekly self-evolution schedule: " + (res["entries"][0] if res["installed"] else "not installed"))
        elif args.action == "install":
            print("Installed weekly self-evolution cron job:\n  " + res["entry"])
        else:
            print(f"Removed {res['removed']} weekly self-evolution cron job(s).")
        return 0

    ap = argparse.ArgumentParser(prog="dtv9 evolve", description="weekly HW/SW engineer self-upgrade engine")
    ap.add_argument("action", nargs="?", choices=("check", "run"), default="check")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--projects-dir", metavar="DIR", help="parent folder where next dtv<N> is created")
    ap.add_argument("--force", action="store_true", help="run evolution even if <7 days and HW unchanged")
    ap.add_argument("--dry-run", action="store_true", help="prepare dtv<N> workspace + brief without calling AI")
    ap.add_argument("--no-models", action="store_true", help="skip applying model updates")
    ap.add_argument("--no-hw-tune", action="store_true", help="skip applying HW config tuning")
    ap.add_argument("--notify", action="store_true", help="send phone notification when done")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    home = home_dir(args.home)

    if args.action == "check":
        chk = check_evolution(home, projects_root=Path(args.projects_dir) if args.projects_dir else None)
        if args.json:
            print(json.dumps(chk.to_dict(), indent=1))
            return 0
        prof = hardware.HardwareProfile.from_dict(chk.hw_profile)
        diff = hardware.HardwareDiff(**chk.hw_diff)
        print(hardware.format_hardware(prof, diff))
        print(f"\nSelf-evolution due: {'YES' if chk.due else 'no'}  (next target: {chk.next_version} at {chk.next_dir})")
        for r in chk.reasons:
            print(f"  - {r}")
        return 0

    res = run_evolution(
        home,
        projects_root=Path(args.projects_dir) if args.projects_dir else None,
        force=args.force,
        dry_run=args.dry_run,
        apply_models=not args.no_models,
        apply_hw_tuning=not args.no_hw_tune,
        notify=args.notify,
    )
    if args.json:
        print(json.dumps(res, indent=1))
    else:
        if res["evolved"]:
            mode = "DRY RUN prepared" if res["dry_run"] else f"Finished (exit {res['exit_code']})"
            print(f"{mode}: {res['target_version']} at {res['target_dir']}")
            print(f"Brief: {res['brief_path']}")
        else:
            print(f"Evolution skipped: {res['reason']}")
        if res.get("applied_models"):
            print(f"Applied {len(res['applied_models'])} model change(s).")
        if res.get("hw_tuning_changes"):
            print("HW tuning applied: " + "; ".join(res["hw_tuning_changes"]))
    return int(res.get("exit_code", 0))
