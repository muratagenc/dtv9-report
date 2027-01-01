"""dtv9 blockers: seed from dtv4 first (.debating.md) and the RELEASED gate in evolve (fake members only)."""
import json
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakes  # noqa: E402
from dtv9 import config, evolve  # noqa: E402

LIVE = {"mode": "live", "runs": 3, "pass_rate": 1.0, "wall_s": 100.0, "credits_est": 10.0}


class SeedFromDtv4(fakes.TempHome):
    def test_dtv4_seed_wins_over_dtv3(self):
        (self.v4home / "config.json").write_text(json.dumps({"user_name": "FromV4", "agents": {}}))
        (self.v3home / "config.json").write_text(json.dumps({"user_name": "FromV3", "agents": {}}))
        cfg, notes = config.load_config(self.home)
        self.assertEqual(cfg["user_name"], "FromV4")
        self.assertTrue(any("dtv4" in n for n in notes))

    def test_dtv4_seed_is_read_only_and_denied_to_agy(self):
        src = self.v4home / "config.json"
        src.write_text(json.dumps({"user_name": "FromV4", "agents": {}}))
        before = src.read_bytes()
        config.load_config(self.home)
        self.assertEqual(src.read_bytes(), before)
        self.assertTrue(any(".config/dtv4" in d for d in config.secret_denies()))

    def test_dtv4_keys_used_when_dtv9_has_none(self):
        (self.v4home / "keys.env").write_text("FAKE_DTV4_KEY=x\n")
        (self.v3home / "keys.env").write_text("FAKE_DTV3_KEY=y\n")
        _, notes = config.load_config(self.home)
        self.assertTrue(any(str(self.v4home / "keys.env") in n for n in notes))


from dtv9 import bench as _bench  # noqa: E402

SMOKE = {"mode": "dry", "exit_code": 0, "verified_tasks": sorted(t.id for t in _bench.BUILTIN_TASKS)}


class ReleaseGate(unittest.TestCase):
    """b8 / design2 §0 (the owner 2026-12-26): tests + strict review PASS + `bench --mode dry` smoke. Live not required."""
    def ok(self, **kw):
        args = dict(tests_ok=True, review_verdict="PASS", bench_smoke=dict(SMOKE))
        args.update(kw)
        return evolve.can_release(**args)

    def test_all_gates_pass(self):
        self.assertEqual(self.ok(), (True, []))

    def test_dry_smoke_satisfies_gate_without_live(self):
        self.assertTrue(self.ok(bench_new=None, bench_old=None)[0])

    def test_each_gate_blocks(self):
        self.assertFalse(self.ok(tests_ok=False)[0])
        self.assertFalse(self.ok(review_verdict="FAIL")[0])
        self.assertFalse(self.ok(review_verdict="")[0])
        self.assertFalse(self.ok(bench_smoke=None)[0])
        self.assertFalse(self.ok(bench_smoke={})[0])
        self.assertFalse(self.ok(bench_smoke={**SMOKE, "exit_code": 1})[0])
        self.assertFalse(self.ok(bench_smoke={**SMOKE, "mode": "live"})[0])
        self.assertFalse(self.ok(bench_smoke={**SMOKE, "verified_tasks": ["off_by_one_bug"]})[0])

    def test_live_is_informational_never_blocks(self):
        bad = {**LIVE, "pass_rate": 0.1}
        self.assertTrue(self.ok(bench_new=bad, bench_old=LIVE)[0])

    def test_bench_not_worse_still_checks_live_pairs(self):
        nw = evolve.bench_not_worse
        self.assertTrue(nw(LIVE, LIVE)[0])
        self.assertFalse(nw({**LIVE, "mode": "dry"}, LIVE)[0])               # dry numbers never count
        self.assertFalse(nw({**LIVE, "runs": 2}, LIVE)[0])
        self.assertFalse(nw({**LIVE, "pass_rate": 0.9}, LIVE)[0])
        self.assertFalse(nw({**LIVE, "wall_s": 111.0}, LIVE)[0])
        self.assertTrue(nw({**LIVE, "wall_s": 110.0}, LIVE)[0])              # within 10% slack
        self.assertFalse(nw({**LIVE, "credits_est": 10.5}, LIVE)[0])

    def test_real_dry_bench_feeds_smoke_gate(self):
        from dtv9 import bench
        with fakes.tempfile.TemporaryDirectory() as td:
            res = bench.run_benchmark(["v1", "dtv9"], mode="dry", home=Path(td))
        for eng in ("v1", "dtv9"):                    # dry is engine-neutral; smoke ignores pass/fail
            self.assertTrue(evolve.bench_smoke_ok(bench.smoke_summary(res, eng))[0], eng)
        self.assertFalse(evolve.bench_smoke_ok(bench.smoke_summary(res, "nope"))[0])

    def test_write_released_only_when_gate_passes(self):
        with fakes.tempfile.TemporaryDirectory() as td:
            ok, why = evolve.write_released(Path(td), tests_ok=True, review_verdict="FAIL", bench_smoke=SMOKE)
            self.assertFalse(ok)
            self.assertFalse((Path(td) / "RELEASED").exists())
            ok, _ = evolve.write_released(Path(td), tests_ok=True, review_verdict="PASS", bench_smoke=SMOKE)
            self.assertTrue(ok)
            rel = json.loads((Path(td) / "RELEASED").read_text())
            self.assertEqual(rel["review_verdict"], "PASS")
            self.assertEqual(rel["bench_mode"], "dry-smoke")

    def test_verify_release_revokes_when_tests_fail(self):
        with fakes.tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.assertFalse(evolve.verify_release(d, lambda p: True)[0])          # no file: built only
            (d / "RELEASED").write_text("{}")
            self.assertEqual(evolve.verify_release(d, lambda p: True), (True, "released"))
            ok, note = evolve.verify_release(d, lambda p: False)
            self.assertFalse(ok)
            self.assertIn("revoked", note)
            self.assertFalse((d / "RELEASED").exists())
            self.assertTrue((d / "RELEASED.revoked").exists())


