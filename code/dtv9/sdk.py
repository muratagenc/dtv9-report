"""Python SDK for other bots on this machine (tradebot2/3, job_seeker_v2, gradeassist, bounty_hunter, ...).

    from dtv9.sdk import debate, vote, cross_check, run_debate, DebateResult

Parameter names follow claude_cli.team (debate(question, members, *, context, judge, rounds, cwd, min_voices, seat);
vote(question, choices, members, ...); cross_check(question, answer, *, checkers, need, ...)), so code written for
team.py reads the same. Differences (decisions.md D3-17): members are dtv9 TEAM members (config.json `agents`),
not claude_cli voice names; every call returns a DebateResult (use .to_dict() for a plain dict); calls are QUIET by
default (nothing printed; safe for bots that print JSON) and never ask a human anything; a read-only call does NOT
take the project lock (lock_project defaults to `build`), so it never queues behind a running build.
`seat` is accepted for call-site parity; dtv9 always runs Claude with seat "debate-team" (no new seat names).

Tests pass `caller=` and `ready=` (fake members). Real calls use the real member runner.
"""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Callable, Sequence

from .api import DebateResult, Options, execute, result_from
from .quality import member_scores, vote_weight, weighted_choice_tally
from .runner import account_of
from .ui import quiet_scope

__all__ = ["DebateResult", "Options", "run_debate", "debate", "vote", "cross_check", "open_room"]

VOTE_RE = re.compile(r"(?im)^[ \t>*_`-]*VOTE:\s*\**\s*(.+?)\s*\**\s*$")


def _config(home, cfg_overrides: dict | None, cfg: dict | None):
    from .config import home_dir, load_config
    h = home_dir(str(home) if home else None)
    if cfg is None:
        cfg, _ = load_config(h)
    cfg = copy.deepcopy(cfg)
    cfg.update(copy.deepcopy(cfg_overrides or {}))
    return h, cfg


def _restrict(cfg: dict, members: Sequence[str] | None, off: Sequence[str] = ()) -> list[str]:
    """Only `members` are at the table this call (config file unchanged). Returns unknown names."""
    unknown = [m for m in (members or []) if m not in cfg["agents"]] + [m for m in off if m not in cfg["agents"]]
    for n, a in cfg["agents"].items():
        if (members and n not in members) or n in off:
            a["enabled"] = False
        elif members and n in members:
            a["enabled"] = True
    if members and cfg.get("leader") not in members:
        backups = [b for b in cfg.get("leader_backups", []) if b in members]
        cfg["leader"] = backups[0] if backups else None
    return unknown


def open_room(*, project=None, home=None, cfg: dict | None = None, cfg_overrides: dict | None = None,
              members: Sequence[str] | None = None, off: Sequence[str] = (), lock_project: bool = False,
              caller: Callable | None = None, ready: Callable | None = None, **room_kw):
    """A Room for custom flows (advanced). Non-interactive; the caller must close() it."""
    from .room import Room
    h, c = _config(home, cfg_overrides, cfg)
    _restrict(c, members, off)
    return Room(c, Path(project).expanduser() if project else None, h, caller=caller, ready=ready,
                interactive=False, lock_project=lock_project, **room_kw)


