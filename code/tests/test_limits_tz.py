"""Time-zone-aware limit resets (decisions.md D3-03) and the ENOENT benching fix (D3-04).

The REAL strings come word for word from v1 session logs (~/.config/debating/sessions, 130 strict-pattern lines in
13 files, every one `resets <time> (America/New_York)`; e.g. 20261202-021147.md:199 and 20261130-082613.md:19).
Cases named *_synthetic_* use formats NO real log line has shown (offsets, Z, abbreviations).
Each test pins TZ (time.tzset) and restores it, so results don't depend on this machine's zone.
"""
import datetime as dt
import os
import time
import unittest

import fakes  # noqa: F401  (sets sys.path)
from dtv9.limits import MARGIN, is_permanent_error, parse_limit_reset

UTC = dt.timezone.utc
REAL_1 = "You've hit your 5-hour limit · resets 3:10am (America/New_York) · out of usage credits"
REAL_2 = "You've hit your usage limit · resets 11:40am (America/New_York)"


def z(*a) -> float:
    return dt.datetime(*a, tzinfo=UTC).timestamp()


class TZ(unittest.TestCase):
    zone = "UTC"

    def setUp(self):
        self._old = os.environ.get("TZ")
        os.environ["TZ"] = self.zone
        time.tzset()

    def tearDown(self):
        if self._old is None:
            os.environ.pop("TZ", None)
        else:
            os.environ["TZ"] = self._old
        time.tzset()


class UtcHost(TZ):
    def test_reset_real_v1_strings(self):
        now = dt.datetime(2026, 12, 16, 10, 0, tzinfo=UTC)          # 05:00 in New York
        r = parse_limit_reset(REAL_2, now=now)
        self.assertEqual(r.ts, z(2026, 12, 16, 16, 40) + MARGIN)    # 11:40 EST = 16:40Z (v2: 11:40Z, too early)
        self.assertEqual(r.source, "clock")
        r = parse_limit_reset(REAL_1, now=now)
        self.assertEqual(r.ts, z(2026, 12, 17, 8, 10) + MARGIN)     # 3:10am NY already passed today -> tomorrow
        r = parse_limit_reset("usage limit · resets Dec 17, 3pm (America/New_York)", now=now)
        self.assertEqual((r.source, r.ts), ("date", z(2026, 12, 17, 20, 0) + MARGIN))

    def test_naive_now_is_local_time(self):
        """The 78 v2 tests pass a naive `now`; it must keep meaning local time (here UTC)."""
        r = parse_limit_reset(REAL_2, now=dt.datetime(2026, 12, 16, 10, 0))
        self.assertEqual(r.ts, z(2026, 12, 16, 16, 40) + MARGIN)

    def test_reset_utc_host_ny_rollover(self):
        now = dt.datetime(2026, 12, 17, 4, 0, tzinfo=UTC)           # still Dec 16, 23:00 in New York
        r = parse_limit_reset("resets 11:50pm (America/New_York)", now=now)
        self.assertEqual(r.ts - now.timestamp(), 50 * 60 + MARGIN)  # 50 minutes, not 24h50m

    def test_dst_transition(self):
        now = dt.datetime(2026, 3, 8, 6, 0, tzinfo=UTC)             # 01:00 EST, spring-forward night
        r = parse_limit_reset("resets 3:10am (America/New_York)", now=now)
        self.assertEqual(r.ts, z(2026, 3, 8, 7, 10) + MARGIN)       # 3:10 EDT
        r = parse_limit_reset("resets 2:30am (America/New_York)", now=now)   # does not exist that night
        self.assertEqual(r.ts, z(2026, 3, 8, 7, 30) + MARGIN)       # fold=0: pre-switch offset, still after now

    def test_dst_fallback_repeated_hour(self):
        now = dt.datetime(2026, 11, 1, 5, 45, tzinfo=UTC)           # 01:45 EDT; 1:30am happens again at 06:30Z
        r = parse_limit_reset("resets 1:30am (America/New_York)", now=now)
        self.assertEqual(r.ts - now.timestamp(), 45 * 60 + MARGIN)  # v2 logic: 24h45m
        early = dt.datetime(2026, 11, 1, 5, 0, tzinfo=UTC)          # 01:00 EDT: the FIRST 1:30am is next
        r = parse_limit_reset("resets 1:30am (America/New_York)", now=early)
        self.assertEqual(r.ts, z(2026, 11, 1, 5, 30) + MARGIN)

    def test_ordinary_time_not_shifted_on_transition_day(self):
        now = dt.datetime(2026, 11, 1, 5, 45, tzinfo=UTC)
        r = parse_limit_reset("resets 9:00am (America/New_York)", now=now)
        self.assertEqual(r.ts, z(2026, 11, 1, 14, 0) + MARGIN)      # 9:00 EST, unambiguous

    def test_reset_synthetic_iso_with_seconds_and_z(self):
        now = dt.datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
        r = parse_limit_reset("quota exceeded; resets on 2026-12-16T15:00:00Z", now=now)
        self.assertEqual(r.ts, z(2026, 12, 16, 15, 0) + MARGIN)
        r = parse_limit_reset("retry at 2026-12-16 15:00:30-05:00", now=now)
        self.assertEqual(r.ts, z(2026, 12, 16, 20, 0, 30) + MARGIN)

    def test_reset_synthetic_offset_and_abbreviation(self):
        now = dt.datetime(2026, 12, 16, 10, 0, tzinfo=UTC)
        self.assertEqual(parse_limit_reset("resets 14:00 +02:00", now=now).ts, z(2026, 12, 16, 12, 0) + MARGIN)  # 12:00Z today
        self.assertEqual(parse_limit_reset("resets 5pm PST", now=now).ts, z(2026, 12, 17, 1, 0) + MARGIN)
        self.assertEqual(parse_limit_reset("resets 5pm (UTC)", now=now).ts, z(2026, 12, 16, 17, 0) + MARGIN)
        self.assertEqual(parse_limit_reset("resets 11:40am (Not/AZone)", now=now).ts,    # unknown zone: local
                         z(2026, 12, 16, 11, 40) + MARGIN)


class NewYorkHost(TZ):
    zone = "America/New_York"

    def test_real_string_same_as_v2_on_this_machine(self):
        """On the real host (New York) the zone-aware result equals v2's local-time result."""
        now = dt.datetime(2026, 12, 16, 10, 0)                      # naive local = 10:00 EST
        r = parse_limit_reset(REAL_2, now=now)
        self.assertEqual(r.ts, dt.datetime(2026, 12, 16, 11, 40).timestamp() + MARGIN)


class Permanent(unittest.TestCase):
    def test_enoent_file_not_permanent(self):
        self.assertFalse(is_permanent_error("exit 1: Error: ENOENT: no such file or directory, open 'notes.md'"))
        self.assertFalse(is_permanent_error("cat: data.csv: No such file or directory"))
        self.assertTrue(is_permanent_error("could not run agy: [Errno 2] No such file or directory"))  # v2 test
        self.assertTrue(is_permanent_error("sh: 1: codex: command not found"))


if __name__ == "__main__":
    unittest.main()
