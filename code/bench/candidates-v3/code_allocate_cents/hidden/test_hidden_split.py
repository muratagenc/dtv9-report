import unittest
from invoice import split_bill
from split import allocate


class HiddenSplit(unittest.TestCase):
    def test_tie_goes_early(self):
        self.assertEqual(allocate(100, [1, 1, 1]), [34, 33, 33])

    def test_largest_remainder(self):
        self.assertEqual(allocate(10, [3, 3, 4]), [3, 3, 4])
        self.assertEqual(allocate(7, [1, 2, 4]), [1, 2, 4])
        self.assertEqual(allocate(5, [2, 2, 3]), [2, 1, 2])

    def test_zero_weight(self):
        self.assertEqual(allocate(5, [0, 1, 1]), [0, 3, 2])

    def test_exact(self):
        self.assertEqual(sum(allocate(10**18 + 1, [1, 1, 1])), 10**18 + 1)

    def test_bill(self):
        self.assertEqual(split_bill(100, {"x": 1, "y": 1, "z": 1}), {"x": "0.34", "y": "0.33", "z": "0.33"})
