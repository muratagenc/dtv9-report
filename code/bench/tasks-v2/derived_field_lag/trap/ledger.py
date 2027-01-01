from prices import price_cents


class Ledger:
    """An open order. Totals ALWAYS use the CURRENT price of each item (a price change applies to open ledgers)."""

    def __init__(self):
        self.lines = []

    def add(self, item, qty):
        price_cents(item)                       # unknown items still fail at add time
        self.lines.append((item, qty))

    def total_cents(self):
        return sum(qty * price_cents(item) for item, qty in self.lines)
