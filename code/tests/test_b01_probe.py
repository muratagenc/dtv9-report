"""b0.1: live probe of paused accounts (fake members only, mocked clock, no sleeping)."""
import json
import time
from pathlib import Path
import unittest

import fakes
from dtv9 import probe
from dtv9.limits import is_limit_error
from dtv9.usage import UsageMemory, usage_main

LIMIT = "You've hit your usage limit. Try again later."
assert is_limit_error(LIMIT)


def limited(p, w, c, n):
    raise RuntimeError(LIMIT)


def agents():
    return {"opus": fakes.member("claude", hands_on=True), "sonnet": fakes.member("claude"),
            "gemini": fakes.member("agy")}


class ProbeBase(fakes.TempHome):
    def mk(self, behaviours=None, until_in=3600, **over):
        cfg = fakes.make_cfg(agents(), leader="opus", leader_backups=["gemini"], **over)
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + until_in, reason="out")
        caller = fakes.FakeCaller(behaviours or {})
        r = self.room(cfg=cfg, caller=caller, usage_memory=mem)
        return r, caller, mem


class ProbeCase(ProbeBase):
    def test_ok_clears_pause_for_whole_account(self):
        r, caller, mem = self.mk()
        self.assertTrue(r.is_paused("opus") and r.is_paused("sonnet"))
        res = r.probe_paused()
        self.assertEqual([x["outcome"] for x in res], ["ok"])
        self.assertFalse(r.is_paused("opus") or r.is_paused("sonnet"))
        self.assertEqual(mem.active(), {})
        self.assertEqual(caller.names(), ["opus"])                 # ONE call for the two members of the account

    def test_limit_keeps_pause_and_moves_reset(self):
        def later(p, w, c, n):
            raise RuntimeError("You've hit your usage limit. Try again in 3 hours.")
        r, caller, mem = self.mk({"opus": later}, until_in=60)
        r.probe_paused()
        self.assertTrue(r.is_paused("opus"))
        self.assertGreater(r.paused["claude"], time.time() + 3 * 3500)   # the message's new time replaces 60 s
        self.assertGreater(mem.out_until("claude"), time.time() + 3 * 3500)

    def test_limit_without_time_never_shortens_a_running_pause(self):
        r, caller, mem = self.mk({"opus": limited}, until_in=7200)
        before = r.paused["claude"]
        r.probe_paused()
        self.assertEqual(r.paused["claude"], before)
        self.assertAlmostEqual(mem.out_until("claude"), before, delta=1)

    def test_other_error_keeps_pause(self):
        def boom(p, w, c, n):
            raise RuntimeError("something odd")
        r, caller, mem = self.mk({"opus": boom})
        before = r.paused["claude"]
        res = r.probe_paused()
        self.assertEqual(res[0]["outcome"], "error")
        self.assertEqual(r.paused["claude"], before)
        self.assertTrue(r.is_paused("opus"))

    def test_timeout_is_error_not_limit(self):
        def slow(p, w, c, n):
            raise RuntimeError("timed out after 30s")
        r, caller, mem = self.mk({"opus": slow})
        before = r.paused["claude"]
        self.assertEqual(r.probe_paused()[0]["outcome"], "error")
        self.assertEqual(r.paused["claude"], before)

    def test_empty_reply_is_not_ok(self):
        r, caller, mem = self.mk({"opus": lambda p, w, c, n: "   "})
        self.assertEqual(r.probe_paused()[0]["outcome"], "error")
        self.assertTrue(r.is_paused("opus"))

    def test_long_limit_flavoured_reply_is_not_ok(self):
        r, caller, mem = self.mk({"opus": lambda p, w, c, n: "Your usage limit has been reached. " + "x" * 400})
        self.assertEqual(r.probe_paused()[0]["outcome"], "limit")
        self.assertTrue(r.is_paused("opus"))

    def test_no_probe_when_not_paused(self):
        cfg = fakes.make_cfg(agents(), leader="opus", leader_backups=["gemini"])
        caller = fakes.FakeCaller()
        r = self.room(cfg=cfg, caller=caller)
        self.assertEqual(r.probe_paused(), [])
        self.assertEqual(caller.calls, [])

    def test_is_paused_is_pure(self):
        r, caller, mem = self.mk()
        for _ in range(5):
            r.is_paused("opus")
            r.active()
        self.assertEqual(caller.names().count("opus"), 0)

    def test_interval_and_cap_per_account(self):
        clock = [1000.0]
        r, caller, mem = self.mk({"opus": limited}, until_in=10 ** 6, probe_interval=600, probe_cap=2)
        r.prober.now = lambda: clock[0]
        r.probe_paused()
        clock[0] += 100
        self.assertEqual(r.probe_paused()[0]["reason"], "interval")
        clock[0] += 600
        self.assertEqual(r.probe_paused()[0]["outcome"], "limit")
        clock[0] += 1200
        self.assertEqual(r.probe_paused()[0]["reason"], "cap")
        self.assertEqual(caller.names().count("opus"), 2)          # 2 probes, not 2 x members

    def test_expired_time_is_probed_not_trusted(self):
        r, caller, mem = self.mk({"opus": limited}, until_in=-5)   # the stored time has already passed
        self.assertTrue(r.is_paused("opus"))                       # still out until a probe says otherwise
        r.probe_paused()
        self.assertEqual(caller.names().count("opus"), 1)
        self.assertTrue(r.is_paused("opus"))
        self.assertIn("claude", mem.active())                      # new reset time written

    def test_account_without_probeable_member_is_released_by_the_clock(self):
        """release review 2026-12-29: a CLI member with no probe_cmd can never be probed; its account must not stay
        out forever, so the passed reset time releases it (as in dtv7), and no probe call is attempted."""
        r, caller, mem = self.mk(until_in=-5)
        for n, a in r.agents.items():
            if r.account(n) == "claude":
                a.pop("probe_cmd", None)
        self.assertFalse(r.is_paused("opus"))
        self.assertEqual([x["reason"] for x in r.probe_paused()], ["no member"])
        self.assertEqual(caller.names(), [])
        r.close()                                                   # releases the project lock
        r2, _, _ = self.mk(until_in=60)                            # a running pause still holds
        for a in r2.agents.values():
            a.pop("probe_cmd", None)
        self.assertTrue(r2.is_paused("opus"))

    def test_expired_and_probe_ok_rejoins(self):
        r, caller, mem = self.mk(until_in=-5)
        r.probe_paused()
        self.assertFalse(r.is_paused("opus"))

    def test_cap_spent_stays_paused_and_gets_one_extra_probe_after_expiry(self):
        clock = [1000.0]
        r, caller, mem = self.mk({"opus": limited}, until_in=-5, probe_cap=1, probe_interval=0)
        r.prober.now = lambda: clock[0]
        r.paused["claude"] = 1500.0
        clock[0] = 1000.0
        self.assertEqual(r.probe_paused()[0]["outcome"], "limit")     # the only capped probe (reset time kept)
        self.assertEqual(r.probe_paused()[0]["reason"], "cap")        # before expiry: refused
        clock[0] = 2000.0                                              # stored time has passed
        self.assertTrue(r.is_paused("opus"))                           # the clock never lifts a pause
        self.assertEqual(r.probe_paused()[0]["outcome"], "limit")     # exactly one extra probe
        n = caller.names().count("opus")
        self.assertEqual(n, 2)
        r.paused["claude"] = 1500.0                                    # same stored time again: edge already used
        self.assertEqual(r.probe_paused()[0]["reason"], "cap")
        self.assertEqual(caller.names().count("opus"), n)

    def test_probe_disabled_is_legacy(self):
        r, caller, mem = self.mk(probe_cap=0, until_in=-5)
        self.assertEqual(r.probe_paused(), [])
        self.assertFalse(r.is_paused("opus"))
        self.assertEqual(caller.calls, [])

    def test_round_probes_first_and_member_rejoins(self):
        r, caller, mem = self.mk()
        r.round()
        self.assertIn("opus", caller.names())
        self.assertIn("probe_ok", r.session.path.read_text())

    def test_probe_uses_tiny_prompt_and_timeout_override(self):
        seen = {}
        from dtv9.runner import call_timeout

        def spy(p, w, c, n):
            seen.update(prompt=p, write=w, timeout=call_timeout.get())
            return "OK"
        r, caller, mem = self.mk({"opus": spy}, probe_timeout=7)
        r.probe_paused()
        self.assertEqual(seen["timeout"], 7)
        self.assertFalse(seen["write"])
        self.assertLess(len(seen["prompt"]), 80)
        self.assertIsNone(call_timeout.get())                      # override reset afterwards

    def test_records_probe_kinds_in_quality(self):
        r, caller, mem = self.mk({"opus": limited})
        r.probe_paused()
        lines = [json.loads(x) for x in (self.home / "quality.jsonl").read_text().splitlines()]
        self.assertEqual([x["kind"] for x in lines if x["kind"].startswith("probe")], ["probe_fail"])

    def test_force_manual_ignores_interval_and_cap(self):
        r, caller, mem = self.mk({"opus": limited}, until_in=10 ** 6, probe_cap=1)
        r.probe_paused()
        res = r.probe_paused(["claude"], force=True)
        self.assertEqual(res[0]["outcome"], "limit")

    def test_manual_cli_probe_clears(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out")
        cfg = fakes.make_cfg(agents(), leader="opus", leader_backups=["gemini"])
        caller = fakes.FakeCaller()
        buf = io.StringIO()
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])), \
                mock.patch("dtv9.runner.Runner", return_value=caller), redirect_stdout(buf):
            rc = usage_main(["probe", "--home", str(self.home), "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(buf.getvalue())["probes"][0]["outcome"], "ok")
        self.assertEqual(UsageMemory(self.home).active(), {})

    def test_manual_cli_unknown_account(self):
        from unittest import mock
        cfg = fakes.make_cfg(agents(), leader="opus", leader_backups=["gemini"])
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])):
            self.assertEqual(usage_main(["probe", "nope", "--home", str(self.home)]), 2)




