"""Process-group cleanup (D3-06): a timed-out child's grandchildren are killed too."""
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path

import fakes  # noqa: F401
from dtv9.proc import run_group


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:                                         # a zombie still answers kill(0); check its state
        return Path(f"/proc/{pid}/stat").read_text().split(")")[-1].split()[0] != "Z"
    except OSError:
        return False


@unittest.skipUnless(shutil.which("sh") and shutil.which("sleep"), "needs sh and sleep")
class Group(unittest.TestCase):
    def test_timeout_kills_grandchildren(self):
        with tempfile.TemporaryDirectory() as td:
            pidf = Path(td) / "pid"
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                run_group(f"sleep 30 & echo $! > {pidf}; wait", shell=True, timeout=0.5)
            self.assertLess(time.monotonic() - t0, 10)
            pid = int(pidf.read_text().strip())
            for _ in range(50):
                if not alive(pid):
                    break
                time.sleep(0.05)
            self.assertFalse(alive(pid), "grandchild `sleep 30` survived the timeout")

    def test_normal_run_output_and_stdin(self):
        r = run_group(["sh", "-c", "cat; echo err >&2; exit 3"], input="hello")
        self.assertEqual((r.returncode, r.stdout, r.stderr.strip()), (3, "hello", "err"))

    def test_runner_cli_timeout_message(self):
        from dtv9.runner import run_cli
        a = {"debate_cmd": ["sh", "-c", "sleep 30"], "build_cmd": ["sh"], "timeout": 0.3}
        with self.assertRaises(RuntimeError) as e:
            run_cli(a, "prompt", False, Path(tempfile.gettempdir()))
        self.assertIn("timed out after 0.3s", str(e.exception))


if __name__ == "__main__":
    unittest.main()
