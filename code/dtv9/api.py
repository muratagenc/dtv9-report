"""The machine-level API: one engine behind both the CLI one-shot mode and the Python SDK.

    execute(room, Options(...), brief)   -> DebateResult      (rounds -> consensus -> build -> verify -> test -> fix)
    resume_session(home, spec, ...)      -> (room, Options)    (re-open a crashed one-shot session)
    DebateResult                         structured result (also `--json` / `--result-json`)

Every step is recorded in room.steps_done and saved in the .state.json sidecar after the .md (state.py), so
--resume skips finished steps. Inside an unfinished round only members who have NOT yet spoken in that round are
called (derived from transcript[].round: one source of truth). Exit codes are v1/v2's: 0 ok, 1 build/test/strict
verification failed, 2 unreadable brief / nobody ready / resume refused.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import adaptive, effort, evidence, preflight, progress, quality
from .state import StateError, StateStore, check_log, digest, file_state_digest, find_session
from .plan import Plan
from .prefix import FrozenError
from .verify import fix_prompt, opted_out, parse_verdict, test_edits

_CONVERGED_RE = re.compile(r"(?im)^[ \t>*_`-]*CONVERGED\s*:\s*YES\b")

FOLLOW_UP = ("Round {k}: read the replies above. (1) Do the checks the leader assigned to you last round and post the "
             "results with evidence (file:line, log counts). (2) Answer the other members: confirm, correct or "
             "refute their claims, especially the disputed ones and those marked 'not checked'. (3) Say what is now "
             "settled and what is still open. Same rules as before (read-only unless the brief says otherwise).")


@dataclass
class DebateResult:
    ok: bool
    exit_code: int
    transcript_path: str | None = None
    state_path: str | None = None
    consensus: str | None = None
    verdict: str | None = None
    built: bool | None = None
    tests_ok: bool | None = None
    fix_loops_used: int = 0
    rounds_completed: int = 0
    entries: list = field(default_factory=list)
    votes: dict | None = None
    tally: dict | None = None
    winner: str | None = None
    error: str | None = None
    preflight: dict | None = None
    pretest_ok: bool | None = None
    factcheck: dict | None = None
    evidence_summary: dict | None = None
    effort_plan: dict | None = None
    quality_record: dict | None = None
    weighted_tally: dict | None = None
    vote_weights: dict | None = None
    brainstorm: dict | None = None          # brainstorm mode only (ranked ideas etc.)
    costs: dict | None = None               # D-5-4: per-member session cost (local = $0)
    team_note: dict | None = None           # D-5-2/3: set only when the team ran reduced (one member / local-only / self-review)

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        if d.get("brainstorm") is None:      # brainstorm off: --json output unchanged
            d.pop("brainstorm", None)
        if d.get("team_note") is None:       # full team: --json output unchanged
            d.pop("team_note", None)
        if d.get("costs") is None:
            d.pop("costs", None)
        # b6: omit opt-in weighted vote fields when the flag is off so --json stays drop-in.
        if d.get("weighted_tally") is None:
            d.pop("weighted_tally", None)
        if d.get("vote_weights") is None:
            d.pop("vote_weights", None)
        return d

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=1, default=str)


@dataclass
class Options:
    """The one-shot behaviour flags. Stored in the sidecar (no prompt text) and digested for --resume."""
    rounds: int = 1
    consensus: bool = False
    build: bool = False
    verify: bool = False
    verify_strict: bool = False
    max_fix_loops: int = 0
    allow_test_edits: bool = False
    test: str | None = None
    as_name: str = ""
    pretest: str | None = None
    fact_check: bool | None = None     # None = follow config (step 2: default ON); False = --no-fact-check
    effort: str = "full"
    rounds_explicit: bool = False
    preflight_strict: bool = False
    quality_weights: bool = False
    notify: bool = False
    parallel_critics: bool = False
    early_stop: bool = False

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Options":
        names = {f.name for f in dataclasses.fields(cls)}
        return cls(**{k: v for k, v in (d or {}).items() if k in names})

    def digest(self) -> str:
        return digest(self.to_dict())


def result_from(room, exit_code: int, *, error: str | None = None) -> DebateResult:
    if hasattr(room, "finish_late"):
        room.finish_late()            # boss trio 12-30: late reviews are in the transcript BEFORE the result is built
    out = getattr(room, "outcomes", {}) or {}
    return DebateResult(
        ok=exit_code == 0, exit_code=exit_code, transcript_path=str(room.log_path),
        state_path=str(room.store.path) if getattr(room, "store", None) else None,
        consensus=room.last_plan, verdict=out.get("verdict"), built=out.get("built"), tests_ok=out.get("tests_ok"),
        fix_loops_used=room.fix_loop_no, rounds_completed=room.round_no,
        entries=[{k: e.get(k) for k in ("speaker", "kind", "text", "round", "pin", "human", "time")}
                 for e in room.transcript],
        error=error, preflight=out.get("preflight"), pretest_ok=out.get("pretest_ok"),
        factcheck=out.get("factcheck"), evidence_summary=out.get("evidence_summary"),
        effort_plan=out.get("effort_plan"), quality_record=out.get("quality_record"), team_note=_team_note(room),
        costs=_costs(room))


def _unload_local(room) -> None:
    mgr = getattr(room, "local_manager", None)
    if mgr is None:
        return
    try:
        for m in mgr.unload_mine():
            room.log("system", "system", f"local model unloaded: {m}")
    except Exception:  # noqa: BLE001 - cleanup never breaks a session
        pass


def _costs(room) -> dict | None:
    if not getattr(room, "stats", None):
        return None
    from .costs import session_costs
    try:
        c = session_costs(room)
    except Exception as e:  # noqa: BLE001 - a report never breaks a result, but the failure is logged
        try:
            room.log("system", "system", f"cost report failed: {e}")
        except Exception:  # noqa: BLE001
            pass
        # Grok re-review #8: still give a per-member table (calls only, cost unknown) instead of nothing
        rows = [{"member": n, "billing": "?", "calls": int(st.get("calls", 0)), "usd": None,
                 "usd_source": f"cost report failed: {e}"} for n, st in sorted(room.stats.items())]
        return {"members": rows, "total_usd_known": 0.0, "extra_charge_usd": 0.0,
                "subscription_api_equivalent_usd": 0.0, "unknown_price": [r["member"] for r in rows],
                "error": str(e)}
    return c if c.get("members") else None


def _team_note(room) -> dict | None:
    """D-5-2/3: say plainly when the work was done by a reduced team, so a reader never mistakes it for a full one."""
    agents = getattr(room, "agents", None) or {}
    spoke = sorted({e["speaker"] for e in getattr(room, "transcript", []) if e.get("speaker") in agents})
    if not spoke:
        return None
    local = [n for n in spoke if hasattr(room, "is_local") and room.is_local(n)]
    self_review = bool(getattr(room, "review_self", False))
    solo = len(spoke) == 1
    local_only = bool(local) and len(local) == len(spoke)
    if not (solo or self_review or local_only):
        return None
    return {"members": spoke, "single_member": solo, "self_review": self_review, "local_only": local_only,
            "note": ("reduced team: " + ", ".join(spoke) + (" played every role" if solo else "")
                     + ("; the build was self-reviewed" if self_review else "")
                     + ("; local model only, claims unverified by an outside model" if local_only else ""))}


def _spoke_in(room, k: int) -> set[str]:
    return {e["speaker"] for e in room.transcript if e.get("round") == k and not e.get("human")
            and e.get("kind") == "msg" and e["speaker"] in room.agents}


def _has_prompt(room, k: int) -> bool:
    return any(e.get("human") and e.get("round") == k for e in room.transcript)


def _step(room, name: str) -> bool:
    """True if this step still has to run (and mark it as the current step)."""
    if name in room.steps_done:
        return False
    room.current_step = name
    return True


def _done(room, name: str) -> None:
    room.steps_done.append(name)
    room.current_step = None
    room.mark_phase_boundary()
    room.persist()


def _round(room, k: int, speaker: str, brief: str | None) -> None:
    room.phase = "round"
    if not _has_prompt(room, k):
        if k == 1:
            room.add(speaker, brief or "", human=True, round_no=1)
        else:
            room.add(speaker, FOLLOW_UP.format(k=k), human=True, blind=False, round_no=k)
    spoke = _spoke_in(room, k)
    room.round_no = k - 1
    if not spoke:
        room.round()
        return
    # resuming inside round k: only the members who have not spoken yet; the leader still speaks last
    room.probe_paused()
    lead = room.leader()
    if lead and lead in spoke:
        room.round_no = k
        return
    rest = [n for n in room.active() if n not in spoke]
    if rest:
        room.log("system", "system", f"resumed round {k}: {', '.join(sorted(spoke))} already answered; "
                 f"asking {', '.join(rest)}")
        room.round(only=rest)
    else:
        room.round_no = k


def _run_preflight_stage(room, opts: Options, proj_label: str, alert_fn) -> DebateResult | None:
    from .ui import warn
    out = room.outcomes
    room.probe_paused()                         # b0.1: a paused member the owner has fixed rejoins before preflight
    rep = preflight.check_preflight(room, opts)
    out["preflight"] = rep.to_dict()
    for w in rep.warnings:
        warn(f"Preflight: {w}")
    if rep.warnings or rep.blocking:
        room.log("system", "system", preflight.format_preflight(rep))
    if rep.ok:
        return None
    room.check_team()          # 2026-12-24: only local models reachable -> NoTeam (exit 3); never wait for a reset
    if not rep.ok and (opts.preflight_strict or room.cfg.get("preflight_strict") or not rep.ready_members
                       or rep.required_missing):
        err = "; ".join(rep.blocking)
        warn(f"Preflight stopped run: {err}")
        room.progress.finish(exit_code=2, error=err)
        res = result_from(room, 2, error=err)
        if opts.notify or room.cfg.get("notify_on_done"):
            progress.notify_needed(proj_label, "Preflight blocked", err, alert_fn=alert_fn)
        return res
    return None


def _apply_effort_tier(room, opts: Options, brief: str | None) -> tuple[int, str]:
    from .ui import info
    eff_req = opts.effort if opts.effort != "full" else (room.cfg.get("effort") or "full")
    effective_rounds = max(1, opts.rounds)
    if eff_req == "full" or room.steps_done:
        return effective_rounds, eff_req
    qmap = quality.reliability_map(room.home) if room.cfg.get("quality_weights") else None
    plan = effort.select_effort(
        eff_req, brief or "", room.cfg, room.active(), leader=room.leader(),
        requested_rounds=effective_rounds, rounds_explicit=opts.rounds_explicit,
        build=opts.build, can_build_fn=room.can_build, quality_order=qmap,
    )
    room.outcomes["effort_plan"] = plan.to_dict()
    effective_rounds = plan.rounds
    for dropped in plan.dropped:
        if dropped in room.agents:
            room.agents[dropped]["enabled"] = False
    msg = (f"Effort tier '{plan.tier}' ({plan.reason}): {len(plan.members)} member(s) "
           f"[{', '.join(plan.members)}], {plan.rounds} round(s)"
           + (f"; skipped {', '.join(plan.dropped)}" if plan.dropped else ""))
    info("  " + msg)
    room.log("system", "system", msg)
    room.progress.update(total_rounds=effective_rounds)
    return effective_rounds, eff_req


def _escalate(room, opts: Options, effective_rounds: int, eff_req: str) -> int:
    """b7 §1c: `--effort auto` only. Deterministic triggers -> full team + requested rounds, once per run."""
    from .ui import info
    plan = room.outcomes.get("effort_plan") or {}
    if eff_req != "auto" or plan.get("tier") in (None, "full") or room.outcomes.get("effort_escalated"):
        return effective_rounds
    why = adaptive.escalate_reasons(room, grounded_min=float(room.cfg.get("effort_escalate_grounded", 0.5)))
    if not why:
        return effective_rounds
    for n in plan.get("dropped") or ():
        if n in room.agents:
            room.agents[n]["enabled"] = True
    room.invalidate_cache(ready=True, context=True)
    room.outcomes["effort_escalated"] = why
    new = max(effective_rounds, max(1, opts.rounds))
    msg = f"Effort auto escalated to full ({'; '.join(why)}): members back, {new} round(s)"
    info("  " + msg)
    room.log("system", "system", msg)
    room.cfg["_target_rounds"] = new
    return new


def fact_check_on(room, opts) -> bool:
    """Step 2: an explicit flag wins (True/False); None follows the config (default ON)."""
    if opts.fact_check is not None:
        return bool(opts.fact_check)
    return bool(room.cfg.get("fact_check"))


def _adaptive_after_round(room, opts: Options, k: int, effective_rounds: int, eff_req: str, fc_on: bool) -> int:
    """b7 §1b + A3. A per-round check runs only when fact_check is on (else no check -> no skip, no stop).
    Returns the (possibly escalated) round target, or -1 to stop early."""
    from .ui import info
    if fc_on and k < effective_rounds and _step(room, f"check:{k}"):
        room.phase = "factcheck"
        # only a check that returned text counts as done (a stale last_factcheck from an earlier round must not)
        if room.fact_check() is not None and isinstance(getattr(room, "last_factcheck", None), dict):
            room.outcomes["factcheck"] = room.last_factcheck
            _done(room, f"check:{k}")
            room.log_open_claims()
    effective_rounds = _escalate(room, opts, effective_rounds, eff_req)
    if k >= effective_rounds:
        return effective_rounds
    lead = room.leader()
    if room.cfg.get("early_stop"):
        stop, why = adaptive.should_stop(room, k, leader=lead)
        room.log("system", "system", f"adaptive stop check after round {k}: {'STOP' if stop else 'go on'} ({why})")
        if stop:
            msg = f"Early convergence reached after round {k}; skipping remaining {effective_rounds - k} round(s)."
            info("  " + msg)
            room.log("system", "system", msg)
            room.outcomes["early_stopped_at_round"] = k
            return -1
    room.round_skip = adaptive.skip_plan(room, k, room.active(), leader=lead)
    return effective_rounds


def _converged_after_round(room, k: int) -> bool:
    lead = room.leader()
    for e in reversed(room.transcript):
        if e.get("round") != k:
            break
        if not e.get("human") and e.get("kind") == "msg" and (lead is None or e.get("speaker") == lead):
            return bool(_CONVERGED_RE.search(e.get("text") or ""))
    return False


def _replan_or_stop(room, still_failing: bool, loops_left: bool = True) -> bool:
    """b8 stall / budget re-plan (design 1 §4). After a fix loop: mark the current plan step; when a step has
    failed STALL_LIMIT times or the call budget is >= 70% used, the leader writes ONE new plan (REPLAN_CAP);
    the next trigger stops the fix loops. Never raises --rounds / --max-fix-loops. False = stop."""
    from .ui import warn
    if room.plan is None:
        room.plan = Plan()
    p, out = room.plan, room.outcomes
    p.record_result(not still_failing)
    _save(room)                                   # Grok G-b8-3: the stall count must survive a crash right here
    reason = p.replan_reason() if still_failing else None
    if not reason:
        return True
    if not p.can_replan():
        out["replan_stopped"] = reason
        msg = f"re-plan cap reached ({p.replan_count}) and {reason}: fix loops stop here."
        warn(msg)
        room.log("system", "system", msg)
        _save(room)
        return False
    if not loops_left:
        return True                               # no fix loop would use a new plan: don't spend a consensus call
    room.log("system", "system", f"re-plan: {reason}; the leader writes a new plan.")
    room.consensus()                              # parse_plan(keep=...) inside keeps the counters
    room.plan.apply_replan(None)                  # count it; new (or old) steps start with stall 0
    out["replans"] = room.plan.replan_count
    _save(room)                                   # Grok G-b8-1: the re-plan (count, steps, last_plan) is durable
    return True


def _save(room) -> None:
    persist = getattr(room, "persist", None)
    if callable(persist):
        persist()


def _run_fix_loops(room, opts: Options, verify_on: bool) -> None:
    from .ui import warn
    out = room.outcomes
    max_loops = max(0, opts.max_fix_loops)

    def needs_fix() -> bool:
        if not out.get("built"):
            return False
        if getattr(room, "review_unavailable", False) and out.get("tests_ok") is not False:
            return False                     # nobody could review: the builder can't fix that (2026-12-16)
        return (bool(opts.test) and out.get("tests_ok") is False) or (
            opts.verify_strict and out.get("verdict") != "PASS")

    prev_test_edit_note = ""
    while opts.build and needs_fix() and room.fix_loop_no < max_loops:
        if out.get("replan_stopped"):        # Grok G-b8-2: a run that already hit the re-plan cap stays stopped on --resume
            room.log("system", "system", f"fix loops stay stopped (re-plan cap reached earlier: {out['replan_stopped']})")
            break
        off, why = opted_out(room.project)
        if off:
            room.log("system", "system", f"fix loop not started: {why}")
            warn(why)
            break
        loop = room.fix_loop_no + 1
        name = f"fix:{loop}"
        if not _step(room, name):
            room.fix_loop_no = loop
            continue
        room.phase, room.fix_loop_no = "fix", loop
        room.progress.update(phase="fix", stage=f"fix loop {loop}/{max_loops}", speaker=f"fix loop {loop}")
        before = room.file_state()
        extra = fix_prompt(loop, max_loops, out.get("test_out") or room.last_test_output,
                           out.get("review") if opts.verify_strict and out.get("verdict") != "PASS" else None)
        if prev_test_edit_note:
            extra = prev_test_edit_note + "\n\n" + extra
            prev_test_edit_note = ""
        out["built"] = room.build(extra=extra, require_plan=False)
        edits = test_edits(before, room.file_state())
        if edits and not opts.allow_test_edits:
            out["test_edits"] = edits
            msg = (f"fix loop {loop} edited test files ({', '.join(edits[:8])}); it can't count as a pass "
                   "(use --allow-test-edits if that is intended).")
            warn(msg)
            room.log("system", "system", msg)
            if loop < max_loops and room.cps and room.cps.ok and room.last_turn_cp:
                room.rollback_partial(room.last_builder or "builder", room.last_turn_cp)
                out["tests_ok"] = False
                prev_test_edit_note = (
                    f"IMPORTANT: fix loop {loop} edited test files ({', '.join(edits[:4])}) and was rolled back. "
                    "Fix ONLY the implementation; do NOT edit any test file."
                )
                _done(room, name)
                continue
        else:
            out.pop("test_edits", None)
        if out["built"] and verify_on:
            review = room.verify()
            out["verdict"], out["review"] = parse_verdict(review), (review or "")[-6000:]
        if opts.test:
            out["tests_ok"] = room.test(opts.test)
        out["test_out"] = room.last_test_output
        _done(room, name)
        if not _replan_or_stop(room, needs_fix(), loops_left=room.fix_loop_no < max_loops):
            break


def _record_session_quality(room, eff_req: str, code: int) -> None:
    out = room.outcomes
    ev_audits = evidence.audit_transcript(room.transcript, room.agents)
    ev_dict = {m: rep.to_dict() for m, rep in ev_audits.items()}
    out["evidence_summary"] = ev_dict
    participants = sorted({e["speaker"] for e in room.transcript if not e.get("human") and e.get("speaker") in room.agents})
    fc_verdicts = (out.get("factcheck") or {}).get("member_verdicts") or {}
    try:
        out["quality_record"] = quality.record_session_outcome(
            room.home,
            session=room.session.stamp,
            project=str(room.project) if room.project else None,
            effort=(out.get("effort_plan") or {}).get("tier", eff_req),
            builder=room.last_builder,
            reviewer=getattr(room, "last_reviewer", None),
            participants=participants,
            built=out.get("built"),
            tests_ok=out.get("tests_ok"),
            verdict=out.get("verdict"),
            fix_loops_used=room.fix_loop_no,
            exit_code=code,
            evidence=ev_dict,
            factcheck=fc_verdicts,
            latency=getattr(room, "member_secs", None),
        )
    except OSError:
        pass


def execute(room, opts: Options, brief: str | None, *, notify_sender=None, alert_fn=None) -> DebateResult:
    """Run (or continue) a one-shot session. Exit 3 = NO TEAM (only local models reachable): everything stops."""
    from .room import NoTeam
    try:
        return _execute(room, opts, brief, notify_sender=notify_sender, alert_fn=alert_fn)
    except NoTeam as e:
        err = str(e)
        room.phase = "done"
        if getattr(room, "progress", None) is not None:
            room.progress.finish(exit_code=3, error=err)
        res = result_from(room, 3, error=err)
        room.result = {"exit_code": 3, "error": err}
        room.persist()
        if opts.notify or room.cfg.get("notify_on_done"):
            proj_label = room.project.name if room.project else "debate"
            progress.notify_needed(proj_label, "No debate team", err, alert_fn=alert_fn)
        return res
    finally:
        _unload_local(room)


def _execute(room, opts: Options, brief: str | None, *, notify_sender=None, alert_fn=None) -> DebateResult:
    """Run (or continue) a one-shot session. The caller has checked the brief and that someone is ready."""
    from .ui import info, warn
    t_start = time.monotonic()
    room.options = opts.to_dict()
    room.argv_digest = opts.digest()
    out = room.outcomes
    if opts.quality_weights:
        room.cfg["quality_weights"] = True
    if opts.parallel_critics:
        room.cfg["parallel_critics"] = True
    if opts.early_stop:
        room.cfg["early_stop"] = True
    proj_label = room.project.name if room.project else "debate"
    if getattr(room, "progress", None) is None:
        room.progress = progress.DebateProgress(room.home, session=room.session.stamp,
                                                project=proj_label, total_rounds=max(1, opts.rounds))

    if not room.steps_done and room.cfg.get("local_fit_for_task", True):
        # D-5-3: the local member runs the best model for THIS hardware and THIS task (pull/load if needed)
        try:
            from .localmodels import LocalManager, fit_local_for_task
            room.local_manager = getattr(room, "local_manager", None) or LocalManager()
            proj = getattr(room, "project", None)
            files = [p.name for p in proj.iterdir() if p.is_file()][:500] if proj and proj.is_dir() else []
            for note in fit_local_for_task(room.cfg, brief, home=room.home, manager=room.local_manager,
                                           files=files):
                info(f"  local model: {note}")
                room.log("system", "system", f"local model: {note}")
            if hasattr(room, "invalidate_cache"):
                room.invalidate_cache(ready=True, context=False)
        except Exception as e:  # noqa: BLE001 - never blocks a session
            warn(f"local model check skipped: {e}")

    if not room.steps_done:
        blocked = _run_preflight_stage(room, opts, proj_label, alert_fn)
        if blocked is not None:
            return blocked

    effective_rounds, eff_req = _apply_effort_tier(room, opts, brief)
    room.cfg["_target_rounds"] = effective_rounds

    pretest_cmd = (opts.test if opts.pretest == "auto" else opts.pretest)
    if pretest_cmd and _step(room, "pretest"):
        room.phase = "pretest"
        out["pretest_ok"] = room.pretest(pretest_cmd)
        _done(room, "pretest")

    speaker = opts.as_name or room.cfg["user_name"]
    fc_on = fact_check_on(room, opts)
    k = 0
    while k < effective_rounds:
        k += 1
        if _step(room, f"round:{k}"):
            _round(room, k, speaker, brief)
            _done(room, f"round:{k}")
        if room.cfg.get("adaptive"):
            effective_rounds = _adaptive_after_round(room, opts, k, effective_rounds, eff_req, fc_on)
            if effective_rounds < 0:
                break
            continue
        effective_rounds = _escalate(room, opts, effective_rounds, eff_req)
        if room.cfg.get("early_stop") and k < effective_rounds and _converged_after_round(room, k):
            msg = f"Early convergence reached after round {k}; skipping remaining {effective_rounds - k} round(s)."
            info("  " + msg)
            room.log("system", "system", msg)
            out["early_stopped_at_round"] = k
            break

    if fc_on and (opts.consensus or opts.build) and _step(room, "factcheck"):
        room.phase = "factcheck"
        room.fact_check()
        if isinstance(getattr(room, "last_factcheck", None), dict):
            out["factcheck"] = room.last_factcheck
            _done(room, "factcheck")       # G79: a failed checker is retried on --resume, not marked done
            room.log_open_claims()         # step 2: transcript shows OPEN/DISPUTED claims with the resolver's reason

    if opts.consensus or opts.build:
        if _step(room, "consensus"):
            room.phase = "consensus"
            out["plan_ok"] = bool(room.consensus())
            _done(room, "consensus")
            room.log_artifact_check(require_files=False)  # step 3: configs that already exist
    plan_ok = out.get("plan_ok", True)
    verify_on = opts.verify or opts.verify_strict or bool(room.cfg.get("verify"))
    if opts.build and _step(room, "build"):
        room.phase = "build"
        if plan_ok:
            out["built"] = room.build(require_plan=True)
        else:
            out["built"] = False
            warn("Consensus failed: the build was skipped.")
            room.log("system", "system", "build skipped: the consensus failed, so there is no agreed plan")
        _done(room, "build")
    built = out.get("built")
    if built and verify_on and _step(room, "verify"):
        room.phase = "verify"
        review = room.verify()
        out["verdict"], out["review"] = parse_verdict(review), (review or "")[-6000:]
        _done(room, "verify")
    if opts.test and _step(room, "test"):
        room.phase = "test"
        room.progress.update(phase="test", stage="tests", speaker=f"running `{opts.test[:60]}`")
        out["tests_ok"] = room.test(opts.test)
        _done(room, "test")

    _run_fix_loops(room, opts, verify_on)

    if built:
        art = room.log_artifact_check(require_files=True)  # step 3: declared artifacts exist after the build
        if art is False:
            out["artifacts_ok"] = False
        elif art is True:
            out["artifacts_ok"] = True

    if built and verify_on and getattr(room, "review_unavailable", False):
        out["error"] = "no member could review the build (their turns failed, e.g. usage limits)"
    code = 0
    if opts.build and not out.get("built"):
        code = 1
    elif out.get("tests_ok") is False:
        code = 1
    elif opts.verify_strict and opts.build and out.get("verdict") != "PASS":
        room.log("system", "system", f"strict verification: verdict {out.get('verdict') or 'missing'} -> exit 1")
        code = 1
    elif out.get("test_edits") and not opts.allow_test_edits:
        code = 1
    elif out.get("artifacts_ok") is False:
        room.log("system", "system", "artifact-to-ledger check failed -> exit 1")
        code = 1

    room.finish_late()                               # step 4: late reviews are on record before the result exists
    _unload_local(room)                              # D-5-3: unload only what this session loaded (also in finally)
    _record_session_quality(room, eff_req, code)

    room.phase = "done"
    room.progress.finish(exit_code=code, verdict=out.get("verdict"), error=out.get("error"))
    res = result_from(room, code, error=out.get("error"))
    if res.costs:
        from .costs import format_costs
        txt = format_costs(res.costs)
        info(txt)
        room.log("system", "system", txt)
    room.result = {"exit_code": code, "built": res.built, "tests_ok": res.tests_ok, "verdict": res.verdict,
                   "fix_loops_used": room.fix_loop_no}
    room.persist()
    if opts.notify or room.cfg.get("notify_on_done"):
        elapsed = time.monotonic() - t_start
        progress.notify_done(room.home, proj_label, res, elapsed, sender=notify_sender)
        if not res.ok:
            progress.notify_needed(proj_label, f"dtv9 needs attention ({proj_label})",
                                   res.error or f"finished with exit {res.exit_code} (verdict {res.verdict or 'none'})",
                                   alert_fn=alert_fn)
    return res


# ----------------------------------------------------------------------------- resume

def load_resume(home: Path, spec: str) -> tuple[Path, dict, str]:
    """(md_path, state, which). Raises StateError when the session can't be resumed safely."""
    md = find_session(Path(home) / "sessions", spec)
    state, which = StateStore.for_log(md).load()
    check_log(state, md)
    if "brainstorm_turns" in state:          # brainstorm v1: its ledger is saved, but resume is not wired yet
        raise StateError("this is a brainstorm session; --resume of brainstorm sessions is not supported yet "
                         "(its turns are saved in the state file under brainstorm_turns)")
    return md, state, which


