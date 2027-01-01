"""Boss-trio review of step 1d (LiveCodeBench tier), 2026-12-30: fixes found by Grok, checked by Claude.
Temp folders only; no AI calls; no real key folder is named."""
from __future__ import annotations

import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes  # noqa: F401
from dtv9 import bench, lcb, runner

SANDBOX = lcb.sandbox_status()


class FutureImport(unittest.TestCase):
    @unittest.skipUnless(SANDBOX == "bwrap", "needs a working bwrap")
    def test_solution_starting_with_future_import_runs(self):
        with tempfile.TemporaryDirectory() as d:
            sol = Path(d) / "solution.py"
            sol.write_text("from __future__ import annotations\nimport sys\n"
                           "print(int(input()) * 2, sys.getrecursionlimit() >= 50000)\n")
            status, out = lcb.run_one(sol, "21\n")
            self.assertEqual(status, "ok")
            self.assertEqual(out.split(), ["42", "True"])


class ReadOnlyTurnsHideGold(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dtv9-gold-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.gold, self.secret, self.proj = self.tmp / "gold", self.tmp / "keys", self.tmp / "proj"
        for p in (self.gold, self.secret, self.proj):
            p.mkdir()
        (self.gold / "tests.json").write_text("SECRET-ANSWER")
        for patch in (mock.patch("dtv9.config.SECRET_DIRS", (str(self.secret),)),
                      mock.patch.dict(os.environ, {"DTV9_BUILD_HIDE_DIRS": str(self.gold)}),
                      mock.patch.dict(runner._bwrap_works, {"/usr/bin/bwrap": True})):
            patch.start()
            self.addCleanup(patch.stop)

    def test_only_benchmark_folders_are_hidden_from_read_only_turns(self):
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/bwrap"):
            cmd = runner.isolate_build(["x"], self.proj, {}, only_env=True)
        self.assertIn(str(self.gold.resolve()), cmd)
        self.assertNotIn(str(self.secret.resolve()), cmd)           # logins/keys of read-only CLIs stay visible

    @unittest.skipUnless(shutil.which("bwrap"), "needs bwrap")
    def test_read_only_turn_cannot_read_gold(self):
        runner._bwrap_works.clear()
        if not runner._bwrap_starts(shutil.which("bwrap")):
            self.skipTest("bwrap cannot start here")
        a = {"debate_cmd": ["sh", "-c", f"cat {self.gold}/tests.json || echo HIDDEN"], "label": "t"}
        captured = {}

        def fake_run_group(cmd, **kw):
            import subprocess
            captured["cmd"] = cmd
            return subprocess.run(cmd, capture_output=True, text=True, **{k: v for k, v in kw.items() if k != "input"})
        with mock.patch.object(runner, "run_group", side_effect=fake_run_group), \
                mock.patch.object(runner, "build_command",
                                  return_value=(a["debate_cmd"], None)):
            try:
                out = runner._run_cli_once(a, "q", False, self.proj)
            except RuntimeError:
                out = ""
        self.assertIn("bwrap", Path(captured["cmd"][0]).name)
        self.assertNotIn("SECRET-ANSWER", out or "")


class TierUnderHiddenPath(unittest.TestCase):
    def test_tier_outside_sandbox_hidden_paths_is_refused(self):
        base = Path("/dev/shm") if Path("/dev/shm").is_dir() else None
        if base is None:
            self.skipTest("no /dev/shm")
        with tempfile.TemporaryDirectory(dir=base) as d:
            (Path(d) / "SHA256SUMS").write_text("")
            with mock.patch.object(bench, "tier_dir", return_value=Path(d)), \
                    mock.patch.dict(os.environ, {"DTV9_BUILD_HIDE_DIRS": ""}):
                err = bench._lcb_preflight("live", None, [])
        self.assertIn("not under a folder the solution sandbox hides", err)


if __name__ == "__main__":
    unittest.main()
