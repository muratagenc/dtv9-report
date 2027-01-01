"""Crash/resume (D3-12): the .state.json sidecar, write order, .prev rotation, guards, and --resume end to end
through the real CLI code (fake members). A crash is simulated with a BaseException that no handler catches,
the same way a kill -9 / power cut stops the run between two saved steps."""
import contextlib
import io
import json
import os
import shutil
import stat
import unittest
from pathlib import Path

import fakes
from dtv9 import cli
from dtv9.api import restore_room
from dtv9.evidence import format_factcheck_summary
from dtv9.plan import Plan, PlanStep
from dtv9.room import TEST_OUTPUT_KEEP
from dtv9.state import SCHEMA, StateError, StateStore, find_session

HAS_GIT = shutil.which("git") is not None


class Crash(BaseException):
    pass


def crash_once(when):
    """A behaviour that crashes the first time when(prompt, n) is true, else answers."""
    state = {"done": False}

    def fn(prompt, can_write, cwd, n):
        if not state["done"] and when(prompt, n):
            state["done"] = True
            raise Crash()
        return f"answer {n}"
    return fn


class Base(fakes.TempHome):
    def setUp(self):
        super().setUp()
        cfg = fakes.make_cfg(blind_first=False)
        (self.home / "config.json").write_text(json.dumps(cfg))      # load_config returns exactly this team

    def run_cli(self, argv, caller):
        from dtv9.room import Room
        from dtv9.runner import LimitGate

        def make_room(cfg, project, home, **kw):
            return Room(cfg, project, home, caller=caller, ready=lambda n, a: (True, "ok"),
                        gate=LimitGate(sleep=lambda s: None, notify=lambda m: None), wait_link=lambda: None,
                        poll=0.01, **kw)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(argv, make_room=make_room)
        return code, out.getvalue()

    def crash_run(self, extra=(), behaviours=None):
        caller = fakes.FakeCaller(behaviours or {"m2": crash_once(lambda p, n: n == 2)})   # m2's 2nd turn
        with self.assertRaises(Crash):
            self.run_cli([str(self.project), "--ask", "UNIQUE-BRIEF-7Q", "--rounds", "2", *extra], caller)
        md = sorted((self.home / "sessions").glob("*.md"))[-1]
        return md, StateStore.for_log(md)


class Resume(Base):
    def test_crash_mid_round_resume(self):
        md, store = self.crash_run()
        st, _ = store.load()
        self.assertEqual(st["steps_done"], ["round:1"])
        self.assertEqual({e["speaker"] for e in st["transcript"] if e["round"] == 2 and not e["human"]}, {"m1"})
        caller = fakes.FakeCaller()
        code, out = self.run_cli(["--resume", "latest"], caller)
        self.assertEqual(code, 0, out)
        self.assertEqual(caller.names(), ["m2", "lead"])                 # m1 already answered round 2
        self.assertIn(f"transcript: {md}", out)
        log = md.read_text()
        self.assertIn("resumed session", log)
        self.assertEqual(log.count("UNIQUE-BRIEF-7Q"), 1)                       # the brief is not posted twice
        self.assertEqual(sorted((self.home / "sessions").glob("*.md")), [md])   # same file, no new session
        st, _ = store.load()
        self.assertEqual((st["phase"], st["result"]["exit_code"]), ("done", 0))

    def test_resume_by_stamp_and_path(self):
        md, _ = self.crash_run()
        self.assertEqual(find_session(self.home / "sessions", md.stem), md)
        self.assertEqual(find_session(self.home / "sessions", str(md.with_name(md.stem + ".state.json"))), md)
        code, _ = self.run_cli(["--resume", str(md)], fakes.FakeCaller())
        self.assertEqual(code, 0)

    def test_resume_truncates_partial_tail(self):
        md, store = self.crash_run()
        size = store.load()[0]["md_size"]
        with open(md, "a") as f:
            f.write("\n### m2 — half-written turn [msg] — 2026-12-16T00:00:00\n\npartial")
        self.run_cli(["--resume", "latest"], fakes.FakeCaller())
        text = md.read_text()
        self.assertNotIn("half-written turn", text)
        self.assertGreater(len(text.encode()), size)

    def test_resume_done_noop(self):
        caller = fakes.FakeCaller()
        code, _ = self.run_cli([str(self.project), "--ask", "hi", "--test", "exit 3"], caller)
        self.assertEqual(code, 1)
        n = len(caller.calls)
        code, out = self.run_cli(["--resume", "latest"], caller)
        self.assertEqual(code, 1)                                          # stored exit code kept
        self.assertEqual(len(caller.calls), n)                             # nobody called again
        self.assertIn("transcript: ", out)

    def test_missing_current_uses_prev(self):
        md, store = self.crash_run()
        self.assertTrue(store.prev.exists())
        store.path.unlink()
        code, _ = self.run_cli(["--resume", "latest"], fakes.FakeCaller())
        # with no current state file, `latest` can't see the session: name it explicitly
        if code != 0:
            code, _ = self.run_cli(["--resume", str(md)], fakes.FakeCaller())
        self.assertEqual(code, 0)

    def test_state_tracks_md_size_and_is_0600(self):
        md, store = self.crash_run()
        st, _ = store.load()
        self.assertEqual(st["md_size"], md.stat().st_size)                 # .md written first, then the state
        self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(store.prev.stat().st_mode), 0o600)
        self.assertEqual(st["schema"], SCHEMA)
        self.assertNotIn("UNIQUE-BRIEF-7Q", json.dumps({k: v for k, v in st.items() if k != "transcript"}))

    def test_state_mode_0600(self):
        p = self.home / "x.state.json"
        StateStore(p).save({"a": 1})
        StateStore(p).save({"a": 2})
        self.assertEqual(stat.S_IMODE(p.stat().st_mode), 0o600)
        self.assertEqual(json.loads(p.with_name(p.name + ".prev").read_text())["a"], 1)


