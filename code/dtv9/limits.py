"""What kind of failure is this? Usage limit, dropped link, permanent error (401, missing program), or other.
And when does a usage limit reset?

Pure functions: no sleeping, no config, no I/O (except the optional sharedlib.net check).

v3 fixes (decisions.md D3-03, D3-04):
  * TIME ZONES. v2 read every reset time as local time and ignored the zone (v2 limits.py:109/140/144/149/156).
    Every real limit line in the v1 logs (130 lines, 13 files) is `resets <time> (America/New_York)`; it only
    worked because this machine runs on New York time. Now every parse branch reads the zone right after the
    match (_zone_after): a bracketed IANA name via zoneinfo first, then `Z` / `±HH:MM`, then a small table of
    abbreviations, else local time. `now` is converted INTO that zone before hour/minute are replaced (a UTC
    host at 04:00Z on Dec 17 is still Dec 16 in New York).
  * DST. In the spring-forward gap (2:30am that doesn't exist) fold=0 is used (the pre-switch offset, 07:30Z on
    2026-03-08). In the fall-back repeated hour, if the first 1:30am already passed, the SECOND 1:30am (fold=1)
    is used before adding a day: a 45-minute wait instead of v2's 24h45m. fold=1 is only tried when the time is
    actually ambiguous (fold=0 and fold=1 give different instants), so ordinary times are never shifted.
  * ISO_RE now accepts optional seconds (v2 :87 stopped at HH:MM, so `T15:00:00Z` lost its zone).
  * PERMANENT_RE no longer contains `no such file or directory`: any missing-FILE error (a member mentioning a
    file it couldn't open) benched a whole shared account for the session. A missing PROGRAM is still caught by
    `could not run ` (the runner's own wrapper, runner.py) and `command not found`.
"""
from __future__ import annotations

import datetime as dt
import re
from dataclasses import dataclass

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover  (Python < 3.9)
    ZoneInfo, ZoneInfoNotFoundError = None, Exception

MARGIN = 60          # seconds added once to clock/date resets (clocks differ; resets are not to the second)

LIMIT_FAIL_RE = re.compile(
    r"hit (?:your|its|the)\b.*?limit|(?:spend|usage|rate) limit|rate_limit_exceeded|out of usage|ClaudeLimitError"
    r"|quota|resource_exhausted|insufficient_quota|quota_exceeded|too many requests|\bHTTP 429\b|\bHTTP 402\b"
    r"|payment required|in_flight_budget_exhausted|out of credits", re.I | re.S)
LIMIT_REPLY_RE = re.compile(
    r"^\W*(?:(?:api\s+)?error\b\W*|http\b\W*)?(?:429\b\W*)?"
    r"(?:(?:you['’]?ve|you have) hit your\b|.*?out of usage\b|.*?hit its limit\b"
    r"|(?:monthly\s+)?(?:usage|spend|rate) limit (?:reached|exceeded|hit)\b"
    r"|rate_limit_exceeded|quota[_ ]exceeded|resource_exhausted|insufficient_quota|too many requests)", re.I)
SHORT_REPLY = 400
LIMIT_WORDS = re.compile(r"(?i)usage limit|rate limit|rate_limit_exceeded|limit reached|out of usage|hit its limit|ClaudeLimitError|quota|out of credits|spend limit|429")
SLOW_LINK_RE = re.compile(r"(?i)timed out|connection (reset|refused|aborted|closed)|network|temporarily unavailable|"
                          r"name resolution|EOF occurred|empty reply|\b50[234]\b")
PERMANENT_RE = re.compile(r"\b401\b|token_revoked|invalid[_ ]api[_ ]key|unauthori[sz]ed|authentication (?:failed|error)"
                          r"|could not run |command not found", re.I)

# Probe-only (b0.1 ruling 6): auth failures, wider than PERMANENT_RE so normal turns keep their behaviour.
AUTH_RE = re.compile(r"\b401\b|token_revoked|invalid[_ ]api[_ ]key|unauthori[sz]ed|authentication (?:failed|error)"
                     r"|not logged in|logged out|login required|please (?:log ?in|sign ?in)|log ?in required", re.I)


def is_auth_error(text: str) -> bool:
    """A failed or missing login. Checked before limit text by the probe: it must never write a new cooldown."""
    return bool(AUTH_RE.search(text or ""))


def is_limit_error(text: str) -> bool:
    return bool(LIMIT_FAIL_RE.search(text or ""))


