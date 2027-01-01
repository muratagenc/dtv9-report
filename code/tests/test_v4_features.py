"""Tests for v4 improvements #3 (quality tracking), #4 (evidence & fact-check), #5 (pre-debate repro test),
#6 (effort tiers), #7 (live progress & alerts), and #8 (benchmark harness). Fake members & temp homes only."""
import contextlib
import io
import json
import unittest

import fakes
from dtv9 import bench, cli, effort, evidence, progress, quality
from dtv9.api import Options, execute
from dtv9.room import Room
from dtv9.runner import LimitGate


class EvidenceAndFactCheck(fakes.TempHome):
    def test_evidence_auditor_flags_uncited_and_accepts_cited(self):
        bad = "We sent 118 applications and got 0 interviews and lost a $95000 offer in Chicago."
        rep_bad = evidence.audit_evidence(bad)
        self.assertEqual(rep_bad.total_claims, 1)
        self.assertEqual(rep_bad.cited_claims, 0)
        self.assertEqual(len(rep_bad.uncited_claims), 1)

        good = (
            "We sent 118 applications (`data/apps.csv:1-119`) and got 0 interviews (notes.txt:4).\n"
            "Estimated 15% reply rate [hypothesis].\n"
        )
        rep_good = evidence.audit_evidence(good)
        self.assertEqual(rep_good.total_claims, 2)
        self.assertEqual(rep_good.cited_claims, 2)
        self.assertEqual(rep_good.grounded_ratio, 1.0)

    def test_pre_consensus_fact_check_runs_and_records_verdicts(self):
        agents = {
            "opus": fakes.member("claude", label="Opus", role="LEADER"),
            "haiku": fakes.member("claude", label="Haiku", role="FACT AND NUMBER CHECKER"),
            "gemini": fakes.member("agy", label="Gemini", role="OUTSIDE CRITIC"),
        }
        cfg = fakes.make_cfg(agents, leader="opus", leader_backups=["gemini"])
        seen_fc = []

        def haiku_fn(prompt, can_write, cwd, n):
            if "PRE-CONSENSUS FACT CHECK" in prompt:
                seen_fc.append(prompt)
                return ("Checked files:\n"
                        "VERIFIED: [gemini] 12 applications (apps.csv:1-13)\n"
                        "REFUTED: [opus] 50 errors (logs show 0 errors)\n")
            return "12 applications (`apps.csv:1-13`)."

        caller = fakes.FakeCaller({
            "haiku": haiku_fn,
            "gemini": lambda p, w, c, n: "Found 12 applications in `apps.csv:1-13`.",
            "opus": lambda p, w, c, n: "We have 50 errors in the log." if n == 1 else "Consensus plan: fix it.",
        })
        r = self.room(cfg=cfg, caller=caller)
        res = execute(r, Options(rounds=1, consensus=True, fact_check=True), "audit counts")
        self.assertTrue(res.ok)
        self.assertEqual(len(seen_fc), 1)
        self.assertIn("50 errors", seen_fc[0])               # uncited claim surfaced to fact-checker!
        self.assertEqual(res.factcheck["checker"], "haiku")
        self.assertEqual(res.factcheck["verified_count"], 1)
        self.assertEqual(res.factcheck["refuted_count"], 1)
        scores = quality.member_scores(self.home)
        self.assertEqual(scores["gemini"]["claims_true"], 1)
        self.assertEqual(scores["opus"]["claims_false"], 1)
        # Prompt includes Evidence rule
        self.assertIn("Evidence rule (v4)", caller.calls[0]["system"])


class QualityTracking(fakes.TempHome):
    def test_first_try_build_and_claim_grading_and_reviewer_ordering(self):
        quality.record_session_outcome(
            self.home, session="20261216-010000", project="/tmp/p", builder="opus", reviewer="sonnet",
            participants=["opus", "sonnet", "gemini"], built=True, tests_ok=True, verdict="PASS",
            fix_loops_used=0, exit_code=0,
            factcheck={"gemini": {"verified": 5, "refuted": 0}, "sonnet": {"verified": 1, "refuted": 4}},
        )
        quality.record_claim_grade(self.home, session="20261216-010000", member="gemini",
                                   claims_true=3, claims_false=0, note="spot-checked")
        scores = quality.member_scores(self.home)
        self.assertEqual(scores["opus"]["first_try_rate"], 1.0)
        self.assertGreater(scores["gemini"]["reliability"], scores["sonnet"]["reliability"])

        # CLI `dtv9 quality` and `dtv9 quality grade` work
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["quality", "--home", str(self.home), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["summary"]["first_try_passes"], 1)

        # With quality_weights=True, Room.verify picks higher-reliability gemini before sonnet
        agents = {
            "opus": fakes.member("claude"),
            "sonnet": fakes.member("claude"),
            "gemini": fakes.member("agy"),
        }
        cfg = fakes.make_cfg(agents, leader="opus", quality_weights=True)
        caller = fakes.FakeCaller({
            "opus": lambda p, w, c, n: "Plan" if not w else "Built",
            "gemini": lambda p, w, c, n: "Reviewed.\nVERDICT: PASS",
            "sonnet": lambda p, w, c, n: "Sonnet ok.\nVERDICT: PASS",
        })
        r = self.room(cfg=cfg, caller=caller)
        res = execute(r, Options(rounds=1, consensus=True, build=True, verify=True, quality_weights=True), "ship")
        self.assertTrue(res.ok)
        self.assertEqual(r.last_reviewer, "gemini")
        # Leader prompt includes historical track record (b3/A1: it lives in the per-member identity block of the
        # prompt, after the shared prefix; system= now carries only the shared prefix)
        leader_calls = [c for c in caller.calls if c["name"] == "opus"]
        self.assertTrue(any("Historical member track record" in c["prompt"] for c in leader_calls))
        self.assertFalse(any("Historical member track record" in c["system"] for c in leader_calls))


