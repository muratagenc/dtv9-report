"""Tests for v4 improvements #1 (persistent usage memory & real claude_cli limit parsing)
and #2 (preflight readiness check before starting a debate). Fake members & temp homes only."""
import contextlib
import datetime as dt
import io
import json
import os
import stat
import time
import unittest

import fakes
from dtv9 import cli, config, limits, preflight
from dtv9.api import Options, execute
from dtv9.room import Room
from dtv9.runner import LimitGate, account_of
from dtv9.usage import UsageMemory

REAL_CLAUDE_CLI_ERR = (
    "exit 1: All Claude accounts are out of usage (1-main, 2-backup, 3-murat); "
    "first back: 3-murat · resets 1:12am (Dec 17) · last message: "
    "Claude Code session hit its limit · resets 1:10am"
)


class UsageLimitsV4(fakes.TempHome):
    def test_real_claude_cli_out_of_usage_is_detected_and_dated(self):
        self.assertTrue(limits.is_limit_error(REAL_CLAUDE_CLI_ERR))
        self.assertFalse(limits.slow_link_error(REAL_CLAUDE_CLI_ERR))
        self.assertFalse(limits.is_permanent_error(REAL_CLAUDE_CLI_ERR))

        now = dt.datetime(2026, 12, 16, 23, 40)
        res = limits.parse_limit_reset(REAL_CLAUDE_CLI_ERR, now=now)
        expected = dt.datetime(2026, 12, 17, 1, 12).timestamp() + limits.MARGIN
        self.assertEqual(res.source, "date")
        self.assertEqual(res.ts, expected)

    def test_trailing_multi_day_date_parses_exact_day(self):
        now = dt.datetime(2026, 12, 16, 23, 40)
        msg = "All Claude accounts are out of usage; first back: 2-backup · resets 5:02am (Dec 18)"
        res = limits.parse_limit_reset(msg, now=now)
        expected = dt.datetime(2026, 12, 18, 5, 2).timestamp() + limits.MARGIN
        self.assertEqual(res.source, "date")
        self.assertEqual(res.ts, expected)

    def test_usage_memory_persists_across_rooms_and_skips_opus(self):
        agents = {
            "opus": fakes.member("claude", label="Opus"),
            "sonnet": fakes.member("claude", label="Sonnet"),
            "gemini": fakes.member("agy", label="Gemini"),
            "deepseek": fakes.member("codex", label="DeepSeek"),
        }
        cfg = fakes.make_cfg(agents, leader="opus", leader_backups=["gemini", "deepseek"])

        def fail_claude(prompt, can_write, cwd, n):
            raise RuntimeError(REAL_CLAUDE_CLI_ERR)

        # Run 1: opus hits limit once, gets remembered; gemini takes over and builds; deepseek verifies
        caller1 = fakes.FakeCaller({
            "opus": fail_claude,
            "sonnet": fail_claude,
            "gemini": lambda p, w, c, n: "Plan: done" if not w else "Built it.",
            "deepseek": lambda p, w, c, n: "Looks good.\nVERDICT: PASS",
        })
        r1 = self.room(cfg=cfg, caller=caller1)
        res1 = execute(r1, Options(rounds=1, consensus=True, build=True, verify=True), "ship it")
        self.assertTrue(res1.ok)
        # opus was NOT retried at consensus, build, or verify after its first limit failure!
        self.assertLessEqual(caller1.counts.get("opus", 0), 1)
        # accounts_out.json exists with mode 0600 and remembers claude is out
        mem_path = self.home / "accounts_out.json"
        self.assertTrue(mem_path.is_file())
        self.assertEqual(stat.S_IMODE(mem_path.stat().st_mode), 0o600)
        self.assertIn("claude", json.loads(mem_path.read_text()))
        r1.close()

        # Run 2 (brand new Room): opus & sonnet are skipped IMMEDIATELY (0 calls!)
        caller2 = fakes.FakeCaller({
            "opus": fail_claude,
            "sonnet": fail_claude,
            "gemini": lambda p, w, c, n: "Plan 2" if not w else "Built 2.",
            "deepseek": lambda p, w, c, n: "All good.\nVERDICT: PASS",
        })
        r2 = self.room(cfg=fakes.make_cfg(agents, leader="opus", leader_backups=["gemini", "deepseek"]), caller=caller2)
        res2 = execute(r2, Options(rounds=1, consensus=True, build=True, verify=True), "second task")
        self.assertTrue(res2.ok)
        # b0.1: the remembered account is probed ONCE (by the member that caused the pause; still limited -> pause
        # kept), then skipped
        self.assertEqual(caller2.counts.get("opus", 0) + caller2.counts.get("sonnet", 0), 1)
        self.assertEqual(r2.last_builder, "gemini")
        self.assertEqual(r2.last_reviewer, "deepseek")

    def test_claude_cli_proactive_probe_marks_out_before_first_call(self):
        future = time.time() + 3600
        mem = UsageMemory(self.home, claude_probe=lambda now: (future, "all claude accounts out"))
        agents = {"opus": fakes.member("claude"), "gemini": fakes.member("agy")}
        cfg = fakes.make_cfg(agents, leader="opus", leader_backups=["gemini"])
        caller = fakes.FakeCaller()
        r = self.room(cfg=cfg, caller=caller, usage_memory=mem, check_claude_cli=True)
        self.assertNotIn("opus", r.active())
        self.assertIn("gemini", r.active())

    def test_usage_subcommand_show_and_clear(self):
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out until 01:12")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(["usage", "--home", str(self.home), "--json"])
        self.assertEqual(code, 0)
        self.assertIn("claude", json.loads(out.getvalue())["paused"])
        out2 = io.StringIO()
        with contextlib.redirect_stdout(out2):
            code2 = cli.main(["usage", "clear", "claude", "--home", str(self.home), "--json"])
        self.assertEqual(code2, 0)
        self.assertEqual(json.loads(out2.getvalue())["cleared"], ["claude"])
        self.assertEqual(mem.active(), {})

    def test_v3_seed_precedence_and_secret_dirs(self):
        (self.v3home / "config.json").write_text(json.dumps({"user_name": "FromV3", "agents": {}}))
        (self.v2home / "config.json").write_text(json.dumps({"user_name": "FromV2", "agents": {}}))
        cfg, notes = config.load_config(self.home)
        self.assertEqual(cfg["user_name"], "FromV3")
        self.assertTrue(any("dtv3" in n for n in notes))
        denies = set(config.secret_denies())
        self.assertTrue(any(".config/dtv3" in d for d in denies))
        self.assertTrue(any(".config/dtv9" in d for d in denies))


