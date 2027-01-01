"""b7: §1b adaptive skip / early stop (+A3), §1c effort auto escalation, §3 gemma standby (+A4, A5, A7, A9).
Fake members only: no AI, no Ollama, no /api/ps, no /proc reads (RAM gate inputs are injected)."""
import json
import unittest
from pathlib import Path

import fakes
from dtv9 import adaptive, compact, quality, standby
from dtv9.api import Options, execute
from dtv9.config import DEFAULT_CONFIG, TEAM
from dtv9.room import NoTeam

GEMMA_MODEL = "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q3_K_M"


def local(model, **kw):
    a = {"type": "api", "api": "ollama", "enabled": True, "label": model, "hands_on": False, "background": True,
         "base_url": "http://127.0.0.1:11434", "model": model, "timeout": 5}
    a.update(kw)
    return a


def skips(home):
    return [r for r in quality.load_records(home) if r.get("kind") == "skip"]


# ------------------------------------------------------------------------------------------------ §1b + A3 (pure)
class AdaptiveRules(fakes.TempHome):
    def setUp(self):
        super().setUp()
        self.r = self.room()

    def say(self, k, who, text):
        self.r.transcript.append({"speaker": who, "text": text, "kind": "msg", "round": k})

    def row(self, status, k, by="m1", checked=None, key=None):
        self.r.findings.append({"key": key or f"{by}{k}{status}{len(self.r.findings)}", "claim": "c", "cite": "",
                                "status": status, "raised_by": by, "round": k, "checked_round": checked or k})

    def settled(self, k=2):
        """Round k: everyone spoke, leader converged, a check ran (one old VERIFIED row re-checked in round k)."""
        self.row("VERIFIED", 1, checked=k)
        self.r.findings_round = k
        self.say(k, "m1", "fine")
        self.say(k, "m2", "fine")
        self.say(k, "lead", "decided.\nCONVERGED: YES")

    def test_settled_room_may_stop(self):
        self.settled()
        self.assertEqual(adaptive.should_stop(self.r, 2, leader="lead"), (True, "all §1b guards hold"))

    def test_1_dissenter_blocks_stop(self):
        self.settled()
        self.say(2, "m2", "DISSENT: the cache key is wrong")
        self.assertFalse(adaptive.should_stop(self.r, 2, leader="lead")[0])

    def test_2_planted_false_cite_agreed_blocks_stop(self):
        self.settled()
        self.row("REFUTED", 2, by="m1")          # m1 planted room.py:9999; m2 agreed in prose ("fine")
        ok, why = adaptive.should_stop(self.r, 2, leader="lead")
        self.assertFalse(ok)

    def test_3_round_one_never_stops_or_skips(self):
        self.settled(k=1)
        self.assertFalse(adaptive.should_stop(self.r, 1, leader="lead")[0])

    def test_4_no_skip_while_findings_open(self):
        self.settled()
        self.row("OPEN", 1, checked=2)
        self.assertEqual(adaptive.skip_plan(self.r, 2, ["lead", "m1", "m2"], leader="lead"), {})
        self.r.findings[-1]["status"] = "DISPUTED"
        self.assertEqual(adaptive.skip_plan(self.r, 2, ["lead", "m1", "m2"], leader="lead"), {})

    def test_5_all_agree_on_wrong_answer_no_stop(self):
        self.settled()
        self.row("REFUTED", 1, checked=2)        # the check refuted what everyone agreed on
        self.assertFalse(adaptive.should_stop(self.r, 2, leader="lead")[0])

    def test_6_late_new_finding_reopens(self):
        self.settled(k=3)
        self.assertTrue(adaptive.should_stop(self.r, 3, leader="lead")[0])
        self.row("OPEN", 3, by="m2")
        self.assertFalse(adaptive.should_stop(self.r, 3, leader="lead")[0])
        self.r.findings[-1]["status"] = "REFUTED"      # settled, but raised in the last 2 rounds -> still go on
        self.assertFalse(adaptive.should_stop(self.r, 3, leader="lead")[0])

    def test_A3_no_check_this_round_no_skip_no_stop(self):
        self.settled()
        self.r.findings_round = 1               # last check was an earlier round
        self.assertFalse(adaptive.should_stop(self.r, 2, leader="lead")[0])
        self.assertEqual(adaptive.skip_plan(self.r, 2, ["lead", "m1", "m2"], leader="lead"), {})
        self.r.findings_round, self.r.findings = None, []   # fact_check off: never ran
        self.assertIn("A3", adaptive.should_stop(self.r, 2, leader="lead")[1])

    def test_skip_keeps_leader_and_one_critic(self):
        self.settled()
        plan = adaptive.skip_plan(self.r, 2, ["lead", "m1", "m2"], leader="lead")
        self.assertNotIn("lead", plan)
        self.assertEqual(len(plan), 1)

    def test_fewer_than_two_outside_speakers_no_stop(self):
        self.r.transcript = []
        self.row("VERIFIED", 1, checked=2)
        self.r.findings_round = 2
        self.say(2, "lead", "CONVERGED: YES")
        self.assertFalse(adaptive.should_stop(self.r, 2, leader="lead")[0])


