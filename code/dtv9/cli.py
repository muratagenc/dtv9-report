"""Command line: the same flags, defaults, exit codes and `transcript: <path>` line as v1's `debating`, dtv2,
and dtv3, plus additive v4 flags (all safe defaults) and subcommands:

  --pretest CMD        v4: run a test/repro command BEFORE Round 1 and pin its output (`auto` reuses --test)
  --fact-check         v4: run a read-only fact-check on key & uncited claims before consensus
  --effort TIER        v4: task effort tier: small | medium | full (default) | auto
  --preflight-strict   v4: exit 2 before Round 1 if a required leader, builder or reviewer is unavailable
  --quality-weights    v4/b6: show claim-grade track record; weight votes; prefer accurate reviewers
  --notify             v4: send phone alert when done (and urgent alert if human attention is needed)

  Subcommands: metrics · doctor · usage · quality · status · bench · models · evolve · hw · dashboard
Exit codes (unchanged from v1): 0 = ok, 1 = build/test failed, 2 = unreadable brief / nobody ready / resume refused.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

from . import __version__
from .api import FOLLOW_UP, DebateResult, Options, execute, guard_files, load_resume, restore_room, result_from
from .config import atomic_write, home_dir, load_config
from .doctor import run_doctor
from .projectlock import _FlockLock
from .room import Room
from .session import SessionLog
from .state import StateError, config_digest
from .ui import c, info, quiet_scope, warn

try:
    import readline  # noqa: F401  (arrow keys + history in input())
except ImportError:
    pass

HELP = """
Just type to talk. Every ready member replies in turn and sees what the others said.
Start with @name to address specific members:  @gemini @sonnet is this schema right?

  /project PATH       set the project folder (or just mention a ~/path in your message)
  /round [focus]      another debate round without you speaking
  /consensus          the moderator summarises agreement, disputes, and a build plan
  /build [agent]      the builder implements the plan (needs a consensus first; /build force to skip that)
  /verify             a member who did NOT build checks the last build (read-only)
  /factcheck          v4: fact-check key and uncited claims before consensus (read-only)
  /pretest [command]  v4: run a reproduction/test command and pin its output for the debate
  /preflight          v4: check who can lead, build and review right now (and any usage pauses)
  /usage [clear]      v4: show or clear remembered out-of-usage account pauses
  /quality            v4: show historical accuracy & first-try build pass rates per member
  /effort TIER        v4: set effort tier (small | medium | full | auto)
  /models [upgrade]   v4: check or upgrade compatible AI models (add free, replace/disable retired)
  /hw                 v4: show detected CPU/RAM/GPU/NPU/TPU hardware profile & tuning
  /dashboard          v4: show PC hardware summary + online/paused/offline models & roles
  /evolve [check|run] v4: check or run weekly HW/SW self-evolution to build optimal next dtvX
  /test [command]     run tests in the project; results go into the debate
  /cycle [N]          N × (debate → consensus → build → test), automatically
  /who                who's at the table      /agents   all members      /on NAME  /off NAME
  /leader NAME        choose the team leader (only it edits files)   /leader none = equal team
  /builder NAME       set builder      /moderator NAME       set moderator
  /blind on|off       members give independent opinions first, then debate (default on)
  /mode parallel|sequential           parallel is faster, sequential debates better
  /critics parallel|sequential        run Round 2+ critics in parallel (leader still speaks last)
  /hands on|off       let the leader edit/run during debate turns (off = talk only)
  /trust on|off       on = API members' shell commands run without asking you
  /wait on|off        on = a usage limit pauses the whole team until it resets, then the turn is retried
  /undo               roll back the last turn   /undo round   /undo #N   /redo
  /checkpoints        list undo points (one is saved before every turn that can change files)
  /doctor             check installs, logins, keys and config problems
  /log                where this session's transcript is saved
  /clear              forget the conversation (keeps project and undo history)
  /quit               leave
