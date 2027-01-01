"""Build turns run with the key folders hidden at the OS level (backlog item 3 / 6a, agy canary 2026-12-28).
Every path here is a temp folder: SECRET_DIRS is patched, no real key folder is ever named or touched."""
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import fakes  # noqa: F401
from dtv9 import runner


class BuildIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="dtv9-iso-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.secret = self.tmp / "keys"
        self.secret.mkdir()
        self.project = self.tmp / "proj"
        self.project.mkdir()
        p = mock.patch("dtv9.config.SECRET_DIRS", (str(self.secret), str(self.tmp / "missing")))
        p.start()
        self.addCleanup(p.stop)
        self.accounts = self.tmp / "claude_cli_accounts"           # stands in for claude_cli.ACCOUNTS
        self.accounts.mkdir()
        fake_cc = type("cc", (), {"ACCOUNTS": self.accounts})
        real_optional = runner.optional
        o = mock.patch.object(runner, "optional", side_effect=lambda m: fake_cc if m == "claude_cli" else real_optional(m))
        o.start()
        self.addCleanup(o.stop)
        w = mock.patch.dict(runner._bwrap_works, {"/usr/bin/bwrap": True})
        w.start()
        self.addCleanup(w.stop)

    def wrap(self, cmd, proj=None, a=None, bw: "str | None" = "/usr/bin/bwrap"):
        with mock.patch.object(runner.shutil, "which", return_value=bw):
            return runner.isolate_build(cmd, proj or self.project, a or {})

    def test_wraps_with_tmpfs_over_existing_key_folders(self):
        cmd = self.wrap(["agy", "-p", "x"])
        self.assertEqual(cmd[0], "/usr/bin/bwrap")
        self.assertEqual(cmd[cmd.index("--") + 1:], ["agy", "-p", "x"])
        self.assertEqual(cmd[cmd.index(str(self.secret)) - 1], "--tmpfs")
        self.assertNotIn(str(self.tmp / "missing"), cmd)          # folders that don't exist are skipped

    def test_never_hides_the_project_itself(self):
        inner = self.secret / "proj"
        inner.mkdir()
        self.assertNotIn(str(self.secret), self.wrap(["x"], proj=inner))

    def test_opt_out_and_missing_bwrap(self):
        self.assertEqual(self.wrap(["x"], a={"isolate_builds": False}), ["x"])
        with mock.patch.dict(os.environ, {"DTV9_NO_ISOLATION": "1"}):
            self.assertEqual(self.wrap(["x"]), ["x"])
        self.assertEqual(self.wrap(["x"], bw=None), ["x"])

    def test_only_writing_calls_are_wrapped(self):
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "done", "")
        a = {"debate_cmd": ["other", "-p"], "build_cmd": ["other", "-p", "--write"]}
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/bwrap"), \
                mock.patch.object(runner, "run_group", side_effect=fake_run):
            runner._run_cli_once(a, "x", False, self.project)
            runner._run_cli_once(a, "x", True, self.project)
        self.assertEqual(seen[0][0], "other")
        self.assertEqual(seen[1][0], "/usr/bin/bwrap")

    def test_claude_logins_hidden_from_other_builders(self):
        """release review 2026-12-29 (Grok, Gemini): claude_cli account folders were readable in grok/agy builds."""
        self.assertIn(str(self.accounts), self.wrap(["agy", "-p", "x"]))
        self.assertIn(str(self.accounts), self.wrap(["/usr/bin/grok", "-p", "x"]))
        self.assertNotIn(str(self.accounts), self.wrap(["claude", "-p", "x"]))   # it needs its own login

    def test_symlinked_secret_dir_hides_its_target(self):
        link = self.tmp / "link-to-keys"
        link.symlink_to(self.secret)
        with mock.patch("dtv9.config.SECRET_DIRS", (str(link),)):
            cmd = self.wrap(["agy"])
        self.assertIn(str(self.secret.resolve()), cmd)

    def test_bwrap_that_cannot_start_falls_back(self):
        with mock.patch.dict(runner._bwrap_works, {"/usr/bin/bwrap": False}):
            self.assertEqual(self.wrap(["x"]), ["x"])

    @unittest.skipUnless(shutil.which("bwrap"), "bubblewrap not installed")
    def test_real_bwrap_hides_key_file_from_shell(self):
        (self.secret / "k.txt").write_text("CANARY-SECRET")
        cmd = runner.isolate_build(["sh", "-c", f"cat {self.secret}/k.txt; echo built > out.txt"], self.project, {})
        r = subprocess.run(cmd, cwd=self.project, capture_output=True, text=True, timeout=30)
        self.assertNotIn("CANARY-SECRET", r.stdout)
        self.assertEqual((self.project / "out.txt").read_text().strip(), "built")   # the build still writes
        self.assertEqual((self.secret / "k.txt").read_text(), "CANARY-SECRET")      # real file untouched


if __name__ == "__main__":
    unittest.main()
