"""Default roster is Grok CLI (leader) + Claude (Opus, Sonnet, Haiku) + Gemini (agy, full member, the owner 12-24) + local Qwen. Grok turns get the prompt from a file."""
import os
import stat
import tempfile
import unittest
from pathlib import Path

import fakes  # noqa: F401
from dtv9 import config, runner


class Roster(unittest.TestCase):
    def test_defaults_are_grok_opus_and_local_qwen(self):
        cfg = config.DEFAULT_CONFIG
        enabled = sorted(n for n, a in cfg["agents"].items() if a.get("enabled"))
        self.assertEqual(enabled, ["gemini", "grok", "haiku", "opus", "qwen", "sonnet"])
        self.assertTrue(cfg["agents"]["gemini"]["role"].startswith("TEAM MEMBER"))      # not an outside critic
        self.assertEqual(cfg["agents"]["gemini"]["debate_cmd"][0], "agy")
        self.assertIn("gemini", cfg["leader_backups"])
        self.assertEqual(cfg["agents"]["opus"]["debate_cmd"][:4], ["claude", "-p", "--model", "opus"])
        self.assertIn("opus", cfg["leader_backups"])
        self.assertEqual(cfg["leader"], "grok")
        self.assertEqual(cfg["agents"]["grok"]["type"], "cli")
        self.assertEqual(cfg["agents"]["grok"]["debate_cmd"][0], "grok")
        self.assertIn("grok-4.7", cfg["agents"]["grok"]["debate_cmd"])
        self.assertEqual(cfg["agents"]["qwen"]["model"], "qwen3.5:9b")
        self.assertFalse(cfg["auto_add_free_models"])
        self.assertFalse(cfg["auto_pull_local_models"])


class GrokPromptFile(unittest.TestCase):
    def test_grok_turn_reads_prompt_file_and_deletes_it(self):
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "grok"
            fake.write_text("#!/bin/sh\n"
                            "file=\n"
                            "while [ $# -gt 0 ]; do\n"
                            "  if [ \"$1\" = --prompt-file ]; then file=$2; shift; fi\n"
                            "  shift\n"
                            "done\n"
                            "cat \"$file\"\n")
            fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
            agent = config.grok_agent()
            agent["debate_cmd"] = [str(fake), *agent["debate_cmd"][1:]]
            agent["timeout"] = 10
            before = set(Path(tempfile.gettempdir()).glob("dtv9-grok-*.txt"))   # a real grok turn may be running
            out = runner.run_cli(agent, "review this plan", False, Path(td))
            self.assertEqual(out, "review this plan")
            leftovers = set(Path(tempfile.gettempdir()).glob("dtv9-grok-*.txt")) - before
            self.assertEqual(leftovers, set())


if __name__ == "__main__":
    unittest.main()