class Refusals(Base):
    def assertRefused(self, argv=("--resume", "latest")):
        caller = fakes.FakeCaller()
        code, _ = self.run_cli(list(argv), caller)
        self.assertEqual(code, 2)
        self.assertEqual(caller.calls, [])

    def test_md_shorter_than_state_refused(self):
        md, _ = self.crash_run()
        data = md.read_bytes()
        md.write_bytes(data[:-10])
        self.assertRefused()
        self.assertEqual(md.read_bytes(), data[:-10])                     # nothing changed

    def test_md_head_edited_refused(self):
        md, _ = self.crash_run()
        data = bytearray(md.read_bytes())
        data[5:9] = b"XXXX"
        md.write_bytes(bytes(data))
        self.assertRefused()

    def test_unknown_schema_refused(self):
        _, store = self.crash_run()
        st = json.loads(store.path.read_text())
        st["schema"] = 99
        store.path.write_text(json.dumps(st))
        with self.assertRaises(StateError):
            store.load()
        self.assertRefused()

    def test_config_digest_mismatch_refused(self):
        self.crash_run()
        self.assertRefused(("--resume", "latest", "--off", "m1"))
        code, _ = self.run_cli(["--resume", "latest", "--off", "m1", "--resume-force"], fakes.FakeCaller())
        self.assertEqual(code, 0)

    def test_flags_mismatch_refused(self):
        self.crash_run()
        self.assertRefused(("--resume", "latest", "--rounds", "3"))
        code, _ = self.run_cli(["--resume", "latest", "--rounds", "3", "--resume-force"], fakes.FakeCaller())
        self.assertEqual(code, 0)

    def test_external_edit_after_finished_step_refused(self):
        self.crash_run()
        (self.project / "edited_by_human.txt").write_text("x")
        self.assertRefused()
        code, _ = self.run_cli(["--resume", "latest", "--resume-force"], fakes.FakeCaller())
        self.assertEqual(code, 0)
        self.assertTrue((self.project / "edited_by_human.txt").exists())   # never rolled back

    def test_session_in_use_refused(self):
        md, _ = self.crash_run()
        from dtv9.projectlock import _FlockLock
        lk = _FlockLock(md.with_suffix(".lock"))
        self.assertTrue(lk.acquire(0))
        self.addCleanup(lk.release)
        self.assertRefused()

    def test_resume_mutually_exclusive_with_ask(self):
        for argv in (["--resume", "latest", "--ask", "x"], ["--resume-force"]):
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
                cli.parse_args(argv)
            self.assertEqual(e.exception.code, 2)

    def test_nothing_to_resume(self):
        self.assertRefused()


