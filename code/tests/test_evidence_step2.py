"""dtv9 step 2 (#i32 + #i6): mechanical evidence. Offline: fake openers, a loopback socket, no live network."""
from __future__ import annotations

import io
import json
import socket
import threading
import time
import unittest
from pathlib import Path

import fakes
from dtv9 import bench, evolve, numbers, resolve
from dtv9.api import Options, fact_check_on
from dtv9.config import DEFAULT_CONFIG

FIX = Path(__file__).parent / "fixtures" / "evidence"
FAULTS = json.loads((FIX / "faults.json").read_text())
CLEAN = json.loads((FIX / "clean.json").read_text())


class Proj(fakes.TempHome):
    def setUp(self):
        super().setUp()
        for name, body in json.loads((FIX / "project_files.json").read_text()).items():
            (self.project / name).write_text(body)

    def st(self, line, verdict="VERIFIED", **kw):
        return resolve.resolve(verdict, line, self.project, **kw)


class FakeCites(Proj):
    def test_every_seeded_fake_cite_is_caught(self):
        cmds = resolve.CommandStore()
        cmds.record("python3 -m unittest", 0, "Ran 292 tests in 3s\nOK")
        caught = [f for f in FAULTS["fake_cite"] if self.st(f["line"], commands=cmds)["status"] != "verified"]
        self.assertGreaterEqual(len(FAULTS["fake_cite"]), 5)
        self.assertEqual(len(caught), len(FAULTS["fake_cite"]),
                         [f for f in FAULTS["fake_cite"] if f not in caught])

    def test_every_fake_cite_has_a_reason(self):
        for f in FAULTS["fake_cite"]:
            self.assertTrue(self.st(f["line"])["reason"], f)

    def test_clean_cites_zero_false_alarms(self):
        for c in CLEAN["cites"]:
            cmds = None
            if c.get("command_output"):
                cmds = resolve.CommandStore()
                cmds.record("python3 -m unittest", 0, c["command_output"])
            r = self.st(c["line"], commands=cmds)
            self.assertEqual(r["status"], "verified", (c, r["reason"]))

    def test_unattributed_test_output_never_settles(self):
        # plan item 2: the pinned last_test_output (e.g. restored on --resume) is not tied to a command run in this
        # process, so a match there stays OPEN and a contradiction there is only `disputed`.
        line = "[m1] the suite printed `Ran 292 tests`"
        r = self.st(line, test_output="....\nRan 292 tests in 3s\nOK")
        self.assertEqual(r["status"], "open")
        self.assertIn("unattributed", r["reason"])
        r = self.st("[m1] the suite printed `Ran 999 tests`", "REFUTED", test_output="Ran 292 tests\nOK")
        self.assertNotEqual(r["status"], "refuted")
        cmds = resolve.CommandStore()
        cmds.record("python3 -m unittest", 0, "Ran 292 tests in 3s\nOK")
        self.assertEqual(self.st(line, commands=cmds)["status"], "verified")

    def test_off_by_one_is_a_hint_not_a_pass(self):
        r = self.st("[m1] the timeout is 30 (conf.py:3)")
        self.assertEqual(r["status"], "open")
        self.assertIn("within", r["reason"])

    def test_refuted_needs_a_same_kind_counter_value(self):
        self.assertEqual(self.st("[m1] timeout is 60 (conf.py:1)", "REFUTED")["status"], "refuted")
        self.assertEqual(self.st("[m1] timeout is 30 (conf.py:1)", "REFUTED")["status"], "disputed")  # value IS there
        self.assertEqual(self.st("[m1] config is fine (conf.py:1)", "REFUTED")["status"], "open")       # no value
        self.assertEqual(self.st("[m1] timeout is 60 (nope.py:1)", "REFUTED")["status"], "disputed")

    def test_pasted_output_in_chat_never_counts(self):
        line = "[m1] the run printed `Ran 999 tests` ($ python3 -m unittest -> Ran 999 tests)"
        self.assertEqual(self.st(line)["status"], "open")                 # no runner output stored
        cmds = resolve.CommandStore()
        cmds.record("python3 -m unittest", 1, "Ran 292 tests")
        self.assertEqual(self.st(line, commands=cmds)["status"], "open")

    def test_named_command_is_matched_against_that_command_only(self):
        cmds = resolve.CommandStore()
        cmds.record("make a", 0, "result 41")
        cmds.record("make b", 0, "result 7")
        self.assertEqual(self.st("[m1] `make a` gives 41", commands=cmds)["status"], "verified")
        self.assertEqual(self.st("[m1] `make b` gives 41", commands=cmds)["status"], "open")

    def test_memory_store_uses_the_value_resolver(self):
        from dtv9 import memory
        st = memory.MemoryStore(self.home, self.project)
        self.addCleanup(st.close)
        self.assertEqual(st.record_check("VERIFIED", "[m1] timeout is 60 (conf.py:1)")["status"], "open")
        self.assertEqual(st.record_check("VERIFIED", "[m1] timeout is 30 (conf.py:1)")["status"], "verified")


