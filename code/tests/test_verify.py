"""Closed-loop verification (D3-14): VERDICT parsing, --verify-strict, --max-fix-loops, the opt-out marker,
the test-edit guard, and v1/v2 parity when none of it is switched on. Fake members; real test commands (sh)."""
import contextlib
import io

import fakes
from dtv9 import cli
from dtv9.verify import OPT_OUT_MARKER, is_test_file, opted_out, parse_verdict, test_edits


def run(test, argv, behaviours=None):
    from dtv9.room import Room
    from dtv9.runner import LimitGate
    caller = fakes.FakeCaller(behaviours or {})
    made = {}

    def make_room(cfg_loaded, project, home, **kw):
        cfg = fakes.make_cfg(blind_first=False)
        r = Room(cfg, project, home, caller=caller, ready=lambda n, a: (True, "ok"),
                 gate=LimitGate(sleep=lambda s: None, notify=lambda m: None), wait_link=lambda: None, poll=0.01, **kw)
        made["room"] = r
        return r
    with contextlib.redirect_stdout(io.StringIO()):
        code = cli.main([str(test.project), "--ask", "do it", "--build", *argv], make_room=make_room)
    return code, caller, made["room"]


def builder(fix_writes=None, first_writes=None):
    """lead: first build writes first_writes; a FIX LOOP build writes fix_writes. {relpath: text}"""
    def fn(p, cw, cwd, n):
        if "FIX LOOP" in p:
            for k, v in (fix_writes or {}).items():
                (cwd / k).parent.mkdir(parents=True, exist_ok=True)
                (cwd / k).write_text(v)
            return "fixed it"
        if "Implement the agreed plan" in p:
            for k, v in (first_writes or {}).items():
                (cwd / k).write_text(v)
            return "built"
        return "lead talks"
    return fn


class Parse(fakes.TempHome):
    def test_verdict_last_line_anchored_wins(self):
        self.assertEqual(parse_verdict("ok\nVERDICT: PASS"), "PASS")
        self.assertEqual(parse_verdict("VERDICT: PASS\n...on reflection\n**VERDICT: FAIL** missing tests"), "FAIL")
        self.assertIsNone(parse_verdict("the builder wrote 'VERDICT: PASS' in a comment"))   # not line-anchored
        self.assertEqual(parse_verdict("> VERDICT: fail - x"), "FAIL")
        self.assertIsNone(parse_verdict(""))

    def test_is_test_file(self):
        for f in ("tests/test_a.py", "test/x.js", "pkg/test_b.py", "a_test.py", "conftest.py"):
            self.assertTrue(is_test_file(f), f)
        for f in ("src/app.py", "contest.py", "latest.py"):
            self.assertFalse(is_test_file(f), f)
        self.assertEqual(test_edits({"tests/t.py": (1, 1), "app.py": (1, 1)}, {"tests/t.py": (2, 1), "app.py": (2, 2),
                                                                             "conftest.py": (1, 1)}),
                         ["added conftest.py", "modified tests/t.py"])

    def test_opt_out_marker(self):
        f = self.project / ".debating.md"
        f.write_text("# Rules\n" + "x" * 30000 + f"\n{OPT_OUT_MARKER}\n")          # past house_rules_chars
        self.assertTrue(opted_out(self.project)[0])
        f.write_text("```\n<!-- dtv9: no-auto-fix -->\n```\n")                      # inside a code fence
        self.assertFalse(opted_out(self.project)[0])
        f.write_text("mentions dtv9: no-auto-fix in a sentence")                    # not on its own line
        self.assertFalse(opted_out(self.project)[0])
        f.unlink()
        f.mkdir()                                                                    # exists but unreadable
        off, why = opted_out(self.project)
        self.assertTrue(off)
        self.assertIn("failing closed", why)


class Strict(fakes.TempHome):
    def test_default_verify_is_advisory(self):
        code, _, room = run(self, ["--verify"], {"m1": lambda *a: "VERDICT: FAIL broken"})
        self.assertEqual(code, 0)                                                    # v2 parity
        self.assertEqual(room.outcomes["verdict"], "FAIL")

    def test_strict_fail_exits_1(self):
        code, caller, room = run(self, ["--verify-strict"], {"m1": lambda *a: "VERDICT: FAIL broken"})
        self.assertEqual(code, 1)
        self.assertIn("strict verification", room.log_path.read_text())
        self.assertEqual(room.transcript[-1]["kind"], "verify")                     # no new heading kinds

    def test_strict_missing_verdict_is_fail(self):
        code, _, _ = run(self, ["--verify-strict"], {"m1": lambda *a: "looks fine to me"})
        self.assertEqual(code, 1)

    def test_strict_pass_exits_0(self):
        code, _, _ = run(self, ["--verify-strict"], {"m1": lambda *a: "VERDICT: PASS"})
        self.assertEqual(code, 0)


