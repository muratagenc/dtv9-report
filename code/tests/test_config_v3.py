"""v3 config: home precedence, seeding dtv2 -> v1 (read-only), keys dtv9 -> dtv2 -> v1, no real-home access."""
import hashlib
import json
import os
from pathlib import Path

import fakes
from dtv9 import config
from dtv9.config import home_dir, load_config, v1_home, v2_home


def fingerprint(p: Path):
    return hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns


class Seed(fakes.TempHome):
    def write(self, base: Path, user: str):
        p = base / "config.json"
        p.write_text(json.dumps({"user_name": user, "agents": {"x": fakes.member("claude")}}))
        return p

    def test_home_precedence(self):
        self.assertEqual(home_dir("/tmp/cli-home"), Path("/tmp/cli-home"))        # --home wins
        self.assertEqual(home_dir(), self.home)                                    # then $DTV9_HOME
        os.environ.pop("DTV9_HOME")
        self.assertEqual(home_dir(), self.fakehome / ".config" / "dtv9")           # then ~/.config/dtv9

    def test_seed_prefers_dtv2_then_v1(self):
        self.write(self.v2home, "from-dtv2")
        self.write(self.v1home, "from-v1")
        cfg, notes = load_config(self.home)
        self.assertEqual(cfg["user_name"], "from-dtv2")
        self.assertTrue(any("dtv2" in n for n in notes))
        (self.home / "config.json").unlink()
        (self.v2home / "config.json").unlink()
        cfg, notes = load_config(self.home)
        self.assertEqual(cfg["user_name"], "from-v1")

    def test_broken_dtv2_config_falls_back_to_v1(self):
        (self.v2home / "config.json").write_text("{ broken")
        self.write(self.v1home, "from-v1")
        cfg, _ = load_config(self.home)
        self.assertEqual(cfg["user_name"], "from-v1")
        self.assertEqual((self.v2home / "config.json").read_text(), "{ broken")    # never "repaired"

    def test_seed_sources_unmodified(self):
        a, b = self.write(self.v2home, "a"), self.write(self.v1home, "b")
        (self.v2home / "keys.env").write_text("DTV9_TEST_K2=two\n")
        (self.v1home / "keys.env").write_text("DTV9_TEST_K1=one\n")
        before = [fingerprint(p) for p in (a, b, self.v2home / "keys.env", self.v1home / "keys.env")]
        self.addCleanup(os.environ.pop, "DTV9_TEST_K2", None)
        self.addCleanup(os.environ.pop, "DTV9_TEST_K1", None)
        load_config(self.home)
        load_config(self.home)
        after = [fingerprint(p) for p in (a, b, self.v2home / "keys.env", self.v1home / "keys.env")]
        self.assertEqual(before, after)
        self.assertFalse((self.home / "keys.env").exists())                        # keys never copied

    def test_keys_prefer_dtv9_then_dtv2_then_v1(self):
        for k in ("DTV9_TEST_KA",):
            self.addCleanup(os.environ.pop, k, None)
        (self.v2home / "keys.env").write_text("DTV9_TEST_KA=from-dtv2\n")
        (self.v1home / "keys.env").write_text("DTV9_TEST_KA=from-v1\n")
        _, notes = load_config(self.home)
        self.assertEqual(os.environ["DTV9_TEST_KA"], "from-dtv2")
        self.assertIn("DTV9_TEST_KA", config.KEYS_FROM_FILE)
        self.assertFalse(any("from-dtv2" in n for n in notes))                      # values never in notes


class NoRealHome(fakes.TempHome):
    def test_no_real_home_access(self):
        """Every path dtv9 would touch resolves inside the test's temp folder, and a full one-shot run (fake
        members) leaves the real ~/.config/dtv9 exactly as it was."""
        real = Path(os.path.expanduser(f"~{os.environ.get('USER', '')}")) if os.environ.get("USER") else None
        tmp = str(self.home.parent)
        for p in (home_dir(), v1_home(), v2_home(), Path("~/.config/dtv9").expanduser()):
            self.assertTrue(str(p).startswith(tmp), p)
        from dtv9.runner import private_tools
        self.assertTrue(str(private_tools()).startswith(tmp))                       # lazy: honours patched HOME
        real_dtv9 = (real / ".config" / "dtv9") if real else None
        before = sorted(os.listdir(real_dtv9)) if real_dtv9 and real_dtv9.is_dir() else None
        from test_sdk import fake_caller
        from dtv9.sdk import run_debate
        res = run_debate("hello", cfg=fakes.make_cfg(), caller=fake_caller(), ready=lambda n, a: (True, "ok"))
        self.assertEqual(res.exit_code, 0)
        self.assertTrue(res.transcript_path.startswith(tmp))
        after = sorted(os.listdir(real_dtv9)) if real_dtv9 and real_dtv9.is_dir() else None
        self.assertEqual(before, after)