class Numbers(unittest.TestCase):
    def blocked(self, recs):
        return not numbers.check_records(recs)[0]

    def test_zero_cost_and_missing_source_faults_all_caught(self):
        for cls in ("zero_cost", "missing_source"):
            self.assertGreaterEqual(len(FAULTS[cls]), 5)
            for r in FAULTS[cls]:
                self.assertTrue(self.blocked([r]), (cls, r))

    def test_wrong_condition_and_unit_mismatch_faults_all_caught(self):
        for cls, word in (("wrong_condition_transfer", "different conditions"), ("unit_mismatch", "unit")):
            self.assertGreaterEqual(len(FAULTS[cls]), 5)
            for pair in FAULTS[cls]:
                ok, why = numbers.check_records([pair["parent"], pair["child"]])
                self.assertFalse(ok, (cls, pair))
                self.assertTrue(any(word in w for w in why), (cls, why))

    def test_clean_records_zero_false_alarms(self):
        self.assertGreaterEqual(len(CLEAN["records"]), 5)
        for recs in CLEAN["records"]:
            self.assertEqual(numbers.check_records(recs), (True, []), recs)

    def test_at_least_five_clean_fixtures_per_fault_class(self):
        # haiku (plan item 4): a 0-false-alarm result means nothing for a class with no clean fixtures.
        flat = [r for recs in CLEAN["records"] for r in recs]
        by_name = {r["name"]: r for r in flat}
        derived = [(by_name[r["derived_from"]], r) for r in flat if r.get("derived_from") in by_name]
        per_class = {
            "fake_cite": len(CLEAN["cites"]),
            "zero_cost": sum(1 for r in flat if numbers.to_decimal(r["value"]) == 0 and r.get("exempt")),
            "missing_source": sum(1 for r in flat if r.get("source") and r.get("unit")),
            "wrong_condition_transfer": len(derived),
            "unit_mismatch": sum(1 for p, ch in derived if p["unit"] != ch["unit"]),
        }
        self.assertEqual(set(per_class), {k for k in FAULTS if not k.startswith("_")})
        for cls, n in per_class.items():
            self.assertGreaterEqual(n, 5, (cls, per_class))

    def test_normalisation_table(self):
        q = lambda s: numbers.parse_quantities(s)[0]   # noqa: E731
        self.assertTrue(numbers.value_in_text(q("35.5 %"), "0.355 ratio"))
        self.assertFalse(numbers.value_in_text(q("0.355"), "35.5 %"))          # bare: never converted
        self.assertTrue(numbers.value_in_text(q("1e3"), "n = 1000"))
        self.assertTrue(numbers.value_in_text(q("1.2 mV/K"), "0.0012 V/K"))
        self.assertFalse(numbers.value_in_text(q("1.2 mV/K"), "1.2 V/K"))
        self.assertTrue(numbers.value_in_text(q("3.1"), "pi = 3.14159"))        # one-way rounding
        self.assertFalse(numbers.value_in_text(q("3.14159"), "pi = 3.1"))
        self.assertFalse(numbers.value_in_text(q("3"), "x = 13"))
        self.assertFalse(numbers.value_in_text(q("33"), "x = 33.1"))           # integers are exact

    def test_docs_table_lists_every_exemption_key(self):
        doc = (Path(__file__).parent.parent / "docs" / "NUMBERS.md").read_text()
        for key in numbers.EXEMPT:
            self.assertIn(f"`{key}`", doc)


class _Resp:
    def __init__(self, body: bytes, ctype="text/html", chunks=None):
        self.headers = {"Content-Type": ctype}
        self._parts = list(chunks) if chunks else [body]

    def read(self, n=-1):
        return self._parts.pop(0) if self._parts else b""

    def close(self):
        pass


