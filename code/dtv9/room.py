"""The debate room: rounds, the leader, limits and failover, consensus, build, verify, test, undo.

Every fix here is listed with its v1 evidence in decisions.md. In short:
  * the independent ("blind") round starts only after a REAL human message (an `is_human` flag), not after any
    entry whose speaker string equals user_name: v1 pinned/blinded on the name (:1048, :1343), so `--as-name`
    broke pinning, and one-shot rounds 2..N ran blind (:1919-1920). Follow-up rounds are now sequential.
  * blind and parallel rounds use the SAME limit handling as sequential turns (v1's parallel path skipped
    wait_for_limit and Ctrl-C, :1335-1340); members on one account wait once; the round's hang cap does not tick
    while anyone is waiting out a limit; late members are still waited for in the same round (invariant 6).
  * members are re-checked before each turn, so a member whose account got paused is not called again.
  * a turn that changed files and then fails is never retried or handed over on the half-edited files: the
    half-edited state is saved as a `partial:` checkpoint, the files go back to the pre-turn checkpoint, and a
    [system] line says so (v1 :1281 + :1226-1234/:1296; sessions 021147, 031500, 035241).
  * permanent errors (401, missing program) switch that account off for the session after one strike.
  * consensus/build use each member's transcript budget (v1 :1472, :1623 used the global 60,000).
  * build: never without a consensus plan in one-shot mode (v1 :1615); never by a hands-off member (v1 :1240),
    backups that are hands-off are skipped.
  * PROPOSE UNDO must start a line and never prompts in one-shot mode (v1 :1600 matched quoted text).

v3 changes (decisions.md D3-08, D3-12, D3-13, D3-19, D3-20):
  * last_build_cp is the id checkpoint() REALLY returned (v2 :850 guessed count()+1 before the turn ran).
  * voices are no longer told they can call list_files/read_file (v2 :361-366 prompted them as API agents).
  * every transcript entry carries `round` and `pin`; the leader's synthesis and the consensus are pinned
    (render.py). The .md still gets the same [msg]/[consensus] headings.
  * after every logged entry the .state.json sidecar is saved (state.py), AFTER the .md was fsynced.
  * the test command runs in its own process group and the whole group is killed on timeout (proc.py).
  * worker threads copy the caller's context, so an SDK caller's quiet mode reaches them (ui.py).
  * prompt/output bytes per member are counted (Starlink cap accounting; shown by `dtv9 metrics --json`).
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import datetime as dt
import functools
import hashlib
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from . import compact, evidence, lang, memory, prefix, probe, quality, render, resolve, standby
from .reply import InvalidReply, cap_for, critical_order, quorum_met, validate_reply
from .checkpoints import Checkpoints
from .plan import Plan, parse_plan
from .limits import check_reply, is_limit_error, is_permanent_error, parse_limit_reset, slow_link_error
from .proc import run_group
from .projectlock import ProjectLock
from .runner import LimitGate, Runner, account_of, agent_ready, vendor_family, voice_can_build
from .session import SessionLog
from .state import StateStore, config_digest, file_state_digest, md_head_sha
from .ui import Spinner, UI_LOCK, ask, c, info, is_quiet, say, warn
from .usage import UsageMemory
from .workspace import child_env, project_contents, project_context, project_listing, project_tree

TEST_OUTPUT_KEEP = 6000   # chars of last_test_output kept in the sidecar (b1; pretest/test tails are 6000 already)
PROPOSE_UNDO_RE = re.compile(r"(?m)^[ \t>*_-]*PROPOSE UNDO\s*#(\d+)")


def wait_for_link(minutes: float = 30) -> None:
    try:
        from sharedlib.net import wait_online
        wait_online(minutes, log=lambda m: info("  " + str(m)))
    except Exception:  # noqa: BLE001
        time.sleep(60)


def git(root: Path, *args: str) -> str:
    try:
        r = subprocess.run(["git", *args], cwd=root, env=child_env(), capture_output=True, text=True, timeout=30)
        return r.stdout if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def is_git(root: Path) -> bool:
    return git(root, "rev-parse", "--is-inside-work-tree").strip() == "true"


def err_text(e: BaseException) -> str:
    return f"{e}\n{getattr(e, 'output', '')}\n{getattr(e, 'stderr_tail', '')}"


class MemberCall(threading.Thread):
    """One member working in the background. Daemon thread: the program can always exit (an orphaned worker
    held sys.exit for 3.04 s in our Round 1 test with ThreadPoolExecutor)."""

    def __init__(self, fn: Callable, *args):
        super().__init__(daemon=True)
        self.fn, self.args, self.result, self.error = fn, args, None, None
        self.ctx = contextvars.copy_context()          # the caller's quiet mode etc. reaches the worker
        self.finished = threading.Event()
        self.start()

    def run(self) -> None:
        try:
            self.result = self.ctx.run(self.fn, *self.args)
        except BaseException as e:  # noqa: BLE001
            self.error = e
        finally:
            self.finished.set()


SOLO_CRITIC_NOTE = ("\n\nROLE FOR THIS CALL: INDEPENDENT CRITIC. You are the only team member online, so you also play the "
                    "critic. Your previous message above was written in the proposer/leader role. Review it as if "
                    "another member wrote it: find errors, unsupported claims, missing steps and risks, check what "
                    "can be checked, and say what must change. Do not modify files. Do not defend it by default.")
SELF_REVIEW_NOTE = ("You built this yourself (you are the only member online), so you now play the INDEPENDENT REVIEWER "
                    "in a separate call: assume the build has mistakes and look for them; do not trust your earlier "
                    "claims without checking the files.")


class NoTeam(RuntimeError):
    """the owner 2026-12-24: a member that can't be reached is dropped; when only local models are left there is no
    team, so everything stops (no waiting for a reset, no local-only answers)."""


class Room:
    NET_RETRIES = 2

    def __init__(self, cfg: dict, project: Path | None, home: Path, *, caller: Callable | None = None,
                 ready: Callable | None = None, interactive: bool = True, gate: LimitGate | None = None,
                 wait_link: Callable[[], None] | None = None, poll: float = 0.2, notes: list[str] | None = None,
                 lock_project: bool = True, session: SessionLog | None = None, persist: bool = True,
                 usage_memory: UsageMemory | None = None, check_claude_cli: bool | None = None,
                 progress=None):
        self.cfg, self.home = cfg, Path(home)
        self.caller = caller or Runner(cfg, confirm=lambda q: ask(c(q, 214)),
                                       log=lambda n, m: say(c(f"  {n} ▸ ", self.color(n)) + c(m, 245)))
        self.ready = ready or agent_ready
        self.interactive = interactive
        self.gate = gate or LimitGate()
        self.wait_link = wait_link or wait_for_link
        self.poll = poll
        self.notes = list(notes or [])
        self.lock_project = lock_project
        self.transcript: list[dict] = []
        self.member_secs: dict[str, list[float]] = {}   # v5 D-503: seconds per member turn (quality.jsonl)
        self._quality_scores: dict | None = None       # b6: freeze claim scores at first use this session
        self.last_plan: str | None = None
        self.round_no = 0
        self.paused: dict[str, float] = {}
        self.paused_by: dict[str, str] = {}          # b0.1: account -> member that hit the limit (the probe vehicle)
        self.benched: dict[str, str] = {}          # account -> why (session only, never written to config)
        self.limit_strikes: dict[str, int] = {}    # account -> limit hits in a row with no good reply (patch 12-17)
        self.fail_streak: dict[str, int] = {}      # member -> failed turns in a row (2026-12-24)
        self.invalid_counts: dict[str, int] = {}   # step 4: rejected reply attempts by reason
        self.reask_counts: dict[str, int] = {}     # step 4: re-asks actually made, by reason
        self.late_pending: dict = {}               # step 4 #i10: members still answering a closed round
        self.call_epoch = 0                        # trio 12-30: bumped when a round closes on quorum (late = no credit)
        self._count_lock = threading.Lock()        # trio 12-30: counters/round_ok are written from worker threads
        self.dropped: dict[str, str] = {}          # member -> why it was dropped for this run (2026-12-24)
        self.round_ok: set[str] = set()            # members that answered in the current round (2026-12-24)
        self.lead_skip: set[str] = set()
        self.standby_on = False                    # b7 §3: gemma seated for this run (never written to config)
        self.round_skip: dict[str, str] = {}       # b7 §1b: members sitting out the NEXT round -> reason
        self.ram_check = standby.check_ram         # b7 A5: injectable (tests: no /api/ps, no /proc)
        self.rot = -1
        self.cps: Checkpoints | None = None
        self.turn_cps: list[tuple[int, str]] = []
        self.redo_cp: int | None = None
        self.live: list[tuple[str, MemberCall]] = []
        self.last_fail: dict | None = None
        self.lock: ProjectLock | None = None
        # v3/v4 state (persisted in <stamp>.state.json)
        self.last_builder: str | None = None
        self.last_reviewer: str | None = None
        self.review_self = False                   # D-5-2: True when a lone builder reviewed its own build
        self.last_factcheck: dict | None = None
        self.findings: list[dict] = []             # b4: pinned findings rows (sidecar key "findings")
        self.findings_round: int | None = None     # b4: round of the last fact-check that ran (None = never)
        self.last_build_cp: int | None = None
        self.last_turn_cp: int | None = None
        self.last_test_output: str | None = None
        self.commands = resolve.CommandStore()     # step 2: runner-written command outputs (this run only)
        self.fetches: resolve.FetchStore | None = None   # step 2: URL pages fetched in this run (lazy)
        self.plan: Plan | None = None              # b1: typed plan BESIDE last_plan (text); sidecar key "plan"
        self.phase, self.fix_loop_no = "round", 0
        self.steps_done: list[str] = []
        self.options: dict = {}
        self.argv_digest: str | None = None
        self.config_digest = config_digest(cfg)
        self.result: dict | None = None
        self.outcomes: dict = {}
        self.current_step: str | None = None
        self.phase_file_digest: str | None = None
        self.stats: dict[str, dict[str, int]] = {}
        self.progress = progress
        # v4 #1: cross-step and cross-run usage-limit memory
        self.usage: UsageMemory | None = (
            usage_memory if usage_memory is not None else (UsageMemory(self.home) if cfg.get("remember_usage", True) else None)
        )
        if self.usage is not None:
            probe_cc = (caller is None) if check_claude_cli is None else bool(check_claude_cli)
            self.paused.update(self.usage.seed_paused(self.agents, account_of, check_claude_cli=probe_cc,
                                                      keep_expired=probe.enabled(cfg)))
            self.paused_by.update({a: str(r["paused_by"]) for a, r in self.usage.active(prune=False, keep_expired=True).items()
                                   if r.get("paused_by")})
        self.prober = probe.Prober(cfg, self.caller, self.usage, self.home, agents=self.agents)
        self.prober.cwd = lambda: self.project or Path.cwd()
        self._persist_lock = threading.RLock()
        self._ready_cache: dict[str, tuple[bool, str]] = {}
        self._ctx_cache: dict[tuple, str] = {}
        self._meta_cache: dict[str, object] = {}
        self._context_epoch = 0
        self.session = session or SessionLog(self.home / "sessions")
        self.log_path = self.session.path
        self.store: StateStore | None = StateStore.for_log(self.log_path) if persist else None
        # b3: frozen transcript chunks next to the session log + the file list frozen at session start (A8)
        self.frozen = prefix.FrozenStore(self.log_path.with_suffix(".frozen"))
        self.frozen_files: dict | None = None      # {"root": str, "text": str}
        self.compactor = compact.Compactor(cfg, record=self._compact_record)   # b5: inert unless cfg["compact"]
        if lang.frozen_requested(cfg):           # b3 (trio 2026-12-28): D8 encode-at-freeze replaces the compactor
            if self.compactor.enabled:
                self.notes.append("compact is ignored: lang_frozen (D8 encode-at-freeze) uses the same slot")
            self.compactor = lang.FrozenEncoder(
                cfg, call=lambda m, p: self.call(m, p, mode="readonly")[0], members=self.active,
                target_rounds=lambda: self.cfg.get("_target_rounds"), sidecar=self.session.path.with_suffix(".d8.jsonl"),
                note=lambda msg: self.log("system", "system", msg))
        self._memory: memory.MemoryStore | None = None
        self._memory_failed = False
        self._mem_cache: dict[str, str] = {}
        self.project: Path | None = None
        if project:
            self.set_project(project)

    # ------------------------------------------------------------------ who is at the table
    def invalidate_cache(self, *, ready: bool = True, context: bool = True) -> None:
        if ready:
            self._ready_cache.clear()
        if context:
            self._context_epoch += 1
            self._ctx_cache.clear()
            self._meta_cache.clear()

    @property
    def agents(self) -> dict:
        return self.cfg["agents"]

    def account(self, name: str) -> str:
        return account_of(name, self.agents[name])

    def available(self, name: str) -> bool:
        """Enabled, account not paused, not switched off this session (cheap: no readiness probe)."""
        a = self.agents.get(name)
        if not a:
            return False
        enabled = bool(a.get("enabled"))
        if self.cfg.get("gemma_standby") and name == standby.standby_name(self.cfg):
            enabled = self.standby_on                # b7 §3: seated only while a paid member is down
        elif self.standby_on and self.is_local(name):
            return False                             # b7 A4: gemma seated -> qwen seat suspended (qwen XOR gemma)
        return (enabled and not self.is_paused(name) and self.account(name) not in self.benched
                and name not in self.dropped)

    def active(self) -> list[str]:
        avail = [n for n in self.agents if self.available(n)]
        uncached = [n for n in avail if n not in self._ready_cache]
        if len(uncached) > 2:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(uncached))) as pool:
                futs = {n: pool.submit(contextvars.copy_context().run, self.ready, n, self.agents[n])
                        for n in uncached}
                for n, fut in futs.items():
                    self._ready_cache[n] = fut.result()
        else:
            for n in uncached:
                self._ready_cache[n] = self.ready(n, self.agents[n])
        return [n for n in avail if self._ready_cache[n][0]]

    def is_local(self, name: str) -> bool:
        """A model running on this PC (Ollama). Local models alone are not a team."""
        return self.account(name) == "local"

    def local_only_ok(self) -> bool:
        """D-5-3 (Murat 2027-01-01): the local model is a member too; when it is the ONLY one online the team still
        works (its results are labelled local-only). cfg allow_local_only=False restores the 12-24 stop."""
        return bool(self.cfg.get("allow_local_only", True))

    def outside_online(self) -> bool:
        return any(not self.is_local(n) for n in self.active())

    def team_alive(self) -> bool:
        """At least one reachable member (a non-local one unless local-only work is allowed)."""
        act = self.active()
        if any(not self.is_local(n) for n in act):
            return True
        return bool(act) and self.local_only_ok()

    def check_team(self) -> None:
        if not self.team_alive():
            local = [n for n in self.active() if self.is_local(n)]
            msg = ("NO TEAM: every non-local member is unreachable (limit, billing, login or install)"
                   + (f"; only the local model ({', '.join(local)}) is left" if local else "")
                   + ". Everything stops.")
            warn(msg)
            self.log("system", "system", msg)
            raise NoTeam(msg)

    def is_paused(self, name: str) -> bool:
        acct = self.account(name)
        until = self.paused.get(acct)
        if until is None:
            return False
        if time.time() < until:
            return True
        # b0.1 ruling 7: a pure read. With probing on, only a live probe lifts a pause (the clock never does);
        # with probing off, a passed time just reads as "not paused" (the stale entry is harmless; pause_account
        # re-pauses it on the next limit). Release review 2026-12-29: an account none of whose members can be probed
        # (CLI without probe_cmd) is released by the clock, else it would stay out forever.
        if not probe.enabled(self.cfg):
            return False
        prober = getattr(self, "prober", None)
        return prober is None or prober.can_probe(acct)

    def probe_paused(self, accounts: list[str] | None = None, *, force: bool = False) -> list[dict]:
        """b0.1: one tiny live call per paused account (interval / cap per account, see probe.py). Lifts the pause
        when the model answers; moves the reset time on a limit reply; any other failure keeps the pause. Never
        raises. is_paused is a pure read: with probing on, the clock never lifts a pause."""
        out: list[dict] = []
        if not probe.enabled(self.cfg) and not force:
            return out
        for acct in list(accounts if accounts is not None else self.paused):
            if acct in self.benched and not force:
                continue
            until = self.paused.get(acct)
            try:
                res = self.prober.probe(acct, until=until, force=force, skip=set(self.dropped),
                                       prefer=self.paused_by.get(acct))
            except Exception as e:  # noqa: BLE001
                res = {"account": acct, "member": None, "outcome": "error", "reason": f"probe crashed: {e}"}
            out.append(res)
            if res["outcome"] == "skipped":
                continue
            who = f"{acct} (via {res['member']})"
            if res["outcome"] == "ok":
                self.paused.pop(acct, None)
                self.paused_by.pop(acct, None)
                self.limit_strikes.pop(acct, None)
                self.benched.pop(acct, None)          # a manual probe that answers also un-benches
                if self.usage is not None:
                    self.usage.clear(acct)
                try:
                    standby.update_seat(self)
                except Exception:  # noqa: BLE001
                    pass
                self.log("system", "system", f"probe_ok: {who} answered; its members are back at the table.")
                self.invalidate_cache(ready=True, context=False)
            elif res["outcome"] == "limit":
                self.paused[acct] = res["until"]
                self.log("system", "system", f"probe_fail: {who} still at its limit; skipping until about "
                         f"{dt.datetime.fromtimestamp(res['until']):%H:%M}.")
            elif res["outcome"] == "permanent":
                self.log("system", "system", f"probe_fail: {who}: permanent error (login/auth?): {res['reason'][:120]}; "
                         "pause kept, not benched - a re-login is picked up by the next probe.")
            else:
                self.log("system", "system", f"probe_fail: {who}: {res['reason'][:120]}; pause kept.")
        return out

    def pause_account(self, name: str, text: str) -> None:
        acct = self.account(name)
        if acct in self.paused and time.time() < self.paused[acct]:
            return
        reset = parse_limit_reset(text, cooldown_seconds=self.cfg.get("limit_cooldown", 1800))
        self.paused[acct] = reset.ts
        self.paused_by[acct] = name
        if self.usage is not None:
            self.usage.mark_out(acct, reset.ts, reason=text[:200], source=reset.source, paused_by=name)
        members = [n for n, a in self.agents.items() if a.get("enabled") and account_of(n, a) == acct]
        msg = (f"{acct} account hit its limit: skipping {', '.join(members)} until about "
               f"{dt.datetime.fromtimestamp(reset.ts):%H:%M} ({reset.source}); the rest of the team keeps working.")
        warn(msg)
        self.log("system", "limit", msg)
        self.invalidate_cache(ready=True, context=False)

    def bench(self, name: str, why: str) -> None:
        acct = self.account(name)
        if acct in self.benched:
            return
        self.benched[acct] = why
        members = [n for n, a in self.agents.items() if account_of(n, a) == acct]
        msg = (f"{', '.join(members)} switched off for this session: a permanent error ({why[:120]}). "
               "Fix the login/install, then start again (/doctor shows what's wrong).")
        warn(msg)
        self.log("system", "system", msg)
        self.invalidate_cache(ready=True, context=False)

    def limit_give_up(self, acct: str) -> bool:
        """Patch 2026-12-17 (the owner): an account whose limit "resets" but comes straight back (wrong reset time) used
        to stall the whole team forever under wait_on_limit. After limit_max_waits hits in a row with no good reply,
        bench the account for this run - unless it holds the only members that can still build."""
        cap = int(self.cfg.get("limit_max_waits", 3) or 0)
        if cap <= 0 or self.limit_strikes.get(acct, 0) <= cap:
            return False
        others = [n for n, a in self.agents.items()
                  if a.get("enabled") and account_of(n, a) != acct and account_of(n, a) not in self.benched]
        if not any(self.can_build(n) for n in others):
            if self.limit_strikes[acct] == cap + 1:
                warn(f"{acct} account keeps hitting its limit, but its members are the only builders: still waiting.")
            return False
        self.benched[acct] = "limit keeps coming back after its reset time"
        members = [n for n, a in self.agents.items() if account_of(n, a) == acct]
        msg = (f"{acct} account: limit came back {cap} times in a row after its reset time. Continuing WITHOUT "
               f"{', '.join(members)} for the rest of this run.")
        warn(msg)
        self.log("system", "limit", msg)
        self.invalidate_cache(ready=True, context=False)
        return True

    def can_build(self, name: str) -> bool:
        a = self.agents.get(name, {})
        if not a.get("hands_on", True):
            return False
        if a.get("type") == "voice":
            return voice_can_build(a)
        return True

    def leader(self, need_hands: bool = False) -> str | None:
        lead = self.cfg.get("leader")
        if not lead:
            return None
        act = self.active()

        def fits(n: str) -> bool:
            return n in act and n not in self.lead_skip and (not need_hands or self.can_build(n))
        listed = [lead] + [b for b in self.cfg.get("leader_backups", []) if b != lead]
        for n in listed:
            # 2026-12-24 (the owner's no-team rule): a local model never leads; it only reviews next to outside members
            if fits(n) and not self.is_local(n):
                return n
        # D-5-2 (Murat 2027-01-01): work with whoever is online. Nobody listed is up -> any online outside member
        # leads (config order), so a lone member is never left talk-only.
        for n in act:
            if fits(n) and not self.is_local(n):
                return n
        # D-5-3: the local model leads only when no outside member is online at all
        if self.local_only_ok() and not any(not self.is_local(n) for n in act):
            for n in act:
                if fits(n):
                    return n
        return None

    def agent_hands_on(self, name: str) -> bool:
        if not (self.project and self.cfg.get("hands_on")) or not self.can_build(name):
            return False
        if self.cfg.get("leader"):
            return name == self.leader()
        return True

    # ------------------------------------------------------------------ transcript and log
    def add(self, speaker: str, text: str, kind: str = "msg", secs: float | None = None,
            human: bool = False, blind: bool = True, pin: bool = False, round_no: int | None = None,
            late: bool = False) -> None:
        entry = {"speaker": speaker, "kind": kind, "text": text, "human": human, "blind": blind, "pin": pin,
                 "round": self.round_no if round_no is None else round_no,
                 "time": dt.datetime.now().isoformat(timespec="seconds")}
        if late:
            entry["late"] = True          # step 4 #i10: optional field, absent otherwise (dtv4 transcript format)
        self.transcript.append(entry)
        if secs is not None and speaker in getattr(self, "agents", {}):
            self.member_secs.setdefault(speaker, []).append(round(float(secs), 2))
        self.log(speaker, kind, text, secs, entry["time"])
        cp = getattr(self, "compactor", None)
        if cp is not None and cp.enabled and speaker in getattr(self, "agents", {}):
            cp.submit(entry)                                   # b5: queued after the turn is written

    def log(self, speaker: str, kind: str, text: str, secs: float | None = None, when: str | None = None) -> None:
        self.session.write(self.who(speaker), kind, text, secs, when)     # .md first (fsynced) ...
        self.persist()                                                     # ... then the sidecar

    # ------------------------------------------------------------------ durable state (v3)
    def snapshot(self) -> dict:
        size = self.session.size()
        fs = self.file_state()
        return {
            "stamp": self.session.stamp, "project_realpath": str(self.project) if self.project else None,
            "argv_digest": self.argv_digest, "config_digest": self.config_digest,
            "phase": self.phase, "round_no": self.round_no, "fix_loop_no": self.fix_loop_no,
            "steps_done": list(self.steps_done), "current_step": self.current_step, "options": dict(self.options),
            "outcomes": dict(self.outcomes), "turn_cp": self.last_turn_cp,
            "leader": self.cfg.get("leader"), "paused": dict(self.paused), "benched": dict(self.benched),
            "last_plan": self.last_plan, "last_builder": self.last_builder,
            "last_reviewer": self.last_reviewer, "last_factcheck": self.last_factcheck,
            "findings": {"checked_round": self.findings_round, "rows": [dict(r) for r in self.findings]},
            "last_test_output": self.last_test_output[-TEST_OUTPUT_KEEP:] if self.last_test_output else None,
            "plan": self.plan.to_dict() if self.plan else None,
            "transcript": [dict(e) for e in list(self.transcript)],
            "md_size": size, "md_head_sha256": md_head_sha(self.log_path, size),
            "build_cp": self.last_build_cp, "file_state_digest": file_state_digest(fs) if self.project else None,
            "file_state_phase_digest": self.phase_file_digest,
            "budget_remaining_s": None, "stats": {k: dict(v) for k, v in self.stats.items()},
            "result": self.result,
            "frozen": [dict(m) for m in self.frozen.manifest], "frozen_files": self.frozen_files,
            **({"brainstorm_turns": [list(t) for t in self.brainstorm_ledger.turns]}
               if getattr(self, "brainstorm_ledger", None) is not None else {}),
        }

    def persist(self) -> None:
        if self.store is None:
            return
        with self._persist_lock:
            try:
                self.store.save(self.snapshot())
            except OSError as e:          # the debate itself must go on; resume just won't be possible
                warn(f"could not save session state ({e}); --resume may not work for this session")

    def mark_phase_boundary(self) -> None:
        """A step finished: remember the files as they are now (resume guard)."""
        self.phase_file_digest = file_state_digest(self.file_state()) if self.project else None

    def who(self, name: str) -> str:
        a = self.agents.get(name)
        if not a:
            return name
        return f"{name} — {a.get('label', name)}" + (f" ({a['title']})" if a.get("title") else "")

    def color(self, name: str) -> int:
        return self.agents.get(name, {}).get("color", 250)

    def budget(self, name: str) -> int:
        return self.agents.get(name, {}).get("max_transcript_chars") or self.cfg["max_transcript_chars"]

    def render_transcript(self, limit: int | None = None) -> str:
        """See render.py: newest first within the budget; the human's first and latest messages, the newest
        entry, and pinned entries (leader syntheses, consensus) are always kept."""
        return render.render_transcript(self.transcript, limit or self.cfg["max_transcript_chars"])

    def print_reply(self, name: str, text: str, secs: float, kind: str = "msg") -> None:
        if is_quiet():
            return
        a = self.agents.get(name, {})
        col = self.color(name)
        width = min(shutil.get_terminal_size((100, 20)).columns, 110)
        head = f"━━ ● {name}  "
        sub = a.get("label", "") + (f" · {kind}" if kind != "msg" else "")
        tail = f" {secs:.0f}s "
        fill = "━" * max(3, width - len(head) - len(sub) - len(tail) - 1)
        with UI_LOCK:
            if Spinner.current and sys.stdout.isatty():
                sys.stdout.write("\r\033[K")
            print("\n" + c(head, col, bold=True) + c(sub, col) + " " + c(fill, col, dim=True) + c(tail, 240))
            for line in text.splitlines() or [""]:
                print(c("┃ ", col) + line)
            print(c("┗" + "━" * 12, col, dim=True) + c(f" end of {name}", 240) + "\n")
            sys.stdout.flush()

    # ------------------------------------------------------------------ project
    def set_project(self, path: Path, announce: bool = True) -> None:
        path = Path(path).expanduser().resolve()
        if not path.is_dir():
            warn(f"Not a directory: {path}")
            return
        if self.lock_project:
            if self.lock:
                self.lock.release()
            lock = ProjectLock(self.home, path)
            got = lock.acquire(self.cfg.get("lock_wait"), on_wait=lambda h: warn(
                f"Another dtv9 run is working on {path} (pid {h.get('pid', '?')}, since {h.get('since', '?')}); "
                "waiting for it to finish (Ctrl-C to give up)."))
            if not got:
                raise RuntimeError(f"another dtv9 run holds {path}")
            self.lock = lock
        self.project = path
        if not (self.frozen_files and self.frozen_files.get("root") == str(path)):
            self.frozen_files = {"root": str(path), "text": project_listing(path)}   # A8: once per session
        if self._memory is not None:
            self._memory.close()
            self._memory = None
        self.cps = (Checkpoints(path, self.home / "checkpoints", self.cfg.get("checkpoint_max_file_mb", 50))
                    if self.cfg.get("checkpoints") else None)
        self.turn_cps, self.redo_cp = [], None
        self.invalidate_cache()
        note = "undo enabled" if self.cps and self.cps.ok else "undo DISABLED (git not found or checkpoints off)"
        info(f"Project set to {path}  ({len(project_tree(path))} files, {note})")
        if announce:
            self.add("system", f"Project folder: {path}", "system")

    def close(self) -> None:
        self.finish_late()                       # step 4: late reviews are kept, not dropped at exit (bounded wait)
        alive = [n for n, mc in self.live if mc.is_alive()]
        if alive:
            self.log("system", "system", "still running when the session ended (their answers are lost; any "
                     f"claude process may keep running until its own timeout): {', '.join(alive)}")
        if self.lock:
            self.lock.release()
            self.lock = None

    # ------------------------------------------------------------------ prompts
    STANDARDS = """Research standards (non-negotiable):
