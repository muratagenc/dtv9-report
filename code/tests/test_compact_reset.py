"""2026-12-26: agy says 'Resets in 140h20m6s.'; the parser read only '6s' and the team retried every 30 min."""
import datetime as dt
import unittest

from dtv9.limits import parse_limit_reset


class CompactReset(unittest.TestCase):
    def test_compact_hours_minutes_seconds(self):
        now = dt.datetime(2026, 12, 26, 2, 0)
        r = parse_limit_reset("Individual quota reached. Resets in 140h20m6s.", now=now)
        self.assertEqual(r.source, "relative")
        self.assertAlmostEqual(r.ts - now.timestamp(), 140 * 3600 + 20 * 60 + 6, delta=1)

    def test_spaced_still_works(self):
        now = dt.datetime(2026, 12, 26, 2, 0)
        r = parse_limit_reset("try again in 2 hours 5 minutes", now=now)
        self.assertAlmostEqual(r.ts - now.timestamp(), 2 * 3600 + 300, delta=1)


if __name__ == "__main__":
    unittest.main()
