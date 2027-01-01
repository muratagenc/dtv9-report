from filter import in_window


def buckets(events, start, end, width):
    """Count events per half-open window [start + i*width, start + (i+1)*width) covering [start, end).
    The last window is cut at `end` and may be shorter than `width`. Every event in [start, end) is counted
    exactly once. Returns the list of counts, one per window."""
    n = -(-(end - start) // width)
    out = []
    for i in range(n):
        lo = start + i * width
        hi = min(lo + width, end)
        out.append(sum(1 for e in events if in_window(e, lo, hi)))
    return out