class PreDebateTest(fakes.TempHome):
    def test_pretest_runs_before_round_1_and_pins_output(self):
        (self.project / "fail_repro.py").write_text("import sys; print('BOOM_BUG_42'); sys.exit(1)\n")
        caller = fakes.FakeCaller()
        r = self.room(caller=caller)
        res = execute(r, Options(rounds=1, pretest="python3 fail_repro.py"), "fix the bug")
        self.assertTrue(res.ok)
        self.assertFalse(res.pretest_ok)
        # Every Round 1 member saw the real failing output in their prompt!
        self.assertTrue(caller.calls)
        self.assertTrue(all("BOOM_BUG_42" in c["prompt"] for c in caller.calls))


class EffortTiers(fakes.TempHome):
    def _big_cfg(self):
        agents = {
            "opus": fakes.member("claude", role="LEADER"),
            "sonnet": fakes.member("claude", role="RED TEAM"),
            "haiku": fakes.member("claude", role="FACT AND NUMBER CHECKER"),
            "cc1": fakes.member("claude", role="TEST-FIRST ENGINEER"),
            "cc2": fakes.member("claude", role="RESEARCH AND DESIGN"),
            "gemini": fakes.member("agy", role="OUTSIDE CRITIC"),
            "gemini-h": fakes.member("agy", role="SECOND OUTSIDE CRITIC"),
            "deepseek": fakes.member("codex", hands_on=False, role="SECOND OUTSIDE CRITIC"),
        }
        return fakes.make_cfg(agents, leader="opus", leader_backups=["gemini", "sonnet"])

    def test_auto_classifies_small_vs_full_and_keeps_non_claude(self):
        cfg = self._big_cfg()
        active = list(cfg["agents"])

        small = effort.select_effort("auto", "Fix a typo in README.md docstring", cfg, active, leader="opus")
        self.assertEqual(small.tier, "small")
        self.assertEqual(small.rounds, 1)
        self.assertEqual(len(small.members), 3)
        self.assertIn("opus", small.members)
        self.assertTrue(any(m in small.members for m in ("gemini", "gemini-h", "deepseek")))

        big = effort.select_effort("auto", "Design the new architecture for tradebot4 strategy", cfg, active,
                                   leader="opus", requested_rounds=2)
        self.assertEqual(big.tier, "full")
        self.assertEqual(len(big.members), len(active))
        self.assertEqual(big.rounds, 2)

    def test_execute_effort_small_only_calls_subset(self):
        cfg = self._big_cfg()
        caller = fakes.FakeCaller()
        r = self.room(cfg=cfg, caller=caller)
        res = execute(r, Options(rounds=2, effort="small"), "quick small fix")
        self.assertTrue(res.ok)
        self.assertEqual(res.effort_plan["tier"], "small")
        self.assertEqual(res.rounds_completed, 1)
        self.assertLessEqual(len(set(caller.names())), 3)


class ProgressAndAlerts(fakes.TempHome):
    def test_progress_json_status_command_and_notify(self):
        notified = []
        alerted = []
        caller = fakes.FakeCaller()
        r = self.room(caller=caller)
        res = execute(
            r,
            Options(rounds=1, consensus=True, notify=True),
            "check status",
            notify_sender=lambda title, body: notified.append((title, body)) or True,
            alert_fn=lambda title, msg, proj: alerted.append((title, msg, proj)) or True,
        )
        self.assertTrue(res.ok)
        self.assertEqual(len(notified), 1)
        self.assertEqual(len(alerted), 0)
        prog = progress.read_progress(self.home)
        self.assertTrue(prog["finished"])
        self.assertIn("finished (exit 0)", prog["status_line"])

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["status", "--home", str(self.home), "--json"])
        self.assertEqual(code, 0)
        self.assertIn("status_line", json.loads(out.getvalue()))

    def test_notify_needed_fires_on_failure(self):
        notified, alerted = [], []
        caller = fakes.FakeCaller({"lead": lambda p, w, c, n: "ok"})
        r = self.room(caller=caller)
        res = execute(
            r,
            Options(rounds=1, consensus=True, build=True, test="false", notify=True),
            "fail test",
            notify_sender=lambda t, b: notified.append((t, b)) or True,
            alert_fn=lambda t, m, p: alerted.append((t, m, p)) or True,
        )
        self.assertEqual(res.exit_code, 1)
        self.assertEqual(len(notified), 1)
        self.assertEqual(len(alerted), 1)


class BenchmarkHarness(fakes.TempHome):
    def test_dry_benchmark_runs_all_tasks_engine_neutral(self):
        n = len(bench.BUILTIN_TASKS)
        res = bench.run_benchmark(["v1", "dtv9"], mode="dry", home=self.home)
        self.assertEqual(res["engines"]["dtv9"]["tasks"], n)
        self.assertEqual(res["engines"]["dtv9"]["passed"], n)  # reference solutions: every verifier accepts them
        self.assertEqual(res["engines"]["v1"], res["engines"]["dtv9"])   # dry never favours an engine

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["bench", "--mode", "dry", "--engines", "v1,dtv9", "--home", str(self.home), "--json"])
        self.assertEqual(code, 0)
        parsed = json.loads(out.getvalue())
        self.assertEqual(len(parsed["runs"]), 2 * len(bench.BUILTIN_TASKS))


if __name__ == "__main__":
    unittest.main()
