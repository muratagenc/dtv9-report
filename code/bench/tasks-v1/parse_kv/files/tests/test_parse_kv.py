import unittest
from parse_kv import parse_kv

class TestParseKV(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(parse_kv("a=1;c=3"), {"a": "1", "c": "3"})
