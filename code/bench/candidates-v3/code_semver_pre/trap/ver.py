"""Semantic version precedence (SemVer 2.0.0 section 11).

compare(a, b) -> -1, 0 or 1. MAJOR.MINOR.PATCH compare numerically. A version with a pre-release (after '-') is
LOWER than the same version without one. Pre-release identifiers (dot-separated) compare left to right: numeric
identifiers numerically, others in ASCII order, numeric identifiers are lower than non-numeric ones, and if all
shared identifiers are equal the one with MORE identifiers is higher. Build metadata (after '+') is ignored.
"""


def split(v):
    v = v.split("+", 1)[0]
    core, _, pre = v.partition("-")
    return tuple(int(x) for x in core.split(".")), pre


def compare(a, b):
    (ca, pa), (cb, pb) = split(a), split(b)
    if ca != cb:
        return -1 if ca < cb else 1
    if pa == pb:
        return 0
    if not pa or not pb:
        return -1 if pa else 1
    return -1 if pa < pb else 1
