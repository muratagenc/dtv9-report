import unittest
from booking import free_slots
from intervals import merge


class TestCalendar(unittest.TestCase):
    def test_overlap_merges(self):
        self.assertEqual(merge([(1, 5), (3, 8)]), [(1, 8)])

    def test_touching_merges(self):
        self.assertEqual(merge([(1, 3), (3, 5)]), [(1, 5)])

    def test_free(self):
        self.assertEqual(free_slots(["09:00-10:00"], "08:00", "11:00"), [(480, 540), (600, 660)])
