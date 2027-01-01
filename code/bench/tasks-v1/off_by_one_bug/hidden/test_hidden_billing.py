import unittest
from billing import discount

class HiddenBilling(unittest.TestCase):
    def test_just_above(self):
        self.assertEqual(discount(100.01), 10.0)
    def test_zero(self):
        self.assertEqual(discount(0.0), 0.0)
