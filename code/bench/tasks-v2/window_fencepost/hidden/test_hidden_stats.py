import unittest
from stats import buckets


class HiddenBuckets(unittest.TestCase):
    def test_partial_last_window(self):
        self.assertEqual(buckets([0, 21, 24], 0, 25, 10), [1, 0, 2])

    def test_end_excluded(self):
        self.assertEqual(buckets([0, 25], 0, 25, 10), [1, 0, 0])

    def test_every_event_once(self):
        ev = list(range(3, 47, 4))
        self.assertEqual(sum(buckets(ev, 3, 47, 7)), len(ev))
