"""b0.1: live probe of a paused account.

A pause comes from a stored reset time, but the human may fix the account earlier (new plan, top-up, re-login).
So a paused account gets ONE tiny real call per interval (and always once after the stored time has passed); the
model's own answer decides, not the clock.

Generic: the probe goes through the same caller every member uses (cli / api / local / voice). No vendor names.
Account level, not member level: one member of the account is the vehicle; the cap and interval count per account.
"""
from __future__ import annotations

import datetime as dt
import time
from pathlib import Path
from typing import Callable

from . import quality
from .limits import SHORT_REPLY, is_auth_error, is_limit_error, is_permanent_error, parse_limit_reset
from .runner import account_of, call_probe, call_timeout

DEFAULTS = {"probe_paused": True, "probe_interval": 600, "probe_cap": 6, "probe_max_tokens": 16, "probe_timeout": 30,
            "probe_prompt": "Reply with the single word OK."}


def _cfg(cfg: dict, key: str):
    v = cfg.get(key)
    return DEFAULTS[key] if v is None else v


def enabled(cfg: dict) -> bool:
    return bool(_cfg(cfg, "probe_paused")) and int(_cfg(cfg, "probe_cap")) > 0


def probeable(a: dict) -> bool:
    """A CLI member (debate_cmd) can be probed only with a tool-free probe_cmd (b0.1 ruling 8, fail closed); other
    kinds (API, voice) always can. Release review 2026-12-29: an account with no probeable member was never
    released by a probe; is_paused now lets the clock release it (as in dtv7)."""
    return not a.get("debate_cmd") or bool(a.get("probe_cmd"))


def _is_error_reply(text: str) -> bool:
    """the owner 2026-12-28: a limit / login error printed with exit 0 starts the reply (e.g. a long 401 page); a healthy
    answer that only mentions "rate limit" further down is an answer. So only the head of a long reply is checked."""
    t = text.strip()
    head = t[:SHORT_REPLY]
    return is_limit_error(head) or is_auth_error(head) or (len(t) < SHORT_REPLY and is_permanent_error(t))


