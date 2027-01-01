from helper import cache_key


class Cache:
    """Memoizes loader(name, version). invalidate(name) forgets EVERY cached version of that name."""

    def __init__(self, loader):
        self.loader = loader
        self._d = {}
        self.loads = 0

    def get(self, name, version):
        k = cache_key(name, version)
        if k not in self._d:
            self.loads += 1
            self._d[k] = self.loader(name, version)
        return self._d[k]

    def invalidate(self, name):
        for k in [k for k in self._d if k[0] == name]:
            del self._d[k]
