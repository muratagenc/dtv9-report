class RetryBudget:
    """At most `n` retries in total for everyone sharing this budget."""

    def __init__(self, n):
        self.left = n

    def take(self):
        """Use one retry; True if one was available."""
        self.left -= 1
        return self.left >= 0
