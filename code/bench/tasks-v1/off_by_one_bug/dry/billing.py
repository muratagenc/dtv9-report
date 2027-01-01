"""Tiered discount calculator."""
def discount(amount: float) -> float:
    """10% off orders of $100 or more, else 0."""
    if amount >= 100:
        return round(amount * 0.10, 2)
    return 0.0