"""

PATH_RE = re.compile(r"(~?/[\w.\-/]+)")


def mentioned(line: str, active: list[str]) -> list[str]:
    return list(dict.fromkeys(n for n in re.findall(r"@([\w-]+)", line) if n in active))


def _on_off(arg: str, current: bool) -> bool:
    return (arg == "on") if arg in ("on", "off") else current


def handle_command(room: Room, line: str) -> bool:
    cmd, _, arg = line[1:].partition(" ")
    arg = arg.strip()
    cfg = room.cfg
    if cmd in ("q", "quit", "exit"):
        return False
    if cmd in ("h", "help", "?"):
        print(HELP)
    elif cmd == "project":
        room.set_project(Path(arg)) if arg else info(f"Project: {room.project}")
    elif cmd == "round":
        room.round(arg or None)
    elif cmd == "consensus":
        room.consensus()
    elif cmd == "build":
        force = arg == "force" or arg.endswith(" force")
        who = arg.replace("force", "").strip() or None
        if room.build(who, require_plan=not force) and cfg.get("verify"):
            room.verify()
    elif cmd == "verify":
        room.verify()
    elif cmd == "factcheck":
        if room.fact_check() is not None:
            room.log_open_claims()
    elif cmd == "pretest":
        c_cmd = arg or cfg.get("test_cmd")
        if c_cmd:
            room.pretest(c_cmd)
        else:
            warn("Usage: /pretest <command>")
    elif cmd == "preflight":
        from .preflight import check_preflight, format_preflight
        room.probe_paused()
        rep = check_preflight(room)
        txt = format_preflight(rep)
        info(txt or f"Preflight OK: {len(rep.ready_members)} ready ({', '.join(rep.ready_members)}), leader={rep.leader}")
    elif cmd == "usage":
        if arg.startswith("clear"):
            acct = arg.split(None, 1)[1].strip() if " " in arg else None
            if acct:
                room.paused.pop(acct, None)
            else:
                room.paused.clear()
            cleared = room.usage.clear(acct) if getattr(room, "usage", None) else []
            info("Cleared usage pauses: " + (", ".join(cleared) if cleared else "none"))
        elif arg.startswith("probe"):
            rest = arg.split(None, 1)[1].strip() if " " in arg else ""
            accts = sorted({room.account(n) for n, a in room.agents.items() if a.get("enabled")}) if rest == "--all" else [rest] if rest else None
            known = {room.account(n) for n in room.agents}
            bad = [a for a in accts or [] if a not in known]
            if bad:
                warn("Unknown account: " + ", ".join(bad) + ". Known: " + ", ".join(sorted(known)))
                accts = [a for a in accts if a in known]
            had_pause = bool(room.paused)
            res = room.probe_paused(accts, force=True) if (accts or not bad) else []
            for r in res or []:
                info(f"  {r['account']}: {r['outcome']} (via {r['member']}) {r['reason'][:100]}")
            if not had_pause and not accts and not bad:
                info("Nothing is paused.")
        else:
            live = room.usage.active(prune=False, keep_expired=True) if getattr(room, "usage", None) else {}
            if not live:
                info("No remembered out-of-usage accounts.")
            else:
                for acct, rec in sorted(live.items()):
                    info(f"  {acct}: out until {rec.get('until_iso', '?')}{' [awaiting probe]' if float(rec.get('until', 0)) <= __import__('time').time() else ''} ({rec.get('reason', '')[:80]})")
    elif cmd == "quality":
        from .quality import format_quality_table
        print(format_quality_table(room.home))
    elif cmd == "effort":
        from .effort import VALID_TIERS
        if arg in VALID_TIERS:
            cfg["effort"] = arg
            info(f"effort = {arg}")
        else:
            info(f"effort = {cfg.get('effort', 'full')}  (/effort small|medium|full|auto)")
    elif cmd == "models":
        from .models import models_main
        sub_argv = [a for a in arg.split() if a] or ["check"]
        models_main(sub_argv + ["--home", str(room.home)])
    elif cmd == "hw":
        from .hardware import detect_hardware, format_hardware
        print(format_hardware(detect_hardware()))
    elif cmd == "dashboard":
        from .dashboard import dashboard_main
        sub_argv = [a for a in arg.split() if a] or ["text"]
        dashboard_main(sub_argv + ["--home", str(room.home)])
    elif cmd == "evolve":
        from .evolve import evolve_main
        sub_argv = [a for a in arg.split() if a] or ["check"]
        evolve_main(sub_argv + ["--home", str(room.home)])
    elif cmd == "test":
        room.test(arg or None)
    elif cmd == "cycle":
        if not arg:
            room.cycle(1)
        elif arg.isdigit() and int(arg) >= 1:
            room.cycle(int(arg))
        else:
            warn("use /cycle N (positive number, e.g. /cycle 2)")
    elif cmd in ("who", "team"):
        for n in room.active():
            a = room.agents[n]
            tags = [t for t, on in (("TEAM LEADER", room.leader() == n), ("hands-on", room.agent_hands_on(n)),
                                    ("background", a.get("background")), ("builder", cfg["builder"] == n),
                                    ("moderator", cfg["moderator"] == n)) if on]
            print(f"  {c('●', a.get('color'))} {c(n.ljust(16), a.get('color'), bold=True)} {a.get('label', ''):24} "
                  f"{c(' '.join(tags), 245)}")
    elif cmd == "agents":
        for n, a in room.agents.items():
            ok, why = room.ready(n, a)
            tag = ("ready" if ok else why) if a.get("enabled") else "disabled" + (f" ({a['note']})" if a.get("note") else "")
            print(f"  {c(n.ljust(16), a.get('color'), bold=True)} {a.get('type', '?'):5}  {tag}")
    elif cmd in ("on", "off"):
        if arg in room.agents:
            room.agents[arg]["enabled"] = cmd == "on"
            info(f"{arg} {'enabled' if cmd == 'on' else 'disabled'} (this session)")
        else:
            warn(f"unknown agent {arg}")
    elif cmd == "leader":
        if arg in ("none", "off"):
            cfg["leader"] = None
            info("No leader: all members are equal and hands-on.")
        elif arg in room.agents:
            cfg["leader"] = arg
            info(f"Team leader = {arg}. Only {arg} edits files; it speaks last each round and does /consensus and /build.")
        else:
            info(f"Team leader: {cfg.get('leader') or 'none'}  (/leader NAME, or /leader none for an equal team)")
    elif cmd in ("builder", "moderator"):
        if not arg:
            info(f"{cmd} = {cfg.get(cmd)}  (/{cmd} NAME|leader|rotate)")
        elif arg in ("leader", "rotate") or arg in room.agents:
            cfg[cmd] = arg
            info(f"{cmd} = {arg}")
        else:
            warn(f"unknown agent {arg} (use a member name, 'leader', or 'rotate')")
    elif cmd == "blind":
        cfg["blind_first"] = _on_off(arg, cfg.get("blind_first", True))
        info(f"independent first round: {'on' if cfg.get('blind_first') else 'off'}  (/blind on|off)")
    elif cmd == "mode":
        if arg in ("parallel", "sequential"):
            cfg["mode"] = arg
            info(f"mode = {arg}")
        else:
            warn("use /mode parallel or /mode sequential")
    elif cmd == "critics":
        if arg in ("parallel", "sequential"):
            cfg["parallel_critics"] = (arg == "parallel")
            info(f"follow-up critics = {arg}")
        else:
            warn("use /critics parallel or /critics sequential")
    elif cmd in ("hands", "trust"):
        if cmd == "hands":
            cfg["hands_on"] = _on_off(arg, cfg.get("hands_on", True))
        elif arg in ("on", "off"):
            cfg["confirm_commands"] = arg == "off"
        info("hands-on: the leader " + ("CAN" if cfg["hands_on"] else "can NOT") + " edit/run during debate turns;  "
             + "API-member commands " + ("need your OK" if cfg["confirm_commands"] else "run automatically"))
    elif cmd == "wait":
        cfg["wait_on_limit"] = _on_off(arg, bool(cfg.get("wait_on_limit")))
        info(f"wait on limits: {'on (the team pauses until the reset, then retries)' if cfg['wait_on_limit'] else 'off (that account is skipped until the reset)'}")
    elif cmd == "undo":
        room.undo(arg)
    elif cmd == "redo":
        room.redo()
    elif cmd in ("checkpoints", "history"):
        room.show_checkpoints()
    elif cmd == "doctor":
        run_doctor(room)
    elif cmd == "log":
        info(str(room.log_path))
    elif cmd == "clear":
        room.transcript.clear()
        room.last_plan = None
        room.plan = None
        room.last_factcheck = None
        room.findings, room.findings_round = [], None    # b4: findings block cleared with the fact-check
        room.frozen.reset()               # Grok G-b3-7/8: the frozen head belongs to the cleared conversation
        room.last_test_output = None      # G83: no stale b1 fields after /clear
        room.last_reviewer = None
        room.last_builder = None
        info("Conversation cleared (undo history kept).")
    else:
        warn(f"Unknown command /{cmd}. Type /help.")
    return True


def read_message(prompt: str) -> str:
    """One message = everything typed or pasted at once (a multi-line paste is one message)."""
    import select
    first = input(prompt)
    if not sys.stdin.isatty():
        return first.strip()
    fd = sys.stdin.fileno()
    chunks = []
    while True:
        try:
            if not select.select([fd], [], [], 0.15)[0]:
                break
            data = os.read(fd, 65536)
        except (OSError, ValueError):
            break
        if not data:
            break
        chunks.append(data)
    rest = b"".join(chunks).decode(errors="replace").replace("\r\n", "\n").replace("\r", "\n")
    return (first + ("\n" + rest if rest else "")).strip()


def options_from(args) -> Options:
    return Options(
        rounds=args.rounds, consensus=args.consensus, build=args.build,
        verify=args.verify or args.verify_strict, verify_strict=args.verify_strict,
        max_fix_loops=args.max_fix_loops, allow_test_edits=args.allow_test_edits, test=args.test,
        as_name=args.as_name, pretest=getattr(args, "pretest", None),
        fact_check=getattr(args, "fact_check", None),
        effort=getattr(args, "effort", "full") or "full",
        rounds_explicit=bool(getattr(args, "_rounds_explicit", False)),
        preflight_strict=bool(getattr(args, "preflight_strict", False)),
        quality_weights=bool(getattr(args, "quality_weights", False)),
        notify=bool(getattr(args, "notify", False)),
        parallel_critics=bool(getattr(args, "parallel_critics", False)),
        early_stop=bool(getattr(args, "early_stop", False)),
    )


def session_lock(log_path: Path) -> _FlockLock | None:
    """One process per session file (a run and a --resume of it can't overlap)."""
    lk = _FlockLock(log_path.with_suffix(".lock"))
    return lk if lk.acquire(0) else None


def one_shot(room: Room, args) -> int:
    """--ask: no prompt loop. 0 = done (tests passed if run), 1 = build/test failed, 2 = unreadable brief / nobody ready."""
    text = args.ask
    if text.startswith("@"):
        p = Path(text[1:]).expanduser()
        try:
            text = p.read_text()
        except OSError as e:
            warn(f"Could not read {p}: {e}")
            return finish(room, args, DebateResult(ok=False, exit_code=2, transcript_path=str(room.log_path),
                                                   error=f"could not read {p}: {e}"))
    opts = options_from(args)
    room.probe_paused()                                  # b0.1: a fixed account rejoins BEFORE the team gates below
    if room.active() and not room.team_alive():          # 2026-12-24: unreachable members are dropped; local models alone = no team
        from .room import NoTeam
        try:
            room.check_team()
        except NoTeam as e:
            return finish(room, args, result_from(room, 3, error=str(e)))
    if not room.active():
        from .preflight import check_preflight, format_preflight
        rep = check_preflight(room, opts)
        detail = format_preflight(rep) or "No agents are ready."
        warn(detail)
        return finish(room, args, result_from(room, 2, error=detail))
    if not args.json and room.active():
        print("  At the table: " + ", ".join(room.active()), flush=True)
    lock = session_lock(room.log_path)
    try:
        if getattr(args, "brainstorm", False):
            res = brainstorm_one_shot(room, args, text)
        else:
            res = execute(room, opts, text)
    finally:
        if lock:
            lock.release()
    return finish(room, args, res)


def brainstorm_one_shot(room: Room, args, text: str) -> DebateResult:
    from . import brainstorm
    out = brainstorm.run(room, text, rounds=args.rounds, speaker=args.as_name or room.cfg.get("user_name", "user"))
    res = result_from(room, 0 if out["ideas"] else 1, error=None if out["ideas"] else "no idea got enough ratings")
    res.brainstorm = out
    res.consensus = out["synthesis"]
    return res


def finish(room, args, res: DebateResult) -> int:
    if room is not None and hasattr(room, "finish_late"):
        room.finish_late()                       # step 4: before the result is written (brainstorm, early exits)
    if getattr(args, "result_json", None):
        try:
            atomic_write(Path(args.result_json).expanduser(), res.to_json())
        except OSError as e:
            warn(f"--result-json: could not write {args.result_json}: {e}")
    if getattr(args, "json", False):
        sys.stdout.write(res.to_json() + "\n")
        sys.stdout.flush()
    elif room is not None:
        print(f"\n  transcript: {room.log_path}", flush=True)
    return res.exit_code


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="dtv9", description="Debate room for you + multiple AI models (version 5). "
                                 "Subcommands: `dtv9 metrics`, `dtv9 doctor`, `dtv9 usage`, `dtv9 quality`, "
                                 "`dtv9 status`, `dtv9 bench`, `dtv9 models`, `dtv9 evolve`, `dtv9 hw`, `dtv9 dashboard`.")
    ap.add_argument("project", nargs="?", help="project folder to work on")
    ap.add_argument("--parallel", action="store_true", help="agents answer simultaneously")
    ap.add_argument("--ask", metavar="TEXT", help="one-shot: post TEXT (or @file) as the lead, run the round(s), exit")
    ap.add_argument("--rounds", type=int, default=1, help="one-shot: debate rounds before the consensus (at least 1)")
    ap.add_argument("--consensus", action="store_true", help="one-shot: then the moderator's consensus")
    ap.add_argument("--brainstorm", action="store_true",
                    help="one-shot: brainstorm instead of debate: ideas (round 1, blind), build on them, score; "
                         "ranked list + synthesis. Read-only; needs --rounds >= 3 (default 3)"),
    ap.add_argument("--build", action="store_true", help="one-shot: then the builder applies the consensus plan")
    ap.add_argument("--test", metavar="CMD", help="one-shot: then run this test command")
    ap.add_argument("--off", default="", help="members to leave out this session, comma-separated")
    ap.add_argument("--set", action="append", default=[], metavar="KEY=VALUE",
                    help="this session only: set a config key (VALUE as JSON, else text), e.g. --set lang=true")
    ap.add_argument("--as-name", default="", help="one-shot: speaker name for the message (default: user_name)")
    ap.add_argument("--wait-on-limit", action="store_true",
                    help="a usage limit stops the whole team until the reset, then the turn is retried")
    ap.add_argument("--verify", action="store_true", help="v2: after --build, a member who did not build checks it")
    ap.add_argument("--home", metavar="DIR", help="settings/sessions folder (default $DTV9_HOME or ~/.config/dtv9)")
    ap.add_argument("--verify-strict", action="store_true",
                    help="v3: a VERDICT: FAIL (or none) from the reviewer fails the run (exit 1); implies --verify")
    ap.add_argument("--max-fix-loops", type=int, default=0, metavar="N",
                    help="v3: after failed tests / strict review, let the builder fix it, up to N times (default 0)")
    ap.add_argument("--allow-test-edits", action="store_true",
                    help="v3: a fix loop that edits test files may still count as a pass")
    ap.add_argument("--resume", metavar="SESSION",
                    help="v3: continue a crashed one-shot session: latest, YYYYMMDD-HHMMSS, or a .md/.state.json path")
    ap.add_argument("--resume-force", action="store_true",
                    help="v3: resume even if project files, config or flags changed since the crash")
    ap.add_argument("--json", action="store_true", help="v3: print only the result as JSON on stdout")
    ap.add_argument("--result-json", metavar="PATH", help="v3: also write the result as JSON to PATH")
    ap.add_argument("--pretest", "--repro", dest="pretest", metavar="CMD",
                    help="v4: run a test/repro command BEFORE Round 1 and pin its output ('auto' reuses --test)")
    ap.add_argument("--fact-check", dest="fact_check", action="store_const", const=True, default=None,
                    help="v4: run a read-only fact-check on key & uncited claims before consensus "
                         "(dtv9 step 2: ON by default via config)")
    ap.add_argument("--no-fact-check", dest="fact_check", action="store_const", const=False,
                    help="dtv9 step 2: skip the fact-check (saves one checker turn per round/consensus)")
    ap.add_argument("--effort", choices=("small", "medium", "full", "auto"), default="full",
                    help="v4: match team size & rounds to task scope (default: full)")
    ap.add_argument("--probe-interval", type=float, metavar="SEC", default=None,
                    help="b0.1: seconds between live probes of a paused account (config probe_interval)")
    ap.add_argument("--probe-cap", type=int, metavar="N", default=None,
                    help="b0.1: max probes per account per run; 0 = trust the clock like before (config probe_cap)")
    ap.add_argument("--preflight-strict", action="store_true",
                    help="v4: exit 2 before Round 1 if a required leader, builder or reviewer is unavailable")
    ap.add_argument("--quality-weights", action="store_true",
                    help="v4/b6: show claim-grade track record, weight votes, prefer accurate reviewers")
    ap.add_argument("--parallel-critics", action="store_true",
                    help="v4: run Round 2+ non-leader critics in parallel while the leader still speaks last")
    ap.add_argument("--early-stop", action="store_true",
                    help="v4: stop multi-round debate early when the leader marks CONVERGED: YES")
    ap.add_argument("--notify", action="store_true",
                    help="v4: send phone alert when finished (and urgent alert if human input is needed)")
    ap.add_argument("--upgrade-models", action="store_true",
                    help="v4: check & apply compatible model upgrades/free additions/replacements before running")
    ap.add_argument("--version", action="version", version=f"dtv9 {__version__}")
    return ap