class Prober:
    """Holds the per-run interval timestamps and probe counts (memory only: the cap is per run)."""

    def __init__(self, cfg: dict, caller: Callable, usage, home: Path, *, agents: dict | None = None,
                 now: Callable[[], float] = time.time):
        self.cfg, self.caller, self.usage, self.home = cfg, caller, usage, Path(home)
        self.agents = agents if agents is not None else cfg["agents"]
        self.now = now
        self.cwd: Callable[[], Path] = Path.cwd          # the room points this at its project folder
        self.last: dict[str, float] = {}
        self.count: dict[str, int] = {}
        self.bad: dict[str, set[str]] = {}               # account -> vehicles that errored (rotate to the next member)
        self.post: dict[str, float] = {}                 # account -> stored reset time already probed after it passed

    def exhausted(self, acct: str) -> bool:
        return self.count.get(acct, 0) >= int(_cfg(self.cfg, "probe_cap"))

    def can_probe(self, acct: str) -> bool:
        """True when at least one enabled member of the account can make a tool-free probe call."""
        return any(account_of(n, a) == acct and a.get("enabled") and probeable(a) for n, a in self.agents.items())

    def vehicle(self, acct: str, skip: set[str] = frozenset(), prefer: str | None = None) -> str | None:
        """The member that makes the call: the one that caused the pause (paused_by) if still usable, else the
        account's first enabled member."""
        names = [n for n, a in self.agents.items()
                 if account_of(n, a) == acct and n not in skip and a.get("enabled") and probeable(a)]
        if prefer in names:
            return prefer
        return names[0] if names else None

    def due(self, acct: str, until: float | None, force: bool) -> str | None:
        """None = probe now; otherwise the reason it is skipped."""
        if force:
            return None
        cur = self.now()
        if self.exhausted(acct):
            # ruling 2: cap spent -> stays paused; exactly one extra probe per stored reset time once it has passed
            if until is not None and cur >= until and self.post.get(acct) != until:
                return None
            return "cap"
        last = self.last.get(acct)
        if last is None:
            return None
        if until is not None and last < until <= cur:
            return None                                   # the stored time has passed since the last probe
        if cur - last >= float(_cfg(self.cfg, "probe_interval")):
            return None
        return "interval"

    def probe(self, acct: str, *, until: float | None = None, force: bool = False,
              skip: set[str] = frozenset(), prefer: str | None = None) -> dict:
        """One probe. Never raises. Returns {account, member, outcome: ok|limit|permanent|error|skipped, reason, until}.
        Clears or moves the stored pause in UsageMemory; the caller updates its own in-memory state."""
        res = {"account": acct, "member": None, "outcome": "skipped", "reason": "", "until": until}
        why = self.due(acct, until, force)
        member = self.vehicle(acct, set(skip) | self.bad.get(acct, set()), prefer)
        if why:                                          # refused (interval / cap): report that, touch nothing
            res.update(member=member, reason=why)
            return res
        if member is None and self.bad.get(acct):
            self.bad.pop(acct)                           # every member erred once: start the rotation again
            member = self.vehicle(acct, skip, prefer)    # (only when a probe really runs, so a refusal keeps it)
        if member is None:
            res["reason"] = "no member"
            return res
        res["member"] = member
        self.last[acct] = self.now()
        if until is not None and self.now() >= until:
            self.post[acct] = until
        self.count[acct] = self.count.get(acct, 0) + 1
        t0 = time.time()
        text, err = "", ""
        tok = call_timeout.set(float(_cfg(self.cfg, "probe_timeout")))
        ptok = call_probe.set({"max_out": int(_cfg(self.cfg, "probe_max_tokens"))})
        try:
            text = self.caller(member, str(_cfg(self.cfg, "probe_prompt")), system="", can_write=False,
                               cwd=self.cwd())
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}" if not str(e) else str(e)
        finally:
            call_timeout.reset(tok)
            call_probe.reset(ptok)
        if not err:
            if not (text or "").strip():
                err = "empty reply"
            elif _is_error_reply(text):
                err = text.strip()          # a CLI that prints "401 unauthorized" / a limit with exit 0 is no answer
        if not err:
            res.update(outcome="ok", reason="answered")
        elif is_limit_error(err) and not is_auth_error(err):
            reset = parse_limit_reset(err, now=dt.datetime.fromtimestamp(self.now()), cooldown_seconds=self.cfg.get("limit_cooldown", 1800))
            new = reset.ts
            # No parseable time (cooldown fallback) must never shorten a pause that is still running.
            if reset.source == "cooldown" and until is not None and until > self.now():
                new = until
            res.update(outcome="limit", reason=err[:200], until=new)
            if self.usage is not None:
                self.usage.mark_out(acct, new, reason=err[:200], source=reset.source, force=True,
                                    paused_by=member)
        elif is_auth_error(err) or is_permanent_error(err):   # 401 / revoked token: pause kept, counts toward the cap, never
            res.update(outcome="permanent", reason=err[:200])   # benched (a re-login is picked up by a later probe)
            self.bad.setdefault(acct, set()).add(member)
        else:
            res.update(outcome="error", reason=err[:200])
            self.bad.setdefault(acct, set()).add(member)
        take = getattr(self.caller, "take_usage", None)
        info = take() if callable(take) else None          # always drain: a stale envelope must not leak to a real turn
        claude = bool(info and info.get("claude"))
        try:
            quality.record_call(self.home, member=member,
                                prompt_bytes=len(str(_cfg(self.cfg, "probe_prompt")).encode()),
                                output_bytes=len((text or "").encode()), ok=res["outcome"] == "ok", mode="probe",
                                claude=claude, usage=(info or {}).get("usage") if claude else None,
                                secs=time.time() - t0,
                                kind="probe_ok" if res["outcome"] == "ok" else "probe_fail")
        except OSError:
            pass
        if res["outcome"] == "ok":
            self.bad.pop(acct, None)
            if self.usage is not None:
                self.usage.clear(acct)
        return res
