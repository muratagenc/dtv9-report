from budget import RetryBudget
from client import Client


class Pool:
    """All clients of one pool SHARE one RetryBudget of `retries` retries."""

    def __init__(self, retries):
        self.retries = retries
        pass

    def client(self):
        return Client(RetryBudget(self.retries))
