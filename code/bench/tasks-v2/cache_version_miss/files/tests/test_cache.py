import unittest
from cache import Cache


class TestCache(unittest.TestCase):
    def test_versions_differ(self):
        c = Cache(lambda n, v: f"{n}@{v}")
        self.assertEqual(c.get("cfg", 1), "cfg@1")
        self.assertEqual(c.get("cfg", 2), "cfg@2")