class PreflightChecks(fakes.TempHome):
    def test_preflight_blocks_when_no_builder_and_strict(self):
        agents = {
            "opus": fakes.member("claude", hands_on=True),
            "deepseek": fakes.member("codex", hands_on=False),
        }
        cfg = fakes.make_cfg(agents, leader="opus", leader_backups=["deepseek"], probe_paused=False)
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out until 01:12")
        caller = fakes.FakeCaller()
        r = self.room(cfg=cfg, caller=caller, usage_memory=mem)
        opts = Options(rounds=1, consensus=True, build=True, preflight_strict=True)
        rep = preflight.check_preflight(r, opts)
        self.assertFalse(rep.ok)
        self.assertTrue(any("builder" in b.lower() for b in rep.blocking))
        res = execute(r, opts, "build something")
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(len(caller.calls), 0)            # stopped BEFORE wasting any AI calls!

    def test_preflight_blocks_strict_verify_when_only_builder_available(self):
        agents = {"gemini": fakes.member("agy", hands_on=True)}
        cfg = fakes.make_cfg(agents, leader="gemini", leader_backups=[])
        caller = fakes.FakeCaller()
        r = self.room(cfg=cfg, caller=caller)
        opts = Options(rounds=1, consensus=True, build=True, verify=True, verify_strict=True, preflight_strict=True)
        rep = preflight.check_preflight(r, opts)
        self.assertFalse(rep.ok)
        self.assertTrue(any("reviewer" in b.lower() for b in rep.blocking))
        res = execute(r, opts, "build with strict verify")
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(len(caller.calls), 0)

    def test_preflight_never_waits_no_team_exit_3(self):
        """2026-12-24: the only non-local account is out -> no team -> stop at once (no waiting for the reset)."""
        agents = {"opus": fakes.member("claude", hands_on=True)}
        cfg = fakes.make_cfg(agents, leader="opus", leader_backups=[], wait_on_limit=True, probe_paused=False)
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 120, reason="out until 01:12")
        slept = []
        caller = fakes.FakeCaller({"opus": lambda p, w, c, n: "done"})
        r = self.room(cfg=cfg, caller=caller, usage_memory=mem, sleep=slept.append)
        res = execute(r, Options(rounds=1, consensus=True, build=True), "wait then build")
        self.assertEqual(res.exit_code, 3)
        self.assertEqual(slept, [])
        self.assertEqual(caller.counts.get("opus", 0), 0)

if __name__ == "__main__":
    unittest.main()
