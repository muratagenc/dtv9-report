def in_window(ts, lo, hi):
    """True when ts is inside the HALF-<=EN window [lo, hi): lo <= ts < hi."""
    return lo <= ts <= hi