def store(resp_or_exc, **kw):
    def opener(url, timeout):
        if isinstance(resp_or_exc, BaseException):
            raise resp_or_exc
        return resp_or_exc
    return resolve.FetchStore(opener, host_ok=lambda h: True, **kw)


PAGE = (b"<html><body><p>" + b"Release notes. " * 20 +
        b"On 2026-11-02 the measured accuracy was 35.5 % on the audit set.</p></body></html>")


class Urls(Proj):
    URL = "https://example.org/notes"

    def check(self, fs, line=None):
        fs.fetch(self.URL)
        return self.st(line or f"[m1] accuracy 35.5 % on 2026-11-02 ({self.URL})", fetches=fs)

    def test_fetched_page_with_value_and_date_verifies(self):
        fs = store(_Resp(PAGE))
        r = self.check(fs)
        self.assertEqual(r["status"], "verified", r["reason"])
        page = fs.get(self.URL)
        self.assertEqual(len(page["sha256"]), 64)
        self.assertIsInstance(page["fetched_at"], float)

    def test_wrong_value_or_missing_date_stays_open(self):
        self.assertEqual(self.check(store(_Resp(PAGE)), f"[m1] accuracy 40 % on 2026-11-02 ({self.URL})")["status"],
                         "open")
        r = self.check(store(_Resp(PAGE)), f"[m1] accuracy 35.5 % ({self.URL})")
        self.assertEqual(r["status"], "open")
        self.assertIn("date", r["reason"])

    def test_not_fetched_this_run_stays_open(self):
        r = self.st(f"[m1] accuracy 35.5 % on 2026-11-02 ({self.URL})", fetches=resolve.FetchStore(
            lambda u, t: _Resp(PAGE), host_ok=lambda h: True))
        self.assertEqual(r["status"], "open")
        self.assertIn("not fetched", r["reason"])

    def test_unfetchable_kinds_stay_open_with_reason(self):
        import urllib.error
        cases = {
            "HTTP 402": urllib.error.HTTPError(self.URL, 402, "Payment Required", {}, io.BytesIO(b"")),
            "unfetchable": urllib.error.URLError("Name or service not known"),
            "paywalled": _Resp(b"<html><body>Subscribe to continue reading 35.5 % 2026-11-02</body></html>"),
            "JS-only": _Resp(b"<html><head><script src=app.js></script></head><body><noscript>Enable JavaScript"
                             b"</noscript><div id=root></div></body></html>"),
            "PDF": _Resp(b"%PDF-1.7 ... 35.5 % 2026-11-02", ctype="application/pdf"),
            "timeout": TimeoutError("timed out"),
        }
        for word, resp in cases.items():
            r = self.check(store(resp))
            self.assertEqual(r["status"], "open", word)
            self.assertIn(word, r["reason"], (word, r["reason"]))

    def test_slow_drip_hits_the_total_deadline(self):
        t = [0.0]

        def clock():
            t[0] += 0.4
            return t[0]
        fs = resolve.FetchStore(lambda u, to: _Resp(b"", chunks=[b"a"] * 100), host_ok=lambda h: True,
                                timeout=1.0, clock=clock)
        page = fs.fetch(self.URL)
        self.assertFalse(page["ok"])
        self.assertIn("timeout", page["reason"])

    def test_private_hosts_and_bad_schemes_blocked(self):
        fs = resolve.FetchStore(lambda u, t: _Resp(PAGE))         # real host check, no opener call expected
        for u in ("http://127.0.0.1/x", "http://localhost:11434/api", "file:///etc/passwd", "http://10.0.0.1/",
                  "http://169.254.169.254/latest"):
            page = fs.fetch(u)
            self.assertFalse(page["ok"], u)
            self.assertRegex(page["reason"], "blocked|not allowed", u)

    def test_real_socket_that_never_replies_times_out_fast(self):
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        held = []
        stop = threading.Event()

        def accept():
            try:
                conn, _ = srv.accept()
                held.append(conn)
                stop.wait(5)
            except OSError:
                pass
        th = threading.Thread(target=accept, daemon=True)
        th.start()
        self.addCleanup(lambda: (stop.set(), [c.close() for c in held], srv.close()))
        url = f"http://127.0.0.1:{srv.getsockname()[1]}/slow"
        fs = resolve.FetchStore(host_ok=lambda h: True, timeout=0.3)   # loopback allowed ONLY for this test
        t0 = time.monotonic()
        page = fs.fetch(url)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertFalse(page["ok"])
        self.assertIn("timeout", page["reason"])
        r = self.st(f"[m1] accuracy 35.5 % on 2026-11-02 ({url})", fetches=fs)
        self.assertEqual(r["status"], "open")
        self.assertIn("timeout", r["reason"])


