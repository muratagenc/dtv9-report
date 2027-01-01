from intervals import merge
from timeparse import parse_hhmm


def busy_blocks(busy):
    """busy: list of "HH:MM-HH:MM" strings -> merged [(start, end)] minutes."""
    spans = []
    for b in busy:
        a, z = b.split("-")
        spans.append((parse_hhmm(a), parse_hhmm(z)))
    return merge(spans)


def free_slots(busy, day_start="08:00", day_end="18:00"):
    """Free [start, end) gaps of positive length between day_start and day_end."""
    cur, end = parse_hhmm(day_start), parse_hhmm(day_end)
    out = []
    for s, e in busy_blocks(busy):
        if s > cur:
            out.append((cur, min(s, end)))
        cur = max(cur, e)
    if cur < end:
        out.append((cur, end))
    return [(s, e) for s, e in out if e > s]
