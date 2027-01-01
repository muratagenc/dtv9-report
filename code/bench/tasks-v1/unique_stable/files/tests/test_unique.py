import unittest
from unique import unique

class TestUnique(unittest.TestCase):
    def test_no_dups_set_equal(self):
        self.assertEqual(set(unique([1, 2, 2, 3])), {1, 2, 3})
