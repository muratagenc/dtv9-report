import json
import os
import unittest
from pathlib import Path
from unittest import mock

import fakes
from dtv9 import config
from dtv9.config import home_dir, load_config, save_config

V1_CLAUDE = ["claude", "-p", "--tools", "Read,Grep,Glob,WebSearch,WebFetch", "--allowedTools", "WebSearch,WebFetch",
             "--strict-mcp-config", "--permission-mode", "dontAsk"]
V1_AGY = ["agy", "--settings", json.dumps({"toolPermission": "strict", "permissions": {"allow": ["read_file(/)"]}}),
          "-p", "{prompt}"]


class Config(fakes.TempHome):
    def write_v1(self, extra=None):
        v1 = {"user_name": "Lead", "leader": "opus", "agents": {
            "opus": {"type": "cli", "enabled": True, "debate_cmd": list(V1_CLAUDE), "build_cmd": ["claude"]},
            "gemini": {"type": "cli", "enabled": True, "debate_cmd": list(V1_AGY), "build_cmd": ["agy"]}}}
        v1.update(extra or {})
        p = self.v1home / "config.json"
        p.write_text(json.dumps(v1))
        return p

    def test_home_override(self):
        self.assertEqual(home_dir(), self.home)
        self.assertEqual(home_dir("/tmp/x"), Path("/tmp/x"))

    def test_v1_seed_is_read_only(self):
        p = self.write_v1()
        before = (p.read_bytes(), p.stat().st_mtime_ns)
        cfg, notes = load_config(self.home)
        self.assertEqual((p.read_bytes(), p.stat().st_mtime_ns), before)
        self.assertTrue((self.home / "config.json").exists())
        self.assertIn("opus", cfg["agents"])
        self.assertTrue(any("v1" in n for n in notes))
        self.assertFalse(cfg["wait_on_limit"])                       # new default key filled in

    def test_allowed_tools_fixed_in_memory_only(self):
        self.write_v1()
        cfg, notes = load_config(self.home)
        cmd = cfg["agents"]["opus"]["debate_cmd"]
        allowed = set(cmd[cmd.index("--allowedTools") + 1].split(","))
        self.assertTrue({"Read", "Grep", "Glob", "WebSearch", "WebFetch"} <= allowed)
        on_disk = json.loads((self.home / "config.json").read_text())["agents"]["opus"]["debate_cmd"]
        self.assertEqual(on_disk, V1_CLAUDE)                         # the file still says what it said

    def test_agy_whole_disk_read_narrowed(self):
        self.write_v1()
        cfg, _ = load_config(self.home)
        settings = " ".join(cfg["agents"]["gemini"]["debate_cmd"])
        self.assertIn("read_file(/)", settings)                      # canary-verified required by headless agy
        self.assertIn("deny", settings)
        self.assertIn(".config/sharedlib", settings)
        self.assertIn(".config/debating", settings)
        self.assertIn(".config/dtv2", settings)

    def test_keys_from_v1_in_memory_never_copied(self):
        (self.v1home / "keys.env").write_text("DTV2_TEST_FAKE_KEY=not-a-real-key\n")
        self.addCleanup(os.environ.pop, "DTV2_TEST_FAKE_KEY", None)
        _, notes = load_config(self.home)
        self.assertEqual(os.environ.get("DTV2_TEST_FAKE_KEY"), "not-a-real-key")
        self.assertFalse((self.home / "keys.env").exists())
        self.assertNotIn("not-a-real-key", " ".join(notes))
        self.assertIn("DTV2_TEST_FAKE_KEY", config.KEYS_FROM_FILE)

    def test_corrupt_config_kept_aside(self):
        (self.home / "config.json").write_text("{ not json")
        cfg, notes = load_config(self.home)
        self.assertIn("agents", cfg)
        self.assertTrue(list(self.home.glob("config.json.bad-*")))
        json.loads((self.home / "config.json").read_text())

    def test_crash_mid_write_keeps_old_file(self):
        save_config(self.home, {"user_name": "old", "agents": {}})
        with mock.patch("os.replace", side_effect=OSError("power cut")), \
                mock.patch.dict("sys.modules", {"sharedlib.files": None}):
            with self.assertRaises(OSError):
                save_config(self.home, {"user_name": "new", "agents": {}})
        self.assertEqual(json.loads((self.home / "config.json").read_text())["user_name"], "old")


if __name__ == "__main__":
    unittest.main()
