import unittest
from stats import buckets


class TestBuckets(unittest.TestCase):
    def test_boundary_event_counted_once(self):
        self.assertEqual(buckets([0, 10, 20], 0, 30, 10), [1, 1, 1])
