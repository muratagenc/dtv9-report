"""Persistent usage-limit memory across steps AND across runs (v4 improvement #1).

Why: in v3, `claude_cli`'s `All Claude accounts are out of usage ... resets 1:12am (Dec 17)` didn't match
LIMIT_FAIL_RE, and even when paused in memory, a new run forgot the pause and retried out-of-usage accounts
at every step (debate, consensus, build, verify).

Now:
  * Active account cooldowns live in `<DTV9_HOME>/accounts_out.json` (mode 0600, atomic write, never touching
    v1/dtv2/dtv3 or claude_cli state).
  * When a Room starts, it loads unexpired cooldowns from `accounts_out.json` AND optionally peeks at
    `claude_cli`'s own account limits (read-only) so an already-exhausted Claude pool is skipped immediately
    without spawning a failing CLI call.
  * Every limit hit persists the reset timestamp until it expires (and clears it automatically once past).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from .config import atomic_write
from .limits import parse_limit_reset
from .runner import optional

FILENAME = "accounts_out.json"


def probe_claude_cli_limit(now: float | None = None) -> tuple[float, str] | None:
    """Read-only peek at claude_cli's account pool: returns (earliest_reset_ts, reason) ONLY when accounts exist
    and EVERY account is currently out of usage. Returns None if any account is ready or claude_cli is absent."""
    cc = optional("claude_cli")
    if cc is None or not hasattr(cc, "accounts"):
        return None
    try:
        accts = cc.accounts()
        if not accts:
            return None
        # Prefer the public _pick_account dry check when present; fall back to _limits()
        if hasattr(cc, "_pick_account") and hasattr(cc, "ClaudeLimitError"):
            try:
                cc._pick_account()
                return None
            except cc.ClaudeLimitError as e:
                msg = str(e)
                now_dt = dt.datetime.fromtimestamp(now) if now is not None else None
                reset = parse_limit_reset(msg, now=now_dt)
                return reset.ts, msg[:240]
        if hasattr(cc, "_limits") and hasattr(cc, "_parse_iso"):
            cur = dt.datetime.fromtimestamp(now) if now is not None else dt.datetime.now()
            lim = cc._limits() or {}
            backs = []
            for a in accts:
                info = lim.get(a.name, {})
                until = cc._parse_iso(info.get("until"))
                if until is None or until <= cur:
                    return None
                backs.append((until.timestamp(), a.name, info.get("why", "")))
            if backs:
                ts, name, why = min(backs)
                return ts, f"All Claude accounts out of usage (first back: {name}; {why[:120]})"
    except Exception:  # noqa: BLE001
        return None
    return None


class UsageMemory:
    """Thread-safe persistent store of account -> {until, reason, source, recorded_at}."""

    def __init__(self, home: Path, *, now: Callable[[], float] = time.time,
                 claude_probe: Callable[[float | None], tuple[float, str] | None] | None = None):
        self.home = Path(home)
        self.path = self.home / FILENAME
        self.now = now
        self._claude_probe = claude_probe
        self._lock = threading.RLock()

    def _read_raw(self) -> dict[str, dict]:
        try:
            data = json.loads(self.path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write_raw(self, data: dict[str, dict]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write(self.path, json.dumps(data, indent=2, sort_keys=True))
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass

    def active(self, *, prune: bool = True, keep_expired: bool = False) -> dict[str, dict]:
        """Unexpired cooldowns (keep_expired: also rows whose time has passed - they wait for a live probe, b0.1): {account: {until, reason, source, recorded_at}}."""
        with self._lock:
            raw = self._read_raw()
            cur = self.now()
            live = {}
            dirty = False
            for acct, rec in raw.items():
                if not isinstance(rec, dict):
                    dirty = True
                    continue
                try:
                    until = float(rec.get("until", 0))
                except (TypeError, ValueError):
                    dirty = True
                    continue
                if until > cur or keep_expired:
                    live[acct] = rec
                else:
                    dirty = True
            if prune and dirty and self.path.exists():
                try:
                    self._write_raw(live)
                except OSError:
                    pass
            return live

    def out_until(self, account: str) -> float | None:
        rec = self.active(prune=False).get(account)
        return float(rec["until"]) if rec else None

    def mark_out(self, account: str, until: float, *, reason: str = "", source: str = "",
                 force: bool = False, paused_by: str = "") -> dict:
        with self._lock:
            cur = self.now()
            data = self.active(prune=False, keep_expired=True)
            prev = data.get(account)
            if prev and not force and float(prev.get("until", 0)) >= until:
                return prev
            rec = {
                "until": float(until),
                "until_iso": dt.datetime.fromtimestamp(until).isoformat(timespec="seconds"),
                "reason": (reason or "")[:240],
                "source": source or "limit",
                "recorded_at": dt.datetime.fromtimestamp(cur).isoformat(timespec="seconds"),
            }
            by = paused_by or (prev or {}).get("paused_by")      # ruling 5: the member that caused the pause
            if by:
                rec["paused_by"] = str(by)
            data[account] = rec
            try:
                self._write_raw(data)
            except OSError:
                pass
            return rec

    def clear(self, account: str | None = None) -> list[str]:
        """Forget one account's cooldown (or all accounts when account is None). Returns cleared account names."""
        with self._lock:
            data = self._read_raw()
            if account is None:
                cleared = sorted(data)
                if data or self.path.exists():
                    try:
                        self._write_raw({})
                    except OSError:
                        pass
                return cleared
            if account in data:
                del data[account]
                try:
                    self._write_raw(data)
                except OSError:
                    pass
                return [account]
            return []

    def seed_paused(self, agents: dict, account_fn: Callable[[str, dict], str],
                    *, check_claude_cli: bool = True, keep_expired: bool = False,
                    prune: bool = True) -> dict[str, float]:
        """Return {account: until_ts} for all currently out-of-usage accounts relevant to `agents`."""
        paused: dict[str, float] = {acct: float(rec["until"]) for acct, rec in self.active(keep_expired=keep_expired, prune=prune).items()}
        if check_claude_cli:
            claude_accts = {
                account_fn(n, a)
                for n, a in (agents or {}).items()
                if a.get("enabled") and (
                    account_fn(n, a) == "claude"
                    or (
                        a.get("type") == "cli"
                        and Path((a.get("debate_cmd") or a.get("build_cmd") or [""])[0]).name == "claude"
                    )
                )
            }
            if claude_accts:
                probe = self._claude_probe or probe_claude_cli_limit
                hit = probe(self.now())
                if hit and hit[0] > self.now():
                    ts, why = hit
                    for acct in sorted(claude_accts):
                        if paused.get(acct, 0.0) < ts:
                            paused[acct] = ts
                            self.mark_out(acct, ts, reason=why, source="claude_cli")
        return paused