# ------------------------------------------------------------------------------------------- §1b end to end
class AdaptiveRun(fakes.TempHome):
    def caller(self):
        return fakes.FakeCaller({"lead": lambda p, w, cwd, n: "plan.\nCONVERGED: YES"})

    def test_legacy_early_stop_unchanged_when_adaptive_off(self):
        r = self.room(caller=self.caller())
        res = execute(r, Options(rounds=3, early_stop=True), "talk")
        self.assertEqual(r.outcomes.get("early_stopped_at_round"), 1)       # dtv4 behaviour kept
        self.assertEqual(res.exit_code, 0)

    def test_A3_fact_check_off_adaptive_never_stops_or_skips(self):
        r = self.room(cfg=fakes.make_cfg(adaptive=True, fact_check=False), caller=self.caller())
        execute(r, Options(rounds=3, early_stop=True), "talk")
        self.assertNotIn("early_stopped_at_round", r.outcomes)
        self.assertEqual(r.round_no, 3)
        self.assertEqual(skips(self.home), [])

    def test_end_to_end_adaptive_stop_through_real_resolver(self):
        """Plan step 3: a real fact-check reply -> b3 resolver -> findings row with checked_round == k -> stop."""
        (self.project / "app.py").write_text("x = 1\ny = 2\n")

        def member_reply(p, w, cwd, n):
            if "PRE-CONSENSUS FACT CHECK" in p:
                return "VERIFIED: [m1] app.py sets `x = 1` (app.py:1)"
            return "fine"
        caller = fakes.FakeCaller({"lead": lambda p, w, cwd, n: "plan.\nCONVERGED: YES",
                                   "m1": member_reply, "m2": member_reply})
        r = self.room(cfg=fakes.make_cfg(adaptive=True, fact_check=True), caller=caller)
        res = execute(r, Options(rounds=4, early_stop=True), "talk")
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(r.outcomes.get("early_stopped_at_round"), 2)          # round 1 never stops
        rows = [x for x in r.findings if "app.py:1" in x.get("cite", "")]
        self.assertEqual([(x["status"], x["round"], x["checked_round"]) for x in rows], [("VERIFIED", 1, 2)])
        self.assertTrue(adaptive.check_ran(r, 2))
        self.assertIn("adaptive stop check after round 2: STOP", r.session.path.read_text())

    def test_end_to_end_unresolved_cite_never_stops(self):
        """Same run, but the cite does not resolve -> row stays OPEN -> no stop (A3 + open-findings guard)."""
        def member_reply(p, w, cwd, n):
            if "PRE-CONSENSUS FACT CHECK" in p:
                return "VERIFIED: [m1] missing.py sets x (missing.py:1)"
            return "fine"
        caller = fakes.FakeCaller({"lead": lambda p, w, cwd, n: "plan.\nCONVERGED: YES",
                                   "m1": member_reply, "m2": member_reply})
        r = self.room(cfg=fakes.make_cfg(adaptive=True, fact_check=True), caller=caller)
        execute(r, Options(rounds=3, early_stop=True), "talk")
        self.assertNotIn("early_stopped_at_round", r.outcomes)
        self.assertEqual(r.round_no, 3)

    def test_7_8_skip_logs_kind_skip_and_keeps_required_member(self):
        cfg = fakes.make_cfg(adaptive=True, required_members=["m1", "m2"])
        r = self.room(cfg=cfg, caller=self.caller())
        r.round_skip = {"m1": "adaptive: test"}
        r.round_no = 1
        r.round()
        self.assertNotIn("m1", r.round_ok)
        self.assertIn("m1", r.active())                       # skip is not drop: still seated / preflight-online
        self.assertNotIn("m1", r.dropped)
        rows = skips(self.home)
        self.assertEqual([(x["member"], x["reason"]) for x in rows], [("m1", "adaptive: test")])
        self.assertEqual(r.round_skip, {})                    # one round only


