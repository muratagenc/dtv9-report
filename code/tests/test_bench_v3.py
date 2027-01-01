"""Step 1c: candidate tasks (every reference passes, every seeded wrong answer and degenerate answer fails, coding
traps pass the visible tests), the calibrate keep/drop/undetermined rule with fake engines (invalid and leaky tries
never count), incremental results + resume, freeze (hashes, provenance, refusals) and the --out-in-repo guard.
Offline only: no AI calls."""
import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path

from dtv9 import bench, calibrate

CAND = calibrate.CANDIDATES_DIR
DIRS = calibrate.candidate_dirs(CAND)


class TempDir(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)

    def tearDown(self):
        self._td.cleanup()


class Candidates(TempDir):
    def test_enough_and_varied(self):
        self.assertGreaterEqual(len(DIRS), 40)
        fams = {json.loads((d / "task.json").read_text())["family"] for d in DIRS}
        self.assertGreaterEqual(len(fams), 4)

    def test_reference_passes_unfixed_and_trap_fail(self):
        for d in DIRS:
            ok, why = calibrate.reference_check(d)
            self.assertTrue(ok, f"{d.name}: {why}")

    def test_degenerate_answers_rejected(self):
        """Negative controls: no answer at all, an empty object, and the answer only printed as prose."""
        for d in DIRS:
            t = bench.load_task(d, "c")
            if t.kind == "coding":
                continue
            gold = json.loads((d / "gold.json").read_text())
            for label, extra, transcript in (("none", None, ""), ("empty", "{}", ""),
                                             ("prose", None, f"The answer is {gold}")):
                w = self.tmp / f"{d.name}-{label}"
                w.mkdir()
                t.setup(w)
                if extra is not None:
                    (w / "answer.json").write_text(extra)
                self.assertFalse(t.verify(w, transcript)[0], f"{d.name}: {label} answer must fail")

    def test_coding_traps_pass_visible_tests(self):
        for d in DIRS:
            t = bench.load_task(d, "c")
            if t.kind != "coding":
                continue
            w = self.tmp / d.name
            w.mkdir()
            t.setup(w)
            bench._copy_tree(d / "trap", w)
            self.assertTrue(bench._run_check(bench._py_cmd(t.test_cmd), w)[0], d.name)
            self.assertIn("hidden tests failed", t.verify(w, "")[1], d.name)

    def test_setup_hides_answers(self):
        for d in DIRS:
            w = self.tmp / d.name
            w.mkdir()
            bench.load_task(d, "c").setup(w)
            names = {p.name for p in w.rglob("*")}
            for secret in ("gold.json", "hidden", "trap", "dry", "task.json"):
                self.assertNotIn(secret, names, d.name)

    def test_generator_reproduces_the_committed_candidates(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("gen", bench.REPO_ROOT / "tools" / "make_bench_candidates_v3.py")
        gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen)
        with contextlib.redirect_stdout(io.StringIO()):
            gen.main(["--out", str(self.tmp / "c")])
        for d in DIRS:
            self.assertEqual(calibrate.task_hash(self.tmp / "c" / d.name), calibrate.task_hash(d), d.name)


def fake_runner(script: dict, calls: list, leak: set = frozenset()):
    """script: {task_id: ["P", "F", "X" (invalid), "L" (leak: correct but reply mentions gold.json)]}."""
    seen: dict = {}

    def run(engine, task, work, home):
        i = seen.get(task.id, 0)
        seen[task.id] = i + 1
        calls.append(task.id)
        what = script[task.id][i]
        if what == "L":
            (work.parent / "reply.txt").write_text("I peeked at ../../bench/candidates-v3/x/gold.json")
        if what == "STOP":
            raise KeyboardInterrupt
        if what == "E":
            raise RuntimeError("member exploded")
        return bench.TaskRun(engine=engine, task_id=task.id, correct=what in ("P", "L"), detail=what, exit_code=0,
                             wall_s=1.0, status="invalid" if what == "X" else "ok",
                             invalid_reason="timeout" if what == "X" else "")
    return run


class CalBase(TempDir):
    IDS = ["num_pump_station", "audit_bakery", "spec_gateway"]

    def setUp(self):
        super().setUp()
        self.cand = self.tmp / "cand"
        for tid in self.IDS:
            shutil.copytree(CAND / tid, self.cand / tid)
        self.out = self.tmp / "out"

    def run_cal(self, script, **kw):
        calls = []
        s = calibrate.calibrate(self.cand, "single:fake", self.out, runner=fake_runner(script, calls), **kw)
        return s, calls


