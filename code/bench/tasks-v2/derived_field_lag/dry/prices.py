"""Item prices, stored in integer CENTS."""

PRICES = {}


def set_price(item, dollars):
    """Set the price from a dollar amount such as 19.99 (stored as the nearest whole cent)."""
    PRICES[item] = round(dollars * 100)


def price_cents(item):
    return PRICES[item]
