"""The 'DEBATE SO FAR' text members read, within a character budget.

v2 (room.py:223-256) kept the newest entries plus the human's first and latest messages; everything else was cut
newest-first, so in a 3-round debate the leader's Round 1 synthesis (the assignments for Round 2) was usually the
first thing to go. v3 (decisions.md D3-13) also PINS entries marked pin=True: each round's leader synthesis and
the consensus (at most the newest MAX_PINS of them, so pins can't eat the whole budget). Pinned entries are cut
in the middle if huge; the rest is filled newest-first; gaps are marked. Pins live only in memory and in the
.state.json sidecar: the .md log still says [msg] / [consensus] (no new heading kinds; v1/v2 parsers are frozen).
"""
from __future__ import annotations

MAX_PINS = 4
GAP = "[... earlier conversation omitted ...]\n"


def block(e: dict) -> str:
    return f"[{e['speaker']}{'' if e['kind'] == 'msg' else ' / ' + e['kind']}]\n{e['text']}\n"


def cut(b: str, n: int, *, tail_heavy: bool = False) -> str:
    n = max(n, 400)
    if len(b) <= n:
        return b
    head = (n // 4) if tail_heavy else (n * 2 // 3)
    tail = n - head
    return b[:head] + "\n[... middle omitted for length ...]\n" + b[-tail:]


def pinned_indexes(tr: list[dict]) -> set[int]:
    human = [i for i, e in enumerate(tr) if e.get("human")]
    pins = [i for i, e in enumerate(tr) if e.get("pin")][-MAX_PINS:]
    return {len(tr) - 1} | ({human[0], human[-1]} if human else set()) | set(pins)


def render_transcript(tr: list[dict], limit: int) -> str:
    if not tr:
        return ""
    pinned = sorted(pinned_indexes(tr), key=lambda i: len(block(tr[i])))
    keep, left = {}, limit
    for n, i in enumerate(pinned):
        is_test = tr[i].get("kind") == "test"
        keep[i] = cut(block(tr[i]), left // (len(pinned) - n), tail_heavy=is_test)
        left = max(0, left - len(keep[i]))
    total = sum(len(b) for b in keep.values())
    for i in range(len(tr) - 2, -1, -1):
        if i in keep:
            continue
        b = block(tr[i])
        if total + len(b) > limit:
            break
        keep[i] = b
        total += len(b)
    parts, prev = [], None
    for i in sorted(keep):
        omitted = i if prev is None else (i - prev - 1)
        if omitted > 0:
            parts.append(f"[... earlier conversation omitted ({omitted} message{'s' if omitted != 1 else ''}) ...]\n")
        parts.append(keep[i])
        prev = i
    return "\n".join(parts)