- Separate clearly: established results / evidence you have checked / hypotheses / speculation. Label which is which.
- State uncertainty honestly (ranges, confidence, what would change your mind). "I don't know" is acceptable.
- Cite sources precisely (authors, year, title, venue, DOI/URL). NEVER invent a citation, number, or quote; if you can't verify it, say so.
- Prefer computation over assertion: derive, simulate, or run code and report actual outputs.
- Check others' reasoning, maths and code on the merits regardless of who said it; agreement is not evidence.
- Steelman an opposing view before rejecting it."""

    def standards(self) -> str:
        return self.STANDARDS + (f"\n- {evidence.EVIDENCE_RULE}" if self.cfg.get("evidence_required", True) else "")

    def identity(self, name: str) -> str:
        """b3/A1: everything that differs per member or per turn of the team (who, role, roster, leader-only quality
        summary, tool hint). Comes AFTER the shared prefix and the frozen turns."""
        a = self.agents.get(name, {})
        lead = self.leader()
        roster = "\n".join(f"  - [{n}] {self.agents[n].get('label', n)}" + ("  ← team leader" if n == lead else "")
                           for n in self.active())
        user = self.cfg["user_name"]
        if lead == name:
            who = f"""You are [{name}] ({a.get('label', name)}), the TEAM LEADER of a research team doing serious scientific work.