# --------------------------------------------------------------------------------------------- §1c escalation
class EffortAuto(fakes.TempHome):
    def test_escalate_reasons_deterministic(self):
        r = self.room()
        self.assertEqual(adaptive.escalate_reasons(r, grounded_min=0.5), [])
        r.findings = [{"status": "DISPUTED"}, {"status": "REFUTED"}]
        r.outcomes["verdict"] = "FAIL"
        why = adaptive.escalate_reasons(r, grounded_min=0.5)
        self.assertEqual(len(why), 3)

    def test_low_grounded_ratio_escalates(self):
        r = self.room()
        r.transcript = [{"speaker": "m1", "kind": "msg", "text": "it takes 45 seconds\nand uses 300 MB", "round": 1}]
        self.assertTrue(any("grounded_ratio" in w for w in adaptive.escalate_reasons(r, grounded_min=0.5)))

    def test_explicit_small_is_never_escalated(self):
        from dtv9.api import _escalate
        r = self.room()
        r.findings = [{"status": "REFUTED"}]
        r.outcomes["effort_plan"] = {"tier": "small", "dropped": ["m2"]}
        r.agents["m2"]["enabled"] = False
        self.assertEqual(_escalate(r, Options(rounds=3), 1, "small"), 1)
        self.assertFalse(r.agents["m2"]["enabled"])
        self.assertEqual(_escalate(r, Options(rounds=3), 1, "auto"), 3)
        self.assertTrue(r.agents["m2"]["enabled"])
        self.assertEqual(_escalate(r, Options(rounds=5), 3, "auto"), 3)     # once per run


