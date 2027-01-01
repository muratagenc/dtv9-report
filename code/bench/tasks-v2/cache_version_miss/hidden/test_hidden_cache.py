import unittest
from cache import Cache


class HiddenCache(unittest.TestCase):
    def test_memoized(self):
        c = Cache(lambda n, v: (n, v))
        c.get("a", 1); c.get("a", 1)
        self.assertEqual(c.loads, 1)

    def test_invalidate_all_versions(self):
        c = Cache(lambda n, v: (n, v))
        c.get("a", 1); c.get("a", 2); c.get("b", 1)
        c.invalidate("a")
        c.get("a", 1); c.get("a", 2); c.get("b", 1)
        self.assertEqual(c.loads, 5)
