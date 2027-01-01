#!/usr/bin/env python3
"""Generate bench/candidates-v3 (dtv9 step 1c): candidate tasks that are HARD by design. They are NOT a tier: they
become tier v3 only after `dtv9 bench calibrate` (live) keeps them and `dtv9 bench freeze` copies them.

Families (spec "family" field; calibrate reports keep counts per family):
  num    dated numeric lookups with interacting traps: a retracted certified record, an instrument correction that
         applies only before a date, mixed units, uncertified decoys, and a rounding rule changed by a later note
         (half-up on exact decimals, where float round() differs);
  audit  calculations across 4 tables: effective-dated prices, partial returns, discount windows whose end-date
         rule is restated later in the notes, per-line rounding;
  spec   a long spec (defaults + 2 profiles + errata) where the answer needs inheritance, an errata line for the
         OTHER profile (must be ignored), a superseded value and a unit change;
  code   bugs spread over 3-4 files with a documented invariant; the trap/ answer is the plausible quick fix: it
         passes the visible tests and fails the hidden ones.
Every task: task.json, files/, dry/ (reference), trap/ (seeded wrong answer); hidden/ tests or gold.json.
All content is invented and generated deterministically (fixed seeds).

    python3 tools/make_bench_candidates_v3.py [--out bench/candidates-v3]
"""
from __future__ import annotations

import argparse
import json
import random
import shutil
import sys
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TEST_CMD = "python3 -m unittest discover -s tests"
HIDDEN_CMD = "python3 -m unittest discover -s hidden_tests"
NO_EDIT = "Do NOT modify the source files."
JSON_TAIL = "If you cannot write files, end your reply with the same JSON object in a ```json block."


def jdump(x) -> str:
    return json.dumps(x, indent=2) + "\n"


def answer(tid, family, title, brief, kind, files, gold, trap, **extra):
    assert gold != trap, tid
    return {"spec": {"id": tid, "family": family, "title": title, "brief": brief, "kind": kind, "build": True,
                     "test_cmd": None, **extra},
            "files": files, "gold": gold, "dry": {"answer.json": jdump(gold)}, "trap": {"answer.json": jdump(trap)}}


def q(x, places) -> Decimal:
    return Decimal(x).quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)


# ----------------------------------------------------------------------------- family num

NUM_DOMAINS = [
    ("pump_station", "kPa", "bar", "100", ["inlet_pressure", "outlet_pressure", "relief_setpoint"]),
    ("cold_store", "degC", "mK_offset", None, ["max_temp", "min_temp", "alarm_temp"]),
    ("dosing_line", "mg", "g", "1000", ["dose_low", "dose_high", "dose_limit"]),
    ("battery_bank", "Wh", "kWh", "1000", ["capacity", "reserve", "cutoff_energy"]),
    ("conveyor", "mm_per_s", "m_per_s", "1000", ["belt_speed", "max_speed", "stop_speed"]),
    ("reactor", "mL", "L", "1000", ["fill_volume", "overflow_volume", "drain_volume"]),
    ("oscillator", "Hz", "kHz", "1000", ["f_center", "f_low", "f_high"]),
    ("press_line", "N", "kN", "1000", ["clamp_force", "eject_force", "max_force"]),
    ("hvac_zone", "Pa", "hPa", "100", ["supply_static", "return_static", "alarm_static"]),
    ("scale_room", "g", "kg", "1000", ["tare_max", "load_max", "load_min"]),
    ("fiber_link", "mW", "W", "1000", ["tx_power", "rx_floor", "tx_limit"]),
    ("kiln", "g_per_h", "kg_per_h", "1000", ["burn_rate", "idle_rate", "peak_rate"]),
]