# ------------------------------------------------------------------------------------------ §3 gemma standby
class GemmaStandby(fakes.TempHome):
    def cfg(self, **over):
        agents = {"lead": fakes.member("claude", label="Leader"), "m1": fakes.member("agy", label="Gemini"),
                  "qwen": local("qwen3.5:9b"), "gemma": local(GEMMA_MODEL, enabled=False, loaded_gb=6.3)}
        over.setdefault("gemma_standby", True)
        return fakes.make_cfg(agents, leader="lead", leader_backups=["m1", "qwen", "gemma"], **over)

    def room_ok_ram(self, caller=None, **over):
        r = self.room(cfg=self.cfg(**over), caller=caller)
        r.ram_check = lambda a, cfg: (True, "ok")
        return r

    def test_default_team_has_gemma_disabled_and_feature_off(self):
        self.assertIn("gemma", TEAM)
        self.assertFalse(TEAM["gemma"]["enabled"])
        self.assertEqual(TEAM["gemma"]["loaded_gb"], 6.3)
        self.assertFalse(DEFAULT_CONFIG["gemma_standby"])
        self.assertFalse(DEFAULT_CONFIG["adaptive"])

    def test_drop_seats_gemma_and_suspends_qwen_return_restores(self):
        r = self.room_ok_ram()
        self.assertIsNotNone(standby.update_seat(r))
        self.assertEqual(sorted(r.active()), ["lead", "m1", "qwen"])
        r.dropped["m1"] = "limit"
        self.assertTrue(standby.update_seat(r))
        self.assertEqual(sorted(r.active()), ["gemma", "lead"])           # A4/A9: qwen XOR gemma
        del r.dropped["m1"]
        self.assertFalse(standby.update_seat(r))
        self.assertEqual(sorted(r.active()), ["lead", "m1", "qwen"])

    def test_required_qwen_is_never_suspended_for_gemma(self):
        """Plan step 2: qwen in required_members -> gemma is not seated (A4 kept as qwen XOR gemma), logged."""
        r = self.room_ok_ram(required_members=["lead", "qwen"])
        r.dropped["m1"] = "limit"
        self.assertFalse(standby.update_seat(r))
        self.assertEqual(sorted(r.active()), ["lead", "qwen"])
        log = r.session.path.read_text()
        self.assertEqual(log.count("gemma not seated"), 1)
        self.assertIn("qwen are required", log)
        standby.update_seat(r)                                              # same state: not logged again
        self.assertEqual(r.session.path.read_text().count("gemma not seated"), 1)

    def test_feature_off_gemma_never_seated(self):
        r = self.room_ok_ram(gemma_standby=False)
        r.dropped["m1"] = "limit"
        self.assertIsNone(standby.update_seat(r))
        self.assertNotIn("gemma", r.active())
        self.assertIn("qwen", r.active())

    def test_gemma_never_leads(self):
        r = self.room_ok_ram()
        r.dropped["m1"] = "x"
        standby.update_seat(r)
        r.lead_skip.add("lead")
        self.assertIsNone(r.leader())

    def test_only_gemma_left_is_no_team(self):
        r = self.room_ok_ram()
        r.dropped["m1"] = "x"
        r.dropped["lead"] = "x"
        r.cfg["allow_local_only"] = False                   # the 12-24 stop (D-5-3 made it opt-in)
        standby.update_seat(r)
        self.assertEqual(r.active(), ["gemma"])
        with self.assertRaises(NoTeam):
            r.check_team()
        r.round_ok = {"gemma"}
        with self.assertRaises(NoTeam):
            r.check_round_answered()

    def test_round_uses_marker_and_strips_reply(self):
        caller = fakes.FakeCaller({"gemma": lambda p, w, cwd, n: "<think>hm</think>\n<<<DTV9_REPLY>>>\nlooks fine"})
        r = self.room_ok_ram(caller=caller)
        r.dropped["m1"] = "x"
        r.round()
        g = [c for c in caller.calls if c["name"] == "gemma"]
        self.assertEqual(len(g), 1)
        self.assertIn(standby.MARKER, g[0]["prompt"])
        self.assertNotIn("qwen", caller.names())
        txt = [e["text"] for e in r.transcript if e.get("speaker") == "gemma"]
        self.assertEqual(txt, ["looks fine"])

    def test_A5_ram_fail_skips_gemma_with_kind_skip_reason_ram(self):
        caller = fakes.FakeCaller()
        r = self.room(cfg=self.cfg(), caller=caller)
        r.ram_check = lambda a, cfg: (False, "ram: other model loaded (qwen3.5:9b)")
        r.dropped["m1"] = "x"
        r.round()
        self.assertNotIn("gemma", caller.names())
        self.assertNotIn("qwen", caller.names())
        rows = skips(self.home)
        self.assertEqual(rows[0]["member"], "gemma")
        self.assertTrue(rows[0]["reason"].startswith("ram:"))

    def test_A9_compactor_skips_while_gemma_seated(self):
        class FakeOl:
            def turn(self, wait_s=0):
                import contextlib
                return contextlib.nullcontext()

            def loaded(self):
                return [GEMMA_MODEL]

            def same(self, a, b):
                return a == b

            def chat_message(self, *a, **k):
                raise AssertionError("must not run")
        got = []
        cp = compact.Compactor({"compact": True, "compactor_model": "qwen3.5:9b"}, ollama=FakeOl(),
                               record=lambda **kw: got.append(kw))
        cp._run("k", "some text " * 50, "m1", 1)
        self.assertTrue(got and got[0]["kind"] == "skip" and "other model seated" in got[0]["reason"])


