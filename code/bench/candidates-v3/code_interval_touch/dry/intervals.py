"""Half-open intervals [start, end) in minutes.

merge(): returns sorted, non-overlapping intervals. Intervals that overlap OR TOUCH ([1, 3) and [3, 5)) are merged
into one. Empty intervals (start == end) cover nothing and are dropped.
"""


def merge(intervals):
    out = []
    for s, e in sorted(intervals):
        if s == e:
            continue
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out