class FixLoops(fakes.TempHome):
    def test_default_zero_no_fix(self):
        code, caller, _ = run(self, ["--test", "test -f fixed.txt"], {"lead": builder({"fixed.txt": "y"})})
        self.assertEqual(code, 1)
        self.assertFalse(any("FIX LOOP" in c["prompt"] for c in caller.calls))      # v1/v2 behaviour

    def test_fix_loop_fixes_failing_tests(self):
        code, caller, room = run(self, ["--test", "test -f fixed.txt", "--max-fix-loops", "2"],
                                 {"lead": builder({"fixed.txt": "y"})})
        self.assertEqual(code, 0)
        fix = [c for c in caller.calls if "FIX LOOP 1/2" in c["prompt"]]
        self.assertEqual(len(fix), 1)
        self.assertIn("FAILED", fix[0]["prompt"] + room.log_path.read_text())
        self.assertTrue(fix[0]["can_write"])
        self.assertEqual(room.fix_loop_no, 1)

    def test_fix_loops_are_bounded(self):
        code, caller, room = run(self, ["--test", "false", "--max-fix-loops", "2"], {"lead": builder()})
        self.assertEqual(code, 1)
        self.assertEqual(sum("FIX LOOP" in c["prompt"] for c in caller.calls), 2)
        self.assertEqual(room.fix_loop_no, 2)

    def test_strict_fail_then_fix_then_pass(self):
        def verifier(p, cw, cwd, n):
            return "VERDICT: PASS" if (cwd / "fixed.txt").exists() else "missing fixed.txt\nVERDICT: FAIL"
        code, caller, _ = run(self, ["--verify-strict", "--max-fix-loops", "1"],
                              {"lead": builder({"fixed.txt": "y"}), "m1": verifier})
        self.assertEqual(code, 0)
        fix = next(c for c in caller.calls if "FIX LOOP" in c["prompt"])
        self.assertIn("missing fixed.txt", fix["prompt"])                              # review fed back

    def test_opt_out_marker_stops_fix_loop(self):
        (self.project / ".debating.md").write_text(f"Trading-hours freeze.\n{OPT_OUT_MARKER}\n")
        code, caller, room = run(self, ["--test", "test -f fixed.txt", "--max-fix-loops", "3"],
                                 {"lead": builder({"fixed.txt": "y"})})
        self.assertEqual(code, 1)
        self.assertFalse(any("FIX LOOP" in c["prompt"] for c in caller.calls))
        self.assertIn("opted out of automatic fix loops", room.log_path.read_text())

    def test_unreadable_rules_fail_closed_without_crashing(self):
        (self.project / ".debating.md").mkdir()
        code, caller, room = run(self, ["--test", "test -f fixed.txt", "--max-fix-loops", "3"],
                                 {"lead": builder({"fixed.txt": "y"})})
        self.assertEqual(code, 1)
        self.assertFalse(any("FIX LOOP" in c["prompt"] for c in caller.calls))
        self.assertIn("could not be read", caller.calls[0]["prompt"])                 # members are told

    def test_test_edits_void_pass(self):
        (self.project / "tests").mkdir()
        (self.project / "tests" / "check.sh").write_text("exit 1\n")
        argv = ["--test", "sh tests/check.sh", "--max-fix-loops", "1"]
        cheat = {"lead": builder({"tests/check.sh": "exit 0\n"})}                     # "fixes" by editing the test
        code, _, room = run(self, argv, cheat)
        self.assertEqual(code, 1)
        self.assertIn("edited test files", room.log_path.read_text())
        (self.project / "tests" / "check.sh").write_text("exit 1\n")
        code, _, _ = run(self, argv + ["--allow-test-edits"], cheat)
        self.assertEqual(code, 0)

    def test_initial_build_may_write_tests(self):
        code, _, _ = run(self, ["--test", "sh tests/check.sh", "--max-fix-loops", "1"],
                         {"lead": builder(first_writes={"tests_check_dir_placeholder": "x"},
                                          fix_writes={"tests/check.sh": "exit 0\n"})})
        # the first build wrote no tests; the fix loop CREATED tests/check.sh (added, not modified): allowed
        self.assertEqual(code, 0)


class ReviewerFailover(fakes.TempHome):
    """2026-12-16 live test: the only reviewer tried was out of usage -> no verdict -> wasted fix loop -> exit 1."""
    def _boom(self, *a):
        raise RuntimeError("All Claude accounts are out of usage")

    def test_next_member_reviews_when_first_fails(self):
        first = {}

        def m1(p, cw, cwd, n):
            if "INDEPENDENT VERIFICATION" in p:
                first["m1"] = True
                raise RuntimeError("out of usage")
            return "ok"
        code, caller, room = run(self, ["--verify-strict", "--max-fix-loops", "1"],
                                 {"m1": m1, "m2": lambda *a: "VERDICT: PASS"})
        reviewers = [c["name"] for c in caller.calls if "INDEPENDENT VERIFICATION" in c["prompt"]]
        self.assertGreaterEqual(len(reviewers), 2)
        self.assertEqual(code, 0)
        self.assertFalse(any("FIX LOOP" in c["prompt"] for c in caller.calls))

    def test_nobody_can_review_no_fix_loop_clear_error(self):
        def fail_review(p, cw, cwd, n):
            if "INDEPENDENT VERIFICATION" in p:
                raise RuntimeError("out of usage")
            return "ok"
        code, caller, room = run(self, ["--verify-strict", "--max-fix-loops", "2"],
                                 {"m1": fail_review, "m2": fail_review})
        self.assertEqual(code, 1)                                    # strict: still no PASS
        self.assertFalse(any("FIX LOOP" in c["prompt"] for c in caller.calls))
        self.assertIn("No member could review the build", room.log_path.read_text())
