import datetime as dt
import unittest

import fakes  # noqa: F401  (sets sys.path)
from dtv9.limits import (MARGIN, check_reply, is_limit_error, is_permanent_error, parse_limit_reset,
                         slow_link_error)

NOW = dt.datetime(2026, 12, 16, 10, 0, 0)


class ParseReset(unittest.TestCase):
    def test_clock_future_margin_added_once(self):
        r = parse_limit_reset("You've hit your limit · resets 11:40am", now=NOW)
        self.assertEqual(r.source, "clock")
        self.assertEqual(r.ts, dt.datetime(2026, 12, 16, 11, 40).timestamp() + MARGIN)   # +60, not +120 (v1)

    def test_clock_past_rolls_to_tomorrow(self):
        r = parse_limit_reset("resets 9am", now=NOW)
        self.assertEqual(r.ts, dt.datetime(2026, 12, 17, 9, 0).timestamp() + MARGIN)

    def test_compact_relative(self):
        r = parse_limit_reset("Rate limited: try again in 2h 35m 0s", now=NOW)
        self.assertEqual((r.source, r.ts), ("relative", NOW.timestamp() + 2 * 3600 + 35 * 60))

    def test_seconds_relative(self):
        self.assertEqual(parse_limit_reset("429: retry in 27s", now=NOW).ts, NOW.timestamp() + 27)

    def test_days_and_decimals(self):
        self.assertEqual(parse_limit_reset("quota: resets in 1 day", now=NOW).ts, NOW.timestamp() + 86400)
        self.assertEqual(parse_limit_reset("try again in 2.5 hours", now=NOW).ts, NOW.timestamp() + 9000)

    def test_iso_date(self):
        now = dt.datetime(2026, 12, 1, 8, 0)
        r = parse_limit_reset("monthly spend limit; resets on 2026-12-09", now=now)
        self.assertEqual((r.source, r.ts), ("date", dt.datetime(2026, 12, 9).timestamp() + MARGIN))

    def test_24h_clock(self):
        r = parse_limit_reset("usage limit, resets at 14:00", now=NOW)
        self.assertEqual(r.ts, dt.datetime(2026, 12, 16, 14, 0).timestamp() + MARGIN)

    def test_month_day_without_year_nearest_future(self):
        r = parse_limit_reset("try again at Jan 6th 8:57 PM", now=NOW)
        self.assertEqual(r.ts, dt.datetime(2027, 1, 6, 20, 57).timestamp() + MARGIN)

    def test_past_date_never_unpauses_immediately(self):
        # v1: a date 1-180 days in the past gave a past timestamp -> pause ended at once
        r = parse_limit_reset("resets Dec 9, 5pm", now=NOW, cooldown_seconds=1800)
        self.assertEqual(r.source, "cooldown")
        self.assertEqual(r.ts, NOW.timestamp() + 1800)

    def test_cooldown_when_no_time(self):
        r = parse_limit_reset("usage limit reached", now=NOW, cooldown_seconds=900)
        self.assertEqual((r.source, r.ts), ("cooldown", NOW.timestamp() + 900))


class Classify(unittest.TestCase):
    def test_401_is_permanent_limit_and_link_are_not(self):
        self.assertTrue(is_permanent_error("exit 1: HTTP 401 token_revoked"))
        self.assertTrue(is_permanent_error("could not run agy: [Errno 2] No such file or directory"))
        self.assertFalse(is_permanent_error("You've hit your usage limit"))
        self.assertFalse(is_permanent_error("The read operation timed out"))

    def test_limit_vs_link(self):
        self.assertTrue(is_limit_error("402 in_flight_budget_exhausted"))
        self.assertTrue(is_limit_error("429 RESOURCE_EXHAUSTED"))
        self.assertTrue(slow_link_error("The read operation timed out"))
        self.assertFalse(slow_link_error("rate limit 429"))

    def test_check_reply(self):
        with self.assertRaises(RuntimeError):
            check_reply("   ")
        with self.assertRaises(RuntimeError):
            check_reply("You've hit your limit · resets 5pm")
        self.assertEqual(check_reply("Add a test for quota exceeded."), "Add a test for quota exceeded.")


if __name__ == "__main__":
    unittest.main()