def parse_args(argv: list[str]) -> argparse.Namespace:
    ap = parser()
    args = ap.parse_args(argv)
    args._rounds_explicit = any(a == "--rounds" or a.startswith("--rounds=") for a in argv)
    if args.rounds < 1:
        ap.error("--rounds must be at least 1")
    if args.max_fix_loops < 0:
        ap.error("--max-fix-loops must be 0 or more")
    if args.ask and args.resume:
        ap.error("--resume and --ask can't be combined (the brief is already in the resumed session)")
    if args.brainstorm:
        if not args.ask:
            ap.error("--brainstorm needs --ask (one-shot mode)")
        if not args._rounds_explicit:
            args.rounds = 3
        if args.rounds < 3:
            ap.error("--brainstorm needs --rounds 3 or more (diverge, build, converge)")
        bad = [f for f, on in (("--build", args.build), ("--verify", args.verify), ("--verify-strict", args.verify_strict),
                               ("--test", args.test), ("--max-fix-loops", args.max_fix_loops),
                               ("--allow-test-edits", args.allow_test_edits), ("--pretest", args.pretest),
                               ("--fact-check", args.fact_check), ("--consensus", args.consensus)) if on]
        if bad:
            ap.error(f"--brainstorm is read-only and writes its own synthesis: can't be combined with {', '.join(bad)}")
    if args.resume_force and not args.resume:
        ap.error("--resume-force needs --resume")
    if not (args.ask or args.resume):
        used = [f for f, on in (("--build", args.build), ("--consensus", args.consensus), ("--test", args.test),
                                ("--verify", args.verify), ("--rounds", args.rounds != 1),
                                ("--verify-strict", args.verify_strict), ("--max-fix-loops", args.max_fix_loops),
                                ("--allow-test-edits", args.allow_test_edits), ("--json", args.json),
                                ("--result-json", args.result_json), ("--pretest", args.pretest),
                                ("--fact-check", args.fact_check), ("--effort", args.effort != "full"),
                                ("--preflight-strict", args.preflight_strict),
                                ("--quality-weights", args.quality_weights), ("--notify", args.notify),
                                ("--parallel-critics", args.parallel_critics), ("--early-stop", args.early_stop)) if on]
        if used:
            ap.error(f"{', '.join(used)}: needs --ask (one-shot mode) or --resume")
    return args





