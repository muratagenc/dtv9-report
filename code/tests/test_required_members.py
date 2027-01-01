"""dtv9 rule (the owner 2026-12-26): Grok, Claude and Gemini with all their submodels must be online for any debate."""
import time

from dtv9 import preflight
from dtv9.api import Options, execute
from dtv9.usage import UsageMemory
import fakes


class RequiredMembers(fakes.TempHome):
    def _cfg(self):
        agents = {"opus": fakes.member("claude", hands_on=True), "sonnet": fakes.member("claude"),
                  "grok": fakes.member("grok", account="grok")}
        return fakes.make_cfg(agents, leader="opus", leader_backups=["sonnet"],
                              required_members=["opus", "sonnet", "grok"])

    def test_paused_required_member_stops_debate_before_any_call(self):
        mem = UsageMemory(self.home)
        mem.mark_out("grok", time.time() + 3600, reason="out")
        def still_limited(p, w, c, n):
            raise RuntimeError("You've hit your usage limit. Try again later.")
        caller = fakes.FakeCaller({"grok": still_limited})      # b0.1: the probe asks grok; it is still limited
        r = self.room(cfg=self._cfg(), caller=caller, usage_memory=mem)
        rep = preflight.check_preflight(r, Options(rounds=1))
        self.assertEqual(rep.required_missing, ["grok"])
        self.assertTrue(any("Required members not online" in b for b in rep.blocking))
        res = execute(r, Options(rounds=1, consensus=True), "debate something")   # not strict: still stops
        self.assertEqual(res.exit_code, 2)
        self.assertEqual(set(caller.names()), {"grok"})          # only the probe; no debate turn was spent

    def test_all_required_online_passes(self):
        r = self.room(cfg=self._cfg(), caller=fakes.FakeCaller())
        rep = preflight.check_preflight(r, Options(rounds=1))
        self.assertEqual(rep.required_missing, [])

    def test_required_member_missing_from_team(self):
        cfg = self._cfg()
        cfg["required_members"].append("gemini-carbon")
        r = self.room(cfg=cfg, caller=fakes.FakeCaller())
        rep = preflight.check_preflight(r, Options(rounds=1))
        self.assertIn("gemini-carbon", rep.required_missing)
        self.assertTrue(any("not in the team" in b for b in rep.blocking))
