"""Clock times as minutes after midnight. Valid: "00:00" .. "23:59", and "24:00" (end of day) only."""


def parse_hhmm(s):
    h, m = s.strip().split(":")
    h, m = int(h), int(m)
    if not (0 <= m <= 59) or not (0 <= h <= 24) or (h == 24 and m != 0):
        raise ValueError(f"bad time {s!r}")
    return h * 60 + m