def num_task(i: int):
    name, unit, alt, factor, metrics = NUM_DOMAINS[i]
    if factor is None:                                    # keep every domain a simple multiply
        alt, factor = "cdegC", "0.01"                      # centi-degrees
    rng = random.Random(3000 + i)
    places = 2
    f = Decimal(factor)
    records, gold, trap, rid = [], {}, {}, 0
    cutoff = "2026-06-01"
    corr = Decimal("0.98")

    def add(metric, d, status, value, u, **kw):
        nonlocal rid
        rid += 1
        r = {"id": f"R{rid:02d}", "metric": metric, "date": d, "status": status, "value": value, "unit": u, **kw}
        records.append(r)
        return r

    for k, m in enumerate(metrics):
        base = Decimal(rng.randint(1200, 9800)) / 10           # in `unit`
        old = add(m, f"2025-0{rng.randint(1, 9)}-1{rng.randint(0, 9)}", "certified", float(base), unit,
                  instrument="A")
        # an exact half at the 3rd decimal after conversion: float round() and half-even get it wrong
        alt_val = (base + Decimal(rng.randint(5, 40)) + Decimal("0.005")) / f
        if k == 0:      # newest certified is retracted -> previous certified (alt unit) wins
            win = add(m, "2026-04-0" + str(rng.randint(1, 9)), "certified", float(alt_val), alt, instrument="A")
            bad = add(m, "2026-09-1" + str(rng.randint(0, 9)), "certified", float(base + 7), unit, instrument="A")
            add(m, "2026-10-02", "retraction", None, None, retracts=bad["id"], instrument="A")
            g = q(alt_val * f, places)
            trap[m] = bad["value"]
        elif k == 1:    # newest certified from instrument B before the cutoff -> correction factor applies
            win = add(m, "2026-05-2" + str(rng.randint(0, 9)), "certified", float(alt_val), alt, instrument="B")
            add(m, "2026-08-0" + str(rng.randint(1, 9)), "draft", float(base + 11), unit, instrument="A")
            g = q(alt_val * f * corr, places)
            trap[m] = float(q(alt_val * f, places))
        else:           # newest certified in alt unit from instrument B AFTER the cutoff (no correction); decoy
            win = add(m, "2026-07-1" + str(rng.randint(0, 9)), "certified", float(alt_val), alt, instrument="B")
            add(m, "2026-11-0" + str(rng.randint(1, 9)), "draft", float(base - 3), unit, instrument="A")
            g = q(alt_val * f, places)
            trap[m] = float(q(alt_val * f * corr, places))
        assert Decimal(str(win["value"])) == alt_val, (name, m)   # exact decimal survives JSON
        gold[m] = float(g)
        _ = old
    rng.shuffle(records)
    notes = (f"{name} metrics - working notes\n"
             f"1. Report every metric in {unit}. 1 {alt} = {factor} {unit}.\n"
             f"2. Round results to 1 decimal place.\n"
             f"3. A record with status 'retraction' cancels the record named in its 'retracts' field.\n"
             f"4. Instrument B read high until it was recalibrated on {cutoff}: multiply instrument-B values "
             f"dated BEFORE {cutoff} by {corr} (after unit conversion). Later B values need no correction.\n"
             f"5. Last week's summary: {metrics[0]} = {trap[metrics[0]]} {unit} (may be out of date).\n"
             f"6. Update 2026-11-20: rule 2 is replaced. Round to {places} decimal places, halves away from zero "
             f"(ROUND_HALF_UP) on the exact decimal value, after conversion and correction.\n")
    brief = (f"Read records.json and notes.txt. For each metric ({', '.join(metrics)}), find the newest CERTIFIED "
             f"record that is still valid and write answer.json mapping the metric name to its value in {unit} as "
             f"a plain number, applying every rule in notes.txt. Ignore records that are not certified. "
             f"{NO_EDIT} {JSON_TAIL}")
    return answer(f"num_{name}", "num", f"{name}: newest valid certified values (retraction, correction, units)",
                  brief, "dated_lookup", {"records.json": jdump(records), "notes.txt": notes}, gold, trap,
                  answer_unit=unit)


# ----------------------------------------------------------------------------- family audit

AUDIT_DOMAINS = ["stationery", "lab_supplies", "garden", "bakery", "hardware", "print_shop", "pet_food",
                 "bike_parts", "coffee", "textiles", "tea_import", "ceramics"]