def run_debate(question: str, *, project=None, cwd=None, context: str | None = None,
               members: Sequence[str] | None = None, off: Sequence[str] = (), rounds: int = 1,
               consensus: bool = False, build: bool = False, verify: bool = False, verify_strict: bool = False,
               max_fix_loops: int = 0, allow_test_edits: bool = False, test_cmd: str | None = None,
               pretest: str | None = None, fact_check: bool | None = None, effort: str = "full",
               preflight_strict: bool = False, quality_weights: bool = False, notify: bool = False,
               parallel_critics: bool = False, early_stop: bool = False,
               parallel: bool = False, as_name: str | None = None, wait_on_limit: bool = False, home=None,
               quiet: bool = True, lock_project: bool | None = None, caller: Callable | None = None,
               ready: Callable | None = None, cfg: dict | None = None, cfg_overrides: dict | None = None,
               min_voices: int | None = None, judge: str | None = None, room_kw: dict | None = None) -> DebateResult:
    """The full one-shot flow (same engine as `dtv9 --ask`). `cwd` is an alias of `project`; `context` is put
    before the question. Never raises for member failures: they show up in the result (exit_code 1/2)."""
    project = project or cwd
    lock = bool(build) if lock_project is None else lock_project
    text = f"{context}\n\n{question}" if context else question
    with quiet_scope(quiet):
        h, c = _config(home, cfg_overrides, cfg)
        unknown = _restrict(c, members, off)
        if parallel:
            c["mode"] = "parallel"
        if wait_on_limit:
            c["wait_on_limit"] = True
        if judge and judge in c["agents"]:
            c["moderator"] = judge
        from .room import Room
        try:
            room = Room(c, Path(project).expanduser() if project else None, h, caller=caller, ready=ready,
                        interactive=False, lock_project=lock, **(room_kw or {}))
        except RuntimeError as e:
            return DebateResult(ok=False, exit_code=2, error=str(e))
        try:
            active = room.active()
            need = max(1, min_voices or 1)
            if len(active) < need:
                why = f"only {len(active)} member(s) ready ({', '.join(active) or 'none'}); need {need}"
                if unknown:
                    why += f"; unknown member name(s): {', '.join(unknown)}"
                room.log("system", "system", why)
                return result_from(room, 2, error=why)
            opts = Options(rounds=max(1, rounds), consensus=consensus, build=build, verify=verify,
                           verify_strict=verify_strict, max_fix_loops=max(0, max_fix_loops),
                           allow_test_edits=allow_test_edits, test=test_cmd, as_name=as_name or "",
                           pretest=pretest, fact_check=fact_check, effort=effort,
                           preflight_strict=preflight_strict, quality_weights=quality_weights, notify=notify,
                           parallel_critics=parallel_critics, early_stop=early_stop)
            return execute(room, opts, text)
        finally:
            room.close()


def debate(question: str, members: Sequence[str] | None = None, *, context: str | None = None,
           judge: str | None = None, rounds: int = 2, cwd=None, min_voices: int | None = None,
           seat: str = "debate-team", consensus: bool = True, quiet: bool = True, lock_project: bool = False,
           **kw) -> DebateResult:
    """team.py-style debate: `rounds` rounds, then the judge's (moderator's) consensus. Read-only."""
    return run_debate(question, members=members, context=context, judge=judge, rounds=rounds, cwd=cwd,
                      min_voices=min_voices, consensus=consensus, quiet=quiet, lock_project=lock_project, **kw)


def _read_only_round(prompt: str, members, cwd, quiet, lock_project, kw) -> tuple[DebateResult, list[dict]]:
    """One parallel, read-only round in which every member answers independently."""
    over = dict(kw.pop("cfg_overrides", None) or {})
    over.update({"mode": "parallel", "hands_on": False, "blind_first": False})
    res = run_debate(prompt, members=members, cwd=cwd, rounds=1, quiet=quiet, lock_project=lock_project,
                     cfg_overrides=over, **kw)
    replies = [e for e in res.entries if e.get("kind") == "msg" and not e.get("human")
               and e.get("speaker") not in ("system",)]
    return res, replies


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def vote(question: str, choices: Sequence[str], members: Sequence[str] | None = None, *,
         context: str | None = None, cwd=None, min_voices: int | None = None, seat: str = "debate-team",
         quiet: bool = True, lock_project: bool = False, **kw) -> DebateResult:
    """Each member picks one choice independently (parallel, read-only). votes = {member: choice or None},
    tally = {choice: n}, winner = the choice with most votes (None on a tie or when nobody voted)."""
    choices = list(choices)
    prompt = ((f"{context}\n\n" if context else "") + f"VOTE. Question: {question}\nChoices: "
              + "; ".join(choices) + "\nGive your reasoning briefly, then END with exactly one line:\n"
              "VOTE: <one of the choices, written exactly as above>")
    res, replies = _read_only_round(prompt, members, cwd, quiet, lock_project, {**kw, "min_voices": min_voices})
    by_norm = {_norm(ch): ch for ch in choices}
    votes: dict[str, str | None] = {}
    for e in replies:
        found = VOTE_RE.findall(e.get("text") or "")
        votes[e["speaker"]] = by_norm.get(_norm(found[-1])) if found else None
    tally = {ch: sum(v == ch for v in votes.values()) for ch in choices}
    top = max(tally.values()) if tally else 0
    leaders = [ch for ch, n in tally.items() if n == top and n > 0]
    res.votes, res.tally = votes, tally
    res.winner = leaders[0] if len(leaders) == 1 else None
    if _quality_weights_on(kw):
        weights, wtally = _weighted_vote(votes, choices, kw, members=members)
        res.vote_weights = weights
        res.weighted_tally = wtally
        wtop = max(wtally.values()) if wtally else 0.0
        wleaders = [ch for ch, n in wtally.items() if n == wtop and n > 0]
        res.winner = wleaders[0] if len(wleaders) == 1 else None
    return res