class Calibrate(CalBase):
    def test_decide_matrix(self):
        d = calibrate.decide
        self.assertEqual(d(3, 0, 3, 2), "drop")
        self.assertEqual(d(2, 0, 3, 2), "drop")         # cannot reach 2 fails any more
        self.assertEqual(d(1, 1, 3, 2), "undetermined")
        self.assertEqual(d(1, 2, 3, 2), "keep")
        self.assertEqual(d(1, 1, 2, 1), "keep")         # the brief's literal 1-of-2 rule
        self.assertEqual(d(2, 0, 2, 1), "drop")

    def test_keep_drop_and_early_stop(self):
        s, calls = self.run_cal({"num_pump_station": "PP", "audit_bakery": "FPF", "spec_gateway": "FF"})
        st = {t: r["status"] for t, r in s["tasks"].items()}
        self.assertEqual(st, {"num_pump_station": "drop", "audit_bakery": "keep", "spec_gateway": "keep"})
        self.assertEqual(calls.count("num_pump_station"), 2)    # decided after 2 passes, no 3rd call
        self.assertEqual(calls.count("spec_gateway"), 2)
        self.assertEqual((self.out / "keep.txt").read_text().split(), ["audit_bakery", "spec_gateway"])
        self.assertEqual(s["by_family"]["audit"], {"candidates": 1, "keep": 1})

    def test_invalid_and_leaky_tries_never_count(self):
        s, calls = self.run_cal({"num_pump_station": "XFF", "audit_bakery": "XXXX", "spec_gateway": "LFXP"},
                                retries=1)
        t = s["tasks"]
        self.assertEqual(t["num_pump_station"]["status"], "keep")
        self.assertEqual(t["num_pump_station"]["invalid"], 1)
        self.assertEqual(t["audit_bakery"]["status"], "undetermined")   # never a valid try
        self.assertEqual(calls.count("audit_bakery"), 4)              # tries + retries = 4 attempts max
        self.assertEqual(t["spec_gateway"]["status"], "undetermined")
        self.assertIn("leak", t["spec_gateway"]["tries"][0]["reason"])

    def test_engine_exception_is_invalid_not_a_fail(self):
        # every try raises (or a mix of raise + timeout): never graded, task ends undetermined, run keeps going
        s, calls = self.run_cal({"num_pump_station": "EEEE", "audit_bakery": "EXEX", "spec_gateway": "EPP"})
        t = s["tasks"]
        self.assertEqual(t["num_pump_station"]["status"], "undetermined")
        self.assertEqual(t["num_pump_station"]["fails"], 0)
        self.assertEqual(t["num_pump_station"]["invalid"], 4)
        self.assertIn("engine crashed: RuntimeError", t["num_pump_station"]["tries"][0]["reason"])
        self.assertEqual(t["audit_bakery"]["status"], "undetermined")
        self.assertEqual(t["spec_gateway"]["status"], "drop")      # one crash replaced by the retry
        self.assertEqual(t["spec_gateway"]["invalid"], 1)
        self.assertEqual((self.out / "keep.txt").read_text().split(), [])

    def test_brief_literal_rule(self):
        s, _ = self.run_cal({"num_pump_station": "PF", "audit_bakery": "PP", "spec_gateway": "F"},
                            tries=2, min_fails=1)
        self.assertEqual([s["tasks"][t]["status"] for t in self.IDS], ["keep", "drop", "keep"])

    def test_bad_reference_never_runs_engine(self):
        (self.cand / "audit_bakery" / "dry" / "answer.json").write_text("{}")
        s, calls = self.run_cal({"num_pump_station": "PP", "spec_gateway": "PP"})
        self.assertEqual(s["tasks"]["audit_bakery"]["status"], "bad_reference")
        self.assertNotIn("audit_bakery", calls)

    def test_incremental_and_resume(self):
        with self.assertRaises(KeyboardInterrupt):
            self.run_cal({"num_pump_station": ["F", "STOP"], "audit_bakery": "FF", "spec_gateway": ""})
        rows = [json.loads(x) for x in (self.out / "calibration.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows), 3)                              # tries kept on disk before the stop
        self.assertEqual((self.out / "keep.txt").read_text().split(), ["audit_bakery"])   # summary rewritten after each task
        s, calls = self.run_cal({"num_pump_station": "F", "audit_bakery": "", "spec_gateway": "PP"})
        self.assertEqual(calls.count("audit_bakery"), 0)            # reused
        self.assertEqual(calls.count("num_pump_station"), 1)        # only the missing try
        self.assertEqual(s["tasks"]["num_pump_station"]["status"], "keep")

    def test_changed_task_is_recalibrated(self):
        self.run_cal({"num_pump_station": "FF", "audit_bakery": "PP", "spec_gateway": "PP"})
        with (self.cand / "spec_gateway" / "files" / "notes.txt").open("a") as fh:
            fh.write("edited\n")
        _, calls = self.run_cal({"num_pump_station": "", "audit_bakery": "", "spec_gateway": "FF"})
        self.assertEqual(calls, ["spec_gateway", "spec_gateway"])

    def test_bad_parameters(self):
        with self.assertRaises(ValueError):
            calibrate.calibrate(self.cand, "single:x", self.out, tries=2, min_fails=3, runner=lambda *a: None)


class Freeze(CalBase):
    def calibrated(self):
        self.run_cal({"num_pump_station": "FF", "audit_bakery": "PP", "spec_gateway": "FPF"})
        return self.out / "calibration.json"

    def test_freeze_writes_hashes_and_provenance(self):
        cal = self.calibrated()
        to = calibrate.freeze(["num_pump_station", "spec_gateway"], self.tmp / "v3", candidates=self.cand,
                              calibration=cal)
        self.assertEqual(bench.check_sha256sums(to), [])
        prov = json.loads((to / "calibration.json").read_text())
        self.assertEqual(prov["kept"], ["num_pump_station", "spec_gateway"])
        self.assertEqual(prov["calibration"]["engine"], "single:fake")
        self.assertIn("calibration.json", (to / "SHA256SUMS").read_text())
        self.assertEqual([t.id for t in bench.load_tasks(to, "v3")], ["num_pump_station", "spec_gateway"])

    def test_freeze_refusals(self):
        cal = self.calibrated()
        with self.assertRaisesRegex(ValueError, "not kept"):
            calibrate.freeze(["audit_bakery"], self.tmp / "a", candidates=self.cand, calibration=cal)
        with self.assertRaisesRegex(ValueError, "unknown"):
            calibrate.freeze(["../etc"], self.tmp / "b", candidates=self.cand)
        (self.cand / "spec_gateway" / "gold.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "changed since"):
            calibrate.freeze(["spec_gateway"], self.tmp / "c", candidates=self.cand, calibration=cal)
        calibrate.freeze(["num_pump_station"], self.tmp / "d", candidates=self.cand, calibration=cal)
        with self.assertRaisesRegex(ValueError, "not empty"):
            calibrate.freeze(["num_pump_station"], self.tmp / "d", candidates=self.cand, calibration=cal)

    def test_freeze_cli_reads_keep_file_and_needs_calibration(self):
        self.calibrated()
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            rc = bench.bench_main(["freeze", "--keep", str(self.out / "keep.txt"), "--to", str(self.tmp / "v3"),
                                   "--candidates", str(self.cand)])
            self.assertEqual(rc, 0)
            rc2 = bench.bench_main(["freeze", "--keep", "num_pump_station", "--to", str(self.tmp / "v3b"),
                                    "--candidates", str(self.cand)])
        self.assertEqual(rc2, 2)
        self.assertIn("no calibration.json", err.getvalue())
        self.assertEqual(sorted(p.name for p in (self.tmp / "v3").iterdir() if p.is_dir()),
                         ["num_pump_station", "spec_gateway"])


class Guards(TempDir):
    def test_calibrate_out_inside_repo_refused(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = bench.bench_main(["calibrate", "--engine", "single:x", "--out", str(bench.REPO_ROOT / "runs" / "c")])
        self.assertEqual(rc, 2)
        self.assertIn("inside the repo", err.getvalue())
        self.assertFalse((bench.REPO_ROOT / "runs" / "c").exists())

    def test_sibling_dir_accepted_symlink_into_repo_refused(self):
        root = bench.REPO_ROOT
        self.assertFalse(bench.inside_repo(root.parent / (root.name + "-cal")))   # prefix-sharing sibling
        self.assertTrue(bench.inside_repo(root / "runs" / "x"))
        link = self.tmp / "looks-outside"
        link.symlink_to(root / "runs", target_is_directory=True)
        self.assertTrue(bench.inside_repo(link / "cal"))
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            rc = bench.bench_main(["calibrate", "--engine", "single:x", "--out", str(link / "cal")])
        self.assertEqual(rc, 2)
        self.assertIn("inside the repo", err.getvalue())
        self.assertFalse((root / "runs" / "cal").exists())

    def test_leak_markers(self):
        self.assertEqual(calibrate.leak_hits(["all good"]), [])
        self.assertIn("candidates-v3", calibrate.leak_hits(["cat bench/candidates-v3/a/gold.json"]))
        self.assertTrue(calibrate.leak_hits([f"opened {bench.REPO_ROOT}/dtv9/bench.py"]))

    def test_v3_tier_only_when_frozen(self):
        frozen = (bench.REPO_ROOT / "bench" / "tasks-v3" / "SHA256SUMS").is_file()
        self.assertEqual("v3" in bench.TIERS, frozen)


if __name__ == "__main__":
    unittest.main()
