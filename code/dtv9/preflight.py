"""Preflight readiness check before starting a debate (v4 improvement #2).

Why: when all Claude accounts were out of usage, v3 still started the debate and only discovered halfway
through that nobody could lead, build, or review. Preflight checks every required capability up front:
  * who is ready vs paused/out-of-usage (and when the earliest paused account comes back);
  * whether a leader (primary or backup) is available;
  * when `--build` is requested, whether a hands-on builder is available;
  * when `--verify` / `--verify-strict` is requested, whether a reviewer distinct from the builder is available.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import time
from dataclasses import dataclass, field


@dataclass
class PreflightReport:
    ok: bool
    ready_members: list[str] = field(default_factory=list)
    paused_members: dict[str, str] = field(default_factory=dict)       # member -> HH:MM (or YYYY-MM-DD HH:MM)
    paused_accounts: dict[str, float] = field(default_factory=dict)    # account -> epoch_ts
    leader: str | None = None
    primary_leader: str | None = None
    builder: str | None = None
    reviewers: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    blocking: list[str] = field(default_factory=list)
    earliest_reset_ts: float | None = None
    required_missing: list[str] = field(default_factory=list)          # dtv9: the owner's required members not online

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d["earliest_reset_iso"] = (
            dt.datetime.fromtimestamp(self.earliest_reset_ts).isoformat(timespec="seconds")
            if self.earliest_reset_ts else None
        )
        return d


def _fmt_until(ts: float, now: float) -> str:
    t = dt.datetime.fromtimestamp(ts)
    cur = dt.datetime.fromtimestamp(now)
    return t.strftime("%H:%M") if t.date() == cur.date() else t.strftime("%b %d %H:%M")


def check_preflight(room, opts=None, *, now: float | None = None) -> PreflightReport:
    """Inspect `room` + `opts` before Round 1 starts. Pure read-only check; never calls AI models."""
    cur = time.time() if now is None else now
    active = room.active()
    paused_accts: dict[str, float] = {}
    paused_members: dict[str, str] = {}
    for n, a in room.agents.items():
        if not a.get("enabled"):
            continue
        acct = room.account(n)
        until = room.paused.get(acct)
        if until is not None and (until > cur or room.is_paused(n)):
            paused_accts[acct] = until
            paused_members[n] = _fmt_until(until, cur)

    primary = room.cfg.get("leader")
    leader = room.leader()
    need_build = bool(getattr(opts, "build", False))
    need_verify = bool(
        getattr(opts, "verify", False)
        or getattr(opts, "verify_strict", False)
        or room.cfg.get("verify", False)
    )
    need_strict = bool(getattr(opts, "verify_strict", False))

    builder: str | None = None
    if need_build:
        pref = room.cfg.get("builder", "leader")
        if pref == "leader":
            builder = room.leader(need_hands=True)
            if not builder:
                hands = [n for n in active if room.can_build(n)]
                builder = hands[0] if hands else None
        elif pref in active and room.can_build(pref):
            builder = pref
        else:
            hands = [n for n in active if room.can_build(n)]
            builder = hands[0] if hands else None

    reviewers = [n for n in active if n != builder and not room.agents[n].get("background")]
    warnings: list[str] = []
    blocking: list[str] = []

    earliest = min(paused_accts.values()) if paused_accts else None
    until_hint = f" until {_fmt_until(earliest, cur)}" if earliest else ""

    if paused_accts:
        parts = [f"{acct} until {_fmt_until(ts, cur)}" for acct, ts in sorted(paused_accts.items())]
        warnings.append("Out of usage (skipped): " + ", ".join(parts) + ".")

    if not active:
        blocking.append(f"No members are ready{until_hint}.")
    else:
        if primary and not leader:
            warnings.append(f"No leader or backup leader can work{until_hint}: rounds will be talk-only.")
            if need_build and not builder:
                blocking.append(f"No builder can work{until_hint}.")
        elif primary and leader and leader != primary:
            warnings.append(f"Primary leader {primary} is unavailable{until_hint}; {leader} will act as leader.")

        if need_build and not builder:
            msg = f"No hands-on builder can work{until_hint}."
            if msg not in blocking:
                blocking.append(msg)

        if need_build and need_verify and not reviewers:
            msg = f"No independent reviewer (other than builder {builder or '?'}) is available{until_hint}."
            if need_strict:
                blocking.append(msg)
            else:
                warnings.append(msg)

    # dtv9 (the owner 2026-12-26): Grok, Claude and Gemini with all their submodels must be online for ANY debate.
    required = list(room.cfg.get("required_members") or [])
    missing = [m for m in required if m not in active]
    if missing:
        why = []
        for m in missing:
            if m not in room.agents:
                why.append(f"{m} (not in the team)")
            elif m in paused_members:
                why.append(f"{m} (out of usage until {paused_members[m]})")
            else:
                why.append(f"{m} (not ready)")
        blocking.append("Required members not online, no debate: " + ", ".join(why) + ".")

    ok = len(blocking) == 0
    return PreflightReport(
        ok=ok,
        ready_members=active,
        paused_members=paused_members,
        paused_accounts=paused_accts,
        leader=leader,
        primary_leader=primary,
        builder=builder,
        reviewers=reviewers,
        warnings=warnings,
        blocking=blocking,
        required_missing=missing,
        earliest_reset_ts=earliest,
    )


def format_preflight(rep: PreflightReport) -> str:
    lines = []
    for b in rep.blocking:
        lines.append(f"Preflight block: {b}")
    for w in rep.warnings:
        lines.append(f"Preflight warning: {w}")
    return "\n".join(lines)
