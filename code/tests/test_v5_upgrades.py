"""dtv9 upgrades D-502..D-504: fair dtv4-vs-dtv9 bench (same flags, repeats, gate summary, clear missing-engine
error), cross-vendor build verifier, per-member latency in quality.jsonl. Fake members and temp dirs only."""
import contextlib
import io
import json
from pathlib import Path
from unittest import mock

import fakes
from dtv9 import bench, cli, evolve, quality
from dtv9.runner import vendor_family


def _task(build=True, test_cmd="python3 -m unittest"):
    return bench.BenchTask(id="t", title="t", brief="b", setup=lambda w: None,
                           verify=lambda w, t: (True, "ok"), build=build, test_cmd=test_cmd)


def _flags(cmd, engine):
    """Everything after the engine program, with the per-engine home dir name normalised."""
    n = len(bench._engine_cmd(engine))
    return [x.replace(f"/{engine}", "/<eng>") for x in cmd[n:]]


class BenchFairness(fakes.TempHome):
    def test_dtv4_is_a_known_engine(self):
        cmd = bench._engine_cmd("dtv4")
        self.assertTrue(cmd[-1].endswith("dtv4/dtv4.py"), cmd)

    def test_dtv4_and_dtv9_get_identical_flags(self):
        caps = bench.common_caps(["dtv4", "dtv9"])
        w, h = Path("/w"), Path("/h")
        a = bench.build_cmd("dtv4", _task(), w, h, caps)
        b = bench.build_cmd("dtv9", _task(), w, h, caps)
        self.assertEqual(_flags(a, "dtv4"), _flags(b, "dtv9"))
        for f in ("--effort", "--pretest", "--home", "--build", "--test", "--consensus"):
            self.assertIn(f, a)

    def test_mixed_comparison_drops_flags_the_older_engine_lacks(self):
        caps = bench.common_caps(["dtv3", "dtv9"])
        b = bench.build_cmd("dtv9", _task(), Path("/w"), Path("/h"), caps)
        self.assertNotIn("--effort", b)               # dtv3 has no --effort, so dtv9 must not get it either
        self.assertNotIn("--pretest", b)
        self.assertIn("--home", b)
        self.assertEqual(bench.common_caps(["v1", "dtv9"]), frozenset())

    def test_live_runner_passes_shared_caps(self):
        seen = []

        def fake_live(e, t, w, h, caps=None, **kw):
            seen.append((e, caps))
            return bench.TaskRun(engine=e, task_id=t.id, correct=True, detail="", exit_code=0, wall_s=1.0,
                                 turns=1, failed_turns=0, credits_est=1.0, total_bytes=1)
        with mock.patch.object(bench, "_live_runner", fake_live), mock.patch.object(bench, "check_engine"):
            res = bench.run_benchmark(["dtv3", "dtv9"], [_task()], mode="live", home=self.home)
        self.assertEqual({c for _, c in seen}, {frozenset({"home"})})
        self.assertEqual(res["shared_flags"], ["home"])

    def test_missing_engine_gives_clear_error_before_any_run(self):
        ran = []
        with mock.patch.object(bench, "_engine_cmd", lambda e: ["/nonexistent/dtv4.py"]), \
                mock.patch.object(bench, "_live_runner", lambda *a, **k: ran.append(a)):
            with self.assertRaises(bench.EngineMissing) as cm:
                bench.run_benchmark(["dtv4"], [_task()], mode="live", home=self.home)
            self.assertIn("dtv4", str(cm.exception))
            self.assertIn("not found", str(cm.exception))
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                code = cli.main(["bench", "--mode", "live", "--engines", "dtv4", "--home", str(self.home)])
        self.assertEqual(code, 2)
        self.assertIn("not found", err.getvalue())
        self.assertEqual(ran, [])                      # no credits spent

    def test_repeat_and_gate_summary_feed_the_release_gate(self):
        res = bench.run_benchmark(["v1", "dtv9"], mode="dry", home=self.home, repeat=3)
        self.assertEqual(res["mode"], "dry")
        self.assertEqual(res["engines"]["dtv9"]["runs"], 3 * len(bench.BUILTIN_TASKS))
        g = bench.gate_summary(res, "dtv9")
        self.assertEqual(set(g), {"mode", "runs", "pass_rate", "wall_s", "credits_est"})
        ok, why = evolve.bench_not_worse(g, bench.gate_summary(res, "v1"))
        self.assertFalse(ok)                           # dry numbers never count
        self.assertTrue(any("not a live run" in w for w in why))
        self.assertEqual(bench.gate_summary(res, "nope"), {})

    def test_gate_uses_per_run_means(self):
        runs = [bench.TaskRun(engine="x", task_id="t", correct=True, detail="", exit_code=0, wall_s=w,
                              turns=1, failed_turns=0, credits_est=2.0, total_bytes=1) for w in (10.0, 20.0, 30.0)]
        s = bench.compare_results(runs)
        s["mode"] = "live"
        g = bench.gate_summary(s, "x")
        self.assertEqual((g["runs"], g["wall_s"], g["credits_est"]), (3, 20.0, 2.0))

    def test_cli_repeat_flag(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["bench", "--mode", "dry", "--engines", "dtv9", "--repeat", "2", "--json",
                             "--home", str(self.home)])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out.getvalue())["repeat"], 2)


