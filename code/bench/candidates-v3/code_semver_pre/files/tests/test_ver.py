import unittest
from sortver import newest
from ver import compare


class TestVer(unittest.TestCase):
    def test_core(self):
        self.assertEqual(compare("1.10.0", "1.2.0"), 1)

    def test_pre_lower(self):
        self.assertEqual(compare("1.0.0-alpha", "1.0.0"), -1)

    def test_build_ignored(self):
        self.assertEqual(compare("1.0.0+b7", "1.0.0"), 0)
        self.assertEqual(newest(["1.0.0+b1", "0.9.0"]), "1.0.0+b1")