def usage_main(argv: list[str]) -> int:
    """`dtv9 usage [--home DIR] [--json] [clear [account]]`: inspect or clear remembered usage limits."""
    import argparse
    from .config import home_dir

    ap = argparse.ArgumentParser(prog="dtv9 usage", description="show or clear remembered usage-limit pauses")
    ap.add_argument("action", nargs="?", choices=("show", "clear", "probe"), default="show")
    ap.add_argument("account", nargs="?", help="account name to clear/probe (omit: clear all / probe the paused ones)")
    ap.add_argument("--all", action="store_true", help="probe: every account in the config, paused or not")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    mem = UsageMemory(home_dir(args.home))
    if args.action == "probe":
        return _probe_main(args, mem)
    if args.action == "clear":
        cleared = mem.clear(args.account)
        if args.json:
            print(json.dumps({"cleared": cleared}, indent=1))
        elif cleared:
            print("Cleared usage-limit pauses for: " + ", ".join(cleared))
        else:
            print("No matching usage-limit pauses to clear.")
        return 0
    live = mem.active(prune=False, keep_expired=True)
    if args.json:
        print(json.dumps({"paused": live}, indent=1))
        return 0
    if not live:
        print("No accounts are currently remembered as out of usage.")
        return 0
    print("Remembered out-of-usage accounts:")
    for acct, rec in sorted(live.items()):
        until = dt.datetime.fromtimestamp(float(rec["until"])).strftime("%Y-%m-%d %H:%M")
        print(f"  - {acct:<14} until {until}{' [expired, awaiting probe]' if float(rec['until']) <= __import__('time').time() else ''}  ({rec.get('source', 'limit')})  {rec.get('reason', '')[:100]}")
    return 0


def _probe_main(args, mem: UsageMemory) -> int:
    """`dtv9 usage probe [account|--all]`: one live call per account, by hand (ignores interval and cap)."""
    from .config import home_dir, load_config
    from .probe import Prober
    from .runner import Runner, account_of

    home = home_dir(args.home)
    cfg, _ = load_config(home)
    known = sorted({account_of(n, a) for n, a in cfg["agents"].items() if a.get("enabled")})
    if args.all:
        accts = known
    elif args.account:
        accts = [args.account]
    else:
        accts = sorted(mem.active(keep_expired=True))
    if args.account and args.account not in set(known):
        print(f"No such account: {args.account} (accounts: {', '.join(known)})")
        return 2
    if not accts:
        print("Nothing is paused; use `dtv9 usage probe --all` or name an account.")
        return 0
    prober = Prober(cfg, Runner(cfg), mem, home)
    recs = mem.active(prune=False, keep_expired=True)
    rows = [prober.probe(a, until=(recs.get(a) or {}).get("until"), force=True,
                         prefer=(recs.get(a) or {}).get("paused_by")) for a in accts]
    if args.json:
        print(json.dumps({"probes": rows}, indent=1))
    else:
        for r in rows:
            print(f"  {r['account']:<14} {r['outcome']:<8} via {r['member']}  {r['reason'][:100]}")
    return 0 if all(r["outcome"] == "ok" for r in rows) else 1