@unittest.skipUnless(HAS_GIT, "git needed for checkpoints")
class HalfEditedTree(Base):
    def test_resume_half_edited_tree_rolls_back(self):
        (self.project / "keep.txt").write_text("original")
        flag = {"crashed": False}

        def lead(p, cw, cwd, n):
            if "Implement the agreed plan" not in p:
                return "lead reply"
            if not flag["crashed"]:                                       # first build: edit, then crash
                flag["crashed"] = True
                (cwd / "half.txt").write_text("half")
                (cwd / "keep.txt").write_text("mangled")
                raise Crash()
            assert not (cwd / "half.txt").exists(), "resume must start the build on the restored files"
            assert (cwd / "keep.txt").read_text() == "original"
            (cwd / "done.txt").write_text("built properly")
            return "built"
        with self.assertRaises(Crash):
            self.run_cli([str(self.project), "--ask", "build it", "--build"], fakes.FakeCaller({"lead": lead}))
        st, _ = StateStore.for_log(sorted((self.home / "sessions").glob("*.md"))[-1]).load()
        self.assertEqual((st["phase"], st["current_step"]), ("build", "build"))
        self.assertIsNotNone(st["turn_cp"])
        code, out = self.run_cli(["--resume", "latest"], fakes.FakeCaller({"lead": lead}))
        self.assertEqual(code, 0, out)
        self.assertFalse((self.project / "half.txt").exists())
        self.assertEqual((self.project / "keep.txt").read_text(), "original")
        self.assertEqual((self.project / "done.txt").read_text(), "built properly")
        md = sorted((self.home / "sessions").glob("*.md"))[-1]
        self.assertIn("put back to #", md.read_text())


NEW_SIDECAR_KEYS = ("plan", "last_factcheck", "last_test_output", "last_reviewer")


def _sample_factcheck() -> dict:
    return {
        "verified": ["[m2] 12 applications (apps.csv:1-13)"],
        "refuted": ["[lead] 50 errors (logs show 0 errors)"],
        "unchecked": [],
        "verified_count": 1,
        "refuted_count": 1,
        "unchecked_count": 0,
        "checker": "m1",
        "member_verdicts": {"m2": {"verified": 1, "refuted": 0}, "lead": {"verified": 0, "refuted": 1}},
    }


def _sample_plan() -> Plan:
    return Plan(
        steps=[PlanStep(id="1", text="fix the off-by-one", owner="lead",
                        success_check="tests pass", status="open", stall_count=0)],
        call_budget=12, calls_used=3, rounds_used=1, replan_count=0,
    )


