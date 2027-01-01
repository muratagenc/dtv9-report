from parse import parse_text


class Store:
    """Settings from `key = value` text (see parse.py for the key rules). A later line for the same key wins."""

    def __init__(self, text=""):
        self._d = {}
        for k, v in parse_text(text):
            self._d[k] = v

    def get(self, key, default=None):
        return self._d.get(key.strip().lower(), default)

    def __len__(self):
        return len(self._d)
