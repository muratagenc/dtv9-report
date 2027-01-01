import unittest
from parse_kv import parse_kv

class HiddenParseKV(unittest.TestCase):
    def test_empty_value(self):
        self.assertEqual(parse_kv("a=1;b=;c=3"), {"a": "1", "b": "", "c": "3"})
    def test_trailing_semicolon(self):
        self.assertEqual(parse_kv("a=1;"), {"a": "1"})