def _str_or_none(v) -> str | None:
    return v if isinstance(v, str) else None


def _reparse_factcheck(room) -> dict | None:
    """Old sidecar (pre-b1) after --fact-check: rebuild last_factcheck from the newest pinned, non-human [msg]
    entry that has VERIFIED/REFUTED/UNCHECKED lines (design 1, dtv9-design-consensus.md:43).
    Debate turns are pinned [msg] too (room.py:1000), so entries from rounds that ran AFTER the fact-check step
    (round > last "round:k" recorded before "factcheck" in steps_done) are skipped: a later debater quoting
    VERIFIED: lines must not be mistaken for the fact-check (D-b1-5)."""
    steps = room.steps_done
    before = steps[:steps.index("factcheck")] if "factcheck" in steps else steps
    ks = [int(s.split(":", 1)[1]) for s in before if s.startswith("round:") and s.split(":", 1)[1].isdigit()]
    limit = max(ks) if ks else None
    if limit is None:
        # No round:k before factcheck: pin the first fact-check-like msg's round so a later
        # quote of VERIFIED: lines cannot win the reverse scan (D-b1-5 / D-b1-8).
        for e in room.transcript:
            if e.get("kind") != "msg" or not e.get("pin") or e.get("human"):
                continue
            fc = evidence.parse_factcheck(e.get("text"))
            if fc["verified_count"] + fc["refuted_count"] + fc["unchecked_count"]:
                if isinstance(e.get("round"), int):
                    limit = e["round"]
                break
    for e in reversed(room.transcript):
        if e.get("kind") != "msg" or not e.get("pin") or e.get("human"):
            continue
        if limit is not None and isinstance(e.get("round"), int) and e["round"] > limit:
            continue
        fc = evidence.parse_factcheck(e.get("text"))
        if fc["verified_count"] + fc["refuted_count"] + fc["unchecked_count"]:
            fc["checker"] = e.get("speaker")
            fc["member_verdicts"] = evidence.extract_member_verdicts(fc, list(room.agents))
            return fc
    return None