def slow_link_error(text: str) -> bool:
    """A failure caused by the (Starlink) link, not by the member: worth waiting and retrying."""
    if LIMIT_WORDS.search(text or ""):
        return False
    try:
        from sharedlib.net import network_problem
        if network_problem(text):
            return True
    except Exception:  # noqa: BLE001
        pass
    return bool(SLOW_LINK_RE.search(text or ""))


def is_permanent_error(text: str) -> bool:
    """401 / revoked token / missing program. Never a limit or a dropped link."""
    if is_limit_error(text) or slow_link_error(text):
        return False
    return bool(PERMANENT_RE.search(text or ""))


def check_reply(text: str) -> str:
    if not (text or "").strip():
        raise RuntimeError("returned an empty reply")
    if len(text.strip()) < SHORT_REPLY and LIMIT_REPLY_RE.search(text.strip()):
        raise RuntimeError("limit reached: " + text.strip()[:200])
    return text


@dataclass(frozen=True)
class LimitReset:
    ts: float          # when to try again (epoch seconds), margin already included
    source: str        # clock | date | relative | cooldown
    message: str       # human-readable explanation


_MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun",
                                       "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_LEAD = r"(?:resets?|try again|retry|available again)"
AMPM_RE = re.compile(
    _LEAD + r"\s+(?:at\s+|on\s+)?"
    r"(?:([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?,?\s+(?:(\d{4}),?\s+)?(?:at\s+)?)?"
    r"(\d{1,2})(?::(\d{2}))?\s*([ap]m)\b", re.I)
ISO_RE = re.compile(_LEAD + r"\s+(?:at\s+|on\s+)?(\d{4})-(\d{2})-(\d{2})(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", re.I)
CLOCK24_RE = re.compile(_LEAD + r"\s+(?:at\s+)?(\d{1,2}):(\d{2})(?::\d{2})?\b(?!\s*[ap]m)", re.I)
REL_RE = re.compile(_LEAD + r"\s+(?:in|after)\s+((?:\d+(?:\.\d+)?\s*[a-z]+[\s,]*(?:and\s+)?)+)", re.I)
_UNIT = re.compile(r"(\d+(?:\.\d+)?)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])", re.I)  # not \b: "140h20m6s" (agy) has no breaks; 12-26 fix

# Abbreviations are SYNTHETIC support (no real log line uses them): mapped to IANA zones so DST is right.
ABBREV = {"UTC": "UTC", "GMT": "UTC", "Z": "UTC",
          "EST": "America/New_York", "EDT": "America/New_York", "ET": "America/New_York",
          "CST": "America/Chicago", "CDT": "America/Chicago", "CT": "America/Chicago",
          "MST": "America/Denver", "MDT": "America/Denver", "MT": "America/Denver",
          "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles", "PT": "America/Los_Angeles"}
_ZONE_RE = re.compile(
    r"\s*(?:\(\s*(?P<iana>[A-Za-z_]+(?:/[A-Za-z0-9_+\-]+)+)\s*\)"
    r"|(?P<off>Z\b|[+-]\d{2}:?\d{2}\b)"
    r"|\(?\s*(?P<abbr>UTC|GMT|EST|EDT|CST|CDT|MST|MDT|PST|PDT|ET|CT|MT|PT)\s*\)?(?![A-Za-z]))")


_AFTER_DATE_RE = re.compile(r"\s*\(\s*([a-z]{3})[a-z]*\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,?\s*(\d{4}))?\s*\)", re.I)


def _after_date(src: str, pos: int):
    """Trailing date like `(Dec 17)` or `(Dec 17, 2026)` emitted by claude_cli: `resets 1:12am (Dec 17)`."""
    m = _AFTER_DATE_RE.match(src, pos)
    if not m:
        return None
    mo = _MONTHS.get(m.group(1).lower())
    if not mo:
        return None
    return mo, int(m.group(2)), (int(m.group(3)) if m.group(3) else None), m.end()


def _zone(name: str):
    if ZoneInfo is None:
        return dt.timezone.utc if name == "UTC" else None
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _zone_after(src: str, pos: int):
    """The time zone written right after a matched time, or None (= local time)."""
    m = _ZONE_RE.match(src, pos)
    if not m:
        return None
    if m.group("iana"):
        return _zone(m.group("iana"))
    if m.group("off"):
        off = m.group("off")
        if off == "Z":
            return dt.timezone.utc
        sign = 1 if off[0] == "+" else -1
        digits = off[1:].replace(":", "")
        return dt.timezone(sign * dt.timedelta(hours=int(digits[:2]), minutes=int(digits[2:])))
    return _zone(ABBREV[m.group("abbr").upper()])


