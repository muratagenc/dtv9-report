"""The real program (python3 dtv2.py) end to end, with fake member PROGRAMS on PATH (tiny shell scripts).
Exercises the real runner/subprocess path without any AI, network, claude_cli or real ~/.config."""
import json
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path

import fakes

ROOT = Path(__file__).resolve().parent.parent

FAKE = """#!/bin/sh
# fake member: reads the prompt on stdin, answers; in build mode (-w) it writes a file
cat > /dev/null
if [ "$1" = "-w" ]; then echo built > built.txt; echo "I built it."; else echo "My view: ship it. ($0)"; fi
"""


@unittest.skipUnless(shutil.which("sh") and shutil.which("git"), "needs sh and git")
class EndToEnd(fakes.TempHome):
    def setUp(self):
        super().setUp()
        bindir = self.home.parent / "bin"
        bindir.mkdir()
        for name in ("fakelead", "fakeone", "faketwo"):
            p = bindir / name
            p.write_text(FAKE)
            p.chmod(0o755)
        agents = {n: {"type": "cli", "enabled": True, "label": n, "hands_on": True, "timeout": 30,
                      "debate_cmd": [f"fake{n}", "-r"], "build_cmd": [f"fake{n}", "-w"]}
                  for n in ("lead", "one", "two")}
        cfg = fakes.make_cfg(agents)
        (self.home / "config.json").write_text(json.dumps(cfg))
        self.env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}", "NO_COLOR": "1",
                    "DTV9_HOME": str(self.home), "DTV9_V1_HOME": str(self.v1home), "DTV9_V2_HOME": str(self.v2home),
                    "HOME": str(self.fakehome), "PYTHONDONTWRITEBYTECODE": "1"}

    def run_dtv9(self, *args):
        return subprocess.run([sys.executable, str(ROOT / "dtv9.py"), *args], env=self.env, capture_output=True,
                              text=True, timeout=120, stdin=subprocess.DEVNULL)

    def test_ask_consensus_build_test(self):
        r = self.run_dtv9(str(self.project), "--ask", "Make built.txt", "--consensus", "--build", "--test",
                          "test -f built.txt")
        self.assertEqual(r.returncode, 0, r.stdout[-2000:] + r.stderr[-2000:])
        m = re.search(r"^  transcript: (.+)$", r.stdout, re.M)
        self.assertTrue(m)
        log = Path(m.group(1)).read_text()
        for kind in ("[consensus]", "[build]", "[test]", "[round]"):
            self.assertIn(kind, log)
        self.assertEqual((self.project / "built.txt").read_text().strip(), "built")
        self.assertTrue(str(Path(m.group(1))).startswith(str(self.home)))
        self.assertFalse((self.project / ".git").exists())

    def test_failing_test_exit_1(self):
        r = self.run_dtv9(str(self.project), "--ask", "hi", "--test", "false")
        self.assertEqual(r.returncode, 1)
        self.assertIn("transcript: ", r.stdout)

    def test_missing_program_is_not_ready(self):
        cfg = json.loads((self.home / "config.json").read_text())
        for a in cfg["agents"].values():
            a["debate_cmd"][0] = "no-such-program-xyz"
        (self.home / "config.json").write_text(json.dumps(cfg))
        r = self.run_dtv9(str(self.project), "--ask", "hi")
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
