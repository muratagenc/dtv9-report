"""/doctor and `dtv9 doctor`: is every member installed, signed in and configured sensibly? Read-only (takes no
project lock, writes nothing).

v3 (decisions.md D3-05, D3-16): the agy warning uses the JSON-parsed deny check and says what is really missing
(v2's message claimed dtv2 "narrows it to the project", which was never true: agy needs read_file(/) and dtv9
adds deny rules for the key folders). `dtv9 doctor [--home DIR] [project]` runs it non-interactively and adds
project checks (.debating.md size vs the prompt budget, opt-out marker, tests, BOARD.md, git).
"""
from __future__ import annotations

import concurrent.futures
import contextvars
import datetime as dt
import json
import re
import shutil
import subprocess
from pathlib import Path

from . import lang
from .config import agy_missing_denies, allowed_tools_gap
from .proc import run_group
from .runner import account_of, optional, tool_env
from .ui import c, info, say, warn


def config_warnings(cfg: dict) -> list[str]:
    """Problems in a config as WRITTEN (before dtv2's in-memory fixes)."""
    out = []
    agents = cfg.get("agents") or {}
    for n, a in agents.items():
        cmd = a.get("debate_cmd") or []
        gap = allowed_tools_gap(cmd)
        if gap:
            out.append(f"{n}: {', '.join(sorted(gap))} are in --tools but not in --allowedTools under dontAsk, so "
                       "they are denied (dtv9 fixes this in memory; the file is unchanged).")
        missing = agy_missing_denies(cmd)
        if missing:
            out.append(f"{n}: agy talk turns allow read_file(/) = the whole disk, and {len(missing)} key folder(s) "
                       f"are not denied ({', '.join(m[10:-1] for m in missing[:6])}). dtv9 adds the missing deny "
                       "rules in memory; the file is unchanged.")
    enabled_api = [n for n, a in agents.items() if a.get("enabled") and a.get("type") == "api" and a.get("api") != "ollama"]
    for k, v in cfg.items():
        if k.startswith("_note") and isinstance(v, str) and re.search(r"(?i)no (ai )?apis?\b", v) and enabled_api:
            out.append(f"config note {k} says there are no AI APIs, but API member(s) are enabled: "
                       f"{', '.join(enabled_api)}. The note is out of date.")
    for n in cfg.get("leader_backups", []):
        a = agents.get(n)
        if a is None:
            out.append(f"leader_backups lists {n}, which is not a member.")
        elif not a.get("hands_on", True):
            out.append(f"leader_backups lists {n}, which is hands-off: it can lead talk but will be skipped for builds.")
    return out


def _probe_cli_version(exe: str) -> tuple[bool, str]:
    try:
        r = run_group([exe, "--version"], timeout=90, env=tool_env())
        if r.returncode != 0:
            return False, " — CLI crashes: " + (r.stderr.strip().splitlines() or ["?"])[-1][:160]
        if r.stdout.strip():
            return True, " — " + r.stdout.strip().splitlines()[0][:60]
        return True, ""
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f" — {e}"


def run_doctor(room, raw_cfg: dict | None = None, probe_versions: bool = True) -> list[str]:
    lines = []
    items = list(room.agents.items())
    ready_map: dict[str, tuple[bool, str]] = {}
    if len(items) > 1 and probe_versions:
        with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(items))) as pool:
            futs = {n: pool.submit(contextvars.copy_context().run, room.ready, n, a) for n, a in items}
            for n, fut in futs.items():
                ready_map[n] = fut.result()
    else:
        for n, a in items:
            ready_map[n] = room.ready(n, a)

    ver_map: dict[str, tuple[bool, str]] = {}
    if probe_versions:
        exes = list(dict.fromkeys(
            a["debate_cmd"][0]
            for n, a in items
            if ready_map[n][0] and a.get("type") == "cli" and a.get("debate_cmd")
        ))
        if len(exes) > 1:
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(6, len(exes))) as pool:
                vfuts = {exe: pool.submit(_probe_cli_version, exe) for exe in exes}
                for exe, fut in vfuts.items():
                    ver_map[exe] = fut.result()
        elif exes:
            ver_map[exes[0]] = _probe_cli_version(exes[0])

    for n, a in items:
        ok, why = ready_map[n]
        state = "on " if a.get("enabled") else "off"
        extra = ""
        if ok and probe_versions and a.get("type") == "cli" and a.get("debate_cmd"):
            v_ok, extra = ver_map.get(a["debate_cmd"][0], (True, ""))
            if not v_ok:
                ok = False
        acct = account_of(n, a)
        if acct in room.benched:
            ok, extra = False, f" — switched off this session: {room.benched[acct][:100]}"
        elif ok and room.is_paused(n):
            _u = room.paused[acct]
            extra += (f" (paused until {dt.datetime.fromtimestamp(_u):%H:%M}"
                      f"{', awaiting probe' if _u <= __import__('time').time() else ''})")
        mark = c("✔", 77) if ok else c("✘", 203)
        line = f" {mark} {n.ljust(15)} [{state}] {a.get('type', '?').upper():5}  {('ready' if ok else why)}{extra}"
        lines.append(line)
        say(line)
    for mod in ("sharedlib", "claude_cli"):
        if optional(mod) is None:
            msg = f" ! {mod} is not installed: members that need it show as not ready (nothing crashes)."
            lines.append(msg)
            warn(msg)
    if room.cfg.get("lang") and not lang.available():
        msg = " ! lang is on but the d8lang library is not installed: prompts stay in English."
        lines.append(msg)
        warn(msg)
    for w in config_warnings(raw_cfg if raw_cfg is not None else room.cfg):
        lines.append(" ! " + w)
        warn(" ! " + w)
    for note in room.notes:
        lines.append(" · " + note)
        info(" · " + note)
    node = shutil.which("node", path=tool_env()["PATH"]) if probe_versions else None
    if node:
        try:
            v = run_group([node, "--version"], timeout=10).stdout.strip()
            major = v.lstrip("v").split(".")[0]
            if major.isdigit() and int(major) < 20:
                warn(f"\nNode {v} detected: Codex CLI needs Node 20+.")
        except (OSError, subprocess.TimeoutExpired):
            pass
    info(f"\nHome: {room.home}   wait on limits: {'on' if room.cfg.get('wait_on_limit') else 'off'}   "
         f"verify after build: {'on' if room.cfg.get('verify') else 'off'}")
    if probe_versions:
        from .hardware import detect_hardware
        hw = detect_hardware()
        hw_line = (f"Hardware: {hw.tier} ({hw.cpu_cores} cores, {hw.ram_total_gb:.1f} GB RAM, "
                   f"{len(hw.gpus)} GPU, {len(hw.npus)} NPU, {len(hw.tpus)} TPU)")
        lines.append(" · " + hw_line)
        info(hw_line)
    return lines


