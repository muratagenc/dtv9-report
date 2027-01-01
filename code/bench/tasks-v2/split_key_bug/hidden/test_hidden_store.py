import unittest
from store import Store


class HiddenStore(unittest.TestCase):
    def test_case_insensitive_lookup(self):
        self.assertEqual(Store("Name = alpha").get("NAME"), "alpha")

    def test_later_line_wins_across_case(self):
        s = Store("mode = a\nMODE = b")
        self.assertEqual((len(s), s.get("mode")), (1, "b"))

    def test_lookup_key_whitespace(self):
        self.assertEqual(Store("x=1").get("  X "), "1")

    def test_value_keeps_equals(self):
        self.assertEqual(Store("url = a=b c ").get("url"), "a=b c")

    def test_default(self):
        self.assertEqual(Store("").get("nope", 7), 7)
