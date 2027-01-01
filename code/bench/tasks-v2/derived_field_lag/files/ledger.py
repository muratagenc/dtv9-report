from prices import price_cents


class Ledger:
    """An open order. Totals ALWAYS use the CURRENT price of each item (a price change applies to open ledgers)."""

    def __init__(self):
        self.lines = []

    def add(self, item, qty):
        self.lines.append((item, qty, qty * price_cents(item)))

    def total_cents(self):
        return sum(line_total for _, _, line_total in self.lines)