class SnapshotHole(Base):
    def test_old_sidecar_without_new_keys_resumes(self):
        md, store = self.crash_run()
        st = json.loads(store.path.read_text())
        for key in NEW_SIDECAR_KEYS:
            st.pop(key, None)
        self.assertEqual(st["schema"], SCHEMA)
        store.path.write_text(json.dumps(st))
        room = self.room(lock_project=False)
        restore_room(room, st)
        self.assertIsNone(room.last_factcheck)
        self.assertIsNone(room.last_test_output)
        self.assertIsNone(room.last_reviewer)
        self.assertIsNone(room.plan)
        self.assertEqual(room.last_plan, st.get("last_plan"))
        # by path: self.room() above opened a newer session, so "latest" would pick that one
        code, out = self.run_cli(["--resume", str(md)], fakes.FakeCaller())
        self.assertEqual(code, 0, out)
        self.assertIn(f"transcript: {md}", out)

    def test_new_sidecar_round_trips_five_fields_and_plan(self):
        room = self.room()
        room.last_plan = "Consensus: ship the typed Plan beside last_plan text."
        room.last_builder = "lead"
        room.last_reviewer = "m1"
        room.last_factcheck = _sample_factcheck()
        room.last_test_output = "FAILED (exit 1)\nAssertionError: 2 != 3"
        room.plan = _sample_plan()
        room.persist()
        raw = json.loads(room.store.path.read_text())
        self.assertIsInstance(raw["plan"], dict)
        self.assertIsInstance(raw["last_plan"], str)
        loaded, _ = room.store.load()
        other = self.room(lock_project=False)
        restore_room(other, loaded)
        self.assertEqual(other.last_plan, room.last_plan)
        self.assertEqual(other.last_builder, room.last_builder)
        self.assertEqual(other.last_reviewer, room.last_reviewer)
        self.assertEqual(other.last_factcheck, room.last_factcheck)
        self.assertEqual(other.last_test_output, room.last_test_output)
        self.assertEqual(other.plan.to_dict(), room.plan.to_dict())

    def test_garbage_plan_and_wrong_typed_fields_restore_as_none(self):
        room = self.room()
        room.persist()
        st, _ = room.store.load()
        st["plan"] = "garbage"
        st["last_factcheck"] = "not-a-dict"
        st["last_test_output"] = ["not", "a", "string"]
        st["last_reviewer"] = 12
        other = self.room(lock_project=False)
        restore_room(other, st)
        self.assertIsNone(other.plan)
        self.assertIsNone(other.last_factcheck)
        self.assertIsNone(other.last_test_output)
        self.assertIsNone(other.last_reviewer)

    def test_old_sidecar_reparses_pinned_factcheck(self):
        room = self.room()
        room.steps_done = ["round:1", "factcheck"]
        room.transcript = [{
            "speaker": "m1", "kind": "msg", "pin": True, "human": False, "round": 1,
            "text": "VERIFIED: [m2] 12 applications (apps.csv:1-13)\n"
                    "REFUTED: [lead] 50 errors (logs show 0 errors)\n",
        }]
        room.persist()
        st, _ = room.store.load()
        st.pop("last_factcheck", None)
        other = self.room(lock_project=False)
        restore_room(other, st)
        self.assertIsNotNone(other.last_factcheck)
        self.assertEqual(other.last_factcheck["checker"], "m1")
        self.assertEqual(other.last_factcheck["verified_count"], 1)
        self.assertEqual(other.last_factcheck["refuted_count"], 1)
        self.assertEqual(other.last_factcheck["member_verdicts"]["m2"]["verified"], 1)

    def test_old_sidecar_reparse_skips_later_round_quoting_verified(self):
        # Disputed #2: a pinned debate msg in a round AFTER the fact-check quotes VERIFIED: lines
        room = self.room()
        room.steps_done = ["round:1", "factcheck", "round:2"]
        room.transcript = [
            {"speaker": "m2", "kind": "msg", "pin": True, "human": False, "round": 1,
             "text": "I think there are 12 applications."},
            {"speaker": "m1", "kind": "msg", "pin": True, "human": False, "round": 1,
             "text": "VERIFIED: [m2] 12 applications (apps.csv:1-13)\n"
                     "REFUTED: [lead] 50 errors (logs show 0 errors)\n"},
            {"speaker": "lead", "kind": "msg", "pin": True, "human": False, "round": 2,
             "text": "Quoting the checker:\nVERIFIED: [lead] something\nVERIFIED: [lead] more\n"
                     "UNCHECKED: [m2] other\n"},
        ]
        room.persist()
        st, _ = room.store.load()
        st.pop("last_factcheck", None)
        other = self.room(lock_project=False)
        restore_room(other, st)
        self.assertEqual(other.last_factcheck["checker"], "m1")
        self.assertEqual(other.last_factcheck["verified_count"], 1)
        self.assertEqual(other.last_factcheck["refuted_count"], 1)

    def test_crash_after_factcheck_resume_injects_findings(self):
        seen = []
        crashed = {"done": False}

        def m1(prompt, can_write, cwd, n):
            if "PRE-CONSENSUS FACT CHECK" in prompt:
                return ("VERIFIED: [m2] 12 applications (apps.csv:1-13)\n"
                        "REFUTED: [lead] 50 errors (logs show 0 errors)\n")
            return "12 applications (`apps.csv:1-13`)."

        def lead(prompt, can_write, cwd, n):
            if "Write the team's synthesis" in prompt:
                if not crashed["done"]:
                    crashed["done"] = True
                    raise Crash()
                seen.append(prompt)
                return "Consensus plan: fix the count."
            return "We have 50 errors in the log."

        caller = fakes.FakeCaller({"m1": m1, "m2": lambda p, w, c, n: "Found 12 applications.", "lead": lead})
        with self.assertRaises(Crash):
            self.run_cli([str(self.project), "--ask", "audit counts", "--rounds", "1",
                          "--fact-check", "--consensus"], caller)
        md = sorted((self.home / "sessions").glob("*.md"))[-1]
        st, _ = StateStore.for_log(md).load()
        self.assertIn("factcheck", st["steps_done"])
        self.assertNotIn("consensus", st["steps_done"])
        self.assertEqual(st["last_factcheck"]["refuted_count"], 1)
        code, out = self.run_cli(["--resume", "latest"], caller)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(seen), 1)
        self.assertIn("=== FINDINGS (fact-check", seen[0])
        self.assertIn("50 errors", seen[0])

    def test_old_sidecar_crash_after_factcheck_still_injects_findings(self):
        seen = []
        crashed = {"done": False}

        def m1(prompt, can_write, cwd, n):
            if "PRE-CONSENSUS FACT CHECK" in prompt:
                return ("VERIFIED: [m2] 12 applications (apps.csv:1-13)\n"
                        "REFUTED: [lead] 50 errors (logs show 0 errors)\n")
            return "12 applications (`apps.csv:1-13`)."

        def lead(prompt, can_write, cwd, n):
            if "Write the team's synthesis" in prompt:
                if not crashed["done"]:
                    crashed["done"] = True
                    raise Crash()
                seen.append(prompt)
                return "Consensus plan: fix the count."
            return "We have 50 errors in the log."

        caller = fakes.FakeCaller({"m1": m1, "m2": lambda p, w, c, n: "Found 12 applications.", "lead": lead})
        with self.assertRaises(Crash):
            self.run_cli([str(self.project), "--ask", "audit counts", "--rounds", "1",
                          "--fact-check", "--consensus"], caller)
        md = sorted((self.home / "sessions").glob("*.md"))[-1]
        store = StateStore.for_log(md)
        st = json.loads(store.path.read_text())
        for key in NEW_SIDECAR_KEYS:
            st.pop(key, None)
        store.path.write_text(json.dumps(st))
        code, out = self.run_cli(["--resume", "latest"], caller)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(seen), 1)
        self.assertIn("=== FINDINGS (fact-check", seen[0])
        self.assertIn("50 errors", seen[0])

    def test_empty_plan_round_trips_as_plan_not_none(self):
        room = self.room()
        self.assertIsNone(room.snapshot()["plan"])
        room.plan = Plan()
        room.persist()
        raw = json.loads(room.store.path.read_text())
        self.assertEqual(raw["plan"], Plan().to_dict())
        other = self.room(lock_project=False)
        restore_room(other, raw)
        self.assertIsInstance(other.plan, Plan)
        self.assertEqual(other.plan.to_dict(), Plan().to_dict())

    def test_plan_infinity_and_bool_ints_do_not_crash_restore(self):
        room = self.room()
        room.persist()
        st, _ = room.store.load()
        st["plan"] = {"steps": [{"id": "1", "text": "x", "stall_count": True}],
                      "call_budget": float("inf"), "calls_used": True}
        other = self.room(lock_project=False)
        restore_room(other, st)
        self.assertIsInstance(other.plan, Plan)
        self.assertEqual(other.plan.call_budget, 0)
        self.assertEqual(other.plan.calls_used, 0)
        self.assertEqual(other.plan.steps[0].stall_count, 0)

    def test_malformed_factcheck_dict_does_not_crash_summary(self):
        room = self.room()
        room.persist()
        st, _ = room.store.load()
        for payload in ({}, {"verified": "x"}, {"verified": ["a"], "checker": "m1"}):
            st["last_factcheck"] = payload
            other = self.room(lock_project=False)
            restore_room(other, st)
            self.assertEqual(other.last_factcheck, payload)
            format_factcheck_summary(other.last_factcheck)  # must not raise

    def test_last_test_output_keeps_tail_over_6000(self):
        room = self.room()
        room.last_test_output = "H" * 1000 + "T" * TEST_OUTPUT_KEEP
        room.persist()
        raw = json.loads(room.store.path.read_text())
        self.assertEqual(len(raw["last_test_output"]), TEST_OUTPUT_KEEP)
        self.assertEqual(raw["last_test_output"], "T" * TEST_OUTPUT_KEEP)
        other = self.room(lock_project=False)
        restore_room(other, raw)
        self.assertEqual(other.last_test_output, "T" * TEST_OUTPUT_KEEP)

    def test_wrong_typed_last_plan_and_builder_restore_as_none(self):
        room = self.room()
        room.persist()
        st, _ = room.store.load()
        st["last_plan"] = {"not": "text"}
        st["last_builder"] = 12
        other = self.room(lock_project=False)
        restore_room(other, st)
        self.assertIsNone(other.last_plan)
        self.assertIsNone(other.last_builder)

    def test_old_sidecar_reparse_without_round_steps_skips_later_quote(self):
        # No round:k in steps_done: a later pinned quote of VERIFIED: must not beat the checker.
        room = self.room()
        self.assertTrue(room.agents)  # restore uses room.agents for member_verdicts
        room.steps_done = ["factcheck"]
        room.transcript = [
            {"speaker": "m1", "kind": "msg", "pin": True, "human": False, "round": 1,
             "text": "VERIFIED: [m2] 12 applications (apps.csv:1-13)\n"
                     "REFUTED: [lead] 50 errors (logs show 0 errors)\n"},
            {"speaker": "lead", "kind": "msg", "pin": True, "human": False, "round": 2,
             "text": "Quoting the checker:\nVERIFIED: [lead] something\nVERIFIED: [lead] more\n"
                     "UNCHECKED: [m2] other\n"},
        ]
        room.persist()
        st, _ = room.store.load()
        st.pop("last_factcheck", None)
        other = self.room(lock_project=False)
        restore_room(other, st)
        self.assertEqual(other.last_factcheck["checker"], "m1")
        self.assertEqual(other.last_factcheck["verified_count"], 1)
        self.assertEqual(other.last_factcheck["refuted_count"], 1)

    def test_crash_after_factcheck_log_before_step_done_reruns(self):
        from dtv9 import api
        seen_fc, seen_consensus = [], []
        orig_done = api._done

        def crash_before_factcheck_done(room, name):
            if name == "factcheck":
                raise Crash()
            return orig_done(room, name)

        def m1(prompt, can_write, cwd, n):
            if "PRE-CONSENSUS FACT CHECK" in prompt:
                seen_fc.append(prompt)
                return ("VERIFIED: [m2] 12 applications (apps.csv:1-13)\n"
                        "REFUTED: [lead] 50 errors (logs show 0 errors)\n")
            return "12 applications (`apps.csv:1-13`)."

        def lead(prompt, can_write, cwd, n):
            if "Write the team's synthesis" in prompt:
                seen_consensus.append(prompt)
                return "Consensus plan: fix the count."
            return "We have 50 errors in the log."

        caller = fakes.FakeCaller({"m1": m1, "m2": lambda p, w, c, n: "Found 12 applications.", "lead": lead})
        api._done = crash_before_factcheck_done
        try:
            with self.assertRaises(Crash):
                self.run_cli([str(self.project), "--ask", "audit counts", "--rounds", "1",
                              "--fact-check", "--consensus"], caller)
        finally:
            api._done = orig_done
        md = sorted((self.home / "sessions").glob("*.md"))[-1]
        st, _ = StateStore.for_log(md).load()
        self.assertNotIn("factcheck", st["steps_done"])
        self.assertIsNone(st.get("last_factcheck"))
        code, out = self.run_cli(["--resume", "latest"], caller)
        self.assertEqual(code, 0, out)
        self.assertEqual(len(seen_fc), 2)
        self.assertEqual(len(seen_consensus), 1)
        self.assertIn("=== FINDINGS (fact-check", seen_consensus[0])
        self.assertIn("50 errors", seen_consensus[0])
        st, _ = StateStore.for_log(md).load()
        self.assertEqual(st["last_factcheck"]["refuted_count"], 1)


if __name__ == "__main__":
    unittest.main()