def _sub_home(argv: list[str]) -> tuple[str | None, list[str]]:
    """--home DIR / --home=DIR anywhere in a subcommand's arguments (v2 ignored it for metrics: cli.py:268-271)."""
    rest, home, i = [], None, 0
    while i < len(argv):
        a = argv[i]
        if a == "--home" and i + 1 < len(argv):
            home, i = argv[i + 1], i + 2
            continue
        if a.startswith("--home="):
            home = a.split("=", 1)[1]
        else:
            rest.append(a)
        i += 1
    return home, rest


def gate_main(pre_home=None, make_room=None) -> int:
    """`dtv9 gate`: exit 0 only when every required member (the owner 2026-12-26: Grok, Claude, Gemini and all their
    submodels) is online; 4 otherwise. Used by sharedlib.teamqueue before it starts any team run."""
    from . import preflight
    from .room import Room
    home = home_dir(pre_home)
    cfg, notes = load_config(home)
    room = (make_room or Room)(cfg, None, home, interactive=False, notes=notes)
    try:
        room.probe_paused()        # b0.1: a fixed account rejoins before the gate decides
    except Exception:
        pass
    rep = preflight.check_preflight(room)
    if rep.required_missing:
        print("NOT ALL REQUIRED MEMBERS ONLINE: " + "; ".join(b for b in rep.blocking if b.startswith("Required")))
        return 4
    print(f"gate OK: all {len(cfg.get('required_members') or [])} required members online")
    return 0