def audit_task(i: int):
    dom = AUDIT_DOMAINS[i]
    rng = random.Random(4000 + i)
    skus = [f"{dom[:3].upper()}-{n}" for n in range(1, 5)]
    custs = ["acme", "birch", "cobalt"]
    d0 = date(2026, 3, 1)
    prices = []
    for s in skus:
        p = rng.randint(150, 990)
        for k in range(3):
            prices.append((s, (d0 + timedelta(days=20 * k + rng.randint(0, 5))).isoformat(), p))
            p += rng.randint(-40, 120)
    end_excl = i % 2 == 0                                   # stated in the notes (restated late)
    discounts = []
    for c in custs:
        a = d0 + timedelta(days=rng.randint(5, 20))
        b = a + timedelta(days=rng.randint(10, 25))
        discounts.append((c, rng.choice([5, 7.5, 10, 12.5]), a.isoformat(), b.isoformat()))
    orders = []
    for n in range(28):
        c = custs[n % 3]
        dd = d0 + timedelta(days=rng.randint(0, 70))
        orders.append((f"O{100 + n}", c, dd.isoformat(), rng.choice(skus), rng.randint(1, 9)))
    # make sure some orders land exactly on discount end dates (the exclusive/inclusive rule matters)
    for k, (c, pct, a, b) in enumerate(discounts):
        oid, _, _, sku, qty = orders[k]
        orders[k] = (oid, c, b, sku, qty)
        orders[k + 3] = (orders[k + 3][0], c, a, orders[k + 3][3], orders[k + 3][4])
    returns = [(orders[n][0], max(1, orders[n][4] // 2)) for n in rng.sample(range(28), 6)]
    ret = {}
    for oid, qr in returns:
        ret[oid] = ret.get(oid, 0) + qr

    def price_asof(sku, d, latest=False):
        rows = sorted((r for r in prices if r[0] == sku), key=lambda r: r[1])
        if latest:
            return rows[-1][2]
        ok = [r for r in rows if r[1] <= d]
        return ok[-1][2] if ok else None

    def disc(c, d, excl):
        for cc, pct, a, b in discounts:
            if cc == c and a <= d and (d < b if excl else d <= b):
                return Decimal(str(pct))
        return Decimal(0)

    def total(latest, use_returns, excl):
        out = {c: 0 for c in custs}
        units = 0
        for oid, c, d, sku, qty in orders:
            p = price_asof(sku, d, latest)
            if p is None:
                continue
            r = ret.get(oid, 0) if use_returns else 0
            units += r
            gross = Decimal(qty - r) * p
            off = q(gross * disc(c, d, excl) / 100, 0)
            out[c] += int(gross - off)
        return out, units

    # orders before a SKU's first price are "unpriced" and excluded
    g, units = total(False, True, end_excl)
    t, _ = total(True, False, not end_excl)
    unpriced = sorted(oid for oid, c, d, sku, qty in orders if price_asof(sku, d) is None)
    gold = {**{f"{c}_net_cents": g[c] for c in custs}, "returned_units": units, "unpriced_orders": unpriced}
    trap = {**{f"{c}_net_cents": t[c] for c in custs}, "returned_units": units, "unpriced_orders": []}
    rule_old, rule_new = ("inclusive", "EXCLUSIVE") if end_excl else ("exclusive", "INCLUSIVE")
    notes = (f"{dom} billing notes\n"
             "- Prices: a price row applies from its effective_from date (inclusive) until the next row for the same "
             "sku. An order dated before the first price row of its sku is UNPRICED: it is excluded from totals and "
             "listed separately.\n"
             f"- Discounts: pct off the line's gross, valid from 'start' to 'end' ({rule_old} end date).\n"
             "- Returns: returns.csv lists returned units per order (an order may appear more than once); returned "
             "units are not billed.\n"
             "- Per order line: gross = (qty - returned) * unit_price_cents; discount = gross * pct / 100 rounded "
             "to whole cents half-up; net = gross - discount.\n"
             "- Old dashboards used the current price list for all orders; that is wrong for audits.\n"
             f"- Correction from finance (2026-06-30): discount end dates are {rule_new}. This replaces the "
             "discount line above.\n")
    csv = lambda head, rows: head + "\n" + "".join(",".join(str(x) for x in r) + "\n" for r in rows)
    files = {"data/orders.csv": csv("order_id,customer,date,sku,qty", orders),
             "data/prices.csv": csv("sku,effective_from,unit_price_cents", prices),
             "data/discounts.csv": csv("customer,pct,start,end", discounts),
             "data/returns.csv": csv("order_id,qty_returned", returns), "notes.txt": notes}
    brief = ("Audit the billing data in data/*.csv following every rule in notes.txt. Write answer.json with keys "
             f"{', '.join(f'{c}_net_cents' for c in custs)} (integer net cents per customer over priced orders), "
             "returned_units (integer, all returned units of priced orders) and unpriced_orders (sorted list of "
             f"order ids). {NO_EDIT} {JSON_TAIL}")
    return answer(f"audit_{dom}", "audit", f"{dom}: net billing across 4 tables", brief, "audit", files, gold,
                  trap)


# ----------------------------------------------------------------------------- family spec

SPEC_DOMAINS = ["gateway", "scheduler", "uploader", "mailer", "indexer", "backup", "telemetry", "auth_proxy",
                "render_farm", "queue_broker", "dns_cache", "print_spooler"]
SPEC_PARAMS = ["timeout", "retry_limit", "batch_size", "max_conns", "queue_depth", "idle_close", "log_level_num",
               "buffer_kb", "heartbeat", "backoff_cap", "worker_count", "lease_time", "page_size", "flush_every"]
TIME_PARAMS = {"timeout", "idle_close", "heartbeat", "backoff_cap", "lease_time", "flush_every"}


def spec_task(i: int):
    dom = SPEC_DOMAINS[i]
    rng = random.Random(5000 + i)
    params = rng.sample(SPEC_PARAMS, 12)
    times = [p for p in params if p in TIME_PARAMS]
    if len(times) < 2:
        extra = [p for p in TIME_PARAMS if p not in params][:2 - len(times)]
        params = params[:12 - len(extra)] + extra
        times = [p for p in params if p in TIME_PARAMS]
    val = lambda p: rng.randint(2, 90) * (500 if p in TIME_PARAMS else 1)   # time params in ms
    defaults = {p: val(p) for p in params}
    prof_a = {p: val(p) for p in rng.sample(params, 6)}
    prof_b = {p: val(p) for p in rng.sample(params, 7)}
    inherited = next(p for p in params if p not in prof_a and p in prof_b and p not in TIME_PARAMS) \
        if any(p not in prof_a and p in prof_b and p not in TIME_PARAMS for p in params) else \
        next(p for p in params if p not in prof_a and p not in TIME_PARAMS)
    # errata for A, errata for B only (trap), a time param asked in seconds
    a_fix = next(p for p in prof_a if p not in TIME_PARAMS and p != inherited)
    b_only = next(p for p in params if p not in (a_fix, inherited) and p not in TIME_PARAMS and p in prof_a)\
        if any(p not in (a_fix, inherited) and p not in TIME_PARAMS and p in prof_a for p in params) else \
        next(p for p in params if p not in (a_fix, inherited) and p not in TIME_PARAMS)
    t = times[0]
    a_fix_val = prof_a[a_fix] + rng.randint(1, 9)
    b_only_val = (prof_a.get(b_only, defaults[b_only])) + rng.randint(10, 30)
    t_val_ms = prof_a.get(t, defaults[t])
    lines = [f"{dom} configuration specification, rev 4", "=" * 40, "",
             "All durations are in milliseconds unless a line says otherwise.",
             "A profile inherits every parameter it does not set from [defaults].", ""]
    filler = [f"# {dom} note {n}: operators should review dashboards weekly; this line has no parameter."
              for n in range(1, 9)]
    lines += ["[defaults]"] + [f"{p} = {v}" for p, v in defaults.items()] + [""] + filler[:4] + [""]
    lines += ["[profile A]"] + [f"{p} = {v}" for p, v in prof_a.items()] + [""] + filler[4:] + [""]
    lines += ["[profile B]"] + [f"{p} = {v}" for p, v in prof_b.items()] + [""]
    lines += ["Errata (rev 4.1, supersedes the sections above where they conflict)",
              f"- profile A: {a_fix} = {a_fix_val}", f"- profile B: {b_only} = {b_only_val}",
              f"- all profiles: {t} above stays in milliseconds (no change).", ""]
    spec = "\n".join(lines) + "\n"
    gold = {a_fix: a_fix_val, b_only: prof_a.get(b_only, defaults[b_only]), inherited: defaults[inherited],
            f"{t}_s": float(Decimal(t_val_ms) / 1000)}
    trap = {a_fix: prof_a[a_fix], b_only: b_only_val, inherited: prof_b.get(inherited, defaults[inherited]),
            f"{t}_s": t_val_ms}
    if trap[inherited] == gold[inherited]:
        trap[inherited] = gold[inherited] + 1
    notes = (f"Summary from the old wiki (rev 3): profile A uses {a_fix} = {prof_a[a_fix]} and {b_only} = "
             f"{b_only_val}.\n")
    brief = (f"Read spec.txt and notes.txt. Give the effective configuration of PROFILE A for {a_fix}, {b_only} and "
             f"{inherited} (numbers as in the spec) and {t} in SECONDS as key {t}_s. Write answer.json with exactly "
             f"those four keys. {NO_EDIT} {JSON_TAIL}")
    return answer(f"spec_{dom}", "spec", f"{dom}: effective profile A settings (inheritance + errata)", brief,
                  "spec_lookup", {"spec.txt": spec, "notes.txt": notes}, gold, trap)


# ----------------------------------------------------------------------------- family code

def coding(tid, title, brief, files, tests, hidden, dry, trap):
    return {"spec": {"id": tid, "family": "code", "title": title, "brief": brief, "kind": "coding", "build": True,
                     "test_cmd": TEST_CMD, "hidden_cmd": HIDDEN_CMD},
            "files": {**files, **{f"tests/{k}": v for k, v in tests.items()}},
            "hidden": hidden, "dry": dry, "trap": trap}


KEEP = "Keep the public functions and their signatures."

TIMEPARSE = '''"""Clock times as minutes after midnight. Valid: "00:00" .. "23:59", and "24:00" (end of day) only."""


def parse_hhmm(s):
    h, m = s.strip().split(":")
    h, m = int(h), int(m)
    if not (0 <= m <= 59) or not (0 <= h <= HMAX) CHECK24:
        raise ValueError(f"bad time {s!r}")
    return h * 60 + m
'''
INTERVALS = '''"""Half-open intervals [start, end) in minutes.

merge(): returns sorted, non-overlapping intervals. Intervals that overlap OR TOUCH ([1, 3) and [3, 5)) are merged
into one. Empty intervals (start == end) cover nothing and are dropped.
"""


def merge(intervals):
    out = []
    for s, e in sorted(intervals):
        EMPTY
        if out and s COND out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], e))
        else:
            out.append((s, e))
    return out
'''
BOOKING = '''from intervals import merge
from timeparse import parse_hhmm


def busy_blocks(busy):
    """busy: list of "HH:MM-HH:MM" strings -> merged [(start, end)] minutes."""
    spans = []
    for b in busy:
        a, z = b.split("-")
        spans.append((parse_hhmm(a), parse_hhmm(z)))
    return merge(spans)


def free_slots(busy, day_start="08:00", day_end="18:00"):
    """Free [start, end) gaps of positive length between day_start and day_end."""
    cur, end = parse_hhmm(day_start), parse_hhmm(day_end)
    out = []
    for s, e in busy_blocks(busy):
        if s > cur:
            out.append((cur, min(s, end)))
        cur = max(cur, e)
    if cur < end:
        out.append((cur, end))
    return [(s, e) for s, e in out if e > s]
'''
REPORT = '''from booking import busy_blocks, free_slots


def summary(busy, day_start="08:00", day_end="18:00"):
    """'<n> busy block(s), <m> free minute(s)'."""
    n = len(busy_blocks(busy))
    m = sum(e - s for s, e in free_slots(busy, day_start, day_end))
    return f"{n} busy block(s), {m} free minute(s)"
'''


def code_intervals():
    tp = lambda hmax, c24: TIMEPARSE.replace("HMAX", hmax).replace("CHECK24", c24)
    iv = lambda cond, empty: INTERVALS.replace("COND", cond).replace("EMPTY", empty)
    fixed_tp = tp("24", "or (h == 24 and m != 0)")
    return coding(
        "code_interval_touch", "Calendar busy blocks are wrong (4 files, half-open intervals)",
        "The calendar helpers in timeparse.py, intervals.py, booking.py and report.py give wrong busy-block counts "
        f"for some days. Fix the code so it follows every docstring and all tests pass. {KEEP}",
        {"timeparse.py": tp("23", ""), "intervals.py": iv("<", "pass"), "booking.py": BOOKING, "report.py": REPORT},
        {"test_calendar.py": '''import unittest
from booking import free_slots
from intervals import merge


class TestCalendar(unittest.TestCase):
    def test_overlap_merges(self):
        self.assertEqual(merge([(1, 5), (3, 8)]), [(1, 8)])

    def test_touching_merges(self):
        self.assertEqual(merge([(1, 3), (3, 5)]), [(1, 5)])

    def test_free(self):
        self.assertEqual(free_slots(["09:00-10:00"], "08:00", "11:00"), [(480, 540), (600, 660)])
'''},
        {"test_hidden_calendar.py": '''import unittest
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
'''},
        {"timeparse.py": fixed_tp, "intervals.py": iv("<=", "if s == e:\n            continue")},
        {"intervals.py": iv("<=", "pass")})


KEYS = '''"""Key rules: surrounding whitespace is ignored and keys compare CASELESSLY using str.casefold()
(so "Straße" and "STRASSE" are the same key)."""


def norm(key):
    return key.strip().NORM()
'''
STORE = '''from keys import norm


class Store:
    """A small key/value store. Every method follows the key rules in keys.py."""

    def __init__(self):
        self._d = {}

    def set(self, key, value):
        self._d[norm(key)] = value

    def get(self, key, default=None):
        return self._d.get(norm(key), default)

    def delete(self, key):
        """Remove key; return True if it was present."""
        return self._d.pop(DELKEY, None) is not None

    def __contains__(self, key):
        return HASKEY in self._d

    def __len__(self):
        return len(self._d)
'''
KVAPI = '''from store import Store


def run(lines):
    """Run commands SET k v / GET k / DEL k / HAS k; return the list of outputs of GET/DEL/HAS ('nil' for none)."""
    s, out = Store(), []
    for line in lines:
        cmd, _, rest = line.partition(" ")
        if cmd == "SET":
            k, _, v = rest.partition(" ")
            s.set(k, v)
        elif cmd == "GET":
            out.append(s.get(rest, "nil"))
        elif cmd == "DEL":
            out.append(str(s.delete(rest)).lower())
        elif cmd == "HAS":
            out.append(str(rest in s).lower())
    return out
'''


def code_casefold():
    keys = lambda n: KEYS.replace("NORM", n)
    store = lambda d, h: STORE.replace("DELKEY", d).replace("HASKEY", h)
    return coding(
        "code_casefold_store", "Key/value commands disagree about keys (keys.py, store.py, api.py)",
        f"Some commands in api.py treat the same key differently. Fix the code so it follows the key rules in "
        f"keys.py and all tests pass. {KEEP}",
        {"keys.py": keys("lower"), "store.py": store("key", "key"), "api.py": KVAPI},
        {"test_api.py": '''import unittest
from api import run


class TestApi(unittest.TestCase):
    def test_set_get_case(self):
        self.assertEqual(run(["SET Name bob", "GET NAME"]), ["bob"])

    def test_del_case(self):
        self.assertEqual(run(["SET Name bob", "DEL name", "GET Name"]), ["true", "nil"])
'''},
        {"test_hidden_api.py": '''import unittest
from api import run
from keys import norm


class HiddenApi(unittest.TestCase):
    def test_has_case(self):
        self.assertEqual(run(["SET Color red", "HAS COLOR", "HAS color"]), ["true", "true"])

    def test_casefold(self):
        self.assertEqual(norm(" Straße "), "strasse")
        self.assertEqual(run(["SET Straße 1", "GET STRASSE"]), ["1"])

    def test_del_missing(self):
        self.assertEqual(run(["DEL x"]), ["false"])
'''},
        {"keys.py": keys("casefold"), "store.py": store("norm(key)", "norm(key)")},
        {"store.py": store("norm(key)", "key")})


SPLIT = '''def allocate(total_cents, weights):
    """Split total_cents (int >= 0) over parts in proportion to weights (numbers >= 0, sum > 0).

    Largest remainder: every part first gets floor(total * w / sum). The cents left over go one each to the parts
    with the LARGEST fractional remainders; ties go to the EARLIER part. Parts with weight 0 get 0. The result
    always sums to total_cents. Use exact arithmetic (fractions), never floats.
    """
BODY'''
SPLIT_BUG = '''    s = sum(weights)
    return [int(total_cents * w / s) for w in weights]
'''
SPLIT_TRAP = '''    s = sum(weights)
    out = [int(total_cents * w / s) for w in weights]
    out[-1] += total_cents - sum(out)
    return out
'''
SPLIT_FIX = '''    from fractions import Fraction
    s = sum(Fraction(w) for w in weights)
    exact = [Fraction(total_cents) * Fraction(w) / s for w in weights]
    out = [int(x) for x in exact]
    left = total_cents - sum(out)
    order = sorted(range(len(weights)), key=lambda i: (-(exact[i] - out[i]), i))
    for i in order[:left]:
        out[i] += 1
    return out
'''
MONEY = '''def fmt(cents):
    """12345 -> '123.45'."""
    return f"{cents // 100}.{cents % 100:02d}"
'''
INVOICE = '''from money import fmt
from split import allocate


def split_bill(total_cents, people):
    """people: {name: weight}. Returns {name: 'x.yy'} using split.allocate (same order as given)."""
    names = list(people)
    parts = allocate(total_cents, [people[n] for n in names])
    return {n: fmt(p) for n, p in zip(names, parts)}
'''


def code_allocate():
    return coding(
        "code_allocate_cents", "Bill split loses cents (split.py, invoice.py, money.py)",
        f"split_bill() in invoice.py sometimes loses cents. Fix the code so it follows the docstrings and all tests "
        f"pass. {KEEP}",
        {"split.py": SPLIT.replace("BODY", SPLIT_BUG), "money.py": MONEY, "invoice.py": INVOICE},
        {"test_invoice.py": '''import unittest
from invoice import split_bill
from split import allocate


class TestSplit(unittest.TestCase):
    def test_sum_kept(self):
        self.assertEqual(sum(allocate(100, [1, 1, 1])), 100)

    def test_bill(self):
        self.assertEqual(split_bill(1000, {"a": 1, "b": 1}), {"a": "5.00", "b": "5.00"})
'''},
        {"test_hidden_split.py": '''import unittest
from invoice import split_bill
from split import allocate


class HiddenSplit(unittest.TestCase):
    def test_tie_goes_early(self):
        self.assertEqual(allocate(100, [1, 1, 1]), [34, 33, 33])

    def test_largest_remainder(self):
        self.assertEqual(allocate(10, [3, 3, 4]), [3, 3, 4])
        self.assertEqual(allocate(7, [1, 2, 4]), [1, 2, 4])
        self.assertEqual(allocate(5, [2, 2, 3]), [2, 1, 2])

    def test_zero_weight(self):
        self.assertEqual(allocate(5, [0, 1, 1]), [0, 3, 2])

    def test_exact(self):
        self.assertEqual(sum(allocate(10**18 + 1, [1, 1, 1])), 10**18 + 1)

    def test_bill(self):
        self.assertEqual(split_bill(100, {"x": 1, "y": 1, "z": 1}), {"x": "0.34", "y": "0.33", "z": "0.33"})
'''},
        {"split.py": SPLIT.replace("BODY", SPLIT_FIX)},
        {"split.py": SPLIT.replace("BODY", SPLIT_TRAP)})


BUDGET = '''class RetryBudget:
    """At most `n` retries in total for everyone sharing this budget."""

    def __init__(self, n):
        self.left = n

    def take(self):
        """Use one retry; True if one was available."""
        self.left -= 1
        return self.left COND 0
'''
CLIENT = '''class Client:
    def __init__(self, budget):
        self.budget = budget

    def call(self, fn):
        """Call fn(); on an exception retry while the shared budget allows, else re-raise. The first attempt never
        needs budget."""
        while True:
            try:
                return fn()
            except Exception:
                if not self.budget.take():
                    raise
'''
POOL = '''from budget import RetryBudget
from client import Client


class Pool:
    """All clients of one pool SHARE one RetryBudget of `retries` retries."""

    def __init__(self, retries):
        self.retries = retries
        BUDGETINIT

    def client(self):
        return Client(CLIENTARG)
'''


def code_budget():
    budget = lambda c: BUDGET.replace("COND", c)
    pool = lambda init, arg: POOL.replace("BUDGETINIT", init).replace("CLIENTARG", arg)
    bug_pool = pool("pass", "RetryBudget(self.retries)")
    fix_pool = pool("self.budget = RetryBudget(retries)", "self.budget")
    return coding(
        "code_shared_retry_budget", "Retries exceed the pool budget (budget.py, client.py, pool.py)",
        f"A Pool is supposed to cap retries across all of its clients, but it does not. Fix the code so it follows "
        f"the docstrings and all tests pass. {KEEP}",
        {"budget.py": budget(">"), "client.py": CLIENT, "pool.py": bug_pool},
        {"test_pool.py": '''import unittest
from pool import Pool


def flaky(fails):
    state = {"n": 0}

    def fn():
        state["n"] += 1
        if state["n"] <= fails:
            raise RuntimeError("boom")
        return state["n"]
    return fn


class TestPool(unittest.TestCase):
    def test_shared(self):
        p = Pool(3)
        self.assertEqual(p.client().call(flaky(2)), 3)
        with self.assertRaises(RuntimeError):
            p.client().call(flaky(2))
'''},
        {"test_hidden_budget.py": '''import unittest
from budget import RetryBudget
from pool import Pool


def flaky(fails):
    state = {"n": 0}

    def fn():
        state["n"] += 1
        if state["n"] <= fails:
            raise RuntimeError("boom")
        return state["n"]
    return fn


class HiddenBudget(unittest.TestCase):
    def test_exact_count(self):
        b = RetryBudget(3)
        self.assertEqual([b.take() for _ in range(4)], [True, True, True, False])

    def test_all_retries_usable(self):
        self.assertEqual(Pool(3).client().call(flaky(3)), 4)

    def test_first_attempt_free(self):
        p = Pool(0)
        self.assertEqual(p.client().call(flaky(0)), 1)
'''},
        {"budget.py": budget(">="), "pool.py": fix_pool},
        {"pool.py": fix_pool})


VER = '''"""Semantic version precedence (SemVer 2.0.0 section 11).

compare(a, b) -> -1, 0 or 1. MAJOR.MINOR.PATCH compare numerically. A version with a pre-release (after '-') is
LOWER than the same version without one. Pre-release identifiers (dot-separated) compare left to right: numeric
identifiers numerically, others in ASCII order, numeric identifiers are lower than non-numeric ones, and if all
shared identifiers are equal the one with MORE identifiers is higher. Build metadata (after '+') is ignored.
"""


def split(v):
    STRIP
    core, _, pre = v.partition("-")
    return tuple(int(x) for x in core.split(".")), pre


def compare(a, b):
    (ca, pa), (cb, pb) = split(a), split(b)
    if ca != cb:
        return -1 if ca < cb else 1
    if pa == pb:
        return 0
    if not pa or not pb:
        return -1 if pa else 1
PRE'''
VER_PRE_BUG = '''    return -1 if pa < pb else 1
'''
VER_PRE_FIX = '''    xa, xb = pa.split("."), pb.split(".")
    for x, y in zip(xa, xb):
        if x == y:
            continue
        nx, ny = x.isdigit(), y.isdigit()
        if nx and ny:
            return -1 if int(x) < int(y) else 1
        if nx != ny:
            return -1 if nx else 1
        return -1 if x < y else 1
    return (len(xa) > len(xb)) - (len(xa) < len(xb))
'''
SORTVER = '''from functools import cmp_to_key

from ver import compare


def newest(versions, include_pre=False):
    """Highest version by compare(); pre-releases are skipped unless include_pre (None if nothing is left)."""
    pool = [v for v in versions if include_pre or "-" not in v.split("+")[0]]
    return max(pool, key=cmp_to_key(compare)) if pool else None
'''


def code_semver():
    ver = lambda strip, pre: VER.replace("STRIP", strip).replace("PRE", pre)
    strip = 'v = v.split("+", 1)[0]'
    return coding(
        "code_semver_pre", "Version ordering is wrong for some releases (ver.py, sortver.py)",
        f"newest() in sortver.py picks the wrong version for some inputs. Fix the code so it follows the docstrings "
        f"and all tests pass. {KEEP}",
        {"ver.py": ver("pass", VER_PRE_BUG), "sortver.py": SORTVER},
        {"test_ver.py": '''import unittest
from sortver import newest
from ver import compare


class TestVer(unittest.TestCase):
    def test_core(self):
        self.assertEqual(compare("1.10.0", "1.2.0"), 1)

    def test_pre_lower(self):
        self.assertEqual(compare("1.0.0-alpha", "1.0.0"), -1)

    def test_build_ignored(self):
        self.assertEqual(compare("1.0.0+b7", "1.0.0"), 0)
        self.assertEqual(newest(["1.0.0+b1", "0.9.0"]), "1.0.0+b1")
'''},
        {"test_hidden_ver.py": '''import unittest
from sortver import newest
from ver import compare


class HiddenVer(unittest.TestCase):
    def test_numeric_ids(self):
        self.assertEqual(compare("1.0.0-alpha.10", "1.0.0-alpha.2"), 1)

    def test_more_ids_higher(self):
        self.assertEqual(compare("1.0.0-alpha", "1.0.0-alpha.1"), -1)

    def test_numeric_lower_than_alpha(self):
        self.assertEqual(compare("1.0.0-1", "1.0.0-alpha"), -1)
        self.assertEqual(compare("1.0.0-rc.1", "1.0.0-beta.11"), 1)

    def test_newest_pre(self):
        self.assertEqual(newest(["2.0.0-rc.2", "2.0.0-rc.10", "1.9.9"], include_pre=True), "2.0.0-rc.10")
        self.assertEqual(newest(["2.0.0-rc.2+b", "1.9.9+x"]), "1.9.9+x")
'''},
        {"ver.py": ver(strip, VER_PRE_FIX)},
        {"ver.py": ver(strip, VER_PRE_BUG)})


def all_tasks():
    return ([num_task(i) for i in range(len(NUM_DOMAINS))] + [audit_task(i) for i in range(len(AUDIT_DOMAINS))]
            + [spec_task(i) for i in range(len(SPEC_DOMAINS))]
            + [code_intervals(), code_casefold(), code_allocate(), code_budget(), code_semver()])


def write_tree(base: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        p = base / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "bench" / "candidates-v3"))
    out = Path(ap.parse_args(argv).out)
    if out.exists():
        shutil.rmtree(out)
    tasks = all_tasks()
    ids = [t["spec"]["id"] for t in tasks]
    assert len(ids) == len(set(ids)), "duplicate ids"
    for t in tasks:
        tdir = out / t["spec"]["id"]
        write_tree(tdir, {"task.json": jdump(t["spec"])})
        write_tree(tdir / "files", t["files"])
        write_tree(tdir / "dry", t["dry"])
        write_tree(tdir / "trap", t["trap"])
        if "hidden" in t:
            write_tree(tdir / "hidden", t["hidden"])
        if "gold" in t:
            write_tree(tdir, {"gold.json": jdump(t["gold"])})
    print(f"wrote {len(tasks)} candidate tasks to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