def _quality_weights_on(kw: dict) -> bool:
    if kw.get("quality_weights"):
        return True
    cfg = kw.get("cfg")
    if isinstance(cfg, dict) and cfg.get("quality_weights"):
        return True
    over = kw.get("cfg_overrides") or {}
    return bool(isinstance(over, dict) and over.get("quality_weights"))


def _vote_leader(cfg: dict | None, agents: dict, members: Sequence[str] | None) -> str | None:
    """Same leader `run_debate` / `Room.leader()` would use: configured leader if at the table,
    else the first non-local backup. Local models never lead."""
    lead = (cfg or {}).get("leader")
    backups = [b for b in ((cfg or {}).get("leader_backups") or []) if b != lead]
    if members:
        pool = set(members)
    else:
        pool = {n for n, a in agents.items() if a.get("enabled", True)}
    for n in ([lead] if lead else []) + backups:
        if n not in pool:
            continue
        a = agents.get(n) or {}
        if a and account_of(n, a) == "local":
            continue
        return n
    return None


def _weighted_vote(votes: dict[str, str | None], choices: list[str], kw: dict,
                   members: Sequence[str] | None = None
                   ) -> tuple[dict[str, float], dict[str, float]]:
    """b6: claim-grade weights. Integer `tally` stays the unweighted count."""
    from .config import home_dir, load_config
    home = home_dir(str(kw["home"]) if kw.get("home") else None)
    cfg = kw.get("cfg")
    if cfg is None:
        cfg, _ = load_config(home)
    agents = (cfg or {}).get("agents") or {}
    scores = member_scores(home)
    lead = _vote_leader(cfg, agents, members)
    lead_w = vote_weight(lead, scores, is_local=False) if lead else 1.0
    weights = {}
    for name in votes:
        a = agents.get(name) or {}
        local = account_of(name, a) == "local" if a else False
        weights[name] = vote_weight(name, scores, is_local=local, leader_weight=lead_w)
    return weights, weighted_choice_tally(votes, choices, weights)


def cross_check(question: str, answer: str, *, checkers: Sequence[str] | None = None,
                members: Sequence[str] | None = None, need: int = 1, context: str | None = None, cwd=None,
                strict: bool = False, seat: str = "debate-team", quiet: bool = True, lock_project: bool = False,
                **kw) -> DebateResult:
    """Members check an answer independently (parallel, read-only), each ending with VERDICT: PASS|FAIL.
    ok = at least `need` PASS verdicts and no FAIL (strict: every checker must give PASS). `checkers` is an
    alias of `members`. votes = {member: PASS|FAIL|None}."""
    from .verify import parse_verdict
    prompt = ((f"{context}\n\n" if context else "") + f"CROSS-CHECK. Question: {question}\n\nProposed answer:\n"
              f"{answer}\n\nCheck it critically (facts, maths, code, sources). List any blocking problem, then END "
              "with exactly one line: VERDICT: PASS (no blocking problem) or VERDICT: FAIL (with the main reason).")
    res, replies = _read_only_round(prompt, checkers or members, cwd, quiet, lock_project, kw)
    verdicts = {e["speaker"]: parse_verdict(e.get("text")) for e in replies}
    passes = sum(v == "PASS" for v in verdicts.values())
    fails = sum(v == "FAIL" for v in verdicts.values())
    ok = passes >= max(1, need) and fails == 0 and (not strict or passes == len(verdicts))
    res.votes = verdicts
    res.tally = {"PASS": passes, "FAIL": fails, "none": len(verdicts) - passes - fails}
    res.verdict = "PASS" if ok else "FAIL"
    if res.exit_code == 0 and not ok:
        res.ok = False
        res.exit_code = 1
    return res