def main(argv: list[str] | None = None, *, make_room=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    pre_home, after = _sub_home(argv)
    if after and after[0] == "gate" and not Path(after[0]).is_dir():
        return gate_main(pre_home)
    own_bench = Path(__file__).resolve().parent.parent / "bench"   # this repo's task folder is not a project
    if after and after[0] in ("metrics", "doctor", "usage", "quality", "status", "bench", "models", "evolve", "hw", "dashboard", "team", "prices") and (
            not Path(after[0]).is_dir() or (after[0] == "bench" and Path(after[0]).resolve() == own_bench)):
        sub, rest = after[0], after[1:]
        home_arg = ["--home", pre_home] if pre_home else []
        if sub == "prices":
            from .pricing import prices_main
            return prices_main(home_dir(pre_home), rest)
        if sub == "metrics":
            from . import metrics
            as_json = "--json" in rest
            paths = [a for a in rest if a != "--json"]
            return metrics.main(paths, home_dir(pre_home) / "sessions", as_json=as_json)
        if sub == "doctor":
            from .doctor import doctor_main
            return doctor_main(home_arg + rest)
        if sub == "usage":
            from .usage import usage_main
            return usage_main(home_arg + rest)
        if sub == "quality":
            from .quality import quality_main
            return quality_main(home_arg + rest)
        if sub == "status":
            from .progress import status_main
            return status_main(home_arg + rest)
        if sub == "models":
            from .models import models_main
            return models_main(home_arg + rest)
        if sub == "evolve":
            from .evolve import evolve_main
            return evolve_main(home_arg + rest)
        if sub == "hw":
            from .hardware import detect_hardware, format_hardware
            import json as _json
            prof = detect_hardware()
            if "--json" in rest:
                print(_json.dumps(prof.to_dict(), indent=1))
            else:
                print(format_hardware(prof))
            return 0
        if sub == "dashboard":
            from .dashboard import dashboard_main
            return dashboard_main(home_arg + rest)
        if sub == "team":
            from .modelfiles import team_main
            return team_main(home_arg + rest)
        from .bench import bench_main
        return bench_main(home_arg + rest)
    args = parse_args(argv)
    if args.json:
        with quiet_scope(True):
            return _main(args, make_room)
    return _main(args, make_room)


def _apply_cli_cfg(cfg: dict, args) -> None:
    if args.parallel:
        cfg["mode"] = "parallel"
    if args.wait_on_limit:
        cfg["wait_on_limit"] = True
    if getattr(args, "probe_interval", None) is not None:
        cfg["probe_interval"] = args.probe_interval
    if getattr(args, "probe_cap", None) is not None:
        cfg["probe_cap"] = args.probe_cap
    from .config import DEFAULT_CONFIG
    for kv in getattr(args, "set", None) or []:
        key, sep, val = kv.partition("=")
        key = key.strip()
        if not sep or key not in DEFAULT_CONFIG or key == "agents":
            _usage_exit(f"--set {kv!r}: use KEY=VALUE with a known config key (not agents)")
        cfg[key] = _set_value(key, val.strip(), DEFAULT_CONFIG[key])   # this session only; config file unchanged
    for n in [x.strip() for x in args.off.split(",") if x.strip()]:
        if n in cfg["agents"]:
            cfg["agents"][n]["enabled"] = False          # this session only; config file unchanged
        else:
            warn(f"--off: there is no member called {n!r} (members: {', '.join(cfg['agents'])})")


def _usage_exit(msg: str) -> None:
    """A bad command line: message on stderr, exit 2 (argparse's usage-error code)."""
    print(f"dtv9: error: {msg}", file=sys.stderr)
    raise SystemExit(2)


_TRUE, _FALSE = {"true", "yes", "on", "1"}, {"false", "no", "off", "0"}


def _set_value(key: str, val: str, default):
    """--set VALUE parsed against the default's type (release review 2026-12-29: 'lang=False' was the truthy text
    "False"). Booleans accept true/false/yes/no/on/off/1/0 in any case; numbers must parse; other keys: JSON, else
    text. A value of the wrong type is a usage error (exit 2)."""
    if isinstance(default, bool):
        if val.lower() in _TRUE:
            return True
        if val.lower() in _FALSE:
            return False
        _usage_exit(f"--set {key}={val}: {key} is true/false")
    if isinstance(default, (int, float)) and default is not None:
        try:
            num = float(val)
        except ValueError:
            _usage_exit(f"--set {key}={val}: {key} is a number")
        return int(num) if isinstance(default, int) and num == int(num) else num
    try:
        v = json.loads(val)
    except ValueError:
        v = val
    if isinstance(default, (list, dict)) and not isinstance(v, type(default)):
        _usage_exit(f"--set {key}={val}: {key} needs a JSON {type(default).__name__}")
    return v


def _main(args, make_room) -> int:
    home = home_dir(args.home)
    cfg, notes = load_config(home)
    if make_room is None:
        if getattr(args, "upgrade_models", False):
            from .hardware import detect_hardware
            from .models import upgrade_models
            cands, _ = upgrade_models(home, cfg, apply=True, hw=detect_hardware(),
                                      add_free=bool(cfg.get("auto_add_free_models", False)),
                                      max_free_additions=int(cfg.get("max_auto_free_members", 2)))
            for u in cands:
                if u.applied:
                    info(f"Model {u.action}: {u.member} {u.current or '(new)'} -> {u.candidate or '(disabled)'}")
        from .evolve import startup_check_note
        ev_note = startup_check_note(home, cfg)
        if ev_note:
            warn(ev_note)
    _apply_cli_cfg(cfg, args)
    if args.resume:
        return resume(args, cfg, home, notes, make_room)
    project = Path(args.project) if args.project else None
    if project is not None and not project.expanduser().is_dir():
        # 2026-12-16 test: a mistyped folder printed "Not a directory" and then ran a whole debate about nothing
        warn(f"Not a directory: {project.expanduser()}")
        return 2
    try:
        room = (make_room or Room)(cfg, project, home, interactive=not args.ask, notes=notes)
    except KeyboardInterrupt:
        warn("Gave up waiting for the project lock.")
        return 2
    except RuntimeError as e:
        warn(str(e))
        return 2
    try:
        if args.ask:
            return one_shot(room, args)
        return repl(room)
    finally:
        room.close()


def resume(args, cfg: dict, home: Path, notes: list[str], make_room) -> int:
    """--resume: continue a one-shot session from its last finished step (decisions.md D3-12)."""
    def refuse(msg: str) -> int:
        warn(f"Not resuming: {msg}")
        return finish(None, args, DebateResult(ok=False, exit_code=2, error=msg)) if (args.json or args.result_json) \
            else 2
    try:
        md, state, which = load_resume(home, args.resume)
    except StateError as e:
        return refuse(str(e))
    if which == "prev":
        warn("the current state file was missing or unreadable; using the previous copy (.prev).")
    stored = Options.from_dict(state.get("options"))
    if state.get("phase") == "done" and state.get("result"):
        r = state["result"]
        info(f"Session {md.stem} already finished (exit {r.get('exit_code')}); nothing to do.")
        res = DebateResult(ok=r.get("exit_code") == 0, exit_code=int(r.get("exit_code") or 0), transcript_path=str(md),
                           state_path=str(md.with_name(md.stem + ".state.json")), consensus=state.get("last_plan"),
                           verdict=r.get("verdict"), built=r.get("built"), tests_ok=r.get("tests_ok"),
                           fix_loops_used=int(r.get("fix_loops_used") or 0),
                           rounds_completed=int(state.get("round_no") or 0))
        if args.result_json:
            atomic_write(Path(args.result_json).expanduser(), res.to_json())
        if args.json:
            sys.stdout.write(res.to_json() + "\n")
        else:
            print(f"\n  transcript: {md}", flush=True)
        return res.exit_code
    opts = options_from(args) if _flags_given(args) else stored      # no flags = the original run's flags
    if opts.digest() != state.get("argv_digest") and not args.resume_force:
        return refuse("the one-shot flags differ from the original run (use the same flags, or --resume-force).")
    if config_digest(cfg) != state.get("config_digest") and not args.resume_force:
        return refuse("the team config (config.json, --off, --parallel, --wait-on-limit) changed since the "
                      "original run (use the same settings, or --resume-force).")
    proj = state.get("project_realpath")
    if args.project and proj and str(Path(args.project).expanduser().resolve()) != proj:
        return refuse(f"this session belongs to {proj}, not {args.project}.")
    lock = _FlockLock(md.with_suffix(".lock"))
    if not lock.acquire(0):
        return refuse("another dtv9 process is running or resuming this session right now.")
    try:
        log = SessionLog.open_existing(md, int(state.get("md_size") or 0))
        try:
            room = (make_room or Room)(cfg, None, home, interactive=False, notes=notes, session=log)
        except RuntimeError as e:
            return refuse(str(e))
        try:
            try:
                restore_room(room, state)
            except StateError as e:
                return refuse(str(e))
            if proj:
                room.set_project(Path(proj), announce=False)
            try:
                note = guard_files(room, state, args.resume_force)
            except StateError as e:
                return refuse(str(e))
            room.log("system", "system", f"resumed session {md.stem} at step "
                     f"{state.get('current_step') or 'after ' + ', '.join(room.steps_done[-1:]) or 'start'}"
                     + (f"; {note}" if note else ""))
            if note:
                warn(note)
            room.probe_paused()
            if not room.active():
                warn("No agents are ready.")
                return finish(room, args, result_from(room, 2, error="no agents are ready"))
            res = execute(room, opts, None)
            return finish(room, args, res)
        finally:
            room.close()
    finally:
        lock.release()


def _flags_given(args) -> bool:
    return bool(args.build or args.consensus or args.test or args.verify or args.verify_strict
                or args.max_fix_loops or args.allow_test_edits or args.rounds != 1 or args.as_name
                or args.pretest or args.fact_check or args.effort != "full" or args.preflight_strict
                or args.quality_weights or args.notify or args.parallel_critics or args.early_stop)


def repl(room: Room) -> int:
    from .room import NoTeam
    cfg = room.cfg
    print(c("\n  ⚖  dtv9", 255, bold=True) + c("  — you vs. the models. /help for commands.\n", 245))
    ready = room.active()
    print("  At the table: " + (", ".join(c(n, room.color(n), bold=True) for n in ready) or c("nobody yet", 203)))
    missing = [n for n, a in room.agents.items() if a.get("enabled") and n not in ready]
    if missing:
        warn(f"  Not ready: {', '.join(missing)}  (run /doctor)")
    print()
    while True:
        try:
            line = read_message(c(f"{cfg['user_name']} › ", 255, bold=True))
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        try:
            if line.startswith("/"):
                if not handle_command(room, line):
                    break
                continue
            if room.project is None:
                for m in PATH_RE.findall(line):
                    p = Path(m.rstrip(".,;:")).expanduser()
                    if p.is_dir():
                        room.set_project(p)
                        break
            room.probe_paused()          # b0.1: before @mention matching and the team check, so a fixed account can revive the team
            only = mentioned(line, room.active())
            room.add(cfg["user_name"], line, human=True)
            room.check_team()
            room.round(only=only or None)
        except NoTeam as e:
            warn(str(e))
            break
        except KeyboardInterrupt:
            warn("\n(interrupted)")
    info(f"Transcript saved: {room.log_path}")
    return 0