def restore_room(room, state: dict) -> None:
    """Put a freshly built Room (project not announced, nothing logged yet) back into the saved state."""
    room.transcript = [dict(e) for e in state.get("transcript") or []]
    room.round_no = int(state.get("round_no") or 0)
    room.fix_loop_no = int(state.get("fix_loop_no") or 0)
    room.steps_done = list(state.get("steps_done") or [])
    room.phase = state.get("phase") or "round"
    room.last_plan = _str_or_none(state.get("last_plan"))
    room.last_builder = _str_or_none(state.get("last_builder"))
    # b1: optional keys under schema 1 (old sidecars lack them -> None); wrong types -> None, never a crash
    room.last_reviewer = _str_or_none(state.get("last_reviewer"))
    room.last_test_output = _str_or_none(state.get("last_test_output"))
    fc = state.get("last_factcheck")
    room.last_factcheck = fc if isinstance(fc, dict) else None
    if "last_factcheck" not in state and "factcheck" in room.steps_done:
        room.last_factcheck = _reparse_factcheck(room)
    fd = state.get("findings")
    if isinstance(fd, dict) and isinstance(fd.get("rows"), list):
        room.findings = [dict(r) for r in fd["rows"] if isinstance(r, dict) and r.get("key") and r.get("claim")]
        cr = fd.get("checked_round")
        room.findings_round = cr if isinstance(cr, int) else None
    elif room.last_factcheck:             # b4: pre-b4 sidecar -> rebuild rows mechanically (no memory re-ingest)
        saved, proj = room.project, state.get("project_realpath")
        if saved is None and isinstance(proj, str) and proj:
            room.project = Path(proj)     # Grok G-b4-5: cites resolve against the saved project (not None)
        try:
            room.ingest_findings(room.last_factcheck, str(room.last_factcheck.get("checker") or "checker"))
        finally:
            room.project = saved
    room.plan = Plan.from_dict(state.get("plan"))
    room.last_build_cp = state.get("build_cp")
    _live = room.usage.active(keep_expired=True, prune=False) if getattr(room, "usage", None) else None
    if _live is None:
        room.paused = {k: float(v) for k, v in (state.get("paused") or {}).items()}
    else:   # b0.1: the live memory wins: a pause cleared by probe/clear stays cleared, post-crash pauses/reset times kept
        room.paused = {k: float(r["until"]) for k, r in _live.items()}
        room.paused_by.update({k: str(r["paused_by"]) for k, r in _live.items() if r.get("paused_by")})
    room.benched = dict(state.get("benched") or {})
    room.outcomes = dict(state.get("outcomes") or {})
    room.stats = {k: dict(v) for k, v in (state.get("stats") or {}).items()}
    room.options = dict(state.get("options") or {})
    room.result = state.get("result")
    # b3: the file list frozen at session start (A8) and the frozen chunks, read back from DISK and hash-checked.
    ff = state.get("frozen_files")
    room.frozen_files = ff if isinstance(ff, dict) and isinstance(ff.get("text"), str) else None
    stamp = state.get("stamp")
    if isinstance(stamp, str) and stamp and "/" not in stamp:
        room.frozen = type(room.frozen)(room.log_path.parent / f"{stamp}.frozen")   # the SAVED session's chunks
    try:
        room.frozen.load(state.get("frozen"))
    except FrozenError as e:
        raise StateError(str(e)) from None
    if room.frozen.upto > len(room.transcript):
        raise StateError(f"frozen chunks cover {room.frozen.upto} transcript entries but the saved transcript has "
                         f"{len(room.transcript)}; refusing to resume")


