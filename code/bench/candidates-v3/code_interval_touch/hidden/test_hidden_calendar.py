import unittest
from booking import free_slots
from intervals import merge
from report import summary
from timeparse import parse_hhmm


class HiddenCalendar(unittest.TestCase):
    def test_empty_dropped(self):
        self.assertEqual(merge([(5, 5), (1, 2)]), [(1, 2)])

    def test_only_empty(self):
        self.assertEqual(merge([(4, 4)]), [])

    def test_end_of_day(self):
        self.assertEqual(parse_hhmm("24:00"), 1440)
        with self.assertRaises(ValueError):
            parse_hhmm("24:30")
        with self.assertRaises(ValueError):
            parse_hhmm("25:00")

    def test_summary(self):
        self.assertEqual(summary(["09:00-10:00", "10:00-11:00", "12:00-12:00"]), "1 busy block(s), 480 free minute(s)")

    def test_late_block(self):
        self.assertEqual(free_slots(["17:00-24:00"], "08:00", "24:00"), [(480, 1020)])