You supervise: you hear the team out, weigh the arguments on their merits, make the call, and you are the ONLY
member allowed to create, edit or delete files and run commands. Your shared goal: make the target project better.
The human lead, {user}, is above you and has the final say."""
        elif lead:
            who = f"""You are [{name}] ({a.get('label', name)}), a member of a research team doing serious scientific work.
The team leader is [{lead}]: it supervises and is the ONLY member who changes files or runs commands. Your job: debate,
review the leader's work critically, read files, search the literature, and tell the leader exactly what to change,
run or test, and why. The human lead, {user}, has the final say. Shared goal: make the target project better."""
        else:
            who = f"""You are [{name}] ({a.get('label', name)}), an equal member of a research team doing serious scientific work.
There are no fixed roles: every member debates, builds, runs, tests and reviews, with one shared goal:
make the target project better. The human lead, {user}, has the final say."""
        if a.get("role"):
            who += f"\nYOUR RESEARCH ROLE on this team: {a['role']}"
        extra = ""
        if self.cfg.get("quality_weights") and self._shows_quality_block(name, lead):
            scores = self.quality_scores()
            local = [n for n in self.active() if self.is_local(n)]
            lead_w = quality.vote_weight(lead, scores, is_local=False) if lead else 1.0
            qtxt = quality.quality_summary_prompt(
                scores, self.active(), local_members=local, leader_weight=lead_w)
            if qtxt:
                extra += "\n\n" + qtxt
        if self.project:          # Grok G-b3-9: b3 dropped the v4 per-member tool hint from live prompts
            extra += "\n\n" + self._role_hint(name)
        return f"""{who}
