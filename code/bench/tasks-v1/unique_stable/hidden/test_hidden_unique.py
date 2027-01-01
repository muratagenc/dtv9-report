import unittest
from unique import unique

class HiddenUnique(unittest.TestCase):
    def test_order(self):
        self.assertEqual(unique(["b", "a", "b", "c", "a"]), ["b", "a", "c"])
    def test_empty(self):
        self.assertEqual(unique([]), [])
