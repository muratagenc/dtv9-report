"""Python SDK (D3-17): run_debate, debate, vote, cross_check, DebateResult, quiet mode. Fake members only."""
import contextlib
import io
import json
import threading

import fakes
from dtv9 import sdk
from dtv9.api import DebateResult
from dtv9.ui import is_quiet, quiet_scope

READY = lambda n, a: (True, "ok")  # noqa: E731


def fake_caller(behaviours=None):
    return fakes.FakeCaller(behaviours or {})


class SDK(fakes.TempHome):
    def test_run_debate(self):
        res = sdk.run_debate("Is X true?", cfg=fakes.make_cfg(), caller=fake_caller(), ready=READY,
                             project=self.project, consensus=True)
        self.assertIsInstance(res, DebateResult)
        self.assertEqual((res.ok, res.exit_code, res.rounds_completed), (True, 0, 1))
        self.assertIn("ok, my reply", res.consensus)
        speakers = {e["speaker"] for e in res.entries}
        self.assertTrue({"lead", "m1", "m2", "Lead"} <= speakers)
        self.assertTrue(res.transcript_path.endswith(".md"))
        self.assertTrue(res.state_path.endswith(".state.json"))
        json.loads(json.dumps(res.to_dict()))                                  # plain JSON-able dict

    def test_quiet_no_stdout(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            sdk.run_debate("q", cfg=fakes.make_cfg(), caller=fake_caller(), ready=READY, project=self.project,
                           consensus=True, rounds=2)
        self.assertEqual(out.getvalue(), "")
        loud = io.StringIO()
        with contextlib.redirect_stdout(loud):
            sdk.run_debate("q", cfg=fakes.make_cfg(), caller=fake_caller(), ready=READY, quiet=False)
        self.assertIn("ok, my reply", loud.getvalue())

    def test_quiet_is_per_caller(self):
        seen = {}

        def other():
            seen["other"] = is_quiet()
        with quiet_scope(True):
            t = threading.Thread(target=other)
            t.start()
            t.join()
            seen["me"] = is_quiet()
        self.assertEqual(seen, {"me": True, "other": False})
        self.assertFalse(is_quiet())

    def test_debate_team_py_names(self):
        caller = fake_caller()
        cfg = fakes.make_cfg()
        res = sdk.debate("Which design?", ["lead", "m1"], context="CONTEXT-ABC", judge="m1", cfg=cfg,
                         caller=caller, ready=READY)
        self.assertEqual(res.rounds_completed, 2)                              # team.py default
        self.assertNotIn("m2", caller.names())                                  # only the listed members
        self.assertEqual(caller.calls[-1]["name"], "m1")                        # the judge wrote the consensus
        self.assertIn("CONTEXT-ABC", caller.calls[0]["prompt"])
        self.assertTrue(all(not c["can_write"] for c in caller.calls))          # no project: read-only

    def test_min_voices(self):
        res = sdk.debate("q", ["lead"], min_voices=2, cfg=fakes.make_cfg(), caller=fake_caller(), ready=READY)
        self.assertEqual((res.ok, res.exit_code), (False, 2))
        self.assertIn("need 2", res.error)

    def test_vote(self):
        b = {"lead": lambda p, cw, cwd, n: "reasons\nVOTE: Plan B",
             "m1": lambda p, cw, cwd, n: "VOTE: **plan b**",
             "m2": lambda p, cw, cwd, n: "I quote 'VOTE: A' but\nVOTE: A"}
        caller = fake_caller(b)
        res = sdk.vote("Pick one", ["A", "Plan B"], cfg=fakes.make_cfg(), caller=caller, ready=READY)
        self.assertEqual(res.votes, {"lead": "Plan B", "m1": "Plan B", "m2": "A"})
        self.assertEqual(res.tally, {"A": 1, "Plan B": 2})
        self.assertEqual(res.winner, "Plan B")
        self.assertTrue(all(not c["can_write"] for c in caller.calls))
        self.assertTrue(all("VOTE:" in c["prompt"] for c in caller.calls))

    def test_vote_tie_no_winner(self):
        b = {"lead": lambda *a: "VOTE: A", "m1": lambda *a: "VOTE: B", "m2": lambda *a: "no vote here"}
        res = sdk.vote("?", ["A", "B"], cfg=fakes.make_cfg(), caller=fake_caller(b), ready=READY)
        self.assertIsNone(res.winner)
        self.assertIsNone(res.votes["m2"])

    def test_cross_check(self):
        ok = {n: (lambda *a: "fine\nVERDICT: PASS") for n in ("lead", "m1", "m2")}
        res = sdk.cross_check("2+2?", "4", checkers=["m1", "m2"], need=2, cfg=fakes.make_cfg(),
                              caller=fake_caller(ok), ready=READY)
        self.assertEqual((res.verdict, res.ok, res.tally["PASS"]), ("PASS", True, 2))
        bad = dict(ok, m2=lambda *a: "wrong!\nVERDICT: FAIL - it's 5")
        res = sdk.cross_check("2+2?", "4", checkers=["m1", "m2"], cfg=fakes.make_cfg(),
                              caller=fake_caller(bad), ready=READY)
        self.assertEqual((res.verdict, res.ok, res.exit_code), ("FAIL", False, 1))
        self.assertEqual(res.votes, {"m1": "PASS", "m2": "FAIL"})

    def test_read_only_calls_take_no_project_lock(self):
        from dtv9.projectlock import ProjectLock
        holder = ProjectLock(self.home, self.project)
        self.assertTrue(holder.try_acquire())                                   # a build is "running"
        self.addCleanup(holder.release)
        res = sdk.debate("q", cwd=self.project, cfg=fakes.make_cfg(), caller=fake_caller(), ready=READY, rounds=1)
        self.assertEqual(res.exit_code, 0)                                      # did not queue behind it

    def test_build_through_sdk(self):
        def lead(p, cw, cwd, n):
            if "Implement the agreed plan" in p:
                (cwd / "out.txt").write_text("built")
            return "done"
        res = sdk.run_debate("make out.txt", project=self.project, build=True, test_cmd="test -f out.txt",
                             cfg=fakes.make_cfg(), caller=fake_caller({"lead": lead}), ready=READY)
        self.assertEqual((res.exit_code, res.built, res.tests_ok), (0, True, True))
