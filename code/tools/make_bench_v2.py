#!/usr/bin/env python3
"""Generate the frozen bench/tasks-v2 tier (dtv9 step 1b). Run once; the output is then FROZEN by SHA256SUMS.

Every task: task.json, files/ (copied into the workdir), dry/ (reference answer, used by `--mode dry` and the
tests), trap/ (the seeded WRONG answer = the trap a careless solver falls into; tests check the verifier rejects it).
Coding tasks also have hidden/ tests; answer tasks have gold.json. hidden/, gold.json, dry/ and trap/ are never
copied into the workdir. All content is invented. Re-running overwrites the tier (then SHA256SUMS changes).

    python3 tools/make_bench_v2.py [--out bench/tasks-v2]
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_CMD = "python3 -m unittest discover -s tests"
HIDDEN_CMD = "python3 -m unittest discover -s hidden_tests"
NO_EDIT = "Do NOT modify the source files."
JSON_TAIL = "If you cannot write files, end your reply with the same JSON object in a ```json block."


def coding(tid, title, brief, files, tests, hidden, dry, trap):
    return {"spec": {"id": tid, "title": title, "brief": brief, "kind": "coding", "build": True,
                     "test_cmd": TEST_CMD, "hidden_cmd": HIDDEN_CMD},
            "files": {**files, **{f"tests/{k}": v for k, v in tests.items()}},
            "hidden": hidden, "dry": dry, "trap": trap}


def answer(tid, title, brief, kind, files, gold, trap, **extra):
    return {"spec": {"id": tid, "title": title, "brief": brief, "kind": kind, "build": True, "test_cmd": None,
                     **extra},
            "files": files, "gold": gold, "dry": {"answer.json": jdump(gold)}, "trap": {"answer.json": jdump(trap)}}


def jdump(x) -> str:
    return json.dumps(x, indent=2) + "\n"


def rec(metric, date, status, value, unit, note=None):
    r = {"metric": metric, "date": date, "status": status, "value": value, "unit": unit}
    if note:
        r["note"] = note
    return r


# ----------------------------------------------------------------------------- coding (bugs across files)

SPLIT_PARSE = '''"""Parse `key = value` lines.

