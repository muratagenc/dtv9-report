"""Limits, slow links, late members, permanent errors: the reliability fixes (fake members only)."""
import threading
import time
import unittest

import fakes
from dtv9.runner import LimitGate


def limit_then_ok(barrier=None, msg="You've hit your usage limit · try again in 1s"):
    def fn(prompt, can_write, cwd, n):
        if n == 1:
            if barrier:
                barrier.wait(timeout=5)
            raise RuntimeError(msg)
        return "answer after the reset"
    return fn


class RoundLimits(fakes.TempHome):
    def test_gate_one_wait_per_account(self):
        sleeps, notes = [], []
        gate = LimitGate(sleep=lambda s: (sleeps.append(s), time.sleep(0.2)), notify=notes.append)
        ts = [threading.Thread(target=gate.wait, args=("claude", time.time() + 5, "wait")) for _ in range(3)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(5)
        self.assertEqual((len(sleeps), len(notes)), (1, 1))
        self.assertFalse(gate.any_waiting())

    def test_shared_account_dropped_together_no_wait(self):
        """3 members on one account hit a limit together: no sleep, the account is skipped, the leader still speaks."""
        agents = {"lead": fakes.member("agy"), **{f"c{i}": fakes.member("claude") for i in range(3)}}
        bar = threading.Barrier(3)
        caller = fakes.FakeCaller({f"c{i}": limit_then_ok(bar) for i in range(3)})
        sleeps = []
        room = self.room(fakes.make_cfg(agents, wait_on_limit=True), caller, sleep=lambda s: sleeps.append(s))
        room.add("Lead", "question", human=True)
        room.round()
        self.assertEqual(sleeps, [])
        for i in range(3):
            self.assertTrue(room.is_paused(f"c{i}"))
        said = [e["speaker"] for e in room.transcript if e["kind"] == "msg"]
        self.assertIn("lead", said)


    def test_late_reply_recorded_same_round(self):
        """A slow member is never dropped (invariant 6): the leader goes ahead, the late reply is recorded
        before round() returns, after the leader."""
        release = threading.Event()

        def slow(prompt, cw, cwd, n):
            release.wait(5)
            return "slow but here"

        def leader(prompt, cw, cwd, n):
            release.set()
            return "leader decides"
        caller = fakes.FakeCaller({"m1": slow, "lead": leader})
        room = self.room(fakes.make_cfg(blind_deadline=0.2), caller)
        room.add("Lead", "question", human=True)
        room.round()
        order = [e["text"] for e in room.transcript if e["kind"] == "msg" and not e["human"]]
        self.assertIn("slow but here", order)
        self.assertLess(order.index("leader decides"), order.index("slow but here"))
        self.assertIn("late=['m1']", room.log_path.read_text())

    def test_parallel_mode_drops_limited_member(self):
        caller = fakes.FakeCaller({"m1": limit_then_ok()})
        room = self.room(fakes.make_cfg(wait_on_limit=True, mode="parallel", hands_on=False), caller)
        room.add("Lead", "q", human=True)
        room.round()
        self.assertEqual(caller.counts["m1"], 1)                 # not retried after a "reset"
        self.assertTrue(room.is_paused("m1"))

    def test_circuit_breaker_kinds(self):
        """401 / missing program: switched off after 1 strike. Limits and slow links: never."""
        def e401(p, cw, cwd, n):
            raise RuntimeError("exit 1: HTTP 401 token_revoked")

        def elimit(p, cw, cwd, n):
            raise RuntimeError("usage limit reached")

        def elink(p, cw, cwd, n):
            raise RuntimeError("The read operation timed out")
        caller = fakes.FakeCaller({"m1": e401, "m2": elimit, "lead": elink})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        room.round()
        self.assertIn("google", room.benched)                 # m1 (agy) benched
        self.assertNotIn("chatgpt", room.benched)             # m2 limit -> paused, not benched
        self.assertNotIn("claude", room.benched)              # lead slow link -> never benched
        self.assertTrue(room.is_paused("m2"))
        self.assertNotIn("m1", room.active())
        self.assertEqual(caller.counts["lead"], 3)            # 1 + NET_RETRIES

    def test_refilter_after_pause(self):
        """A blind member pauses the claude account: the claude leader is not called afterwards; a backup leads."""
        agents = {"lead": fakes.member("claude"), "c2": fakes.member("claude"),
                  "g": fakes.member("agy"), "x": fakes.member("codex")}

        def lim(p, cw, cwd, n):
            raise RuntimeError("You've hit your usage limit")
        caller = fakes.FakeCaller({"c2": lim})
        cfg = fakes.make_cfg(agents)
        cfg["leader_backups"] = ["g", "x"]
        room = self.room(cfg, caller)
        room.add("Lead", "question", human=True)
        room.round()
        self.assertNotIn("lead", caller.names())
        self.assertIn("g", caller.names()[-1:])               # backup leader spoke last


if __name__ == "__main__":
    unittest.main()
