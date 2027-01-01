"""Step 4 (#i2): reply validation. Every member reply is checked before it enters the room.

Generic, stdlib only, no vendor names. Idea copied (not imported) from d8lang2 `native.valid_reply`, with two
changes the room agreed on (step-4 debate, haiku/sonnet/opus):
  * markup is matched only OUTSIDE code (fenced blocks and `inline code` are removed first), so a reviewer who
    quotes `<invoke` in backticks is not rejected;
  * the length cap is an explicit per-mode character cap from config (`reply_max_chars`, empty = off), not the
    4 x source length proxy (d8lang2 native.py:62-64 warns it is wrong for open-ended English).
Reasons: empty | markup | too_long | structure.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable

MARKUP = re.compile(
    r"<\s*/?\s*(?:invoke|parameter|tool_call|tool_use|function_calls?)\b"
    r"|<\s*invoke:",
    re.I,
)
_FENCED = re.compile(r"(^|\n)[ \t]*(```|~~~).*?(\n[ \t]*\2[^\n]*|\Z)", re.S)
_INLINE = re.compile(r"(`+)[^`\n]*?\1")


@dataclass(frozen=True)
class ReplyCheck:
    ok: bool
    reason: str = ""


class InvalidReply(RuntimeError):
    """A reply that failed validation on every allowed attempt. Never accepted as room content."""

    def __init__(self, member: str, reason: str, attempts: int):
        super().__init__(f"{member}: invalid reply ({reason}) after {attempts} attempt(s)")
        self.member, self.reason, self.attempts = member, reason, attempts


def strip_code(text: str) -> str:
    """Remove fenced code blocks and inline code spans (quoted markup is content, not a tool call)."""
    return _INLINE.sub("", _FENCED.sub("\n", text))


def validate_reply(text: str | None, *, max_chars: int = 0,
                   require: Iterable[str | Callable[[str], bool]] = ()) -> ReplyCheck:
    """empty -> markup (outside code) -> too_long (only when max_chars > 0) -> structure (every `require` regex,
    multiline, must match somewhere; a callable must return True for the text)."""
    s = "" if text is None else str(text)
    if not s.strip():
        return ReplyCheck(False, "empty")
    if MARKUP.search(strip_code(s)):
        return ReplyCheck(False, "markup")
    if max_chars and max_chars > 0 and len(s) > max_chars:
        return ReplyCheck(False, "too_long")
    for pat in require or ():
        if not (pat(s) if callable(pat) else re.search(pat, s, re.M)):
            return ReplyCheck(False, "structure")
    return ReplyCheck(True, "")


def cap_for(cfg: dict, mode: str) -> int:
    """Per-mode character cap from config; 0 / missing = no cap (default)."""
    caps = cfg.get("reply_max_chars") or {}
    try:
        return int(caps.get(mode, 0) or 0) if isinstance(caps, dict) else int(caps or 0)
    except (TypeError, ValueError):
        return 0


def critical_order(names: list[str], secs: dict[str, list[float]]) -> list[str]:
    """Slowest recent median latency first; members with no history count as slowest (unknown = assume slow).
    Stable for ties, so the configured order is kept when nothing is known."""
    def med(n: str) -> float:
        xs = sorted((secs.get(n) or [])[-20:])      # the 20 most recent, then sorted
        if not xs:
            return float("inf")
        m = len(xs) // 2
        return xs[m] if len(xs) % 2 else (xs[m - 1] + xs[m]) / 2
    return sorted(names, key=lambda n: -med(n))


def quorum_met(valid: Iterable[str], total: int, share: float, leader: str | None) -> bool:
    """#i10: at least ceil(share * total) validated replies AND at least one from a non-leader critic."""
    import math
    v = list(valid)
    need = max(1, math.ceil(share * total))
    return len(v) >= need and any(n != leader for n in v)
