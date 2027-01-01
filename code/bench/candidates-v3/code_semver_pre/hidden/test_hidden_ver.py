import unittest
from sortver import newest
from ver import compare


class HiddenVer(unittest.TestCase):
    def test_numeric_ids(self):
        self.assertEqual(compare("1.0.0-alpha.10", "1.0.0-alpha.2"), 1)

    def test_more_ids_higher(self):
        self.assertEqual(compare("1.0.0-alpha", "1.0.0-alpha.1"), -1)

    def test_numeric_lower_than_alpha(self):
        self.assertEqual(compare("1.0.0-1", "1.0.0-alpha"), -1)
        self.assertEqual(compare("1.0.0-rc.1", "1.0.0-beta.11"), 1)

    def test_newest_pre(self):
        self.assertEqual(newest(["2.0.0-rc.2", "2.0.0-rc.10", "1.9.9"], include_pre=True), "2.0.0-rc.10")
        self.assertEqual(newest(["2.0.0-rc.2+b", "1.9.9+x"]), "1.9.9+x")
