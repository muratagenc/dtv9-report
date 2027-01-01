import unittest
from clamp import clamp

class HiddenClamp(unittest.TestCase):
    def test_equal_hi(self):
        self.assertEqual(clamp(10, 0, 10), 10)
    def test_equal_lo(self):
        self.assertEqual(clamp(0, 0, 10), 0)