class ProbeReviewFixes(ProbeBase):
    def test_disabled_member_is_never_the_vehicle(self):
        cfg = fakes.make_cfg(agents(), leader="opus")
        cfg["agents"]["opus"]["enabled"] = False
        p = probe.Prober(cfg, fakes.FakeCaller({}), None, self.home)
        self.assertEqual(p.vehicle("claude"), "sonnet")
        cfg["agents"]["sonnet"]["enabled"] = False
        self.assertIsNone(p.vehicle("claude"))

    def test_probe_uses_project_cwd_and_drains_usage(self):
        r, caller, mem = self.mk()
        seen = {}
        orig = caller.__call__
        def spy(name, prompt, **kw):
            seen.update(kw)
            return orig(name, prompt, **kw)
        r.prober.caller = spy
        r.prober.cwd = lambda: self.home
        drained = []
        spy.take_usage = lambda: drained.append(1)
        r.probe_paused()
        self.assertEqual(seen.get("cwd"), self.home)
        self.assertEqual(drained, [1])

    def test_usage_show_does_not_prune_expired_pause(self):
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() - 5, reason="out", force=True)
        self.assertEqual(mem.active(prune=False), {})
        self.assertIn("claude", mem.active(keep_expired=True))   # row still on disk


class ProbeCapAndErrors(fakes.TempHome):
    def mk(self, behaviours, **over):
        cfg = fakes.make_cfg(agents(), leader="opus", leader_backups=["gemini"], **over)
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out")
        r = self.room(cfg=cfg, caller=fakes.FakeCaller(behaviours), usage_memory=mem)
        return r, mem

    def test_probe_sets_output_cap_flag_and_resets(self):
        from dtv9.runner import call_probe
        seen = {}

        def spy(p, w, c, n):
            seen["flag"] = call_probe.get()
            return "OK"
        r, mem = self.mk({"opus": spy}, probe_max_tokens=9)
        r.probe_paused()
        self.assertEqual(seen["flag"], {"max_out": 9})
        self.assertIsNone(call_probe.get())

    def test_api_probe_gets_max_tokens_and_no_tools(self):
        from dtv9 import runner
        body = {}

        def fake_post(a, b):
            body.update(b)
            return {"choices": [{"message": {"content": "OK"}}]}
        orig = runner._post
        runner._post = fake_post
        try:
            cfg = {"agents": {"x": {"type": "api", "api": "openai", "model": "m", "enabled": True}}}
            tok = runner.call_probe.set({"max_out": 5})
            try:
                out = runner.Runner(cfg)("x", "hi", system="", can_write=False, cwd=self.home)
            finally:
                runner.call_probe.reset(tok)
        finally:
            runner._post = orig
        self.assertEqual(out, "OK")
        self.assertEqual(body.get("max_tokens"), 5)
        self.assertNotIn("tools", body)

    def test_permanent_error_keeps_pause_never_benches(self):
        def dead(p, w, c, n):
            raise RuntimeError("HTTP 401 unauthorized: invalid api key")
        r, mem = self.mk({"opus": dead, "sonnet": dead})
        res = r.probe_paused()
        self.assertEqual(res[0]["outcome"], "permanent")
        self.assertNotIn("claude", r.benched)
        self.assertTrue(r.is_paused("opus"))
        self.assertEqual(r.prober.count["claude"], 1)               # counts toward the cap

    def test_exit0_auth_text_is_permanent_not_ok(self):          # ruling 6: reply text "401" must not clear the pause
        r, mem = self.mk({"opus": lambda p, w, c, n: "Error: 401 Unauthorized"})
        res = r.probe_paused()
        self.assertEqual(res[0]["outcome"], "permanent")
        self.assertTrue(r.is_paused("opus"))
        self.assertIn("claude", mem.active())

    def test_limit_reply_records_the_member_that_hit_it(self):   # ruling 5
        def lim(p, w, c, n):
            raise RuntimeError("You've hit your usage limit. Resets 11pm")
        r, mem = self.mk({"opus": lim})
        res = r.probe_paused()
        self.assertEqual(mem.active()["claude"]["paused_by"], res[0]["member"])

    def test_old_config_without_probe_cmd_gets_tool_free_one(self):  # ruling 8, upgraded/seeded configs
        from dtv9 import config, runner
        a = {"type": "cli", "debate_cmd": ["claude", "-p", "--model", "mymodel", "--tools", "Read,Grep"],
             "build_cmd": ["claude"]}
        config.normalize_agent("opus", a)
        self.assertEqual(a["probe_cmd"][a["probe_cmd"].index("--model") + 1], "mymodel")
        tok = runner.call_probe.set({"max_out": 5})
        try:
            cmd, _ = runner.build_command(a, "x", False, self.home)
        finally:
            runner.call_probe.reset(tok)
        self.assertNotIn("Read,Grep", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")      # the probe really runs tool-free
        b = {"type": "cli", "debate_cmd": ["other", "-p"]}      # unknown executable: left alone
        config.normalize_agent("opus", b)
        self.assertNotIn("probe_cmd", b)

    def test_backfill_is_keyed_on_executable_not_agent_name(self):  # ruling 8, gap 2
        from dtv9 import config
        a = {"type": "cli", "debate_cmd": ["/usr/bin/claude", "-p", "--model", "m2", "--tools", "Read"],
             "build_cmd": ["claude"]}
        config.normalize_agent("my-custom-reviewer", a)          # a name that is not in TEAM
        pc = a["probe_cmd"]
        self.assertEqual(Path(pc[0]).name, "claude")
        self.assertEqual(pc[pc.index("--tools") + 1], "")
        self.assertEqual(pc[pc.index("--model") + 1], "m2")
        g = {"type": "cli", "debate_cmd": ["grok", "--model", "grok-4.7", "--tools", "Read"]}
        config.normalize_agent("opus", g)                        # TEAM name of another executable: grok template
        self.assertEqual(g["probe_cmd"][0], "grok")
        self.assertEqual(g["probe_cmd"][g["probe_cmd"].index("--tools") + 1], "")

    def test_probe_without_probe_cmd_fails_closed(self):  # ruling 8: never fall back to debate_cmd's tools
        from dtv9 import runner
        a = {"type": "cli", "debate_cmd": ["other", "-p", "--tools", "Read"], "build_cmd": ["other"]}
        tok = runner.call_probe.set({"max_out": 5})
        try:
            with self.assertRaises(RuntimeError):
                runner.build_command(a, "x", False, self.home)
        finally:
            runner.call_probe.reset(tok)
        cmd, _ = runner.build_command(a, "x", False, self.home)  # normal talk turns are unchanged
        self.assertIn("Read", cmd)

    def test_long_healthy_reply_mentioning_limits_lifts_pause(self):  # the owner 2026-12-28: head-only check
        txt = "OK. " + "fine " * 120 + " (note: the API has a rate limit; 401 unauthorized means a bad key)"
        r, mem = self.mk({"opus": lambda *a, **k: txt})
        self.assertEqual(r.probe_paused()[0]["outcome"], "ok")

    def test_long_auth_page_with_exit0_is_not_an_answer(self):  # ruling 6
        r, mem = self.mk({"opus": lambda *a, **k: "Error: 401 Unauthorized " + "x" * 600})
        res = r.probe_paused()
        self.assertEqual(res[0]["outcome"], "permanent")
        self.assertIn("claude", mem.active())

    def test_cli_probe_has_no_add_dir_and_uses_probe_cmd(self):  # ruling 8
        from dtv9 import runner
        a = {"debate_cmd": ["claude", "-p", "--tools", "Read"], "probe_cmd": ["claude", "-p", "--tools", ""],
             "build_cmd": ["claude"]}
        d = self.home
        cmd, _ = runner.build_command(a, "x", False, d, read_dirs=[d])
        self.assertIn("--add-dir", cmd)
        tok = runner.call_probe.set({"max_out": 5})
        try:
            cmd, _ = runner.build_command(a, "x", False, d, read_dirs=[d])
        finally:
            runner.call_probe.reset(tok)
        self.assertNotIn("--add-dir", cmd)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "")
        self.assertNotIn("Read", cmd)

    def test_error_rotates_vehicle(self):
        def flaky(p, w, c, n):
            raise RuntimeError("connection reset")
        r, mem = self.mk({"opus": flaky}, probe_interval=0)
        a = r.probe_paused()[0]["member"]
        b = r.probe_paused()[0]["member"]
        self.assertNotEqual(a, b)

    def test_state_digest_ignores_probe_overrides(self):
        from dtv9.state import config_digest
        c = {"agents": {}, "probe_cap": 6, "probe_interval": 600}
        self.assertEqual(config_digest(c), config_digest({**c, "probe_cap": 1, "probe_interval": 5}))


