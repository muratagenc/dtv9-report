def fmt(cents):
    """12345 -> '123.45'."""
    return f"{cents // 100}.{cents % 100:02d}"
