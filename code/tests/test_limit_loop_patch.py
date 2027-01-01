"""the owner 2026-12-24: a member that can't be reached is dropped (never waited for); when only local models are left
there is no team and everything stops. (Replaces the 12-17 'limit loop' waiting tests.)"""
import time
import unittest

import fakes
from dtv9.api import Options, execute
from dtv9.room import NoTeam

LIMIT = "You've hit your usage limit · resets in 5 days"
LOCAL = {"type": "api", "api": "ollama", "enabled": True, "label": "Local", "hands_on": False,
         "model": "fake-local", "timeout": 5}


def always_limit(prompt, can_write, cwd, n):
    raise RuntimeError(LIMIT)


def crash(prompt, can_write, cwd, n):
    raise RuntimeError("exit 1: something broke")


class DropUnreachable(fakes.TempHome):
    def agents(self):
        return {"lead": fakes.member("grok"), "c1": fakes.member("claude"), "local": dict(LOCAL)}

    def test_limit_drops_account_without_waiting_and_team_goes_on(self):
        caller = fakes.FakeCaller({"lead": always_limit})
        sleeps = []
        cfg = fakes.make_cfg(self.agents(), wait_on_limit=True, leader="lead", leader_backups=["c1", "local"])
        room = self.room(cfg, caller, sleep=lambda s: sleeps.append(s))
        room.add("Lead", "question", human=True)
        t0 = time.time()
        room.round()
        self.assertLess(time.time() - t0, 10)
        self.assertEqual(sleeps, [])                               # never waits for the 5-day reset
        self.assertTrue(room.is_paused("lead"))
        self.assertNotIn("lead", room.active())
        said = [e["speaker"] for e in room.transcript if e["kind"] == "msg"]
        self.assertIn("c1", said)                                  # backup leader took over

    def test_only_local_left_is_no_team(self):
        caller = fakes.FakeCaller({"lead": always_limit, "c1": always_limit})
        cfg = fakes.make_cfg(self.agents(), wait_on_limit=True, leader="lead", leader_backups=["c1", "local"],
                             allow_local_only=False)       # the 12-24 stop, still available (D-5-3 made it opt-in)
        room = self.room(cfg, caller, sleep=lambda s: None)
        room.add("Lead", "question", human=True)
        with self.assertRaises(NoTeam):
            room.round()
        self.assertIn("NO TEAM", room.log_path.read_text())

    def test_one_shot_exit_3_when_no_team(self):
        caller = fakes.FakeCaller({"lead": always_limit, "c1": always_limit})
        cfg = fakes.make_cfg(self.agents(), leader="lead", leader_backups=["c1", "local"], allow_local_only=False)
        room = self.room(cfg, caller, sleep=lambda s: None)
        res = execute(room, Options(rounds=1, consensus=True, build=True), "build it")
        self.assertEqual(res.exit_code, 3)
        self.assertIn("NO TEAM", res.error)
        self.assertNotIn("local", [c["name"] for c in caller.calls if "Implement" in c["prompt"]])

    def test_round_where_only_local_answered_is_no_team(self):
        """Live 12-24: the only outside member (gemini) crashed once, local qwen led and answered alone."""
        caller = fakes.FakeCaller({"lead": crash})
        agents = {"lead": fakes.member("gemini"), "local": dict(LOCAL)}
        cfg = fakes.make_cfg(agents, leader="lead", leader_backups=["local"], blind_first=False,
                             allow_local_only=False)       # the 12-24 stop (opt-in since D-5-2/Grok #9)
        room = self.room(cfg, caller, sleep=lambda s: None)
        room.add("Lead", "question", human=True)
        with self.assertRaises(NoTeam):
            room.round()
        self.assertNotIn("local", [e["speaker"] for e in room.transcript
                                   if e["kind"] == "msg" and e.get("pin")])     # local never led

    def test_round_where_only_local_answered_goes_on_by_default(self):
        """D-5-2 / Grok review #9: work with whoever actually answered; the round is labelled, not stopped."""
        caller = fakes.FakeCaller({"lead": crash})
        agents = {"lead": fakes.member("gemini"), "local": dict(LOCAL)}
        cfg = fakes.make_cfg(agents, leader="lead", leader_backups=["local"], blind_first=False)
        room = self.room(cfg, caller, sleep=lambda s: None)
        room.add("Lead", "question", human=True)
        room.round()
        self.assertTrue(room.round_ok)                                           # the round went on
        self.assertNotIn("local", [e["speaker"] for e in room.transcript
                                   if e["kind"] == "msg" and e.get("pin")])     # local still never led

    def test_local_never_leads(self):
        caller = fakes.FakeCaller({})
        cfg = fakes.make_cfg(self.agents(), leader="local", leader_backups=["local", "c1"])
        room = self.room(cfg, caller, sleep=lambda s: None)
        self.assertEqual(room.leader(), "c1")

    def test_member_failing_twice_is_dropped(self):
        caller = fakes.FakeCaller({"c1": crash})
        cfg = fakes.make_cfg(self.agents(), leader="lead", leader_backups=["c1", "local"], blind_first=False)
        room = self.room(cfg, caller, sleep=lambda s: None)
        for _ in range(2):
            room.add("Lead", "question", human=True)
            room.round()
        self.assertIn("c1", room.dropped)
        self.assertNotIn("c1", room.active())
        self.assertIn("lead", room.active())                       # the rest of the team stays

    def test_local_only_roster_is_no_team(self):
        cfg = fakes.make_cfg({"local": dict(LOCAL)}, leader="local", leader_backups=[], allow_local_only=False)
        room = self.room(cfg, fakes.FakeCaller({}), sleep=lambda s: None)
        self.assertFalse(room.team_alive())
        with self.assertRaises(NoTeam):
            room.check_team()


if __name__ == "__main__":
    unittest.main()