class ProbeRulingGaps(ProbeBase):
    def test_errors_count_toward_cap(self):                       # ruling 4
        def flaky(p, w, c, n):
            raise RuntimeError("connection reset")
        r, caller, mem = self.mk({"opus": flaky, "sonnet": flaky, "gemini": flaky},
                                 until_in=10 ** 6, probe_cap=2, probe_interval=0)
        self.assertEqual(r.probe_paused()[0]["outcome"], "error")
        self.assertEqual(r.probe_paused()[0]["outcome"], "error")
        self.assertEqual(r.probe_paused()[0]["reason"], "cap")
        self.assertEqual(r.prober.count["claude"], 2)

    def test_permanent_then_relogin_clears(self):                 # ruling 6
        state = {"ok": False}

        def opus(p, w, c, n):
            if state["ok"]:
                return "OK"
            raise RuntimeError("401 unauthorized")

        def sibling(p, w, c, n):                  # a sibling that is still broken must never be the one that clears
            raise RuntimeError("connection reset")
        r, caller, mem = self.mk({"opus": opus, "sonnet": sibling}, probe_interval=0)
        self.assertEqual(r.probe_paused()[0]["outcome"], "permanent")
        self.assertIn("claude", mem.active())
        self.assertNotIn("claude", r.benched)
        state["ok"] = True
        out = []
        for _ in range(3):
            res = r.probe_paused()[0]
            out.append((res["member"], res["outcome"]))
            if res["outcome"] == "ok":
                break
        self.assertEqual(out[-1], ("opus", "ok"))
        self.assertEqual(mem.active(), {})

    def test_not_logged_in_is_permanent(self):                    # ruling 6
        r, caller, mem = self.mk({"opus": lambda p, w, c, n: "Not logged in"})
        self.assertEqual(r.probe_paused()[0]["outcome"], "permanent")
        self.assertIn("claude", mem.active())

    def test_auth_plus_quota_text_is_permanent_and_keeps_reset(self):   # ruling 6: auth wins over limit words
        r, caller, mem = self.mk({"opus": lambda p, w, c, n: "401 unauthorized: quota exceeded"})
        before = mem.active()["claude"]["until"]
        res = r.probe_paused()[0]
        self.assertEqual(res["outcome"], "permanent")
        self.assertEqual(mem.active()["claude"]["until"], before)

    def test_manual_probe_logs_quality_even_with_cap_zero(self):  # ruling 3
        from unittest import mock
        import io
        from contextlib import redirect_stdout
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out")
        cfg = fakes.make_cfg(agents(), leader="opus", probe_cap=0)
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])), \
                mock.patch("dtv9.runner.Runner", return_value=fakes.FakeCaller()), redirect_stdout(io.StringIO()):
            rc = usage_main(["probe", "--home", str(self.home)])
        self.assertEqual(rc, 0)
        lines = [json.loads(x) for x in (self.home / "quality.jsonl").read_text().splitlines()]
        self.assertIn("probe_ok", [x["kind"] for x in lines])

    def test_ollama_probe_caps_output_and_offers_no_tools(self):  # ruling 8
        from unittest import mock
        from dtv9 import runner
        seen = {}

        def chat(model, messages, tools=None, **kw):
            seen["tools"] = tools
            seen["opts"] = kw.get("options")
            return {"content": "OK"}
        cfg = {"agents": {"x": {"type": "api", "api": "ollama", "model": "m", "enabled": True,
                                "base_url": "http://localhost:1"}}}
        tok = runner.call_probe.set({"max_out": 7})
        try:
            fake_ol = mock.Mock(OllamaError=RuntimeError, chat_message=chat)
            with mock.patch.object(runner, "optional", return_value=fake_ol):
                out = runner.Runner(cfg)("x", "hi", system="", can_write=False, cwd=self.home)
        finally:
            runner.call_probe.reset(tok)
        self.assertEqual(out, "OK")
        self.assertFalse(seen["tools"])
        self.assertEqual(seen["opts"].get("num_predict"), 7)

    def test_mem_reads_of_expired_pause_never_write_pause_file(self):   # ruling 7 (memory layer used by dashboard/standby)
        from dtv9.usage import FILENAME
        r, caller, mem = self.mk(until_in=-5)
        f = self.home / FILENAME
        before = f.read_bytes()
        mem.active(prune=False, keep_expired=True)
        self.assertEqual(f.read_bytes(), before)

    def test_expired_pause_reads_never_write_the_file(self):      # ruling 7
        from dtv9.usage import FILENAME
        r, caller, mem = self.mk(until_in=-5)
        f = self.home / FILENAME
        before = f.read_bytes()
        for _ in range(3):
            self.assertTrue(r.is_paused("opus"))
            r.active()
        self.assertEqual(f.read_bytes(), before)
        self.assertEqual(caller.names().count("opus"), 0)

    def test_dashboard_standby_doctor_never_write_pause_file(self):  # ruling 7, real entry points
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        from dtv9 import dashboard, standby
        from dtv9.doctor import doctor_main
        from dtv9.usage import FILENAME
        r, caller, mem = self.mk(until_in=-5)
        f = self.home / FILENAME
        before = f.read_bytes()
        cfg = r.cfg
        dashboard.collect_dashboard_data(self.home, cfg, check_claude_cli=False)
        dashboard.collect_dashboard_data(self.home, cfg, check_claude_cli=False, probe_live=False)
        standby.paid_member_down(r, "gemini")
        standby.update_seat(r)
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])), \
                mock.patch("dtv9.runner.agent_ready", return_value=(True, "ok")), redirect_stdout(io.StringIO()):
            doctor_main(["--home", str(self.home), "--json", "--no-probe"])
        self.assertEqual(f.read_bytes(), before)
        self.assertEqual(caller.names().count("opus"), 0)

    def test_failed_last_capped_probe_after_expiry_stays_paused(self):   # deepseek edge case
        clock = [2000.0]
        def flaky(p, w, c, n):
            raise RuntimeError("connection reset")
        r, caller, mem = self.mk({"opus": flaky, "sonnet": flaky, "gemini": flaky},
                                 until_in=-5, probe_cap=1, probe_interval=0)
        r.prober.now = lambda: clock[0]
        r.paused["claude"] = 1500.0
        self.assertEqual(r.probe_paused()[0]["outcome"], "error")
        self.assertEqual(r.probe_paused()[0]["reason"], "cap")
        self.assertTrue(r.is_paused("opus"))                      # documented: stays paused, one probe per reset time


