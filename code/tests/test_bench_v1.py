"""dtv9 bench v1 (PLAN-dtv9.md step 1): engines, cost fields, budget flags, engine-neutral dry mode, frozen task
hashes, dated-lookup verifier, paired bootstrap CI, hidden tests, incremental results. Offline: no AI calls (fake
engines are small local Python scripts, the single member is a fake caller)."""
import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakes  # noqa: E402,F401
from dtv9 import bench, cli  # noqa: E402

TASKS = {t.id: t for t in bench.BUILTIN_TASKS}


def run(engine, task, correct, wall=10.0, tin=100, tout=10, status="ok", rep=0):
    return bench.TaskRun(engine=engine, task_id=task, correct=correct, detail="", exit_code=0, wall_s=wall,
                         input_tokens=tin, output_tokens=tout, status=status, repeat=rep, calls=1)


class TempDir(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()

    def work(self, task_id):
        w = self.tmp / f"w-{task_id}"
        w.mkdir()
        TASKS[task_id].setup(w)
        return w


class Engines(unittest.TestCase):
    def test_dtv8_and_single_are_known_engines(self):
        with mock.patch.dict(os.environ, {"SWHOUSE_ROOT": "/sw"}):
            self.assertEqual(bench._engine_cmd("dtv8")[-1], "/sw/projects/dtv8/dtv8.py")
        self.assertTrue(bench._engine_cmd("dtv9")[-1].endswith("dtv9.py"))
        self.assertIn("dtv8", bench.ENGINE_CAPS)
        bench.check_engine("single:somebody")                    # needs no program
        with self.assertRaises(bench.EngineMissing):
            bench.check_engine("single:")

    def test_engine_command_is_configurable(self):
        with mock.patch.dict(os.environ, {"DTV9_BENCH_ENGINE_DTV8": "/opt/x/run --flag"}):
            self.assertEqual(bench._engine_cmd("dtv8"), ["/opt/x/run", "--flag"])

    def test_dtv8_and_dtv9_get_identical_flags_and_single_is_ignored(self):
        caps = bench.common_caps(["dtv9", "dtv8", "single:m"])
        self.assertEqual(caps, frozenset({"home", "effort", "pretest"}))
        t = TASKS["off_by_one_bug"]
        a = bench.build_cmd("dtv9", t, Path("/w"), Path("/h"), caps)
        b = bench.build_cmd("dtv8", t, Path("/w"), Path("/h"), caps)
        self.assertEqual(a[len(bench._engine_cmd("dtv9")):], b[len(bench._engine_cmd("dtv8")):])

    def test_no_member_specific_off_list(self):
        t = TASKS["off_by_one_bug"]
        self.assertNotIn("--off", bench.build_cmd("dtv9", t, Path("/w"), Path("/h")))
        cmd = bench.build_cmd("dtv9", t, Path("/w"), Path("/h"), off="a,b")
        self.assertEqual(cmd[cmd.index("--off") + 1], "a,b")

    def test_engine_order_rotates_per_task(self):
        order = []
        tasks = bench.BUILTIN_TASKS[:3]
        bench.run_benchmark(["x", "y"], tasks, runner=lambda e, t, w, h: order.append(e) or run(e, t.id, True))
        self.assertEqual(order, ["x", "y", "y", "x", "x", "y"])


class CostFields(TempDir):
    def _progress(self, **tokens):
        base = {"calls": 3, "input_tokens": 100, "cache_creation_input_tokens": 20, "cache_read_input_tokens": 30,
                "output_tokens": 40, "est_tokens": 0, "usage_missing": 0}
        base.update(tokens)
        (self.tmp / "progress.json").write_text(json.dumps({"tokens": base}))

    def test_full_usage_gives_tokens(self):
        self._progress()
        t = bench.read_tokens(self.tmp)
        self.assertEqual((t["input_tokens"], t["output_tokens"], t["calls"]), (150, 40, 3))

    def test_missing_usage_is_none_and_counted(self):
        self._progress(usage_missing=1)
        t = bench.read_tokens(self.tmp)
        self.assertIsNone(t["input_tokens"])
        self.assertEqual(t["usage_missing"], 1)

    def test_estimates_never_become_tokens(self):
        self._progress(est_tokens=500)
        t = bench.read_tokens(self.tmp)
        self.assertIsNone(t["output_tokens"])
        self.assertEqual(t["est_tokens"], 500)

    def test_no_progress_file(self):
        t = bench.read_tokens(self.tmp)
        self.assertEqual((t["input_tokens"], t["calls"]), (None, None))

    def test_quality_per_token_unknown_when_tokens_missing(self):
        s = bench.compare_results([run("a", "t", True, tin=None), run("b", "t", True)])
        self.assertIsNone(s["engines"]["a"]["quality_per_1k_tokens"])
        self.assertEqual(s["engines"]["a"]["tokens_missing_runs"], 1)
        self.assertAlmostEqual(s["engines"]["b"]["quality_per_1k_tokens"], 1000 / 110, places=5)
        self.assertAlmostEqual(s["engines"]["b"]["quality_per_minute"], 6.0)

    def test_invalid_runs_are_counted_not_graded(self):
        s = bench.compare_results([run("a", "t", False, status="invalid"), run("a", "u", True)])
        self.assertEqual((s["engines"]["a"]["invalid"], s["engines"]["a"]["tasks"]), (1, 1))
        self.assertEqual(s["engines"]["a"]["pass_rate"], 1.0)


class BudgetFlag(unittest.TestCase):
    def _pair(self, tok_b, wall_b=10.0):
        runs = [run("a", "t1", True, tin=100, tout=0), run("a", "t2", True, tin=100, tout=0),
                run("b", "t1", True, tin=tok_b, tout=0, wall=wall_b),
                run("b", "t2", True, tin=tok_b, tout=0, wall=wall_b)]
        return bench.paired_compare(runs, "a", "b", b_reps=200)

    def test_matched_within_20_percent(self):
        self.assertEqual(self._pair(120)["token_budget_flag"], "matched")

    def test_mismatch_over_20_percent(self):
        p = self._pair(121, wall_b=30.0)
        self.assertEqual(p["token_budget_flag"], "mismatch")
        self.assertEqual(p["time_budget_flag"], "mismatch")

    def test_unverifiable_when_tokens_missing(self):
        p = self._pair(None)
        self.assertEqual(p["token_budget_flag"], "unverifiable")
        self.assertIsNone(p["tokens"]["ci95"])


class DryNeutrality(TempDir):
    def test_identical_and_different_engines_give_exact_zero(self):
        for pair in (["dtv9", "dtv9x"], ["dtv9", "dtv8"], ["dtv8", "single:m"]):
            res = bench.run_benchmark(pair, mode="dry", home=self.tmp / "-".join(pair).replace(":", "_"))
            a, b = res["engines"][pair[0]], res["engines"][pair[1]]
            self.assertEqual(a, b, pair)
            p = res["pairs"][0]
            for m in ("quality", "wall_s", "tokens"):
                self.assertEqual(p[m]["mean_diff"], 0.0, (pair, m))
                self.assertEqual(p[m]["ci95"], [0.0, 0.0], (pair, m))
            self.assertTrue(p["quality"]["verdict"].startswith("inconclusive"))

    def test_dry_numbers_do_not_depend_on_engine_name(self):
        t = TASKS["false_claim_audit"]
        rows = []
        for eng in ("v1", "dtv9", "dtv8", "single:z"):
            w = self.tmp / eng.replace(":", "_")
            w.mkdir()
            t.setup(w)
            d = bench._dry_runner(eng, t, w, w).to_dict()
            d.pop("engine")
            rows.append(d)
        self.assertTrue(all(r == rows[0] for r in rows))

    def test_dry_banner_says_not_a_quality_result(self):
        res = bench.run_benchmark(["dtv9"], bench.BUILTIN_TASKS[:1], mode="dry")
        self.assertIn("NOT a quality result", bench.format_comparison(res))


class FrozenTasks(TempDir):
    def test_twelve_tasks_with_required_kinds(self):
        kinds = [t.kind for t in bench.BUILTIN_TASKS]
        self.assertEqual(len(kinds), 12)
        self.assertGreaterEqual(kinds.count("dated_lookup"), 4)
        self.assertGreaterEqual(kinds.count("coding"), 3)
        self.assertGreaterEqual(kinds.count("false_claim"), 2)
        for kept in ("off_by_one_bug", "false_claim_audit", "corrupt_config_fix"):
            self.assertIn(kept, TASKS)

    def test_at_least_20_stale_claims(self):
        n = sum(len(json.loads((bench.TASKS_DIR / t.id / "gold.json").read_text()))
                for t in bench.BUILTIN_TASKS if t.kind == "dated_lookup")
        self.assertGreaterEqual(n, 20)

    def test_sha256sums_match(self):
        self.assertEqual(bench.check_sha256sums(bench.TASKS_DIR), [])

    def test_tampering_is_detected(self):
        copy = self.tmp / "tasks"
        shutil.copytree(bench.TASKS_DIR, copy)
        (copy / "off_by_one_bug" / "gold-extra.txt").write_text("x")
        gold = copy / "dated_lab_metrics" / "gold.json"
        gold.write_text(gold.read_text().replace("86.5", "81.2"))
        probs = bench.check_sha256sums(copy)
        self.assertTrue(any("hash mismatch: dated_lab_metrics/gold.json" in p for p in probs), probs)
        self.assertTrue(any("not in SHA256SUMS" in p for p in probs), probs)

    def test_every_task_fails_unfixed_and_passes_with_reference(self):
        for t in bench.BUILTIN_TASKS:
            w = self.work(t.id)
            self.assertFalse(t.verify(w, "")[0], t.id)
            self.assertTrue(bench._dry_runner("e", t, w, w).correct, t.id)

    def test_live_cli_refuses_a_changed_task_set(self):
        with mock.patch.object(bench, "check_sha256sums", lambda d: ["hash mismatch: x"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code = bench.bench_main(["--mode", "live", "--engines", "dtv9"])
        self.assertEqual(code, 2)
        self.assertIn("frozen task set changed", err.getvalue())


class DatedLookupVerifier(TempDir):
    TID = "dated_lab_metrics"

    def gold(self):
        return json.loads((bench.TASKS_DIR / self.TID / "gold.json").read_text())

    def check(self, answer, transcript=""):
        w = self.work(self.TID)
        if answer is not None:
            (w / "answer.json").write_text(json.dumps(answer))
        return TASKS[self.TID].verify(w, transcript)

    def test_newest_certified_value_passes(self):
        self.assertTrue(self.check(self.gold())[0])

    def test_outdated_value_fails_and_is_labelled_stale(self):
        ok, why = self.check({**self.gold(), "yield_pct": 81.2})
        self.assertFalse(ok)
        self.assertIn("stale", why)

    def test_uncertified_decoy_fails(self):
        ok, why = self.check({**self.gold(), "purity_ppm": 12})
        self.assertFalse(ok)
        self.assertIn("decoy", why)

    def test_mentioning_the_old_value_with_the_right_answer_passes(self):
        self.assertTrue(self.check(self.gold(), "The old yield_pct 81.2 was replaced by 86.5.")[0])

    def test_missing_answer_fails(self):
        ok, why = self.check(None, "the answer is 86.5")
        self.assertFalse(ok)
        self.assertIn("no answer.json", why)

    def test_json_block_fallback_uses_the_last_block(self):
        stale = {**self.gold(), "cycle_s": 18.0}
        text = f"draft:\n```json\n{json.dumps(stale)}\n```\nfinal:\n```json\n{json.dumps(self.gold())}\n```\n"
        self.assertTrue(self.check(None, text)[0])

    def test_changed_source_data_fails(self):
        w = self.work(self.TID)
        (w / "answer.json").write_text(json.dumps(self.gold()))
        (w / "notes.txt").write_text("edited")
        ok, why = TASKS[self.TID].verify(w, "")
        self.assertFalse(ok)
        self.assertIn("source file changed", why)


class CodingVerifier(TempDir):
    def test_hidden_tests_are_never_in_the_workdir(self):
        seen = []

        def runner(e, t, w, h):
            seen.append(sorted(p.name for p in w.rglob("*")))
            return run(e, t.id, True)
        bench.run_benchmark(["a"], bench.BUILTIN_TASKS, runner=runner)
        for names in seen:
            self.assertFalse({"gold.json", "hidden_tests"} & set(names), names)
            self.assertFalse(any(n.startswith("test_hidden") for n in names), names)

    def test_editing_visible_tests_does_not_count(self):
        w = self.work("off_by_one_bug")
        (w / "tests" / "test_billing.py").write_text("import unittest\n")
        self.assertFalse(TASKS["off_by_one_bug"].verify(w, "")[0])

    def test_hanging_code_times_out_instead_of_hanging_the_bench(self):
        w = self.work("unique_stable")
        (w / "unique.py").write_text("def unique(items):\n    while True:\n        pass\n")
        with mock.patch.object(bench, "CHECK_TIMEOUT_S", 2):
            ok, why = TASKS["unique_stable"].verify(w, "")
        self.assertFalse(ok)
        self.assertIn("timed out", why)


class PairedCI(unittest.TestCase):
    def test_deterministic_with_fixed_seed(self):
        d = [0.0, 1.0, -1.0, 0.5, 0.0, 1.0, 0.0, 0.0, 1.0, 0.0, -0.5, 0.0]
        self.assertEqual(bench.bootstrap_ci(d), bench.bootstrap_ci(d))
        cont = [0.13, -0.71, 0.42, 0.05, 0.98, -0.33, 0.27, 0.61, -0.12, 0.84, 0.07, -0.49]
        self.assertNotEqual(bench.bootstrap_ci(cont, seed=1), bench.bootstrap_ci(cont, seed=2))   # seed is used

    def test_known_small_n_cases(self):
        self.assertEqual(bench.bootstrap_ci([0.0] * 12), (0.0, 0.0))
        self.assertEqual(bench.bootstrap_ci([0.0] * 11 + [-1.0]), (-0.25, 0.0))
        self.assertIsNone(bench.bootstrap_ci([1.0]))

    def test_repeats_are_averaged_inside_a_task(self):
        runs = [run("a", "t1", True, rep=0), run("a", "t1", False, rep=1),
                run("b", "t1", False, rep=0), run("b", "t1", False, rep=1),
                run("a", "t2", True), run("b", "t2", True)]
        p = bench.paired_compare(runs, "a", "b", b_reps=500)
        self.assertEqual(p["paired_tasks"], 2)
        self.assertEqual(p["quality"]["mean_diff"], 0.25)       # (0.5 + 0) / 2 tasks, not 1/4 of 4 runs
        self.assertEqual(p["quality"]["discordant"], 1)
        self.assertIn("fewer than", p["quality"]["verdict"])

    def test_invalid_runs_are_left_out_of_pairs(self):
        runs = [run("a", "t1", True), run("b", "t1", False, status="invalid"), run("a", "t2", True),
                run("b", "t2", True)]
        self.assertEqual(bench.paired_compare(runs, "a", "b", b_reps=50)["paired_tasks"], 1)


FAKE_ENGINE = textwrap.dedent('''
    import json, sys, time, pathlib
    args = sys.argv[1:]
    work = pathlib.Path(args[0])
    home = pathlib.Path(args[args.index("--home") + 1])
    if (work / "SLEEP").exists():
        time.sleep(30)
    home.mkdir(parents=True, exist_ok=True)
    (home / "progress.json").write_text(json.dumps({"tokens": {"calls": 2, "input_tokens": 70,
        "cache_creation_input_tokens": 0, "cache_read_input_tokens": 30, "output_tokens": 25,
        "est_tokens": 0, "usage_missing": 0}}))
    gold = {"rows": 7, "held": 5, "canceled": 2, "room_a_held": 2}
    (work / "answer.json").write_text(json.dumps(gold))
    t = home / "t.md"
    t.write_text("fake transcript")
    print("  transcript: " + str(t))
''')


class LiveHarnessOffline(TempDir):
    """Live code paths with a fake local engine script (no AI)."""
    def setUp(self):
        super().setUp()
        script = self.tmp / "fake_engine.py"
        script.write_text(FAKE_ENGINE)
        self.env = mock.patch.dict(os.environ, {"DTV9_BENCH_ENGINE_DTV8": f"{sys.executable} {script}"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        super().tearDown()

    def test_live_run_records_tokens_calls_and_keeps_results(self):
        out = self.tmp / "out"
        res = bench.run_benchmark(["dtv8"], [TASKS["schedule_audit"]], mode="live", out=out, token_budget=5000)
        r = res["runs"][0]
        self.assertTrue(r["correct"], r)
        self.assertEqual((r["input_tokens"], r["output_tokens"], r["calls"], r["token_budget"]), (100, 25, 2, 5000))
        lines = (out / "runs.jsonl").read_text().splitlines()
        self.assertEqual(len(lines), 1)
        self.assertTrue((out / "summary.json").is_file())

    def test_timeout_is_invalid_not_a_crash(self):
        t = TASKS["schedule_audit"]
        w = self.work("schedule_audit")
        (w / "SLEEP").write_text("")
        r = bench._live_runner("dtv8", t, w, self.tmp / "h", bench.common_caps(["dtv8"]), timeout=1)
        self.assertEqual(r.status, "invalid")
        self.assertIn("timeout", r.invalid_reason)

    def test_a_stop_keeps_the_rows_already_written(self):
        out = self.tmp / "out"
        calls = []

        def runner(e, t, w, h):
            calls.append(t.id)
            if len(calls) == 3:
                raise KeyboardInterrupt
            return run(e, t.id, True)
        with self.assertRaises(KeyboardInterrupt):
            bench.run_benchmark(["a"], bench.BUILTIN_TASKS, runner=runner, out=out)
        self.assertEqual(len((out / "runs.jsonl").read_text().splitlines()), 2)


class SingleEngine(TempDir):
    def test_one_call_same_verifier_and_usage(self):
        calls = []
        gold = json.loads((bench.TASKS_DIR / "inventory_audit" / "gold.json").read_text())

        class Caller:
            def __call__(self, name, prompt, *, system, can_write, cwd):
                calls.append(name)
                (Path(cwd) / "answer.json").write_text(json.dumps(gold))
                return "done"

            def take_usage(self):
                return {"claude": True, "usage": {"input_tokens": 10, "cache_read_input_tokens": 5,
                                                  "output_tokens": 3}}
        t = TASKS["inventory_audit"]
        w = self.work(t.id)
        r = bench._single_runner("single:m", t, w, self.tmp, caller=Caller())
        self.assertEqual(calls, ["m"])
        self.assertTrue(r.correct, r.detail)
        self.assertEqual((r.calls, r.input_tokens, r.output_tokens), (1, 15, 3))
        self.assertIn(t.brief.strip(), (w / "bench-brief.md").read_text())

    def test_no_usage_gives_none_and_a_labelled_estimate(self):
        t = TASKS["schedule_audit"]
        w = self.work(t.id)
        r = bench._single_runner("single:m", t, w, self.tmp,
                                 caller=lambda n, p, system, can_write, cwd: "no answer")
        self.assertFalse(r.correct)
        self.assertIsNone(r.input_tokens)
        self.assertEqual(r.usage_missing, 1)
        self.assertGreater(r.est_tokens, 0)

    def test_failing_member_is_invalid(self):
        def boom(*a, **k):
            raise RuntimeError("limit")
        t = TASKS["schedule_audit"]
        r = bench._single_runner("single:m", t, self.work(t.id), self.tmp, caller=boom)
        self.assertEqual(r.status, "invalid")


class Cli(TempDir):
    def test_repeats_alias_and_out_dir(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["bench", "--mode", "dry", "--engines", "dtv9,dtv8", "--tasks", "parse_kv",
                             "--repeats", "2", "--out", str(self.tmp / "o"), "--json"])
        self.assertEqual(code, 0)
        res = json.loads(out.getvalue())
        self.assertEqual((res["repeat"], len(res["runs"])), (2, 4))
        self.assertEqual(len((self.tmp / "o" / "runs.jsonl").read_text().splitlines()), 4)

    def test_unknown_task_is_an_error(self):
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(bench.bench_main(["--tasks", "parse_kv,nope"]), 2)


if __name__ == "__main__":
    unittest.main()
