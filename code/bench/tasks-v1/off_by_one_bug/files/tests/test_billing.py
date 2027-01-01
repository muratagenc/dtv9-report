import unittest
from billing import discount

class TestBilling(unittest.TestCase):
    def test_below(self):
        self.assertEqual(discount(99.99), 0.0)
    def test_exact_boundary(self):
        self.assertEqual(discount(100.0), 10.0)
    def test_above(self):
        self.assertEqual(discount(200.0), 20.0)