class EvolveRespectsReleased(fakes.TempHome):
    def _run(self, builder):
        proj_root = Path(self._td.name) / "projects"
        src_root = proj_root / "dtv4"
        (src_root / "dtv4").mkdir(parents=True)
        (src_root / "dtv4" / "__init__.py").write_text("")
        (src_root / ".debating.md").write_text("old rules\n")
        res = evolve.run_evolution(self.home, projects_root=proj_root, src_root=src_root, force=True,
                                   apply_models=False, apply_hw_tuning=False,
                                   discoverer=lambda p, t: [], builder_runner=builder,
                                   tests_runner=lambda p: True, now=lambda: 1_900_000_000.0)
        return res, evolve.load_state(self.home), proj_root / res["target_version"]

    def test_built_but_not_released_is_not_latest(self):
        res, state, tdir = self._run(lambda tdir, bpath: 0)
        self.assertEqual(res["exit_code"], 0)
        self.assertEqual(state["built_version"], res["target_version"])
        self.assertNotIn("latest_version", state)
        self.assertFalse(state["history"][-1]["released"])
        rules = (tdir / ".debating.md").read_text()
        self.assertIn("RELEASED", rules)                                         # rule propagates to the child
        self.assertIn("bench --mode dry", rules)
        self.assertIn("smoke", rules)
        self.assertNotIn("is not worse than the previous", rules)

    def test_released_child_becomes_latest(self):
        res, state, _ = self._run(lambda tdir, bpath: (tdir / "RELEASED").write_text("{}") and 0)
        self.assertEqual(state["latest_version"], res["target_version"])
        self.assertTrue(state["history"][-1]["released"])

    def _session(self, project: Path, rows: list[dict], stamp: str = "20991231-000000") -> None:
        d = self.home / "sessions"
        d.mkdir(parents=True, exist_ok=True)
        (d / f"{stamp}.state.json").write_text(json.dumps(
            {"stamp": stamp, "project_realpath": str(project), "findings": {"checked_round": 1, "rows": rows}}))

    def _builder_with_findings(self, rows, other_project=False):
        def build(tdir, bpath):
            self._session(self.home / "elsewhere" if other_project else tdir, rows)
            (tdir / "RELEASED").write_text("{}")
            return 0
        return build

    def test_open_claim_in_the_build_run_revokes_release(self):
        rows = [{"status": "OPEN", "claim": "[m1] latency is 12 ms (a.py:3)", "reason": "12 not found at a.py:3"},
                {"status": "VERIFIED", "claim": "[m1] ok", "reason": "value found"}]
        res, state, tdir = self._run(self._builder_with_findings(rows))
        self.assertFalse(state["history"][-1]["released"])
        self.assertNotIn("latest_version", state)
        note = state["history"][-1]["release_note"]
        self.assertIn("not settled by code", note)
        self.assertIn("12 not found at a.py:3", note)
        self.assertFalse((tdir / "RELEASED").exists())
        self.assertTrue((tdir / "RELEASED.revoked").exists())

    def test_settled_claims_or_other_projects_do_not_block(self):
        res, state, _ = self._run(self._builder_with_findings(
            [{"status": "VERIFIED", "claim": "x", "reason": "r"}, {"status": "REFUTED", "claim": "y", "reason": "r"}]))
        self.assertTrue(state["history"][-1]["released"], state["history"][-1])

    def test_open_claims_of_another_project_do_not_block(self):
        res, state, _ = self._run(self._builder_with_findings(
            [{"status": "DISPUTED", "claim": "x", "reason": "r"}], other_project=True))
        self.assertTrue(state["history"][-1]["released"], state["history"][-1])


if __name__ == "__main__":
    unittest.main()