def _unit_secs(unit: str) -> int:
    u = unit.lower()
    if u.startswith("min") or u == "m":
        return 60
    if u.startswith("h"):
        return 3600
    if u.startswith("d"):
        return 86400
    return 1


def parse_limit_reset(text: str, *, now: dt.datetime | None = None, cooldown_seconds: float = 1800) -> LimitReset:
    """When a limited account should be tried again. `now` without a zone means local time (as in v2).
    A reset that would already be in the past falls back to the cooldown (never 'unpause right now')."""
    now = now or dt.datetime.now()
    now_ts = now.timestamp()
    src = text or ""
    cooldown = LimitReset(now_ts + cooldown_seconds, "cooldown",
                          f"no usable reset time in the error; waiting the {cooldown_seconds:.0f}s cooldown")

    def local_now(tz) -> dt.datetime:
        return dt.datetime.fromtimestamp(now_ts, tz)        # tz None -> naive local

    def instant(t: dt.datetime) -> float:
        """Epoch for a wall-clock time. In a repeated (fall-back) hour whose first occurrence has passed, the
        second occurrence. In a spring-forward gap, fold=0 (the offset before the switch)."""
        t0, t1 = t.replace(fold=0).timestamp(), t.replace(fold=1).timestamp()
        if t1 > t0 and t0 <= now_ts < t1:
            return t1
        return t0

    def make(y: int, mo: int, d: int, h: int, mi: int, tz, s: int = 0) -> float | None:
        try:
            return instant(dt.datetime(y, mo, d, h, mi, s, tzinfo=tz))
        except ValueError:
            return None

    def at(ts: float | None, source: str, tz) -> LimitReset:
        if ts is None or ts <= now_ts:
            return cooldown
        shown = dt.datetime.fromtimestamp(ts, tz)
        zone = f" {shown.tzname()}" if tz is not None else ""
        return LimitReset(ts + MARGIN, source, f"resets {shown:%Y-%m-%d %H:%M}{zone} (+{MARGIN}s margin)")

    def clock(h: int, mi: int, tz) -> LimitReset:
        today = local_now(tz)
        ts = make(today.year, today.month, today.day, h, mi, tz)
        if ts is None or ts <= now_ts:
            nxt = today.date() + dt.timedelta(days=1)
            ts = make(nxt.year, nxt.month, nxt.day, h, mi, tz)
        return at(ts, "clock", tz)

    def nearest(month: int, day: int, h: int, mi: int, tz) -> float | None:
        """A date without a year: the occurrence (last/this/next year) closest to now."""
        yr, best = local_now(tz).year, None
        for y in (yr - 1, yr, yr + 1):
            ts = make(y, month, day, h, mi, tz)
            if ts is not None and (best is None or abs(ts - now_ts) < abs(best - now_ts)):
                best = ts
        return best

    m = AMPM_RE.search(src)
    if m:
        end = m.end()
        ad = None if m.group(1) else _after_date(src, end)
        if ad:
            end = ad[3]
        tz = _zone_after(src, end)
        h = int(m.group(4)) % 12 + (12 if m.group(6).lower() == "pm" else 0)
        minute = int(m.group(5) or 0)
        if h > 23 or minute > 59:
            return cooldown
        if m.group(1) and m.group(1).lower() in _MONTHS:
            month, day = _MONTHS[m.group(1).lower()], int(m.group(2))
            if m.group(3):
                return at(make(int(m.group(3)), month, day, h, minute, tz), "date", tz)
            return at(nearest(month, day, h, minute, tz), "date", tz)
        if ad:
            month, day, yr, _ = ad
            if yr is not None:
                return at(make(yr, month, day, h, minute, tz), "date", tz)
            return at(nearest(month, day, h, minute, tz), "date", tz)
        return clock(h, minute, tz)
    m = ISO_RE.search(src)
    if m:
        tz = _zone_after(src, m.end())
        return at(make(int(m.group(1)), int(m.group(2)), int(m.group(3)), int(m.group(4) or 0),
                       int(m.group(5) or 0), tz, int(m.group(6) or 0)), "date", tz)
    m = CLOCK24_RE.search(src)
    if m and int(m.group(1)) < 24 and int(m.group(2)) < 60:
        return clock(int(m.group(1)), int(m.group(2)), _zone_after(src, m.end()))
    m = REL_RE.search(src)
    if m:
        secs = sum(float(n) * _unit_secs(u) for n, u in _UNIT.findall(m.group(1)))
        if secs > 0:
            return LimitReset(now_ts + secs, "relative", f"resets in {secs:.0f}s")
    return cooldown
