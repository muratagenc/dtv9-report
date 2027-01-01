"""Step 1b: token accounting for team engines (measured part kept, estimates separate and labelled), the harder
tasks-v2 tier (frozen, every verifier passes its reference and fails the seeded TRAP answer), --tier selection, and
the live leak guard. Offline only: no AI calls."""
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dtv9 import bench, quality

V2 = bench.TIERS["v2"]
V2_TASKS = bench.tier_tasks("v2")


class TempDir(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()


class UsageSidecar(TempDir):
    def _calls(self, *rows):
        with (self.tmp / "quality.jsonl").open("w") as fh:
            for r in rows:
                fh.write(json.dumps({"kind": "call", "prompt_bytes": 400, "output_bytes": 100, **r}) + "\n")
            fh.write(json.dumps({"kind": "session", "participants": ["a"]}) + "\n")   # ignored
            fh.write("not json\n")                                                    # ignored

    def test_mixed_team_keeps_measured_and_estimate_apart(self):
        self._calls({"member": "c", "usage": {"input_tokens": 10, "cache_creation_input_tokens": 100,
                                              "cache_read_input_tokens": 1000, "output_tokens": 50}},
                    {"member": "c", "usage": {"input_tokens": 5, "cache_read_input_tokens": 500, "output_tokens": 20}},
                    {"member": "g", "est_tokens": 125, "est_label": "[hypothesis] bytes/4"})
        t = bench.read_tokens(self.tmp)
        self.assertIsNone(t["input_tokens"])                       # not every call measured -> no cost-grade total
        self.assertIsNone(t["output_tokens"])
        self.assertEqual((t["measured_input_tokens"], t["measured_output_tokens"]), (1615, 70))
        self.assertEqual(t["cache_read_tokens"], 1500)
        self.assertEqual((t["calls"], t["measured_calls"], t["est_calls"]), (3, 2, 1))
        self.assertEqual(t["est_tokens"], 125)
        self.assertEqual(t["token_source"], "quality.jsonl")
        self.assertIn("[hypothesis]", t["est_source"])
        self.assertIn("LOWER BOUND", t["est_source"])                # D-1b-9: measured 5-14x above bytes/4

    def test_all_measured_gives_cost_tokens(self):
        self._calls({"member": "c", "usage": {"input_tokens": 7, "output_tokens": 3}})
        t = bench.read_tokens(self.tmp)
        self.assertEqual((t["input_tokens"], t["output_tokens"], t["est_tokens"]), (7, 3, None))

    def test_claude_call_without_usage_counts_missing_and_estimates(self):
        self._calls({"member": "c", "usage": None})
        t = bench.read_tokens(self.tmp)
        self.assertEqual((t["usage_missing"], t["est_calls"], t["est_tokens"]), (1, 1, 125))
        self.assertIsNone(t["measured_input_tokens"])

    def test_real_dtv8_progress_totals_not_thrown_away(self):
        # numbers copied from runs/bench-smoke2/runs/dtv8-dated_lab_metrics-r0/home/progress.json (tokens block)
        (self.tmp / "progress.json").write_text(json.dumps({"tokens": {
            "calls": 12, "prompt_bytes": 162283, "output_bytes": 25921, "input_tokens": 18,
            "cache_creation_input_tokens": 27578, "cache_read_input_tokens": 87053, "output_tokens": 6307,
            "est_tokens": 36086, "usage_missing": 0}}))
        t = bench.read_tokens(self.tmp)
        self.assertIsNone(t["input_tokens"])
        self.assertEqual((t["measured_input_tokens"], t["measured_output_tokens"]), (114649, 6307))
        self.assertEqual(t["est_tokens"], 36086)
        self.assertIsNone(t["measured_calls"])                     # progress.json does not say the mix
        self.assertEqual(t["token_source"], "progress.json")

    def test_transcript_fallback_is_flagged_lower_bound(self):
        t = bench.read_tokens(self.tmp, transcript_bytes=27499)
        self.assertEqual(t["est_tokens"], 27499 // bench.CHARS_PER_TOKEN)
        self.assertEqual(t["token_source"], "transcript")
        self.assertIn("LOWER BOUND", t["est_source"])
        self.assertIsNone(t["input_tokens"])
        self.assertIsNone(bench.read_tokens(self.tmp)["est_tokens"])

    def test_report_shows_measured_and_estimate_separately(self):
        a = bench.TaskRun(engine="team", task_id="t", correct=True, detail="", exit_code=0, wall_s=1.0,
                          measured_input_tokens=1000, measured_output_tokens=100, cache_read_tokens=800,
                          measured_calls=2, est_calls=1, est_tokens=125, est_source="per-call bytes/4 [hypothesis]")
        s = bench.compare_results([a])
        d = s["engines"]["team"]
        self.assertIsNone(d["input_tokens"])
        self.assertIsNone(d["quality_per_1k_tokens"])              # estimates never become a cost
        self.assertEqual((d["measured_input_tokens"], d["est_tokens"], d["est_runs"]), (1000, 125, 1))
        text = bench.format_comparison({**s, "mode": "live"})
        self.assertIn("measured part: in 1000 (cache read 800) out 100", text)
        self.assertIn("est_tokens ~125", text)

    def test_non_claude_member_reporting_usage_is_measured(self):
        quality.record_call(self.tmp, member="g", prompt_bytes=40, output_bytes=8,
                            usage={"input_tokens": 9, "output_tokens": 2}, claude=False)
        (rec,) = [r for r in quality.load_records(self.tmp) if r.get("kind") == "call"]
        self.assertEqual(rec["usage"], {"input_tokens": 9, "output_tokens": 2})
        self.assertNotIn("est_tokens", rec)


class Tiers(unittest.TestCase):
    def test_v1_is_builtin_and_default(self):
        self.assertEqual([t.id for t in bench.tier_tasks("v1")], [t.id for t in bench.BUILTIN_TASKS])
        self.assertEqual({t.tier for t in bench.BUILTIN_TASKS}, {"v1"})

    def test_v2_has_at_least_12_tasks_all_kinds(self):
        self.assertGreaterEqual(len(V2_TASKS), 12)
        self.assertEqual({t.tier for t in V2_TASKS}, {"v2"})
        self.assertEqual({t.kind for t in V2_TASKS}, {"coding", "dated_lookup", "false_claim"})

    def test_all_has_unique_ids(self):
        ids = [t.id for t in bench.tier_tasks("all")]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), len(bench.BUILTIN_TASKS) + len(V2_TASKS))

    def test_unknown_tier(self):
        with self.assertRaises(ValueError):
            bench.tier_tasks("v9")

    def test_cli_dry_all_tiers_reports_per_tier(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = bench.bench_main(["--mode", "dry", "--tier", "all", "--engines", "dtv9", "--json"])
        self.assertEqual(code, 0)
        res = json.loads(out.getvalue())
        self.assertEqual(sorted(res["by_tier"]), ["v1", "v2"])
        self.assertEqual(res["by_tier"]["v2"]["dtv9"]["tasks"], len(V2_TASKS))
        self.assertEqual(sorted(res["task_sets"]), ["bench/tasks-v1", "bench/tasks-v2"])
        self.assertEqual(res["task_hash_problems"], [])

    def test_cli_task_from_other_tier_is_unknown(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            code = bench.bench_main(["--mode", "dry", "--tier", "v1", "--tasks", "zero_cost_plan"])
        self.assertEqual(code, 2)

    def test_live_refuses_out_inside_repo(self):
        for flag in ("--out", "--home"):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = bench.bench_main(["--mode", "live", "--tier", "v2", "--engines", "dtv9",
                                         flag, str(bench.REPO_ROOT / "runs" / "x")])
            self.assertEqual(code, 2, flag)
            self.assertIn("inside the repo", err.getvalue())


class V2Frozen(TempDir):
    def test_hashes_match(self):
        self.assertEqual(bench.check_sha256sums(V2), [])

    def work(self, task):
        w = self.tmp / task.id
        shutil.rmtree(w, ignore_errors=True)
        w.mkdir()
        task.setup(w)
        return w

    def test_setup_never_copies_answers_or_tests_out_of_view(self):
        for t in V2_TASKS:
            w = self.work(t)
            names = {p.name for p in w.rglob("*")}
            for secret in ("gold.json", "hidden", "trap", "dry", "hidden_tests", "task.json"):
                self.assertNotIn(secret, names, t.id)
            for p in w.rglob("*.py"):
                self.assertNotIn("test_hidden", p.name, t.id)

    def test_every_verifier_passes_reference_and_fails_unfixed_and_trap(self):
        for t in V2_TASKS:
            src = V2 / t.id
            w = self.work(t)
            self.assertFalse(t.verify(w, "")[0], f"{t.id}: unfixed files must fail")
            ok, detail = bench._dry_runner("e", t, self.work(t), self.tmp).correct, ""
            self.assertTrue(ok, f"{t.id}: reference must pass")
            w = self.work(t)
            bench._copy_tree(src / "trap", w)
            ok, detail = t.verify(w, "")
            self.assertFalse(ok, f"{t.id}: the seeded trap answer must fail ({detail})")

    def test_coding_traps_pass_visible_tests(self):
        """The trap is a PLAUSIBLE partial fix: it passes the visible tests and only the hidden ones catch it."""
        for t in (t for t in V2_TASKS if t.kind == "coding"):
            w = self.work(t)
            bench._copy_tree(V2 / t.id / "trap", w)
            ok, _ = bench._run_check(bench._py_cmd(t.test_cmd), w)
            self.assertTrue(ok, t.id)
            self.assertIn("hidden tests failed", t.verify(w, "")[1], t.id)

    def test_unit_trap_is_labelled(self):
        t = next(t for t in V2_TASKS if t.id == "dated_energy_wh")
        w = self.work(t)
        bench._copy_tree(V2 / t.id / "trap", w)
        ok, detail = t.verify(w, "")
        self.assertFalse(ok)
        self.assertIn("unit trap (raw kWh value, answer wants Wh)", detail)

    def test_stale_value_is_labelled(self):
        t = next(t for t in V2_TASKS if t.id == "dated_mass_mg")
        w = self.work(t)
        bench._copy_tree(V2 / t.id / "trap", w)
        self.assertIn("stale (older certified)", t.verify(w, "")[1])


if __name__ == "__main__":
    unittest.main()
