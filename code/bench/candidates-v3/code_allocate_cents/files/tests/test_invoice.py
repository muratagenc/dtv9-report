import unittest
from invoice import split_bill
from split import allocate


class TestSplit(unittest.TestCase):
    def test_sum_kept(self):
        self.assertEqual(sum(allocate(100, [1, 1, 1])), 100)

    def test_bill(self):
        self.assertEqual(split_bill(1000, {"a": 1, "b": 1}), {"a": "5.00", "b": "5.00"})