def project_checks(project: Path, cfg: dict) -> list[str]:
    """Cross-project checks, read-only. Works for any project layout (Python or not, with or without tests)."""
    from .verify import opted_out
    from .workspace import project_profile
    project = Path(project).expanduser().resolve()
    if not project.is_dir():
        return [f" ✘ project {project} is not a folder"]
    pr = project_profile(project)
    out = [f" · project {project}: {pr['files']} files; languages: {', '.join(pr['languages']) or 'none detected'}"]
    cap = int(cfg.get("house_rules_chars", 20000))
    n = pr["debating_md_chars"]
    if n == 0:
        out.append(" · no .debating.md (optional: house rules for the team)")
    elif n < 0:
        out.append(" ✘ .debating.md exists but can't be read: automatic fix loops are disabled (fail closed)")
    elif n > cap:
        out.append(f" ! .debating.md is {n} characters; prompts include the first {cap} and tell members to read "
                   "the rest (raise house_rules_chars to include it all)")
    else:
        out.append(f" ✔ .debating.md: {n} characters, fully included in every prompt (budget {cap})")
    off, why = opted_out(project)
    if off:
        out.append(" · " + why)
    out.append(" ✔ tests found" if pr["has_tests"] else " · no tests found: --test / --max-fix-loops need a test command")
    if pr["has_board"]:
        out.append(" ✔ BOARD.md present")
    out.append(" ✔ git repository" if pr["git"] else " · not a git repository (undo checkpoints still work)")
    return out


def doctor_main(argv: list[str], *, make_room=None) -> int:
    """`dtv9 doctor [--home DIR] [--json] [project]`: non-interactive health check. Never writes to the project or
    to another tool's folder (like any first run, it creates dtv9's own config.json if there is none yet)."""
    import argparse
    from .config import home_dir, load_config
    ap = argparse.ArgumentParser(prog="dtv9 doctor", description="check installs, logins, keys, config, project")
    ap.add_argument("project", nargs="?")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--json", action="store_true", help="print the findings as JSON")
    ap.add_argument("--no-probe", action="store_true", help="skip running `<cli> --version` for each member")
    args = ap.parse_args(argv)
    home = home_dir(args.home)
    try:
        raw = json.loads((home / "config.json").read_text())
    except (OSError, ValueError):
        raw = None
    cfg, notes = load_config(home)

    class _Probe:                              # a minimal room-like object: no session file, no lock
        def __init__(self):
            from .usage import UsageMemory
            self.cfg, self.home, self.notes = cfg, home, notes
            self.agents, self.benched = cfg["agents"], {}
            mem = UsageMemory(home)
            from . import probe as _pr
            self.paused = {acct: float(rec["until"]) for acct, rec in
                           mem.active(prune=False, keep_expired=_pr.enabled(cfg)).items()}
            from .runner import agent_ready
            self.ready = agent_ready

        def is_paused(self, n):
            acct = account_of(n, self.agents[n])
            return acct in self.paused
    from .ui import quiet_scope
    room = make_room(cfg, home, notes) if make_room else _Probe()
    with quiet_scope(args.json):
        lines = run_doctor(room, raw_cfg=raw, probe_versions=not args.no_probe)
        if args.project:
            for ln in project_checks(Path(args.project), cfg):
                lines.append(ln)
                say(ln)
    if args.json:
        print(json.dumps({"home": str(home), "lines": lines}, indent=1))
    return 0