class StripReply(unittest.TestCase):
    M = standby.MARKER

    def test_marker_at_start(self):
        self.assertEqual(standby.strip_reply(f"  {self.M}\nanswer"), ("answer", "marked"))

    def test_no_marker(self):
        self.assertEqual(standby.strip_reply("<think>x</think>plain"), ("plain", "unmarked"))

    def test_marker_in_middle_not_cut(self):
        self.assertEqual(standby.strip_reply(f"real content {self.M} more"), (f"real content {self.M} more", "mid"))

    def test_unclosed_think_cut_at_marker(self):
        self.assertEqual(standby.strip_reply(f"<think>I should say {self.M}\nreal"), ("real", "marked"))
        self.assertEqual(standby.strip_reply("<think>leak only"), ("leak only", "think_unclosed"))

    def test_prefix_only_leak_is_empty(self):
        self.assertEqual(standby.strip_reply(f"{self.M}   "), ("", "empty"))

    def test_first_marker_wins(self):
        self.assertEqual(standby.strip_reply(f"{self.M}a {self.M} b")[0], f"a {self.M} b")


class RamGate(unittest.TestCase):
    A = {"model": GEMMA_MODEL, "loaded_gb": 6.3}
    C = {"gemma_headroom_gb": 2.0}
    NEED = int(8.3 * standby.GB)

    def gate(self, ps, mem):
        return standby.ram_gate(self.A, self.C, ps=ps, mem_avail=mem)

    def test_boundary(self):
        self.assertTrue(self.gate({"models": []}, self.NEED)[0])
        self.assertFalse(self.gate({"models": []}, self.NEED - 1)[0])

    def test_fail_closed_cases(self):
        for ps, mem in (({"models": []}, None), (None, 10 ** 12), ({"error": "x"}, 10 ** 12),
                        ({"models": [{"name": "qwen3.5:9b"}]}, 10 ** 12), ({"models": ["junk"]}, 10 ** 12)):
            self.assertFalse(self.gate(ps, mem)[0], (ps, mem))
        self.assertFalse(standby.ram_gate({"model": GEMMA_MODEL}, self.C, ps={"models": []}, mem_avail=10 ** 12)[0])

    def test_gemma_itself_loaded_is_fine(self):
        self.assertTrue(self.gate({"models": [{"name": GEMMA_MODEL}]}, self.NEED)[0])

    def test_meminfo_parse(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "meminfo"
            p.write_text("MemTotal: 16000000 kB\nMemAvailable:    6292904 kB\n")
            self.assertEqual(standby.mem_available_bytes(p), 6292904 * 1024)
            p.write_text("MemTotal: 16000000 kB\nMemAvailable: garbage kB\n")
            self.assertIsNone(standby.mem_available_bytes(p))
            p.write_text("MemTotal: 16000000 kB\n")
            self.assertIsNone(standby.mem_available_bytes(p))
            self.assertIsNone(standby.mem_available_bytes(Path(d) / "missing"))

    def test_check_ram_uses_injected_inputs(self):
        ok = standby.check_ram(self.A, self.C, fetch=lambda base: {"models": []}, meminfo=lambda: self.NEED)
        self.assertTrue(ok[0])
        bad = standby.check_ram(self.A, self.C, fetch=lambda base: None, meminfo=lambda: self.NEED)
        self.assertEqual(bad, (False, "ram: /api/ps unreadable"))


if __name__ == "__main__":
    unittest.main()