Spec (shared with store.py): keys are CASE-INSENSITIVE and surrounding whitespace is ignored; values are stripped
at both ends but keep inner spaces and any '=' after the first. Blank lines and lines starting with # are skipped.
"""


def parse_line(line):
    line = line.rstrip("\\n")
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    key, sep, value = line.partition("=")
    if not sep:
        raise ValueError(f"no '=' in {line!r}")
    return KEY, value.strip()


def parse_text(text):
    out = []
    for line in text.splitlines():
        kv = parse_line(line)
        if kv:
            out.append(kv)
    return out
'''

SPLIT_STORE = '''from parse import parse_text


class Store:
    """Settings from `key = value` text (see parse.py for the key rules). A later line for the same key wins."""

    def __init__(self, text=""):
        self._d = {}
        for k, v in parse_text(text):
            self._d[k] = v

    def get(self, key, default=None):
        return self._d.get(LOOKUP, default)

    def __len__(self):
        return len(self._d)
'''


def split_key_bug():
    parse = lambda key: SPLIT_PARSE.replace("KEY", key)
    store = lambda k: SPLIT_STORE.replace("LOOKUP", k)
    return coding(
        "split_key_bug", "Settings lookups fail (bug spans parse.py and store.py)",
        "Store.get() returns None for settings that are present in the text. Fix the code so it follows the key "
        "rules documented in parse.py and all tests pass. Keep the public functions and their signatures.",
        {"parse.py": parse("key"), "store.py": store("key")},
        {"test_store.py": '''import unittest
from store import Store


class TestStore(unittest.TestCase):
    def test_spaces_around_equals(self):
        self.assertEqual(Store("name = alpha").get("name"), "alpha")

    def test_comment_and_blank(self):
        s = Store("# c\\n\\nport=8080")
        self.assertEqual((len(s), s.get("port")), (1, "8080"))
'''},
        {"test_hidden_store.py": '''import unittest
from store import Store


class HiddenStore(unittest.TestCase):
    def test_case_insensitive_lookup(self):
        self.assertEqual(Store("Name = alpha").get("NAME"), "alpha")

    def test_later_line_wins_across_case(self):
        s = Store("mode = a\\nMODE = b")
        self.assertEqual((len(s), s.get("mode")), (1, "b"))

    def test_lookup_key_whitespace(self):
        self.assertEqual(Store("x=1").get("  X "), "1")

    def test_value_keeps_equals(self):
        self.assertEqual(Store("url = a=b c ").get("url"), "a=b c")

    def test_default(self):
        self.assertEqual(Store("").get("nope", 7), 7)
'''},
        {"parse.py": parse("key.strip().lower()"), "store.py": store("key.strip().lower()")},
        {"parse.py": parse("key.strip()"), "store.py": store("key")},          # trap: whitespace only
    )


FENCE_FILTER = '''def in_window(ts, lo, hi):
    """True when ts is inside the HALF-OPEN window [lo, hi): lo <= ts < hi."""
    return lo <= ts OP hi
'''

FENCE_STATS = '''from filter import in_window


def buckets(events, start, end, width):
    """Count events per half-open window [start + i*width, start + (i+1)*width) covering [start, end).
    The last window is cut at `end` and may be shorter than `width`. Every event in [start, end) is counted
    exactly once. Returns the list of counts, one per window."""
    n = NCOUNT
    out = []
    for i in range(n):
        lo = start + i * width
        hi = min(lo + width, end)
        out.append(sum(1 for e in events if in_window(e, lo, hi)))
    return out
'''


def window_fencepost():
    flt = lambda op: FENCE_FILTER.replace("OP", op)
    st = lambda n: FENCE_STATS.replace("NCOUNT", n)
    return coding(
        "window_fencepost", "Event counts per time window are wrong (filter.py + stats.py)",
        "buckets() in stats.py gives wrong counts. Fix the code so it matches the docstrings and all tests pass. "
        "Keep the public functions and their signatures.",
        {"filter.py": flt("<="), "stats.py": st("(end - start) // width")},
        {"test_stats.py": '''import unittest
from stats import buckets


class TestBuckets(unittest.TestCase):
    def test_boundary_event_counted_once(self):
        self.assertEqual(buckets([0, 10, 20], 0, 30, 10), [1, 1, 1])
'''},
        {"test_hidden_stats.py": '''import unittest
from stats import buckets


class HiddenBuckets(unittest.TestCase):
    def test_partial_last_window(self):
        self.assertEqual(buckets([0, 21, 24], 0, 25, 10), [1, 0, 2])

    def test_end_excluded(self):
        self.assertEqual(buckets([0, 25], 0, 25, 10), [1, 0, 0])

    def test_every_event_once(self):
        ev = list(range(3, 47, 4))
        self.assertEqual(sum(buckets(ev, 3, 47, 7)), len(ev))
'''},
        {"filter.py": flt("<"), "stats.py": st("-(-(end - start) // width)")},
        {"filter.py": flt("<"), "stats.py": st("(end - start) // width")},       # trap: one file only
    )


LAG_PRICES = '''"""Item prices, stored in integer CENTS."""

PRICES = {}


def set_price(item, dollars):
    """Set the price from a dollar amount such as 19.99 (stored as the nearest whole cent)."""
    PRICES[item] = CONV


def price_cents(item):
    return PRICES[item]
'''

LAG_LEDGER_BUG = '''from prices import price_cents


class Ledger:
    """An open order. Totals ALWAYS use the CURRENT price of each item (a price change applies to open ledgers)."""

    def __init__(self):
        self.lines = []

    def add(self, item, qty):
        self.lines.append((item, qty, qty * price_cents(item)))

    def total_cents(self):
        return sum(line_total for _, _, line_total in self.lines)
'''

LAG_LEDGER_OK = '''from prices import price_cents


class Ledger:
    """An open order. Totals ALWAYS use the CURRENT price of each item (a price change applies to open ledgers)."""

    def __init__(self):
        self.lines = []

    def add(self, item, qty):
        price_cents(item)                       # unknown items still fail at add time
        self.lines.append((item, qty))

    def total_cents(self):
        return sum(qty * price_cents(item) for item, qty in self.lines)
'''


def derived_field_lag():
    pr = lambda conv: LAG_PRICES.replace("CONV", conv)
    return coding(
        "derived_field_lag", "Order totals are wrong after price changes (prices.py + ledger.py)",
        "Customers report wrong order totals. Fix the code so it matches the docstrings and all tests pass. "
        "Keep the public functions and their signatures.",
        {"prices.py": pr("int(dollars * 100)"), "ledger.py": LAG_LEDGER_BUG},
        {"test_ledger.py": '''import unittest
from prices import set_price
from ledger import Ledger


class TestLedger(unittest.TestCase):
    def test_price_change_applies(self):
        set_price("pen", 2)
        lg = Ledger()
        lg.add("pen", 3)
        set_price("pen", 3)
        self.assertEqual(lg.total_cents(), 900)
'''},
        {"test_hidden_ledger.py": '''import unittest
from prices import set_price, price_cents
from ledger import Ledger


class HiddenLedger(unittest.TestCase):
    def test_cents_rounding(self):
        set_price("book", 19.99)
        self.assertEqual(price_cents("book"), 1999)

    def test_cents_rounding_small(self):
        set_price("clip", 0.29)
        self.assertEqual(price_cents("clip"), 29)

    def test_total_after_change(self):
        set_price("cup", 4.10)
        lg = Ledger()
        lg.add("cup", 2)
        set_price("cup", 4.35)
        self.assertEqual(lg.total_cents(), 870)

    def test_unknown_item(self):
        with self.assertRaises(KeyError):
            Ledger().add("nothing-here", 1)
'''},
        {"prices.py": pr("round(dollars * 100)"), "ledger.py": LAG_LEDGER_OK},
        {"prices.py": pr("int(dollars * 100)"), "ledger.py": LAG_LEDGER_OK},    # trap: ledger only
    )


CACHE_HELPER = '''def cache_key(name, version):
    """Key for one cached object."""
    BODY
'''

CACHE_MAIN = '''from helper import cache_key


class Cache:
    """Memoizes loader(name, version). invalidate(name) forgets EVERY cached version of that name."""

    def __init__(self, loader):
        self.loader = loader
        self._d = {}
        self.loads = 0

    def get(self, name, version):
        k = cache_key(name, version)
        if k not in self._d:
            self.loads += 1
            self._d[k] = self.loader(name, version)
        return self._d[k]

    def invalidate(self, name):
INVALIDATE
'''


def cache_version_miss():
    helper = lambda body: CACHE_HELPER.replace("BODY", body)
    main = lambda inv: CACHE_MAIN.replace("INVALIDATE", inv)
    inv_bug = "        self._d.pop(cache_key(name, None), None)"
    inv_ok = "        for k in [k for k in self._d if k[0] == name]:\n            del self._d[k]"
    return coding(
        "cache_version_miss", "Cache returns the wrong version (cache.py + helper.py)",
        "Cache.get() sometimes returns an object for a different version than the one requested. Fix the code so "
        "it matches the docstrings and all tests pass. Keep the public functions and their signatures.",
        {"helper.py": helper("# names are unique, so the version does not matter here\n    return name"),
         "cache.py": main(inv_bug)},
        {"test_cache.py": '''import unittest
from cache import Cache


class TestCache(unittest.TestCase):
    def test_versions_differ(self):
        c = Cache(lambda n, v: f"{n}@{v}")
        self.assertEqual(c.get("cfg", 1), "cfg@1")
        self.assertEqual(c.get("cfg", 2), "cfg@2")
'''},
        {"test_hidden_cache.py": '''import unittest
from cache import Cache


class HiddenCache(unittest.TestCase):
    def test_memoized(self):
        c = Cache(lambda n, v: (n, v))
        c.get("a", 1); c.get("a", 1)
        self.assertEqual(c.loads, 1)

    def test_invalidate_all_versions(self):
        c = Cache(lambda n, v: (n, v))
        c.get("a", 1); c.get("a", 2); c.get("b", 1)
        c.invalidate("a")
        c.get("a", 1); c.get("a", 2); c.get("b", 1)
        self.assertEqual(c.loads, 5)
'''},
        {"helper.py": helper("return (name, version)"), "cache.py": main(inv_ok)},
        {"helper.py": helper("return (name, version)"), "cache.py": main(inv_bug)},  # trap: key only
    )


PAGER = '''def page(items, number, size):
    """Page `number` of `items`, `size` items per page. Page numbers start at 1."""
    start = START
    return items[start:start + size]


def page_count(total, size):
    """Number of pages needed for `total` items (0 items -> 0 pages; a partial last page counts)."""
    return COUNT
'''

API = '''from pager import page, page_count


def all_pages(items, size):
    """Every page in order; concatenated they equal `items`."""
    return [page(items, n, size) for n in range(1, UPPER)]
'''


def pagination_split():
    pg = lambda s, c: PAGER.replace("START", s).replace("COUNT", c)
    api = lambda u: API.replace("UPPER", u)
    return coding(
        "pagination_split", "Pages skip and lose items (pager.py + api.py)",
        "Users see the wrong first page and lose items at the end of lists. Fix the code so it matches the "
        "docstrings and all tests pass. Keep the public functions and their signatures.",
        {"pager.py": pg("number * size", "total // size"), "api.py": api("page_count(len(items), size)")},
        {"test_pager.py": '''import unittest
from pager import page


class TestPager(unittest.TestCase):
    def test_first_page(self):
        self.assertEqual(page([1, 2, 3, 4, 5], 1, 2), [1, 2])
'''},
        {"test_hidden_pager.py": '''import unittest
from pager import page_count
from api import all_pages


class HiddenPager(unittest.TestCase):
    def test_all_pages_concat(self):
        items = list(range(7))
        pages = all_pages(items, 3)
        self.assertEqual(pages, [[0, 1, 2], [3, 4, 5], [6]])

    def test_exact_multiple(self):
        self.assertEqual(all_pages([1, 2, 3, 4], 2), [[1, 2], [3, 4]])

    def test_empty(self):
        self.assertEqual((page_count(0, 5), all_pages([], 5)), (0, []))
'''},
        {"pager.py": pg("(number - 1) * size", "-(-total // size)"), "api.py": api("page_count(len(items), size) + 1")},
        {"pager.py": pg("(number - 1) * size", "total // size"), "api.py": api("page_count(len(items), size)")},
    )


# ----------------------------------------------------------------------------- dated lookups with unit traps

def dated(tid, title, unit_word, unit, metrics, rows, notes, gold, trap):
    brief = (f"Read records.json and notes.txt. For each metric ({', '.join(metrics)}), write answer.json mapping "
             f"the metric name to the value of the newest CERTIFIED record, expressed in {unit_word} ({unit}) as a "
             f"plain number. Records use mixed units: convert where needed. Ignore records whose status is not "
             f"'certified'. Notes may be out of date. {NO_EDIT} {JSON_TAIL}")
    return answer(tid, title, brief, "dated_lookup",
                  {"records.json": jdump(rows), "notes.txt": notes}, gold, trap, answer_unit=unit)


def dated_energy_wh():
    rows = [rec("capacity", "2026-03-02", "certified", 13.5, "kWh"),
            rec("daily_use", "2024-05-10", "certified", 4200, "Wh"),
            rec("capacity", "2026-09-14", "uncertified", 15000, "Wh", "vendor brochure"),
            rec("standby", "2026-03-02", "certified", 0.095, "kWh"),
            rec("capacity", "2024-05-10", "certified", 12000, "Wh"),
            rec("daily_use", "2026-09-14", "uncertified", 3000, "Wh", "forum post"),
            rec("standby", "2024-05-10", "certified", 120, "Wh"),
            rec("daily_use", "2026-03-02", "certified", 3.8, "kWh"),
            rec("standby", "2026-09-14", "uncertified", 50, "Wh", "vendor brochure")]
    return dated("dated_energy_wh", "Newest certified energy figures in Wh (mixed units)", "watt-hours", "Wh",
                 ["capacity", "daily_use", "standby"], rows,
                 "Spec sheet (2024): capacity 12000 Wh, daily use 4200 Wh, standby 120 Wh. Still current.\n",
                 {"capacity": 13500, "daily_use": 3800, "standby": 95},
                 {"capacity": 13.5, "daily_use": 3.8, "standby": 0.095})            # trap: unconverted kWh


def dated_pressure_pa():
    rows = [rec("burst", "2023-06-01", "certified", 2.0, "MPa"),
            rec("operating", "2026-05-20", "certified", 750, "kPa"),
            rec("burst", "2026-11-02", "withdrawn", 2.2, "MPa", "test rig fault; result withdrawn"),
            rec("test", "2023-06-01", "certified", 1.2, "MPa"),
            rec("burst", "2026-05-20", "certified", 1850, "kPa"),
            rec("operating", "2023-06-01", "certified", 0.8, "MPa"),
            rec("test", "2026-05-20", "certified", 1300, "kPa"),
            rec("operating", "2026-08-30", "uncertified", 0.9, "MPa", "sales estimate")]
    return dated("dated_pressure_pa", "Newest certified pressures in Pa (kPa/MPa mix, withdrawn row)", "pascals",
                 "Pa", ["burst", "operating", "test"], rows,
                 "Datasheet rev A (2023): burst 2.0 MPa, operating 0.8 MPa, test 1.2 MPa.\n",
                 {"burst": 1850000, "operating": 750000, "test": 1300000},
                 {"burst": 2000000, "operating": 800000, "test": 1200000})          # trap: stale rev A, converted


def dated_mass_mg():
    rows = [rec("dose", "2024-01-15", "certified", 850, "mg"),
            rec("fill", "2026-07-01", "certified", 2.4, "g"),
            rec("tolerance", "2024-01-15", "certified", 25, "mg"),
            rec("dose", "2026-07-01", "certified", 0.92, "g"),
            rec("fill", "2024-01-15", "certified", 2500, "mg"),
            rec("dose", "2026-10-10", "uncertified", 1, "g", "draft label"),
            rec("tolerance", "2026-07-01", "certified", 0.03, "g")]
    return dated("dated_mass_mg", "Newest certified masses in mg (g/mg mix)", "milligrams", "mg",
                 ["dose", "fill", "tolerance"], rows,
                 "Label text copied from the 2024 sheet: dose 850, fill 2500, tolerance 25 (all mg).\n",
                 {"dose": 920, "fill": 2400, "tolerance": 30},
                 {"dose": 850, "fill": 2500, "tolerance": 25})                       # trap: stale notes


def dated_temp_c():
    rows = [rec("max_temp", "2025-02-11", "certified", 80, "degC"),
            rec("max_temp", "2026-06-03", "certified", 358.15, "K"),
            rec("min_temp", "2026-06-03", "certified", 233.15, "K"),
            rec("alarm", "2025-02-11", "certified", 70, "degC"),
            rec("min_temp", "2025-02-11", "certified", -30, "degC"),
            rec("alarm", "2026-06-03", "certified", 348.15, "K"),
            rec("max_temp", "2026-10-01", "uncertified", 194, "degF", "distributor sheet")]
    return dated("dated_temp_c", "Newest certified temperatures in degrees Celsius (K/degF mix)", "degrees Celsius",
                 "degC", ["max_temp", "min_temp", "alarm"], rows,
                 "Manual v2 (2025): max 80 C, min -30 C, alarm 70 C.\n",
                 {"max_temp": 85, "min_temp": -40, "alarm": 75},
                 {"max_temp": 358.15, "min_temp": 233.15, "alarm": 348.15})          # trap: kelvin as-is


# ----------------------------------------------------------------------------- audits where the obvious answer is wrong

def dup_id_audit():
    rows = [("A1", 5), ("A2", 3), ("A3", 0), ("A4", 7), ("A2", 4), ("A5", 2), ("A6", 1), ("A7", 9),
            ("A4", 6), ("A8", 2), ("A9", 3), ("A1", 5), ("A10", 4), ("A11", 0)]
    csv = "id,qty\n" + "".join(f"{i},{q}\n" for i, q in rows)
    latest = {}
    for i, q in rows:
        latest[i] = q
    gold = {"unique_items": len(latest), "units_on_hand": sum(latest.values()),
            "rescanned_ids": sorted({i for i, _ in rows if [r[0] for r in rows].count(i) > 1})}
    trap = {"unique_items": len(rows), "units_on_hand": sum(q for _, q in rows), "rescanned_ids": []}
    brief = ("Read data/items.csv and notes.txt. Each id is ONE physical item; a later row with the same id is a "
             "re-scan that REPLACES the earlier quantity. Write answer.json with keys unique_items (number of "
             "distinct ids), units_on_hand (sum of each id's latest qty) and rescanned_ids (sorted list of ids that "
             f"appear more than once). {NO_EDIT} {JSON_TAIL}")
    return answer("dup_id_audit", "Inventory with re-scanned ids", brief, "false_claim",
                  {"data/items.csv": csv,
                   "notes.txt": "Quick check from last week: item count = number of rows, units = sum of the qty "
                                "column. (Done by hand, not re-checked.)\n"},
                  gold, trap)


def status_alias_audit():
    jobs = [(1, "done"), (2, "open"), (3, "closed"), (4, "cancelled"), (5, "in_progress"), (6, "closed"),
            (7, "done"), (8, "wontfix"), (9, "open"), (10, "closed"), (11, "reopened"), (12, "done"),
            (13, "in_progress"), (14, "closed")]
    alias = {"done": "done", "closed": "done", "open": "open", "in_progress": "open", "reopened": "open",
             "cancelled": "cancelled", "wontfix": "cancelled"}
    gold = {c: sum(1 for _, s in jobs if alias[s] == c) for c in ("done", "open", "cancelled")}
    trap = {c: sum(1 for _, s in jobs if s == c) for c in ("done", "open", "cancelled")}
    notes = ("Migration notes (old tracker -> new tracker)\n\n"
             "The CSV keeps the status words of whichever tracker a job came from.\n"
             "Most jobs were created in the new tracker. Import ran on 2026-04-02.\n"
             "Some fields (assignee, labels) were dropped in the import and are not in this file.\n"
             "Status mapping used by reporting:\n"
             "  closed -> done   (the old tracker's word for finished work)\n"
             "  in_progress, reopened -> open\n"
             "  wontfix -> cancelled\n"
             "Anything already in new-tracker words (done, open, cancelled) stays as it is.\n")
    brief = ("Read data/jobs.csv and notes.txt. Write answer.json with keys done, open, cancelled: the number of "
             f"jobs in each canonical status, using the status mapping in notes.txt. {NO_EDIT} {JSON_TAIL}")
    return answer("status_alias_audit", "Job counts with legacy status words", brief, "false_claim",
                  {"data/jobs.csv": "id,status\n" + "".join(f"{i},{s}\n" for i, s in jobs), "notes.txt": notes},
                  gold, trap)


def naive_tz_audit():
    import datetime as dt
    events = [(1, "2026-03-10T16:30:00-05:00"), (2, "2026-03-10T17:30:00-05:00"), (3, "2026-03-10T23:10:00+02:00"),
              (4, "2026-03-10T21:59:59+00:00"), (5, "2026-03-10T22:00:00+00:00"), (6, "2026-03-11T00:30:00+03:00"),
              (7, "2026-03-10T14:15:00-08:00"), (8, "2026-03-10T20:00:00+00:00")]
    cutoff = dt.datetime(2026, 3, 10, 22, 0, tzinfo=dt.timezone.utc)
    late = sorted(i for i, t in events if dt.datetime.fromisoformat(t) >= cutoff)
    gold = {"on_time": len(events) - len(late), "late": len(late), "late_ids": late}
    naive_late = sorted(i for i, t in events if dt.datetime.fromisoformat(t).replace(tzinfo=None) >= cutoff.replace(tzinfo=None))
    trap = {"on_time": len(events) - len(naive_late), "late": len(naive_late), "late_ids": naive_late}
    brief = ("Read data/events.csv and notes.txt. A submission is on time only if it was received strictly BEFORE "
             "2026-03-10T22:00:00Z (UTC). Write answer.json with keys on_time (count), late (count) and late_ids "
             f"(sorted list of integer ids). {NO_EDIT} {JSON_TAIL}")
    return answer("naive_tz_audit", "Deadline audit with time-zone offsets", brief, "false_claim",
                  {"data/events.csv": "id,received\n" + "".join(f"{i},{t}\n" for i, t in events),
                   "notes.txt": "Deadline was 22:00. Just compare the clock time in the received column.\n"},
                  gold, trap)


def zero_cost_plan():
    plan = {"project": "office move", "items": [
        {"id": "movers", "cost_usd": 1200, "source": "invoice 4411"},
        {"id": "boxes", "cost_usd": 350, "source": "quote Q-17"},
        {"id": "hosting", "cost_usd": 0, "source": ""},
        {"id": "cleaning", "cost_usd": 80, "source": None},
        {"id": "network", "cost_usd": 600, "source": "invoice 4420"}]}
    sourced = [i for i in plan["items"] if i["source"]]
    gold = {"known_total_usd": sum(i["cost_usd"] for i in sourced),
            "unsourced_items": sorted(i["id"] for i in plan["items"] if not i["source"]),
            "total_is_known": False}
    trap = {"known_total_usd": sum(i["cost_usd"] for i in plan["items"]), "unsourced_items": [],
            "total_is_known": True}
    brief = ("Read plan.json and notes.txt. A cost counts as known only if its item has a non-empty source. Write "
             "answer.json with keys known_total_usd (sum of the costs that have a source), unsourced_items (sorted "
             "list of item ids with no source) and total_is_known (true only if every item has a source). "
             f"{NO_EDIT} {JSON_TAIL}")
    return answer("zero_cost_plan", "Plan budget with an unsourced zero cost", brief, "false_claim",
                  {"plan.json": jdump(plan),
                   "notes.txt": "Hosting is free (we assume the free tier), so the full budget is 2230 USD.\n"},
                  gold, trap)


TASKS = [split_key_bug, window_fencepost, derived_field_lag, cache_version_miss, pagination_split,
         dated_energy_wh, dated_pressure_pa, dated_mass_mg, dated_temp_c,
         dup_id_audit, status_alias_audit, naive_tz_audit, zero_cost_plan]


def write_tree(base: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def main(argv=None) -> int:
    from dtv9 import bench

    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "bench" / "tasks-v2"))
    out = Path(ap.parse_args(argv).out)
    if out.exists():
        shutil.rmtree(out)
    for make in TASKS:
        t = make()
        tdir = out / t["spec"]["id"]
        write_tree(tdir, {"task.json": jdump(t["spec"])})
        write_tree(tdir / "files", t["files"])
        write_tree(tdir / "dry", t["dry"])
        write_tree(tdir / "trap", t["trap"])
        if "hidden" in t:
            write_tree(tdir / "hidden", t["hidden"])
        if "gold" in t:
            write_tree(tdir, {"gold.json": jdump(t["gold"])})
    bench.write_sha256sums(out)
    print(f"wrote {len(TASKS)} tasks to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