class ProbeFollowUps(fakes.TempHome):
    def mk(self, behaviours=None, **over):
        cfg = fakes.make_cfg(agents(), leader="opus", leader_backups=["gemini"], **over)
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out")
        caller = fakes.FakeCaller(behaviours or {})
        return self.room(cfg=cfg, caller=caller, usage_memory=mem), caller, mem

    def test_rotation_reset_survives_a_refused_probe(self):
        cfg = fakes.make_cfg(agents(), leader="opus")
        p = probe.Prober(cfg, fakes.FakeCaller({}), None, self.home, now=lambda: 1000.0)
        p.bad["claude"] = {"opus", "sonnet"}
        p.last["claude"] = 999.0                      # interval not yet over
        self.assertEqual(p.probe("claude")["reason"], "interval")
        self.assertEqual(p.bad["claude"], {"opus", "sonnet"})   # refused: rotation state untouched
        p.last["claude"] = 0.0
        self.assertEqual(p.probe("claude")["outcome"], "ok")

    def test_three_members_broken_first_reaches_second(self):
        def boom(p, w, c, n):
            raise RuntimeError("segfault")
        ag = agents()
        ag["haiku"] = fakes.member("claude")
        cfg = fakes.make_cfg(ag, leader="opus", leader_backups=["gemini"], probe_interval=0)
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() + 3600, reason="out")
        caller = fakes.FakeCaller({"opus": boom})
        r = self.room(cfg=cfg, caller=caller, usage_memory=mem)
        r.probe_paused()
        r.probe_paused()
        self.assertEqual(caller.names()[:2], ["opus", "sonnet"])      # second probe reaches the healthy sibling
        self.assertFalse(r.is_paused("opus"))

    def test_probe_uses_the_member_that_caused_the_pause(self):
        r, caller, mem = self.mk()
        r.paused.clear()
        mem.clear()
        r.pause_account("sonnet", LIMIT)
        self.assertEqual(mem.active()["claude"]["paused_by"], "sonnet")
        r.paused_by.clear()                                            # as if read back by a new run: from the record
        r.paused_by.update({a: x["paused_by"] for a, x in mem.active().items() if x.get("paused_by")})
        r.probe_paused()
        self.assertEqual(caller.names(), ["sonnet"])

    def test_restore_room_reloads_paused_by(self):
        from dtv9.api import restore_room
        r, caller, mem = self.mk()
        mem.mark_out("claude", time.time() + 5000, reason="x", force=True, paused_by="sonnet")
        r.paused_by.clear()
        restore_room(r, {})
        self.assertEqual(r.paused_by.get("claude"), "sonnet")

    def test_restore_room_keeps_post_crash_pause_and_new_reset_time(self):
        from dtv9.api import restore_room
        r, caller, mem = self.mk()
        stale = {"paused": {"claude": time.time() + 10}}               # the crashed run's sidecar
        newer = time.time() + 9000
        mem.mark_out("claude", newer, reason="moved", force=True)      # a later probe moved the reset time
        mem.mark_out("other", time.time() + 5000, reason="new", force=True)   # paused after the crash
        restore_room(r, stale)
        self.assertAlmostEqual(r.paused["claude"], newer, delta=1)
        self.assertIn("other", r.paused)
        mem.clear("claude")                                            # a probe/clear after the crash stays cleared
        restore_room(r, stale)
        self.assertNotIn("claude", r.paused)

    def test_force_probes_benched_account_and_unbenches(self):
        r, caller, mem = self.mk()
        r.bench("opus", "401 unauthorized")
        self.assertEqual(r.probe_paused(), [])
        res = r.probe_paused(["claude"], force=True)
        self.assertEqual(res[0]["outcome"], "ok")
        self.assertNotIn("claude", r.benched)

    def test_cli_usage_probe_all_skips_disabled(self):
        r, caller, mem = self.mk()
        cfg = r.cfg
        cfg["agents"]["gemini"]["enabled"] = False
        from unittest import mock
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])), \
                mock.patch("dtv9.runner.Runner", return_value=fakes.FakeCaller()), redirect_stdout(buf):
            rc = usage_main(["probe", "--all", "--home", str(self.home), "--json"])
        self.assertEqual(rc, 0)
        accts = [x["account"] for x in json.loads(buf.getvalue())["probes"]]
        self.assertNotIn("gemini", accts)

    def test_manual_probe_of_expired_pause_gets_old_until(self):
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() - 5, reason="out", force=True)
        cfg = fakes.make_cfg(agents(), leader="opus")
        from unittest import mock
        import io
        from contextlib import redirect_stdout
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])), \
                mock.patch("dtv9.runner.Runner", return_value=fakes.FakeCaller()), redirect_stdout(io.StringIO()):
            self.assertEqual(usage_main(["probe", "--home", str(self.home)]), 0)
        self.assertEqual(UsageMemory(self.home).active(keep_expired=True), {})

    def test_expired_pause_visible_in_doctor_view(self):
        import io
        from contextlib import redirect_stdout
        from unittest import mock
        mem = UsageMemory(self.home)
        mem.mark_out("claude", time.time() - 5, reason="out", force=True)
        cfg = fakes.make_cfg(agents(), leader="opus")
        from dtv9 import doctor
        buf = io.StringIO()
        with mock.patch("dtv9.config.load_config", return_value=(cfg, [])), \
                mock.patch("dtv9.runner.agent_ready", return_value=(True, "")), \
                redirect_stdout(buf):
            doctor.doctor_main(["--home", str(self.home), "--no-probe", "--json"])
        lines = [x for x in json.loads(buf.getvalue())["lines"] if "opus" in x]
        self.assertTrue(any("awaiting probe" in x for x in lines), lines)

    def test_fact_check_probes_first(self):
        r, caller, mem = self.mk()
        r.fact_check()
        self.assertEqual(mem.active(), {})
        self.assertIn("probe_ok", r.session.path.read_text())

    def test_failed_claude_call_still_counts_as_claude(self):
        from dtv9 import runner
        runner._usage_tls.info = None
        import unittest.mock as m
        a = {"type": "cli", "cmd": ["claude", "-p"], "enabled": True}
        with m.patch.object(runner, "build_command", return_value=(["claude", "-p"], "x")), \
                m.patch.object(runner, "optional", return_value=None), \
                m.patch.object(runner, "run_group", side_effect=OSError("nope")):
            with self.assertRaises(RuntimeError):
                runner._run_cli_once(a, "hi", False, self.home)
        self.assertEqual(runner._usage_tls.info, {"claude": True, "usage": None})


if __name__ == "__main__":
    unittest.main()