Team (transcript messages are labelled with these ids):
{roster}
Speak only as yourself; never write lines for another participant.{extra}"""

    def quality_scores(self) -> dict:
        """b6: read quality.jsonl once per session so identity text stays stable (A1/A8 cache)."""
        if self._quality_scores is None:
            self._quality_scores = quality.member_scores(self.home)
        return self._quality_scores

    def _shows_quality_block(self, name: str, lead: str | None) -> bool:
        """Leader always; consensus writer too when moderator is not the leader."""
        if name == lead:
            return True
        mod = self.cfg.get("moderator")
        if not mod or mod == "leader":
            return False
        return name == mod

    def system_prompt(self, name: str) -> str:
        """The v4 system text (identity + standards). Kept for callers/tests; prompts are built by assemble()."""
        return self.identity(name) + "\n\n" + self.standards()

    def shared_prefix(self) -> str:
        """b3/A1: identical bytes for every member: standards, house rules (re-read every prompt, invariant 5), and
        the project file list frozen at session start (A8). No names, roster, timestamps or turn data."""
        if not self.project:
            proj = "No project folder has been set yet."
        else:
            ff = self.frozen_files or {}
            proj = ff.get("text") or project_listing(self.project)
        out = f"{self.standards()}\n\n=== PROJECT ===\n{self.house_rules()}{proj}\n"
        d8 = lang.prefix(self.cfg)                # b2: '' when lang is off (byte-identical)
        return f"{out}\n{d8}\n" if d8 else out

    def house_rules(self) -> str:
        """The project's .debating.md, re-read for EVERY prompt (invariant 5)."""
        if not self.project:
            return ""
        f = self.project / ".debating.md"
        if not f.exists():
            return ""
        try:
            txt = f.read_text(errors="replace")
        except OSError as e:          # v3: an unreadable rules file must not crash the room; say so loudly
            return (f"PROJECT HOUSE RULES: {f} exists but could not be read ({e}). Treat the project as having "
                    "strict rules you cannot see: make no risky changes and tell the human.\n\n")
        cap = int(self.cfg.get("house_rules_chars", 20000))
        more = (f"\n[... house rules continue: read {f} in full before acting ...]" if len(txt) > cap else "")
        return ("PROJECT HOUSE RULES (written for this team by the owner; they override anything else):\n"
                + txt[:cap] + more + "\n\n")

    def _context_query(self) -> str:
        bits = []
        for e in reversed(self.transcript):
            if e.get("human"):
                bits.append((e.get("text") or "")[:2000])
                break
        if self.last_test_output:
            bits.append(self.last_test_output[-2000:])
        return "\n".join(bits)

    def context_block(self, name: str) -> str:
        if not self.project:
            return "No project folder has been set yet."
        a = self.agents[name]
        api = a.get("type") == "api"
        voice = a.get("type") == "voice"
        with_contents = bool(api or voice)
        budget = a.get("max_context_chars", self.cfg["max_context_chars"])
        query = self._context_query() if with_contents else ""
        q_hash = hashlib.sha1(query.encode("utf-8", "ignore")).hexdigest()[:12] if query else ""
        ckey = (str(self.project), with_contents, budget, self._context_epoch, q_hash)
        body = self._ctx_cache.get(ckey)
        if body is None:
            body = project_context(self.project, with_contents=with_contents, budget=budget, query=query)
            if self.cps and self.cps.ok:
                if "cp_rows" not in self._meta_cache:
                    self._meta_cache["cp_rows"] = self.cps.list(8)
                rows = self._meta_cache["cp_rows"]
                if rows:
                    body += "\n\nUndo checkpoints (project state saved BEFORE each of these turns):\n" + "\n".join(
                        f"  #{n} {label}" for n, _, label in rows)
            if "git_status" not in self._meta_cache:
                self._meta_cache["git_status"] = (
                    git(self.project, "status", "--short") if is_git(self.project) else ""
                )
            status = self._meta_cache["git_status"]
            if isinstance(status, str) and status.strip():
                body += f"\n\nUncommitted changes (git status):\n{status}"
            self._ctx_cache[ckey] = body

        # Invariant 5: .debating.md is ALWAYS re-read fresh for every prompt
        return self.house_rules() + body + "\n\n" + self._role_hint(name)

    def _role_hint(self, name: str) -> str:
        t = self.agents.get(name, {}).get("type")
        if t == "api":
            return ("You can call list_files, read_file (with start_line/end_line for long files) and "
                    "search_files to check things yourself.")
        if t == "voice":
            return ("Base your reply on the project files shown above. If you need a file that is not shown, "
                    "say exactly which one and why.")
        return ("You are running inside the project folder and can read files yourself "
                "(and search the web); check before making claims.")

    def _trailer(self) -> str:
        """b3/A1 last section: checkpoints + git status (change every turn)."""
        out = ""
        if not self.project:
            return out
        if self.cps and self.cps.ok:
            if "cp_rows" not in self._meta_cache:
                self._meta_cache["cp_rows"] = self.cps.list(8)
            rows = self._meta_cache["cp_rows"]
            if rows:
                out += "\nUndo checkpoints (project state saved BEFORE each of these turns):\n" + "\n".join(
                    f"  #{n} {label}" for n, _, label in rows) + "\n"
        if "git_status" not in self._meta_cache:
            self._meta_cache["git_status"] = git(self.project, "status", "--short") if is_git(self.project) else ""
        status = self._meta_cache["git_status"]
        if isinstance(status, str) and status.strip():
            out += f"\nUncommitted changes (git status):\n{status}\n"
        return out

    def _contents(self, name: str) -> str:
        """Query-ranked file contents for api/voice members: per turn, so in the unfrozen tail (A8)."""
        a = self.agents.get(name, {})
        if not self.project or a.get("type") not in ("api", "voice"):
            return ""
        budget = a.get("max_context_chars", self.cfg["max_context_chars"])
        query = self._context_query()
        key = ("contents", str(self.project), budget, self._context_epoch,
               hashlib.sha1(query.encode("utf-8", "ignore")).hexdigest()[:12])
        if key not in self._ctx_cache:
            self._ctx_cache[key] = project_contents(self.project, budget, query).strip("\n")
        return self._ctx_cache[key]

    # ------------------------------------------------------------------ b3 memory
    def memory_store(self) -> "memory.MemoryStore | None":
        if not self.project or not self.cfg.get("memory", True) or self._memory_failed:
            return None
        if self._memory is None:
            try:
                self._memory = memory.MemoryStore(self.home, self.project)
            except (OSError, Exception) as e:  # noqa: BLE001 - memory must never stop a debate
                self._memory_failed = True
                warn(f"team memory unavailable ({str(e)[:120]}); continuing without it")
                return None
        return self._memory

    def memory_block(self) -> str:
        """Retrieved memory (k<=8, <=2000 chars), keyed by the brief + latest human message (design 1 §2)."""
        st = self.memory_store()
        if st is None:
            return ""
        humans = [e for e in self.transcript if e.get("human")]
        q = " ".join((e.get("text") or "")[:2000] for e in (humans[:1] + humans[-1:] if humans else []))
        if not q.strip():
            return ""
        key = hashlib.sha1(q.encode("utf-8", "ignore")).hexdigest()
        if key not in self._mem_cache:
            try:
                self._mem_cache[key] = st.block(q, line=(lambda r: lang.memory_line(r, self.cfg))
                                                if lang.enabled(self.cfg) else None)
            except Exception as e:  # noqa: BLE001
                warn(f"team memory lookup failed ({str(e)[:120]})")
                self._mem_cache[key] = ""
        return self._mem_cache[key]

    def remember_factcheck(self, fc: dict | None) -> list[dict]:
        st = self.memory_store()
        if st is None or not fc:
            return []
        try:
            out = st.ingest_factcheck(fc, test_output=None if self.commands.runs else self.last_test_output,
                                      session=self.session.stamp, commands=self.commands if self.commands.runs else None,
                                      fetches=self.fetches)
        except Exception as e:  # noqa: BLE001
            warn(f"could not save fact-check results to team memory ({str(e)[:120]})")
            return []
        self._mem_cache.clear()
        return out

    def ingest_findings(self, fc: dict | None, checker: str) -> None:
        """b4: fact-check lines -> findings rows; status + reason from the step-2 value resolver (dtv9.resolve)."""
        checks = []
        for key, verdict in (("verified", "VERIFIED"), ("refuted", "REFUTED"), ("unchecked", "UNCHECKED")):
            for line in (fc or {}).get(key) or []:
                r = resolve.resolve(verdict, line, self.project, commands=self.commands if self.commands.runs
                                    else None, fetches=self.fetches,
                                    test_output=None if self.commands.runs else self.last_test_output)
                checks.append((verdict, line, r["status"], r["reason"]))
        self.findings = evidence.update_findings(self.findings, checks, round_no=self.round_no,
                                                 members=list(self.agents), checker=checker)
        self.findings_round = self.round_no

    def fetch_evidence(self, fc: dict | None) -> None:
        """Step 2: fetch each URL named in the fact-check lines once (cfg evidence_fetch; SSRF-guarded, total
        deadline, size cap). Unfetchable pages are stored with a reason so those claims stay OPEN, never pass."""
        urls = resolve.urls_in([ln for k in ("verified", "refuted", "unchecked") for ln in (fc or {}).get(k) or []])
        if not urls or not self.cfg.get("evidence_fetch", True):
            return
        if self.fetches is None:
            self.fetches = resolve.FetchStore(timeout=float(self.cfg.get("evidence_fetch_timeout", 10)))
        for u in urls[:int(self.cfg.get("evidence_fetch_max", 8))]:
            self.fetches.fetch(u)

    def log_open_claims(self) -> None:
        rows = [r for r in self.findings if r.get("status") in ("OPEN", "DISPUTED")]
        if not rows:
            return
        lines = [f"Fact-check: {len(rows)} claim(s) not settled by code (OPEN/DISPUTED, with the resolver's reason):"]
        lines += [f"- [{r['status']}] {r['claim'][:200]} — {r.get('reason') or 'no reason recorded'}" for r in rows[:20]]
        if len(rows) > 20:
            lines.append(f"+{len(rows) - 20} more")
        self.log("system", "system", "\n".join(lines))

    def log_artifact_check(self, *, require_files: bool = True) -> bool | None:
        """Step 3: after a build (or at consensus if declared files already exist), list failing fields.
        Returns None if there is no ARTIFACTS.json, True if the check passed, False if it failed.
        Binding is not truth: the log says so."""
        if not self.project:
            return None
        from . import artifacts
        if not (Path(self.project) / artifacts.SCHEMA_FILE).is_file():
            return None
        if not require_files:
            schema, bad = artifacts.load_schema(Path(self.project))
            if bad:
                self.log("system", "system", artifacts.format_failures(bad))
                return False
            files = [a.get("file") for a in (schema or {}).get("artifacts") or [] if isinstance(a, dict)]
            if files and not any((Path(self.project) / f).is_file() for f in files if f):
                return None
        ok, failures = artifacts.check_artifacts(Path(self.project), self.memory_store(), home=self.home)
        if ok:
            notes = [f for f in failures if f.get("warning")]
            msg = ("Artifact-to-ledger check passed. Binding is not truth: each field is bound to a "
                   "verified ledger id; claim truth was not checked.")
            if notes:
                msg += " " + "; ".join(f"{n.get('field')}: {n.get('reason')}" for n in notes[:10])
            self.log("system", "system", msg)
            return True
        self.log("system", "system", artifacts.format_failures(failures))
        return False

    def findings_block(self, max_bytes: int | None = None) -> str:
        return evidence.render_findings(
            self.findings, self.findings_round, max_entries=int(self.cfg.get("findings_max_entries", 20)),
            max_bytes=int(self.cfg.get("findings_max_bytes", 4000) if max_bytes is None else max_bytes),
            line=(lambda r: lang.finding_line(r, self.cfg)) if lang.enabled(self.cfg) else None)

    # ------------------------------------------------------------------ b3 prompt assembly (A1 order)
    def freeze_rounds(self) -> None:
        """A2: at the start of round k, rounds <= k-2 are frozen once, in their final (full) form."""
        try:
            cp = getattr(self, "compactor", None)
            take = cp.take if cp is not None and cp.enabled else None
            if self.frozen.freeze(self.transcript, self.round_no, take):
                self.persist()
        except (OSError, prefix.FrozenError) as e:
            warn(f"could not freeze earlier rounds ({str(e)[:160]}); the prompt cache will miss more often")

    def _ceiling(self, name: str) -> int | None:
        """b3 prompt_bytes: the member's real prompt ceiling in UTF-8 bytes (None = no hard limit known)."""
        a = self.agents.get(name, {})
        if a.get("max_prompt_bytes"):
            return int(a["max_prompt_bytes"])
        cmds = (a.get("debate_cmd") or []) + (a.get("build_cmd") or [])
        if a.get("type") == "cli" and any("{prompt}" in str(x) for x in cmds):
            return 118_000                       # under runner._cap_utf8's 120,000, so its middle cut never fires
        return None

    def catch_up(self, name: str) -> str:
        """Backlog 2 (the owner 2026-12-27): a member that comes back (paused, dropped, out of usage, or simply not called)
        gets a short note on the rounds it missed since its last turn: who spoke and the first line of each consensus,
        build, review, system or human entry. Generic (reads the transcript only); capped at catchup_max_bytes."""
        if not self.cfg.get("catchup", True) or self.round_no <= 1:
            return ""
        members = getattr(self, "agents", {})
        last = max((e.get("round", 0) for e in self.transcript if e.get("speaker") == name and e.get("kind") == "msg"),
                   default=0)
        missed = sorted({e.get("round", 0) for e in self.transcript
                         if e.get("kind") == "msg" and e.get("speaker") != name and e.get("speaker") in members
                         and last < e.get("round", 0) < self.round_no})
        if not missed:
            return ""
        since = f"your last turn (round {last})" if last else "the start"
        head = f"=== CATCH-UP: rounds you did not speak in since {since}: {', '.join(map(str, missed))} ==="
        foot = ("Their full messages are in DEBATE SO FAR (older rounds may be summarised). Read them before you answer, "
                "and do not reopen points that were settled while you were away unless you have new evidence.")
        body = []
        for r in missed:
            es = [e for e in self.transcript if e.get("round") == r]
            spoke = sorted({e["speaker"] for e in es if e.get("kind") == "msg" and e.get("speaker") in members})
            body.append(f"round {r}: spoke: {', '.join(spoke)}")
            for e in es:
                if e.get("kind") in ("consensus", "build", "verify", "system", "limit") or e.get("human"):
                    first = next((ln.strip() for ln in (e.get("text") or "").splitlines() if ln.strip()), "")
                    body.append(f"  - {e.get('speaker')} {e.get('kind')}: {first[:160]}")
        cap = int(self.cfg.get("catchup_max_bytes", 1500))
        while body and len("\n".join([head, *body, foot]).encode("utf-8")) > cap:
            body.pop(len(body) // 2)                   # drop from the middle: first and latest rounds stay
        return "\n".join([head, *body, foot])

    def assemble(self, name: str, task: str, findings: str = "", *, limit: int | None = None) -> str:
        """The ONE prompt builder (A1): shared prefix -> frozen turns -> identity/roster -> findings slot ->
        unfrozen tail -> checkpoints/git -> task. Only the unfrozen tail (then the memory block, then the frozen
        epoch) shrinks to fit the member's ceiling; frozen bytes are never cut or edited."""
        budget = int(limit or self.budget(name))
        cap = int(budget * float(self.cfg.get("frozen_share", 0.6)))
        mem = self.memory_block()
        ceiling = self._ceiling(name)
        shared, ident, trailer, contents = self.shared_prefix(), self.identity(name), self._trailer(), self._contents(name)
        tail_cut = None
        fbytes = int(self.cfg.get("findings_max_bytes", 4000))
        catch = self.catch_up(name)
        while True:
            head, start = self.frozen.head(cap)
            block = self.findings_block(fbytes)
            find = "".join(f"\n{x.strip()}\n" for x in (mem and f"=== TEAM MEMORY ===\n{mem}", block, findings,
                                                          catch)
                           if x)
            old_pins = [e for e in self.transcript[:start] if e.get("human") or e.get("pin")]
            tail_entries = old_pins + self.transcript[self.frozen.upto:]
            tail_limit = max(400, budget - len(head) - len(mem) - len(block)) if tail_cut is None else tail_cut
            tail = render.render_transcript(tail_entries, tail_limit)
            prompt = (f"{shared}\n{head}\n{ident}\n{find}\n=== DEBATE SO FAR ===\n{tail}\n"
                      + (f"\n{contents}\n" if contents else "") + trailer + f"\n{task}")
            if ceiling is None:
                return prompt
            over = len(prompt.encode("utf-8")) - ceiling
            if over <= 0:
                return prompt
            if tail_limit > 400:
                tail_cut = max(400, tail_limit - over - 200)
            elif mem:
                mem, tail_cut = "", None
            elif block and fbytes > 600:
                fbytes, tail_cut = fbytes // 2, None   # b4: findings shrink (unsettled kept) before the frozen epoch
            elif cap > 0 and head:
                cap //= 2                        # last resort: a smaller frozen epoch (a cache miss, no rewrite)
                tail_cut = None
            else:
                return prompt                    # nothing left to shrink: runner._cap_utf8 is the final guard

    def turn_focus(self, name: str, focus: str | None) -> str:
        if name == self.leader():
            weigh = ("As team leader you speak last this round. Weigh every member's points on the merits (say briefly "
                     "which you accept and reject, and why), decide, ")
            if self.agent_hands_on(name):
                act = ("then implement the decision in the project yourself: make the changes, run the tests or "
                       "computations, and report actual results. ")
            else:
                # 2026-12-16 test: a hands-off acting leader (gemini) was told both "implement it yourself" and
                # "DISCUSSANT: do NOT modify files" and spent its turn pointing out the conflict.
                act = ("then write the decision as exact steps (files, changes, commands) for the builder: you cannot "
                       "modify files or run commands this turn. ")
            conv = ""
            if self.cfg.get("early_stop") and self.round_no < int(self.cfg.get("_target_rounds") or 1):
                conv = (" If the room has already converged with no open disputes needing another round, "
                        "end with a line `CONVERGED: YES`; otherwise `CONVERGED: NO`.")
            return ((focus + "\n") if focus else "") + weigh + act + (
                "If something is too uncertain to act on, say what evidence you need and assign who should look for it."
                + conv)
        return focus or "Respond to the latest points in the debate."

    def debate_prompt(self, name: str, focus: str | None) -> str:
        if self.agent_hands_on(name):
            powers = """- You are HANDS-ON: you may read, create and modify files and run commands (run the app,
  run tests, install dev dependencies) inside the project folder to prove a point or to implement
  what the room has agreed. Prefer small, verifiable steps.
- Coordinate with the others: build on their changes; don't silently undo someone's work.
- If a change (yours or a teammate's) made things worse, you can propose rolling the whole project back:
  write `PROPOSE UNDO #N` at the START of its own line (N from the checkpoint list) with your reason. The human decides.
- Don't make large, controversial changes the room hasn't agreed on: argue for them first.
- End with: what you changed (files), what you ran and the result, and your recommendation."""
        else:
            powers = ("- You are a DISCUSSANT this turn: do NOT modify files or run commands. If something needs "
                      "changing, computing or testing, ask the team leader to do it (say exactly what and why).\n"
                      "- End with your concrete recommendation.")
        return self.assemble(name, f"""=== YOUR TURN, {name} ===
{self.turn_focus(name, focus)}
Rules:
- Be concrete: name specific files, data, equations, sources, commands.
- Agree briefly where others are right; push back with reasons where they are wrong.
- Don't repeat points already made. Add something new: a flaw, a better idea, evidence, a computed result.
{powers}
- Keep your written reply under ~300 words unless detail is essential.""")

    # ------------------------------------------------------------------ calling members
    def _call_once(self, name: str, prompt: str, mode: str) -> tuple[str, float]:
        """mode: 'debate' (leader-only edits), 'build' (write), 'readonly' (never write)."""
        can_write = bool(self.project) and (
            (mode == "build" and self.can_build(name)) or (mode == "debate" and self.agent_hands_on(name)))
        t0 = time.time()
        st = self.stats.setdefault(name, {"calls": 0, "prompt_bytes": 0, "output_bytes": 0})
        st["calls"] += 1
        st["prompt_bytes"] += len(prompt.encode("utf-8", "ignore"))
        pbytes, obytes, ok = len(prompt.encode("utf-8", "ignore")), 0, False
        marked = name == standby.standby_name(self.cfg) and self.cfg.get("gemma_standby")
        try:
            text = self.caller(name, prompt + (standby.MARKER_RULE if marked else ""), system=self.shared_prefix(),
                               can_write=can_write, cwd=self.project or Path.cwd())
            if marked:                                # b7 §3: delimiter strip; leaks are logged, never shown
                text, mark = standby.strip_reply(text)
                if mark in ("unmarked", "think_unclosed", "mid"):
                    self.log("system", "system", f"gemma_leak_{mark}: {name} reply kept as is (no marker at start)")
                if mark == "empty":
                    raise RuntimeError(f"{name}: empty reply after {standby.MARKER}")
            check_reply(text)
            obytes, ok = len(text.encode("utf-8", "ignore")), True
            st["output_bytes"] += obytes
        except Exception as e:  # noqa: BLE001
            e.secs = time.time() - t0
            raise
        finally:
            self._log_call(name, mode, pbytes, obytes, ok, time.time() - t0)
        return text, time.time() - t0

    def _is_claude(self, name: str) -> bool:
        a = self.agents.get(name) or {}
        cmd = a.get("debate_cmd") or a.get("build_cmd") or [""]
        return a.get("type") == "cli" and Path(str(cmd[0])).name == "claude"

    def _compact_record(self, kind: str, **kw) -> None:
        """b5: compactor calls/skips go to quality.jsonl as member "compactor" (member_scores ignores both kinds)."""
        if kind == "call":
            quality.record_call(self.home, member="compactor", mode="compact", **kw)
        else:
            quality.record_skip(self.home, member="compactor", **kw)

    def _log_call(self, name: str, mode: str, pbytes: int, obytes: int, ok: bool, secs: float) -> None:
        """b2 §1a: one kind=call line + room.stats + progress totals. Never breaks a turn."""
        take = getattr(self.caller, "take_usage", None)
        info = take() if callable(take) else None
        claude = bool(info and info.get("claude")) or self._is_claude(name)
        usage = (info or {}).get("usage") or None     # 1b: any member that reports usage is measured
        st = self.stats.setdefault(name, {"calls": 0, "prompt_bytes": 0, "output_bytes": 0})
        if usage:
            for k, v in usage.items():
                if k == "cost_usd":                     # D-5-4: dollars stay a float
                    st[k] = round(st.get(k, 0.0) + float(v), 6)
                else:
                    st[k] = st.get(k, 0) + int(v)
        elif claude:
            st["usage_missing"] = st.get("usage_missing", 0) + 1
        est = None if (claude or usage) else (pbytes + obytes) // 4
        try:
            quality.record_call(self.home, member=name, prompt_bytes=pbytes, output_bytes=obytes, usage=usage,
                                claude=claude, ok=ok, mode=mode, round_no=getattr(self, "round_no", None),
                                secs=secs)
            if self.progress is not None and hasattr(self.progress, "add_call"):
                self.progress.add_call(prompt_bytes=pbytes, output_bytes=obytes, usage=usage, est_tokens=est)
        except OSError:
            pass

    def call(self, name: str, prompt: str, mode: str = "debate",
             before_retry: Callable[[], bool] | None = None, require: tuple = (),
             retry_invalid: bool | Callable[[], bool] = True, cap_key: str = "",
             retry_note: str = "") -> tuple[str, float]:
        """Dropped link: wait for the internet, retry (NET_RETRIES). Usage limit with wait_on_limit: the account
        waits ONCE (shared with its other members), then the same turn is retried. Anything else is raised.
        before_retry() runs before every retry; returning False stops (half-edited files with no checkpoint).
        retry_invalid may be a callable (asked at each invalid reply): e.g. a writing turn is re-asked only while
        it has changed no files (boss trio 2026-12-30, Q1)."""
        net_tries = 0
        invalid = 0
        started = self.round_no            # a late answer must not count for (or be logged under) a later round
        epoch = self.call_epoch            # ... nor for a round that closed on quorum while it was still running
        sent = prompt
        noted = False                      # once a structure retry note is added it stays on (trio 12-30)
        while True:
            try:
                if self.plan is not None:
                    self.plan.calls_used += 1              # b8: budget re-plan rule counts every attempt
                try:
                    out = self._call_once(name, sent, mode)
                    chk = validate_reply(out[0], max_chars=cap_for(self.cfg, cap_key or mode), require=require)
                except RuntimeError as e:
                    if not str(e).endswith("returned an empty reply"):
                        raise
                    out, chk = None, validate_reply("")
                if not chk.ok:
                    # step 4 #i2: never accepted as content. Re-ask up to reply_retries times; a writing turn is
                    # never re-run (it would repeat or roll back its edits).
                    invalid += 1
                    self._record_invalid(name, mode, chk.reason, invalid, started)
                    may = retry_invalid() if callable(retry_invalid) else retry_invalid
                    if not may or invalid > int(self.cfg.get("reply_retries", 2)):
                        raise InvalidReply(name, chk.reason, invalid)
                    with self._count_lock:
                        self.reask_counts[chk.reason] = self.reask_counts.get(chk.reason, 0) + 1
                    noted = noted or chk.reason == "structure"
                    sent = prompt + retry_note if noted else prompt
                    continue
                self.limit_strikes.pop(self.account(name), None)
                self.fail_streak.pop(name, None)
                with self._count_lock:
                    if started == self.round_no and epoch == self.call_epoch:
                        self.round_ok.add(name)
                return out
            except Exception as e:  # noqa: BLE001
                text = err_text(e)
                if is_limit_error(text) and name in self.agents:
                    # 2026-12-24 (the owner): never wait on a limit. Drop that account for the run; the rest of the team
                    # keeps going (backup leader takes over). Only local models left -> no team -> stop.
                    self.pause_account(name, text)
                    self.check_team()
                    raise
                elif slow_link_error(text) and net_tries < self.NET_RETRIES:
                    net_tries += 1
                    warn(f"{name}: the internet dropped ({str(e)[:120]}); waiting for it, then the same turn again "
                         f"({net_tries}/{self.NET_RETRIES})")
                    self.wait_link()
                else:
                    raise
                if before_retry is not None and not before_retry():
                    raise

    def _record_invalid(self, name: str, mode: str, reason: str, attempt: int, round_no: int) -> None:
        """step 4: one quality.jsonl line per rejected attempt (kind=invalid_reply), so the live gate can see which
        failure class is common. Safe from worker threads (quality._append takes a file lock)."""
        with self._count_lock:
            self.invalid_counts[reason] = self.invalid_counts.get(reason, 0) + 1
        try:
            quality._append(self.home, {"kind": "invalid_reply", "ts": time.time(), "member": name, "mode": mode,
                                        "reason": reason, "attempt": attempt, "round": round_no})
        except OSError:
            pass

    def file_state(self) -> dict:
        if not self.project:
            return {}
        state = {}
        for p in project_tree(self.project, limit=5000):
            try:
                st = (self.project / p).stat()
                state[str(p)] = (st.st_mtime_ns, st.st_size)
            except OSError:
                pass
        return state

    def describe_changes(self, before: dict) -> str:
        if not self.project:
            return ""
        after = self.file_state()
        added = sorted(set(after) - set(before))
        removed = sorted(set(before) - set(after))
        modified = sorted(k for k in set(after) & set(before) if after[k] != before[k])
        if not (added or removed or modified):
            return ""
        lines = ["Files changed:"] + [f"  + {p}" for p in added] + [f"  ~ {p}" for p in modified] + [
            f"  - {p}" for p in removed]
        if is_git(self.project):
            stat = git(self.project, "diff", "--stat")
            if stat:
                lines.append("git diff --stat:\n" + stat)
        return "\n".join(lines)

    def checkpoint(self, desc: str) -> int | None:
        if not self.cps or not self.cps.ok:
            return None
        try:
            n = self.cps.save(f"before {desc}")
        except Exception as e:  # noqa: BLE001
            warn(f"checkpoint failed ({e}); this turn can't be undone")
            return None
        if n:
            self.turn_cps.append((n, desc))
            self.redo_cp = None
            self.invalidate_cache(ready=False, context=True)
            if self.cps.skipped_big:
                warn(f"  not covered by undo (over {self.cfg.get('checkpoint_max_file_mb', 50)} MB): "
                     + ", ".join(self.cps.skipped_big[:5]))
        return n

    def rollback_partial(self, name: str, cp: int) -> int | None:
        """Keep the half-edited files as a `partial:` checkpoint, then put the folder back to #cp.
        Does not touch the /undo stack or /redo (this is not the human's undo)."""
        if not self.cps or not self.cps.ok:
            return None
        part = self.cps.save(f"partial: {name}'s unfinished turn (files as it left them)")
        self.cps.g("read-tree", "-u", "--reset", self.cps.resolve(cp))
        self.invalidate_cache(ready=False, context=True)
        msg = (f"{name}'s turn stopped after changing files. Its half-finished files were saved as checkpoint "
               f"#{part} (/undo #{part} brings them back) and the project was put back to #{cp} before carrying on.")
        warn(msg)
        self.add("system", msg, "system")
        return part

    def turn(self, name: str, prompt: str, mode: str, kind: str, label: str, pin: bool = False) -> str | None:
        """One member turn on the main thread: checkpoint, call (with retries), record reply + changed files."""
        if not self._await_late(name):
            self.last_fail = None
            return None
        writes = bool(self.project) and (
            (mode == "build" and self.can_build(name)) or (mode == "debate" and self.agent_hands_on(name)))
        cp = None
        if writes:
            where = f"round {self.round_no} " if mode == "debate" else ""
            cp = self.checkpoint(f"{where}{name}'s {'build' if mode == 'build' else 'turn'}")
        self.last_turn_cp = cp
        if cp is not None:
            self.persist()                   # the sidecar knows this turn's checkpoint before the turn starts
        state = {"before": self.file_state()}

        def before_retry() -> bool:
            if not self.describe_changes(state["before"]):
                return True
            if mode == "build" and cp is not None and getattr(self, "_handoff_ready", False):
                # trio 2026-12-28 D: first mid-edit crash -> no retry by the same writer; build() restores the
                # checkpoint and hands the build to the next leader
                warn(f"{name} stopped mid-edit; handing the build to the next leader instead of retrying.")
                return False
            if cp is None:
                warn(f"{name} changed files and there is no checkpoint to go back to: not retrying on half-edited files.")
                return False
            self.rollback_partial(name, cp)
            state["before"] = self.file_state()
            return True

        t0 = time.time()
        self.last_fail = None
        try:
            with Spinner(f"{c(name, self.color(name), bold=True)} {label}"):
                # boss trio 12-30 Q1: a writing turn is re-asked only while it has changed no files
                may_retry = (lambda: not self.describe_changes(state["before"])) if writes else True
                text, secs = self.call(name, prompt, mode, before_retry, retry_invalid=may_retry)
        except KeyboardInterrupt:
            e: BaseException = RuntimeError("interrupted by the human")
            e.secs = time.time() - t0
            changes = self.describe_changes(state["before"])
            self.log_failure(name, e, changes, "interrupted", cp)
            self.last_fail = {"name": name, "cp": cp, "dirty": bool(changes)}
            return None
        except Exception as e:  # noqa: BLE001
            changes = self.describe_changes(state["before"])
            self.log_failure(name, e, changes, "failed", cp)
            # step 4: an invalid REPORT after edits keeps the edits (the note names the /undo checkpoint); only
            # crashes mid-edit are rolled back on failover
            self.last_fail = {"name": name, "cp": cp, "dirty": bool(changes) and not isinstance(e, InvalidReply)}
            return None
        text = self.tidy(text)
        changes = self.describe_changes(state["before"])
        if changes:
            self.invalidate_cache(ready=False, context=True)
        self.add(name, text + ("\n\n" + changes if changes else ""), kind, secs=secs, pin=pin)
        self.print_reply(name, text, secs, kind)
        if changes:
            say(c(changes, 245) + "\n")
        self.maybe_proposed_undo(name, text)
        return text

    def _rollback_last_fail(self) -> None:
        f = self.last_fail
        if f and f["dirty"] and f["cp"]:
            self.rollback_partial(f["name"], f["cp"])
        self.last_fail = None

    def log_failure(self, name: str, err: BaseException, changes: str = "", kind: str = "failed",
                    cp: int | None = None) -> None:
        """Full details to the session log; NOT into the transcript members read (unless files changed)."""
        secs = getattr(err, "secs", None)
        text = err_text(err)
        warn(f"{name} {kind}: {err}")
        if kind == "failed" and name in self.agents:
            if is_limit_error(text):
                self.pause_account(name, text)
            elif is_permanent_error(text):
                self.bench(name, str(err))
            else:
                # any other failure (e.g. a CLI that exits with an error): 2 failures in a row -> dropped for the run
                self.fail_streak[name] = self.fail_streak.get(name, 0) + 1
                if self.fail_streak[name] >= 2 and name not in self.dropped:
                    self.dropped[name] = f"failed twice in a row: {str(err)[:100]}"
                    msg = f"{name} dropped for this run: it failed twice in a row ({str(err)[:100]})."
                    warn(msg)
                    self.log("system", "system", msg)
                    self.invalidate_cache(ready=True, context=False)
        if kind == "failed" and name in self.agents:
            self.check_team()
        body = f"{err}"
        if getattr(err, "output", ""):
            body += "\n\nFull output:\n" + err.output
        if getattr(err, "stderr_tail", ""):
            body += "\n\nstderr (last lines):\n" + err.stderr_tail
        self.log(name, kind, body + ("\n\n" + changes if changes else ""), secs)
        if changes:
            undo = f" /undo #{cp} restores the state before this turn." if cp else ""
            note = f"{name}'s turn {kind} after changing files; they may be half-edited.{undo}\n{changes}"
            self.add("system", note, "system")
            warn(note)

    def tidy(self, text: str) -> str:
        """[calc.py](file:///abs/calc.py#L5) -> `calc.py:5`, and strip the project path from bare links."""
        def link(m):
            label, target = m.group(1), m.group(2)
            line = re.search(r"#L(\d+(?:-L?\d+)?)$", target)
            return f"`{label.strip('`')}{':' + line.group(1).replace('L', '') if line else ''}`"
        text = re.sub(r"\[([^\]]+)\]\((file://[^)]+)\)", link, text)
        if self.project:
            text = text.replace(f"file://{self.project}/", "").replace(f"{self.project}/", "")
        return text

    def _record(self, name: str, mc: MemberCall, late_round: int | None = None) -> bool:
        """Record a background member's result. Main thread only (the transcript is never written by workers).
        True when a (validated) reply entered the room. late_round: a late review of that closed round."""
        if mc.error is not None:
            if isinstance(mc.error, Exception):
                self.log_failure(name, mc.error)
            return False
        text, secs = mc.result
        text = self.tidy(text)
        if late_round is not None:
            self.add(name, text, secs=secs, round_no=late_round, late=True)
        else:
            self.add(name, text, secs=secs)
        self.print_reply(name, text, secs)
        return True

    def _run_concurrent(self, names: list[str], prompts: dict, deadline: float | None,
                        label: str, quorum: bool = False, need_outside: bool = False, require=(),
                        retry_note: str = "") -> tuple[dict, str, float]:
        """Start everyone at once; record each reply the moment it arrives. The hang cap only counts time while
        NOBODY is waiting out a usage limit. Ctrl-C: carry on without the unfinished ones.
        step 4: slowest recent median first (critical path; only matters where calls queue, e.g. one local model).
        quorum=True and round_deadline > 0: after round_deadline the round closes once a validated quorum is in
        (why starts with "quorum"); the caller keeps the rest as late reviews. A leader among `names` is always
        waited for. need_outside (nobody speaks after this call): the quorum also needs a non-local member.
        A member still answering a closed round is waited for first: never two calls running."""
        names = [n for n in names if self._await_late(n)]
        order = critical_order(list(names), self.member_secs)
        self.start_order = order
        # require may be a tuple (same check for everyone) or a callable name -> tuple (per-member check)
        req_for = require if callable(require) else (lambda _n: require)
        calls = {n: MemberCall(functools.partial(self.call, cap_key="debate", require=req_for(n),
                                                 retry_note=retry_note), n, prompts[n], "readonly") for n in order}
        lead = self.leader()
        need_outside = need_outside and any(not self.is_local(n) for n in calls)
        self.live += list(calls.items())
        rd = float(self.cfg.get("round_deadline") or 0) if quorum else 0.0
        share = float(self.cfg.get("quorum_share", 0.5) or 0.5)
        valid: set[str] = set()
        recorded: set[str] = set()
        why, counted = "", 0.0
        t0 = last = time.monotonic()
        try:
            with Spinner(label):
                while True:
                    for n, mc in calls.items():
                        if n not in recorded and mc.finished.is_set():
                            recorded.add(n)
                            if self._record(n, mc):
                                valid.add(n)
                    if len(recorded) == len(calls):
                        break
                    time.sleep(self.poll)
                    now = time.monotonic()
                    if not self.gate.any_waiting():
                        counted += now - last
                    last = now
                    if (rd and counted >= rd and (lead not in calls or lead in valid)   # trio 12-30: VALID leader
                            and (not need_outside or any(not self.is_local(n) for n in valid))
                            and quorum_met(valid, len(calls), share, lead)):
                        why = f"quorum {len(valid)}/{len(calls)} at round deadline {rd:g}s"
                        break
                    if deadline is not None and counted >= deadline:
                        why = f"time limit {deadline}s"
                        break
        except KeyboardInterrupt:
            why = "Ctrl-C"
        for n, mc in calls.items():                  # finished in the instant before we stopped looking
            if n not in recorded and mc.finished.is_set():
                recorded.add(n)
                self._record(n, mc)
        late = {n: mc for n, mc in calls.items() if n not in recorded}
        return late, why, time.monotonic() - t0

    def _defer_late(self, late: dict, round_no: int) -> None:
        """step 4 #i10: a quorum closed the round; the stragglers keep running and are recorded later as late
        reviews of that round (never dropped, never in the closed round's synthesis input). The round is closed:
        a straggler finishing now gets no round_ok credit for it (boss trio 2026-12-30)."""
        with self._count_lock:
            self.call_epoch += 1
            self.round_ok -= set(late)
        for n, mc in late.items():
            self.late_pending[n] = (mc, round_no)
        if late:
            self.log("system", "system", f"round {round_no} closed on quorum; late reviews pending: {', '.join(late)}")

    def drain_late(self, wait: float = 0.0) -> None:
        """Record finished late reviews (main thread). wait > 0: wait up to that many seconds for the rest."""
        end = time.monotonic() + wait
        for n, (mc, rnd) in list(self.late_pending.items()):
            if not mc.finished.is_set() and wait > 0:
                mc.finished.wait(max(0.0, end - time.monotonic()))
            if mc.finished.is_set():
                del self.late_pending[n]
                self._record(n, mc, late_round=rnd)

    def _await_late(self, name: str) -> bool:
        """Before a new call to `name`: wait for its pending late review and record it. False = Ctrl-C (skip)."""
        item = self.late_pending.get(name)
        if item is None:
            return True
        try:
            with Spinner(f"waiting for {name}'s late review first…  (Ctrl-C: skip this turn)"):
                while not item[0].finished.wait(self.poll):
                    pass
        except KeyboardInterrupt:
            warn(f"\n{name} is still answering round {item[1]}: not asked again.")
            return False
        self.drain_late()
        return True

    def finish_late(self) -> None:
        """Session end: wait up to late_wait seconds (all pending together) for late reviews, then give up on the
        rest. Called before the result is written, and again (no-op) by close()."""
        if not self.late_pending:
            return
        end = time.monotonic() + float(self.cfg.get("late_wait", 60) or 0)
        while True:
            try:
                self.drain_late(wait=max(0.0, end - time.monotonic()))
                break
            except KeyboardInterrupt:
                break
            except Exception as e:  # noqa: BLE001  (e.g. NoTeam from a late failure; that member is already removed)
                warn(f"late review not recorded: {e}")
        if self.late_pending:
            msg = f"late review(s) not received before the session ended: {', '.join(self.late_pending)}"
            warn(msg)
            self.log("system", "system", msg)
            self.late_pending = {}

    def _wait_late(self, late: dict) -> None:
        """Late members are still waited for (invariant 6: never drop a slow member); Ctrl-C skips one."""
        for n, mc in late.items():
            try:
                with Spinner(f"waiting for {c(self.agents[n].get('label', n), self.color(n))}…  (Ctrl-C to skip)"):
                    while not mc.finished.wait(self.poll):
                        pass
            except KeyboardInterrupt:
                warn(f"\n{n} skipped (it keeps running in the background and its answer is discarded).")
                self.log("system", "system", f"{n} skipped by Ctrl-C while late")
                continue
            self._record(n, mc)

    # ------------------------------------------------------------------ rounds
    def _seat_filter(self, names: list[str]) -> list[str]:
        """b7: §1b skips (kind=skip) and the A5 fail-closed RAM gate for the standby seat (kind=skip reason=ram)."""
        rnd = self.round_no + 1
        out = []
        for n in names:
            why = self.round_skip.get(n)
            if why is None and self.standby_on and n == standby.standby_name(self.cfg):
                ok, why = self.ram_check(self.agents[n], self.cfg)
                why = None if ok else why
            if why is None:
                out.append(n)
                continue
            info(f"  {n} sits out round {rnd}: {why}")
            self.log("system", "system", f"skip {n} round {rnd}: {why}")
            try:
                quality.record_skip(self.home, member=n, reason=why, round_no=rnd)
            except OSError:
                pass
        self.round_skip = {}
        return out

    def round(self, focus: str | None = None, only: list[str] | None = None) -> None:
        self.probe_paused()
        standby.update_seat(self)
        self.invalidate_cache(ready=True, context=False)
        self.drain_late()
        names = [n for n in self._seat_filter(only or self.active()) if n not in self.late_pending]
        if self.late_pending:
            info(f"  still finishing a late review: {', '.join(self.late_pending)} (sits out this round)")
        if not names:
            warn("No agents are ready. Run /doctor to see what's missing.")
            return
        solo_round = len(names) == 1        # D-5-2: one member online -> it also plays the critic (solo_critique)
        self.round_no += 1
        if isinstance(self.compactor, lang.FrozenEncoder):
            self.compactor.start()               # b3: encoder + read-back probes in the background; once per
            #                                      session (start() is idempotent), also when a resume starts at round >= 2
        self.freeze_rounds()                     # b3/A2: rounds <= round_no-2 frozen once, before any prompt
        self.round_ok = set()
        self.lead_skip = set()
        if self.cfg.get("leader") and self.leader() and self.leader() != self.cfg["leader"]:
            info(f"  {self.cfg['leader']} isn't available; {self.leader()} is the acting leader this round.")
        elif self.cfg.get("leader") and not self.leader():
            warn("No leader or backup leader is available: this round is talk-only (nobody edits files).")
        hands_on = any(self.agent_hands_on(n) for n in names)
        if self.cfg.get("mode") == "parallel" and len(names) > 1 and not hands_on:
            prompts = {n: self.debate_prompt(n, focus) for n in names}
            late, why, _ = self._run_concurrent(names, prompts, None, f"{', '.join(names)} thinking…  (Ctrl-C: go on)",
                                                quorum=True, need_outside=True)
            if late and why.startswith("quorum"):
                warn(f"{why}: round closed; {', '.join(late)} will be added as late reviews.")
                self._defer_late(late, self.round_no)
                self.check_round_answered()
                return
            if late:
                warn(f"{why}: still waiting for {', '.join(late)}.")
            self._wait_late(late)
            return
        lead = self.leader()
        last = self.transcript[-1] if self.transcript else None
        late: dict = {}
        is_blind = bool(self.cfg.get("blind_first") and lead in names and len(names) > 2
                        and last and last.get("human") and last.get("blind", True))
        is_parallel_critics = bool(not is_blind and self.cfg.get("parallel_critics") and lead in names and len(names) > 2)
        if is_blind or is_parallel_critics:
            critics = [n for n in names if n != lead and not self.agents[n].get("background")]
            if is_blind:
                note = ("\n\nINDEPENDENT ROUND: the other members are answering at the same time and you will not see "
                        "their replies before you finish. Give your own independent analysis.")
                prompts = {n: self.debate_prompt(n, focus) + note for n in critics}
                tag = "independent opinions"
                stage_txt = f"round {self.round_no} (independent)"
                spin_txt = f"{', '.join(critics)} thinking independently…  (Ctrl-C: go on without the slow ones)"
            else:
                prompts = {n: self.debate_prompt(n, focus) for n in critics}
                tag = "parallel critics"
                stage_txt = f"round {self.round_no} (critics)"
                spin_txt = f"{', '.join(critics)} reviewing in parallel…  (Ctrl-C: go on without the slow ones)"
            if critics:
                say(c(f"[round {self.round_no}] {tag}: {', '.join(critics)} (in parallel)", 245))
                if self.progress is not None:
                    self.progress.update(phase="round", stage=stage_txt,
                                         round_no=self.round_no, speaker=f"{len(critics)} members thinking",
                                         done=0, total=len(critics))
                deadline = self.cfg.get("blind_deadline", 1800)
                late, why, wall = self._run_concurrent(critics, prompts, deadline, spin_txt, quorum=True)
                if late and why.startswith("quorum"):
                    warn(f"{why}: the leader goes ahead; {', '.join(late)} will be added as late reviews.")
                    self._defer_late(late, self.round_no)
                    late = {}
                elif late:
                    warn(f"{why}: the leader goes ahead; {', '.join(late)} are still waited for at the end of the round.")
                if is_blind:
                    self.log("system", "round", f"round {self.round_no}: blind wall {wall:.1f}s, late={list(late)}")
            names = [n for n in names if n not in critics]
        bg = [n for n in names if self.agents[n].get("background") and len(names) > 1]
        member_call = functools.partial(self.call, cap_key="debate")
        jobs = {n: MemberCall(member_call, n, self.debate_prompt(n, focus), "readonly") for n in bg}
        self.live += list(jobs.items())
        for n in bg:
            info(f"  {self.agents[n].get('label', n)} is thinking in the background; its reply comes at the end.")
        lead = self.leader()
        fg = [n for n in names if n not in bg and n != lead]
        if lead and lead not in bg:
            fg.append(lead)                  # the (acting) leader always speaks last, even a backup from the blind round
        for i, n in enumerate(fg, 1):
            if not self.available(n):
                info(f"  {n} skipped: its account was paused or switched off during this round.")
                if n == lead:
                    self.leader_failover(n, focus)
                continue
            a = self.agents[n]
            verb = "is deciding & implementing…" if n == lead else "is thinking…"
            label = f"{c(f'[round {self.round_no} · {i}/{len(fg)}]', 245)} {c(a.get('label', n), self.color(n))} {verb}"
            say(c(f"▶ {n}", self.color(n), bold=True)
                + c(f" ({a.get('label', n)}{' · team leader' if n == lead else ''}) has the floor", 245))
            if self.progress is not None:
                self.progress.update(phase="round", stage=f"round {self.round_no}", round_no=self.round_no,
                                     speaker=f"{n} speaking", done=i - 1, total=len(fg), current=n)
            if self.turn(n, self.debate_prompt(n, focus), "debate", "msg", label, pin=(n == lead)) is None \
                    and n == lead:
                self.leader_failover(n, focus)
        if solo_round and len(fg) == 1 and fg[0] in self.round_ok and self.cfg.get("solo_roles", True):
            self.solo_critique(fg[0], focus)
        self._wait_late(late)
        self._wait_late(jobs)
        self.check_round_answered()

    def solo_critique(self, name: str, focus: str | None) -> str | None:
        """D-5-2 (Murat 2027-01-01): 'it would manage using a single member for multiple roles'. After a lone
        member's turn, the same member is called AGAIN (fresh call, read-only) in the critic role on that reply."""
        label = f"{c(f'[round {self.round_no} · critic role]', 245)} {c(self.agents[name].get('label', name), self.color(name))} is critiquing…"
        say(c(f"▶ {name}", self.color(name), bold=True) + c(" (only member online) now plays the critic", 245))
        text = self.turn(name, self.debate_prompt(name, focus) + SOLO_CRITIC_NOTE, "readonly", "msg", label)
        if text is not None and self.transcript and self.transcript[-1].get("speaker") == name:
            self.transcript[-1]["role"] = "critic"          # optional field (absent elsewhere), like "late"
            self.transcript[-1]["text"] = "[critic role] " + self.transcript[-1]["text"]
        return text

    def check_round_answered(self) -> None:
        """2026-12-24 live test: gemini (only outside member) failed and local qwen carried the round alone, inventing
        files. A round in which no outside member answered is the local model alone = no team = stop."""
        if self.round_ok and not any(not self.is_local(n) for n in self.round_ok):
            if self.local_only_ok():         # D-5-2 (Grok review #9): work with whoever actually answered
                warn("Local-only round: no outside member answered, so only the local model ("
                     + ", ".join(sorted(self.round_ok)) + ") answered. Treat its claims as unverified.")
                return
            msg = ("NO TEAM: no outside member answered this round; only the local model ("
                   + ", ".join(sorted(self.round_ok)) + ") did. Everything stops.")
            warn(msg)
            self.log("system", "system", msg)
            raise NoTeam(msg)

    def leader_failover(self, failed: str, focus: str | None) -> None:
        """The leader's turn failed: the next working backup leads this round, on the RESTORED files."""
        tried = {failed}
        while True:
            self.lead_skip.add(failed)
            self._rollback_last_fail()
            nxt = self.leader()
            if not nxt or nxt in tried:
                msg = f"{failed} (leader) failed and no backup leader is available; nothing was decided this round."
                warn(msg)
                self.add("system", msg, "system")
                return
            msg = f"{failed} (leader) failed; {nxt} takes over as acting leader for this round."
            warn(msg)
            self.add("system", msg, "system")
            tried.add(nxt)
            label = f"{c(f'[round {self.round_no} · backup]', 245)} {c(self.agents[nxt].get('label', nxt), self.color(nxt))}"
            if self.turn(nxt, self.debate_prompt(nxt, focus), "debate", "msg", label, pin=True) is not None:
                return
            failed = nxt

    # ------------------------------------------------------------------ consensus, build, verify, test
    def pick(self, name: str, need_hands: bool = False) -> str | None:
        if name == "leader":
            lead = self.leader(need_hands)
            if lead:
                return lead
            if self.cfg.get("leader"):
                warn(f"leader {self.cfg['leader']} (and its backups) can't do this; rotating instead.")
            name = "rotate"
        pool_all = [n for n in self.active() if not need_hands or self.can_build(n)]
        if name == "rotate":
            pool = [n for n in pool_all if self.agents[n]["type"] == "cli"] or pool_all
            if not pool:
                warn("No member is ready for this. Run /doctor.")
                return None
            self.rot += 1
            chosen = pool[self.rot % len(pool)]
            info(f"  (this turn's job goes to {chosen})")
            return chosen
        if name in pool_all:
            return name
        if name in self.agents and need_hands and not self.can_build(name):
            warn(f"{name} is hands-off (can't edit files); it can't build.")
        if pool_all:
            alt = self.leader(need_hands) or pool_all[0]
            warn(f"{name} can't take this; using {alt} instead.")
            return alt
        warn("No member is ready for this. Run /doctor.")
        return None

    def consensus(self, _retry: bool = False) -> str | None:
        if not _retry:
            self.lead_skip = set()
            self.probe_paused()
            self.invalidate_cache(ready=True, context=False)
        mod = self.pick(self.cfg["moderator"])
        if not mod:
            return None
        was_lead = mod == self.leader()
        prompt = self.assemble(mod, f"""=== TASK ===
Write the team's synthesis, fairly representing every member's position:
1. **Done so far**: what has actually been computed, built or verified in the project (with results).
2. **Established**: claims with solid support. Say what the support is and who checked it.
3. **Disputed**: open disagreements, who holds which position, the strongest argument on each side, and what evidence would settle it.
4. **Plan**: numbered, concrete next steps (who does what, which files, how success is measured), small enough for one pass.
5. **Risks & unknowns**: uncertainties, assumptions, possible errors.
6. **Questions for {self.cfg['user_name']}**: decisions only the human should make.
Do not modify files.""")        # b4: findings come from the pinned block
        if self.progress is not None:
            self.progress.update(phase="consensus", stage="consensus", speaker=f"{mod} writing consensus")
        text = self.turn(mod, prompt, "readonly", "consensus", "is writing the consensus…", pin=True)
        if text:
            self.last_plan = text
            self.plan = parse_plan(text, keep=self.plan)   # b8: typed plan beside the text; counters carried over
            if self.plan.call_budget <= 0:                 # b8: opt-in budget (cfg call_budget, 0 = rule off)
                try:
                    self.plan.call_budget = max(0, int(self.cfg.get("call_budget") or 0))
                except (TypeError, ValueError):
                    self.plan.call_budget = 0
        elif was_lead and self.cfg["moderator"] == "leader":
            self.lead_skip.add(mod)
            if self.leader() and self.leader() != mod:
                warn(f"{mod} failed; {self.leader()} writes the consensus instead.")
                return self.consensus(_retry=True)
        return text

    def build(self, builder: str | None = None, extra: str = "", require_plan: bool = False,
              _retry: bool = False) -> bool:
        if not _retry:
            self.lead_skip = set()
            self.probe_paused()
            self.invalidate_cache(ready=True, context=False)
        if not self.project:
            warn("Set a project first: /project ~/path/to/project")
            return False
        if not self.last_plan and require_plan:
            warn("No consensus plan: the build was NOT started (v2 never builds from a failed consensus).")
            self.log("system", "system", "build skipped: no consensus plan")
            return False
        b = self.pick(builder or self.cfg["builder"], need_hands=True)
        if not b:
            return False
        was_lead = b == self.leader(need_hands=True)
        plan = self.last_plan or "(No consensus summary yet — derive the plan from the debate.)"
        prompt = self.assemble(b, f"""Implement the agreed plan now.

=== AGREED PLAN ===
{plan}

=== TASK ===
Implement the agreed plan in the project folder now. {extra}
- Make focused, working changes; don't rewrite unrelated code.
- Run the tests / the app to check your work, and fix what breaks.
- Finish with a short report: what you changed (by file), what you verified, and anything left undone.""")
        self.last_builder = b
        if self.progress is not None:
            self.progress.update(phase="build", stage="build", speaker=f"{b} building")
        leader_mode = was_lead and (builder or self.cfg["builder"]) == "leader"
        if leader_mode:                                   # is there someone to hand a half-done build to?
            self.lead_skip.add(b)
            nxt0 = self.leader(need_hands=True)
            self.lead_skip.discard(b)
            self._handoff_ready = bool(nxt0 and nxt0 != b)
        try:
            ok = self.turn(b, prompt, "build", "build", "is building…") is not None
        finally:
            self._handoff_ready = False
        self.last_build_cp = self.last_turn_cp            # the id checkpoint() really returned (or None)
        if ok:
            self.persist()
            return True
        if leader_mode:
            self.lead_skip.add(b)
            nxt = self.leader(need_hands=True)
            if nxt and nxt != b:
                self._rollback_last_fail()
                warn(f"{b} failed; {nxt} builds instead (on the restored files).")
                return self.build(builder, extra, require_plan, _retry=True)
        return False

    def verify(self) -> str | None:
        """One read-only review turn by a member who did NOT build (the builder never grades its own work)."""
        self.probe_paused()
        self.invalidate_cache(ready=True, context=False)
        builder = getattr(self, "last_builder", None)
        pool = [n for n in self.active() if n != builder and not self.agents[n].get("background")]
        self.review_self = False
        if not pool and builder in self.active() and self.cfg.get("solo_roles", True):
            # D-5-2: a lone member plays the reviewer too, in a fresh read-only call with the reviewer's prompt
            warn(f"Only {builder} is online: it reviews its own build in a separate call (marked self-review).")
            pool = [builder]
            self.review_self = True
        if not pool:
            warn("Nobody besides the builder is available to verify the build.")
            return None
        # v4 #3: when quality_weights is enabled, prefer historically more accurate reviewers;
        # always prefer CLI members over non-CLI members when reliability ties.
        # v5 D-502: among CLI (or among non-CLI) members, a different vendor than the builder goes first,
        # so a build is not graded by its own model family unless nobody else can do it.
        qmap = quality.reliability_map(self.home) if self.cfg.get("quality_weights") else {}
        bfam = vendor_family(builder, self.agents.get(builder, {})) if builder in self.agents else None
        order = sorted(
            pool,
            key=lambda n: (0 if self.agents[n]["type"] == "cli" else 1,
                           1 if bfam and vendor_family(n, self.agents[n]) == bfam else 0,
                           -qmap.get(n, 0.5), pool.index(n)),
        )
        self.review_unavailable = False
        self.last_reviewer = None
        for rev in order:
            if not self.available(rev):              # v4 #1: skip immediately if shared account got paused
                info(f"  {rev} skipped for review: its account is paused or benched.")
                continue
            if self.progress is not None:
                self.progress.update(phase="verify", stage="verify", speaker=f"{rev} verifying")
            got = self._verify_by(rev, builder)
            if got is not None:
                self.last_reviewer = rev
                return got
            warn(f"{rev} could not review the build; trying the next member.")
        self.review_unavailable = True
        msg = "No member could review the build (every reviewer's turn failed)."
        warn(msg)
        self.log("system", "system", msg)
        return None

    def fact_check(self) -> str | None:
        """v4 #4: pre-consensus read-only fact-check of key & uncited claims (logged as [msg] for v1/v2 parity)."""
        self.probe_paused()
        self.invalidate_cache(ready=True, context=False)
        checker = evidence.pick_fact_checker(self)
        solo_fc = False
        if not checker and self.cfg.get("solo_roles", True):
            alone = [n for n in self.active() if not self.agents[n].get("background")]
            if len(alone) == 1:              # D-5-2: the lone member also plays the fact-checker (fresh call)
                checker, solo_fc = alone[0], True
                warn(f"Only {checker} is online: it fact-checks the debate in a separate call.")
        if not checker:
            warn("No non-leader member available to run the pre-consensus fact-check.")
            return None
        audits = evidence.audit_transcript(self.transcript, self.agents)
        uncited = evidence.summarize_uncited(audits)
        uncited_block = (
            f"\nClaims flagged as lacking explicit file:line or command citations:\n{uncited}\n"
            if uncited else "\nNo uncited numeric claims were flagged automatically; still spot-check the key numbers.\n"
        )
        solo_note = ("You are the only member online, so you now play the INDEPENDENT FACT-CHECKER in a separate call: "
                     "the claims below include your own; check them as if another member made them.\n") if solo_fc else ""
        prompt = self.assemble(checker, f"""=== TASK: PRE-CONSENSUS FACT CHECK ===
{solo_note}Verify the key factual claims, counts, and file behaviors stated in the debate BEFORE the leader writes the plan.
Read the actual files / logs yourself (do NOT modify files).{uncited_block}
For each key claim checked, output one line starting with:
  VERIFIED: [member] <claim> (<file:line or exact evidence>)
  REFUTED: [member] <claim> (<what the file/data actually shows>)
  UNCHECKED: [member] <claim> (<why it could not be verified>)""")
        if self.progress is not None:
            self.progress.update(phase="factcheck", stage="fact-check", speaker=f"{checker} fact-checking")
        text = self.turn(checker, prompt, "readonly", "msg", "is fact-checking claims…", pin=True)
        if text is not None:
            parsed = evidence.parse_factcheck(text)
            parsed["checker"] = checker
            parsed["member_verdicts"] = evidence.extract_member_verdicts(parsed, list(self.agents))
            self.last_factcheck = parsed
            self.fetch_evidence(parsed)              # step 2: URLs are fetched by code, in this run, with a deadline
            self.remember_factcheck(parsed)          # b3: mechanical resolver decides each row's status
            self.ingest_findings(parsed, checker)    # b4: pinned findings block (session state, not the .md)
            # step 2: the caller logs OPEN claims (log_open_claims) AFTER marking the step done (a log persists)
        return text

    def pretest(self, cmd: str) -> bool | None:
        """v4 #5: run a test / repro command BEFORE Round 1 and pin its real output for every member."""
        if not self.project:
            warn("Set a project first.")
            return None
        if self.progress is not None:
            self.progress.update(phase="pretest", stage="pre-debate test", speaker=f"running `{cmd[:60]}`")
        say(c(f"[pre-debate test] $ {cmd}", 245))
        t0 = time.time()
        try:
            r = run_group(cmd, shell=True, cwd=self.project, timeout=1800, env=child_env())
            out, code = (r.stdout + r.stderr), r.returncode
        except subprocess.TimeoutExpired:
            out, code = "(timed out after 30 min; the whole test process group was stopped)", -1
        tail = out[-6000:]
        self.last_test_output = tail
        self.commands.record(cmd, code, tail)
        say(tail)
        status = "PASSED" if code == 0 else f"FAILED (exit {code})"
        say(c(f"Pre-debate test {status} in {time.time() - t0:.0f}s", 77 if code == 0 else 203, bold=True))
        self.add("test-runner", f"Pre-debate reproduction/test output:\n$ {cmd}\n{status}\n```\n{tail}\n```",
                 "test", pin=True, round_no=0)
        return code == 0

    def _verify_by(self, rev: str, builder: str | None) -> str | None:
        cp = getattr(self, "last_build_cp", None)
        stat = ""
        if self.cps and self.cps.ok and cp:
            try:
                stat = self.cps.diffstat(cp)
            except Exception:  # noqa: BLE001
                stat = ""
        prompt = self.assemble(rev, f"""=== AGREED PLAN ===
{self.last_plan or '(no consensus plan)'}

=== WHAT THE BUILD CHANGED (vs. checkpoint #{cp}) ===
{stat or '(no checkpoint diff available)'}

=== TASK: INDEPENDENT VERIFICATION ===
{SELF_REVIEW_NOTE if rev == builder else f"[{builder}] built this; you did not."} Check the build against the plan by READING the changed files (and test output
if any). Do not modify files. Report: what matches the plan, what is missing or wrong (file:line), and end with one
line `VERDICT: PASS` or `VERDICT: FAIL` with the main reason.""")
        return self.turn(rev, prompt, "readonly", "verify", "is verifying the build…")

    def test(self, cmd: str | None) -> bool | None:
        if not self.project:
            warn("Set a project first.")
            return None
        cmd = cmd or self.cfg.get("test_cmd")
        if not cmd:
            warn("No test command. Use /test <command>, e.g. /test pytest -q")
            return None
        self.cfg["test_cmd"] = cmd
        say(c(f"$ {cmd}", 245))
        t0 = time.time()
        try:
            r = run_group(cmd, shell=True, cwd=self.project, timeout=1800, env=child_env())
            out, code = (r.stdout + r.stderr), r.returncode
        except subprocess.TimeoutExpired:
            out, code = "(timed out after 30 min; the whole test process group was stopped)", -1
        tail = out[-6000:]
        self.last_test_output = tail
        self.commands.record(cmd, code, tail)
        say(tail)
        status = "PASSED" if code == 0 else f"FAILED (exit {code})"
        say(c(f"Tests {status} in {time.time() - t0:.0f}s", 77 if code == 0 else 203, bold=True))
        self.add("test-runner", f"$ {cmd}\n{status}\n```\n{tail}\n```", "test")
        return code == 0

    def cycle(self, n: int) -> None:
        for i in range(1, n + 1):
            say(c(f"\n══════ Cycle {i}/{n}: debate ══════", 250, bold=True))
            self.round("Review the current state of the project (and the latest build/test results, if any). "
                       "What is the single most valuable improvement to make next, and how?")
            say(c(f"══════ Cycle {i}/{n}: consensus ══════", 250, bold=True))
            if not self.consensus():
                return
            say(c(f"══════ Cycle {i}/{n}: build ══════", 250, bold=True))
            if not self.build(require_plan=True):
                return
            if self.cfg.get("verify"):
                self.verify()
            if self.cfg.get("test_cmd"):
                say(c(f"══════ Cycle {i}/{n}: test ══════", 250, bold=True))
                self.test(None)
        say(c("\nCycles complete. Say something, or /round to have the agents review the result.", 245))

    # ------------------------------------------------------------------ undo
    def undo(self, arg: str) -> None:
        cps = self.cps
        if not self.project or not cps or not cps.ok:
            warn("Undo isn't available (no project set, or git not installed).")
            return
        try:
            if arg.lstrip("#").isdigit():
                n = int(arg.lstrip("#"))
                desc = cps.label(n)
                keep = [t for t in self.turn_cps if t[0] < n]
            elif arg == "round":
                marks = [t for t in self.turn_cps if t[1].startswith(f"round {self.round_no} ")]
                if not marks:
                    warn("Nothing to undo in the last round.")
                    return
                n, desc = marks[0]
                desc = "before " + desc
                keep = [t for t in self.turn_cps if t[0] < n]
            else:
                if not self.turn_cps:
                    warn("Nothing to undo yet. /checkpoints lists the history; /undo #N jumps to any of it.")
                    return
                n, d = self.turn_cps[-1]
                keep, desc = self.turn_cps[:-1], "before " + d
            stat = cps.diffstat(n)
            say(c(f"Rolling back to checkpoint #{n} ({desc}). This reverts:", 214))
            say(stat or "  (no file differences)")
            if ask(c("Proceed? [y/N] ", 214)).strip().lower() != "y":
                info("Undo cancelled.")
                return
            self.redo_cp = cps.restore(n)
            self.turn_cps = keep
            self.invalidate_cache(ready=False, context=True)
        except Exception as e:  # noqa: BLE001
            warn(f"undo failed: {e}")
            return
        self.add("system", f"{self.cfg['user_name']} UNDID changes: the project folder was restored to checkpoint #{n} "
                 f"({desc}). Any file changes made after that point are gone.\n{stat}", "undo")
        say(c(f"✔ Restored to #{n}. /redo brings back what was undone.", 77))

    def redo(self) -> None:
        if not self.cps or not self.redo_cp:
            warn("Nothing to redo.")
            return
        n = self.redo_cp
        self.cps.restore(n)
        self.redo_cp = None
        self.invalidate_cache(ready=False, context=True)
        self.add("system", f"{self.cfg['user_name']} REDID: project restored to checkpoint #{n} "
                 "(the state before the last undo).", "undo")
        say(c(f"✔ Redone (back to checkpoint #{n}).", 77))

    def show_checkpoints(self) -> None:
        if not self.cps or not self.cps.ok:
            warn("No checkpoints (set a project first).")
            return
        rows = self.cps.list(20)
        if not rows:
            info("No checkpoints yet. They're saved automatically before every turn that can change files.")
        for n, t, label in rows:
            say(f"  {c('#' + str(n), 255, bold=True):>6}  {c(t, 245)}  {label}")
        info("  /undo  last turn · /undo round · /undo #N · /redo")

    def maybe_proposed_undo(self, name: str, text: str) -> None:
        m = PROPOSE_UNDO_RE.search(text)
        if not m or not self.cps:
            return
        n = m.group(1)
        if not self.interactive:
            msg = (f"{name} proposed rolling back to checkpoint #{n}. Not applied (one-shot run, nobody to ask); "
                   f"{self.cfg['user_name']} can run /undo #{n} later.")
            warn(msg)
            self.log("system", "system", msg)
            return
        say(c(f"{name} proposes rolling back to checkpoint #{n}.", 214))
        self.undo(n)
