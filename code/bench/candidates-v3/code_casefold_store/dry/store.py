from keys import norm


class Store:
    """A small key/value store. Every method follows the key rules in keys.py."""

    def __init__(self):
        self._d = {}

    def set(self, key, value):
        self._d[norm(key)] = value

    def get(self, key, default=None):
        return self._d.get(norm(key), default)

    def delete(self, key):
        """Remove key; return True if it was present."""
        return self._d.pop(norm(key), None) is not None

    def __contains__(self, key):
        return norm(key) in self._d

    def __len__(self):
        return len(self._d)