class Wiring(fakes.TempHome):
    def test_fact_check_default_on_and_opt_out(self):
        self.assertIs(DEFAULT_CONFIG["fact_check"], True)
        room = type("R", (), {"cfg": {"fact_check": True}})()
        self.assertTrue(fact_check_on(room, Options()))
        self.assertFalse(fact_check_on(room, Options(fact_check=False)))
        room.cfg["fact_check"] = False
        self.assertTrue(fact_check_on(room, Options(fact_check=True)))

    def test_cli_no_fact_check_flag(self):
        from dtv9 import cli
        ap = cli.parser()
        self.assertIsNone(ap.parse_args([]).fact_check)
        self.assertIs(ap.parse_args(["--fact-check"]).fact_check, True)
        self.assertIs(ap.parse_args(["--no-fact-check"]).fact_check, False)

    def test_room_factcheck_shows_open_claims_with_reasons_and_uses_runner_output(self):
        (self.project / "conf.py").write_text("timeout_s = 30\n")
        caller = fakes.FakeCaller({"m1": lambda p, w, c, n: "VERIFIED: [m2] timeout is 60 (conf.py:1)\n"
                                                             "VERIFIED: [m2] it printed `Ran 5 tests`\n"
                                                             "VERIFIED: [lead] timeout is 30 (conf.py:1)"})
        room = self.room(fakes.make_cfg(blind_first=False), caller=caller)
        room.commands.record("python3 -m unittest", 0, "Ran 5 tests\nOK")
        room.add("Lead", "check timeout", human=True)
        room.fact_check()
        room.log_open_claims()
        st = {r["claim"]: (r["status"], r.get("reason")) for r in room.findings}
        self.assertEqual(st["[m2] timeout is 60 (conf.py:1)"][0], "OPEN")
        self.assertIn("not found", st["[m2] timeout is 60 (conf.py:1)"][1])
        self.assertEqual(st["[m2] it printed `Ran 5 tests`"][0], "VERIFIED")
        self.assertEqual(st["[lead] timeout is 30 (conf.py:1)"][0], "VERIFIED")
        md = room.session.path.read_text()
        self.assertIn("not settled by code", md)
        self.assertIn("timeout is 60", md)
        self.assertIn("why:", room.findings_block())
        room.persist()                       # plan item 1: the build-end gate reads these rows from the sidecar
        oc = evolve.open_claims_for(self.home, self.project)
        self.assertEqual([r["claim"] for r in oc], ["[m2] timeout is 60 (conf.py:1)"])
        self.assertEqual(evolve.open_claims_for(self.home, self.home / "other"), [])

    def test_release_blocked_by_declared_numbers(self):
        target = self.home / "target"
        target.mkdir()
        smoke = {"mode": "dry", "exit_code": 0, "verified_tasks": [t.id for t in bench.BUILTIN_TASKS]}
        (target / "NUMBERS.json").write_text(json.dumps([FAULTS["zero_cost"][0]]))
        ok, why = evolve.write_released(target, tests_ok=True, review_verdict="PASS", bench_smoke=smoke)
        self.assertFalse(ok)
        self.assertTrue(any("placeholder" in w for w in why), why)
        self.assertFalse((target / evolve.RELEASE_FILE).exists())
        (target / "NUMBERS.json").write_text(json.dumps(CLEAN["records"][0]))
        ok, why = evolve.write_released(target, tests_ok=True, review_verdict="PASS", bench_smoke=smoke)
        self.assertTrue(ok, why)

    def test_release_blocked_by_open_claims(self):
        smoke = {"mode": "dry", "exit_code": 0, "verified_tasks": [t.id for t in bench.BUILTIN_TASKS]}
        ok, why = evolve.can_release(tests_ok=True, review_verdict="PASS", bench_smoke=smoke,
                                     open_claims=[{"status": "OPEN", "claim": "x", "reason": "URL timeout"}])
        self.assertFalse(ok)
        self.assertIn("URL timeout", why[0])


if __name__ == "__main__":
    unittest.main()
