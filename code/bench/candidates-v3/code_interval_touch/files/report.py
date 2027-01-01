from booking import busy_blocks, free_slots


def summary(busy, day_start="08:00", day_end="18:00"):
    """'<n> busy block(s), <m> free minute(s)'."""
    n = len(busy_blocks(busy))
    m = sum(e - s for s, e in free_slots(busy, day_start, day_end))
    return f"{n} busy block(s), {m} free minute(s)"