class CrossVendorVerifier(fakes.TempHome):
    def _room(self):
        cfg = fakes.make_cfg({
            "lead": fakes.member("claude", label="Leader"),
            "c2": fakes.member("claude", label="Same vendor"),
            "g": fakes.member("agy", label="Other vendor"),
        })
        r = self.room(cfg)
        r.last_builder = "lead"
        tried = []

        def by(rev, builder):
            tried.append(rev)
            return "VERDICT: PASS"
        r._verify_by = by
        return r, tried

    def test_vendor_family_folds_claude_accounts(self):
        self.assertEqual(vendor_family("x", {"account": "claude-2"}), "claude")
        self.assertEqual(vendor_family("x", fakes.member("claude")), "claude")
        self.assertEqual(vendor_family("x", fakes.member("agy")), "google")

    def test_other_vendor_verifies_first(self):
        r, tried = self._room()                        # c2 is listed before g, so the old order picked c2
        r.verify()
        self.assertEqual(tried, ["g"])
        self.assertEqual(r.last_reviewer, "g")

    def test_falls_back_to_same_vendor_when_no_other(self):
        r, tried = self._room()
        real = r.available
        r.available = lambda n: n != "g" and real(n)
        r.verify()
        self.assertEqual(tried, ["c2"])


class Latency(fakes.TempHome):
    def test_room_collects_member_seconds_without_touching_transcript(self):
        r = self.room()
        r.add("m1", "hi", secs=12.345)
        r.add("m1", "again", secs=20)
        r.add("you", "human", human=True)
        self.assertEqual(r.member_secs, {"m1": [12.35, 20.0]})
        self.assertNotIn("secs", r.transcript[0])      # sidecar/transcript format unchanged (dtv4 parity)

    def test_record_and_rolling_median(self):
        quality.record_session_outcome(self.home, session="a", project=None, effort="small",
                                       latency={"m1": [10.0, 30.0], "m2": [100.0]})
        quality.record_session_outcome(self.home, session="b", project=None, effort="full",
                                       latency={"m1": [50.0]})
        quality.record_session_outcome(self.home, session="c", project=None)      # no latency: no key
        recs = quality.load_records(self.home)
        self.assertNotIn("latency", recs[-1])
        all_ = quality.latency_medians(self.home)
        self.assertEqual(all_["m1"], {"median_s": 30.0, "turns": 3, "sessions": 2})
        small = quality.latency_medians(self.home, effort="small")
        self.assertEqual(small["m1"]["median_s"], 20.0)
        self.assertEqual(quality.latency_medians(self.home, window=1)["m1"]["median_s"], 50.0)
        self.assertIn("median s/turn", quality.format_quality_table(self.home))