def guard_files(room, state: dict, force: bool) -> str | None:
    """Compare the project files with the saved state. Returns a note, or raises StateError.
    Crash in the middle of a build/fix turn: put the files back to that turn's checkpoint (the half-edited files
    are kept as a `partial:` checkpoint). Files changed after a COMPLETED step: refuse unless --resume-force
    (rolling back would destroy finished work)."""
    if not room.project or state.get("file_state_digest") is None:
        return None
    now = file_state_digest(room.file_state())
    if now == state.get("file_state_digest"):
        return None
    mid_turn = state.get("phase") in ("build", "fix") and state.get("current_step") \
        and state.get("current_step") not in (state.get("steps_done") or []) and state.get("turn_cp")
    if mid_turn and room.cps and room.cps.ok:
        cp = int(state["turn_cp"])
        part = room.cps.save("partial: files as the crashed build turn left them")
        room.cps.g("read-tree", "-u", "--reset", room.cps.resolve(cp))
        return (f"the run stopped in the middle of a build turn; its half-finished files were saved as checkpoint "
                f"#{part} and the project was put back to #{cp} before resuming.")
    if force:
        return "project files changed since the saved state; resuming anyway (--resume-force)."
    raise StateError("project files changed since the saved state (after a finished step). Not resuming, so "
                     "nothing is lost; use --resume-force to continue on the files as they are.")
