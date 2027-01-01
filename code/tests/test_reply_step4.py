"""Step 4 (#i2 + #i24 + #i10): reply validation, critical-path start order, quorum close with late reviews.
Fake members only; no AI calls."""
from __future__ import annotations

import json
import threading
import time
import unittest

import fakes
from dtv9.reply import InvalidReply, critical_order, quorum_met, validate_reply

SMOKE_MARKUP = 'I will check the file.\n<invoke name="Bash">\n<parameter name="command">ls</parameter>\n</invoke>'


def invalid_lines(home) -> list[dict]:
    p = home / "quality.jsonl"
    if not p.exists():
        return []
    return [r for r in map(json.loads, p.read_text().splitlines()) if r.get("kind") == "invalid_reply"]


class Validator(unittest.TestCase):
    def test_smoke_run_markup_rejected(self):
        self.assertEqual(validate_reply(SMOKE_MARKUP).reason, "markup")
        self.assertEqual(validate_reply("<invoke:bash>ls</invoke:bash>").reason, "markup")

    def test_quoted_markup_is_content(self):
        self.assertTrue(validate_reply("The regex matches `<invoke` anywhere, see native.py:23.").ok)
        self.assertTrue(validate_reply("Example:\n```xml\n<invoke name=\"x\">\n```\nend").ok)

    def test_empty_cap_structure(self):
        self.assertEqual(validate_reply("  \n").reason, "empty")
        self.assertTrue(validate_reply("x" * 500).ok)                      # no cap by default
        self.assertEqual(validate_reply("x" * 500, max_chars=100).reason, "too_long")
        self.assertEqual(validate_reply("idea only", require=[r"^SCORE "]).reason, "structure")
        self.assertTrue(validate_reply("SCORE #1 7 good", require=[r"^SCORE "]).ok)

    def test_quorum_counts_only_valid_and_needs_a_critic(self):
        self.assertFalse(quorum_met(["lead"], 2, 0.5, "lead"))             # share met, but only the leader
        self.assertTrue(quorum_met(["m1"], 2, 0.5, "lead"))
        self.assertFalse(quorum_met(["m1"], 3, 0.67, "lead"))


class Retries(fakes.TempHome):
    def test_two_retry_cap_then_failed_turn_recorded(self):
        caller = fakes.FakeCaller({"m1": lambda p, cw, cwd, n: SMOKE_MARKUP})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        self.assertIsNone(room.turn("m1", "q", "readonly", "msg", "m1"))
        self.assertEqual(caller.counts["m1"], 3)                           # 1 try + 2 retries
        self.assertFalse(any(e["speaker"] == "m1" for e in room.transcript))   # never accepted as content
        self.assertEqual([r["reason"] for r in invalid_lines(self.home)], ["markup"] * 3)
        self.assertIn("invalid reply (markup) after 3", room.session.path.read_text())
        self.assertEqual(room.fail_streak.get("m1"), 1)                    # one failed turn, not three

    def test_retry_then_valid(self):
        caller = fakes.FakeCaller({"m1": lambda p, cw, cwd, n: SMOKE_MARKUP if n == 1 else "fine reply"})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        self.assertEqual(room.turn("m1", "q", "readonly", "msg", "m1"), "fine reply")
        self.assertEqual(caller.counts["m1"], 2)

    def test_empty_reply_is_retried(self):
        caller = fakes.FakeCaller({"m1": lambda p, cw, cwd, n: "" if n == 1 else "ok"})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        self.assertEqual(room.call("m1", "q", "readonly")[0], "ok")
        self.assertEqual(invalid_lines(self.home)[0]["reason"], "empty")

    def test_writing_turn_is_not_retried_and_keeps_its_files(self):
        def edits(p, cw, cwd, n):
            (cwd / "made.txt").write_text("work")
            return SMOKE_MARKUP
        caller = fakes.FakeCaller({"lead": edits})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        room.agent_hands_on = lambda n: True
        self.assertIsNone(room.turn("lead", "q", "debate", "msg", "lead"))
        self.assertEqual(caller.counts["lead"], 1)
        self.assertTrue((self.project / "made.txt").exists())
        self.assertFalse(room.last_fail["dirty"])                          # failover won't roll it back

    def test_call_raises_invalid_reply(self):
        caller = fakes.FakeCaller({"m1": lambda p, cw, cwd, n: "x" * 50})
        room = self.room(fakes.make_cfg(reply_max_chars={"readonly": 10}), caller)
        with self.assertRaises(InvalidReply) as cm:
            room.call("m1", "q", "readonly")
        self.assertEqual(cm.exception.reason, "too_long")


class CriticalPath(fakes.TempHome):
    def test_order(self):
        secs = {"a": [1.0, 2.0, 1.5], "b": [30.0, 40.0, 35.0], "c": []}
        self.assertEqual(critical_order(["a", "b", "c"], secs), ["c", "b", "a"])   # unknown = assume slow
        self.assertEqual(critical_order(["a", "b"], {}), ["a", "b"])               # nothing known: config order

    def test_slowest_started_first(self):
        room = self.room(fakes.make_cfg(mode="parallel", hands_on=False))
        room.member_secs = {"lead": [1.0], "m1": [5.0], "m2": [50.0]}
        room.add("Lead", "q", human=True)
        room.round()
        self.assertEqual(room.start_order, ["m2", "m1", "lead"])


class Quorum(fakes.TempHome):
    def _slow_m2(self, release: threading.Event):
        def slow(p, cw, cwd, n):
            release.wait(5)
            return "m2 thought longer"
        return fakes.FakeCaller({"m2": slow})

    def test_quorum_closes_on_deadline_and_late_reply_is_a_late_review(self):
        release = threading.Event()
        room = self.room(fakes.make_cfg(mode="parallel", hands_on=False, round_deadline=0.05, quorum_share=0.5),
                         self._slow_m2(release))
        room.add("Lead", "q", human=True)
        t0 = time.monotonic()
        room.round()
        self.assertLess(time.monotonic() - t0, 3)
        r1 = [e["speaker"] for e in room.transcript if e.get("round") == 1 and not e.get("human")
              and e["kind"] == "msg"]
        self.assertEqual(sorted(r1), ["lead", "m1"])                     # synthesis input of round 1: no m2
        self.assertIn("m2", room.late_pending)
        room.round()                                                     # m2 still running: sits out round 2
        self.assertFalse(any(e["speaker"] == "m2" and e.get("round") == 2 for e in room.transcript))
        release.set()
        room.late_pending["m2"][0].finished.wait(5)
        room.drain_late()
        late = [e for e in room.transcript if e["speaker"] == "m2"]
        self.assertEqual(len(late), 1)
        self.assertTrue(late[0]["late"])
        self.assertEqual(late[0]["round"], 1)                            # attached to the round it answered
        self.assertEqual(room.late_pending, {})

    def test_default_deadline_off_waits_for_everyone(self):
        release = threading.Event()
        room = self.room(fakes.make_cfg(mode="parallel", hands_on=False), self._slow_m2(release))
        self.assertEqual(room.cfg["round_deadline"], 0)
        threading.Timer(0.2, release.set).start()
        room.add("Lead", "q", human=True)
        room.round()
        m2 = [e for e in room.transcript if e["speaker"] == "m2"]
        self.assertEqual(len(m2), 1)
        self.assertNotIn("late", m2[0])                                  # dtv4 transcript format unchanged
        self.assertEqual(room.late_pending, {})

    def test_invalid_replies_do_not_make_quorum(self):
        release = threading.Event()
        caller = self._slow_m2(release)
        caller.behaviours["m1"] = lambda p, cw, cwd, n: SMOKE_MARKUP
        room = self.room(fakes.make_cfg(mode="parallel", hands_on=False, round_deadline=0.05, quorum_share=0.5),
                         caller)
        threading.Timer(0.4, release.set).start()
        room.add("Lead", "q", human=True)
        room.round()                     # only lead valid (leader-only quorum is not enough) -> waits for m2
        self.assertTrue(any(e["speaker"] == "m2" and not e.get("late") for e in room.transcript))
        self.assertFalse(any(e["speaker"] == "m1" and e["kind"] == "msg" for e in room.transcript))


class LateHandling(fakes.TempHome):
    """Fixes to the late-reply paths (only reachable with round_deadline > 0, the live gate's treatment arm)."""

    def slow(self, release, who, extra=None, text="slow but fine"):
        def fn(p, cw, cwd, n):
            release.wait(5)
            return text
        caller = fakes.FakeCaller({who: fn, **(extra or {})})
        self.addCleanup(release.set)
        return caller

    def parallel(self, caller, agents=None, **over):
        kw = dict(mode="parallel", hands_on=False, round_deadline=0.05, quorum_share=0.5)
        kw.update(over)
        room = self.room(fakes.make_cfg(agents, **kw), caller)
        room.add("Lead", "q", human=True)
        return room

    def test_local_only_quorum_does_not_close_the_round(self):
        release = threading.Event()
        agents = {"loc": {"type": "api", "api": "ollama", "enabled": True, "label": "Local", "model": "x"},
                  "m2": fakes.member("codex")}
        room = self.parallel(self.slow(release, "m2"), agents)
        self.assertTrue(room.is_local("loc"))
        room.leader = lambda need_hands=False: None
        threading.Timer(0.4, release.set).start()
        room.round()
        self.assertEqual(room.late_pending, {})
        self.assertTrue(any(e["speaker"] == "m2" and not e.get("late") for e in room.transcript))

    def test_late_success_does_not_count_for_a_later_round(self):
        release = threading.Event()
        room = self.parallel(self.slow(release, "m2"))
        room.round()
        mc = room.late_pending["m2"][0]
        room.round_no, room.round_ok = 2, set()
        release.set()
        mc.finished.wait(5)
        self.assertNotIn("m2", room.round_ok)

    def test_parallel_round_does_not_close_without_the_leader(self):
        release = threading.Event()
        room = self.parallel(self.slow(release, "lead"))
        threading.Timer(0.4, release.set).start()
        room.round()
        self.assertEqual(room.late_pending, {})
        self.assertTrue(any(e["speaker"] == "lead" and not e.get("late") for e in room.transcript))

    def test_finish_records_late_review_before_the_result_is_written(self):
        from types import SimpleNamespace
        from dtv9 import cli
        from dtv9.api import result_from
        release = threading.Event()
        room = self.parallel(self.slow(release, "m2"))
        room.round()
        threading.Timer(0.2, release.set).start()
        out = self.home / "result.json"
        seen = []
        real = cli.atomic_write
        cli.atomic_write = lambda p, t: (seen.append([e["speaker"] for e in room.transcript]), real(p, t))
        self.addCleanup(setattr, cli, "atomic_write", real)
        cli.finish(room, SimpleNamespace(result_json=str(out), json=False), result_from(room, 0))
        self.assertIn("m2", seen[0])

    def test_late_wait_is_bounded_by_its_own_setting(self):
        release = threading.Event()
        room = self.parallel(self.slow(release, "m2"), late_wait=0.1)
        room.round()
        t0 = time.monotonic()
        room.close()
        self.assertLess(time.monotonic() - t0, 2)                  # not blind_deadline (1800 s)
        self.assertEqual(room.late_pending, {})
        self.assertIn("late review(s) not received", room.session.path.read_text())
        release.set()
        for _, mc in room.live:
            mc.join(5)                                             # nothing left running when the temp home goes

    def test_a_member_never_has_two_calls_running(self):
        release = threading.Event()
        running, peak, lock = [0], [0], threading.Lock()

        def m2(p, cw, cwd, n):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            release.wait(5)
            time.sleep(0.05)
            with lock:
                running[0] -= 1
            return f"answer {n}"
        room = self.parallel(fakes.FakeCaller({"m2": m2}))
        self.addCleanup(release.set)
        room.round()
        threading.Timer(0.2, release.set).start()
        self.assertEqual(room.turn("m2", "q", "readonly", "msg", "m2"), "answer 2")   # consensus/build path
        self.assertEqual(peak[0], 1)
        release.clear()
        room.round()
        threading.Timer(0.2, release.set).start()
        room._run_concurrent(["m2"], {"m2": "q"}, 5, "x")                              # brainstorm path
        self.assertEqual(peak[0], 1)
        self.assertEqual(room.late_pending, {})

    def test_debate_cap_covers_parallel_replies(self):
        room = self.parallel(fakes.FakeCaller({"m1": lambda *a: "x" * 500}), round_deadline=0,
                             reply_max_chars={"debate": 100})
        room.round()
        self.assertFalse(any(e["speaker"] == "m1" for e in room.transcript))
        self.assertEqual({r["reason"] for r in invalid_lines(self.home)}, {"too_long"})


class BrainstormStructure(fakes.TempHome):
    def test_missing_lines_share_one_retry_budget(self):
        from dtv9 import brainstorm
        def m1(p, cw, cwd, n):
            return "no lines here"
        def other(p, cw, cwd, n):
            if "SCORE" in p and "criteria" in p.lower():
                return "SCORE #i1 3 3 3 - ok\nSCORE #i2 3 3 3 - ok"
            return "IDEA: a title - some text"
        caller = fakes.FakeCaller({"m1": m1, "m2": other, "lead": other})
        room = self.room(fakes.make_cfg(), caller)
        L = brainstorm.Ledger()
        stats = {}
        brainstorm._phase(room, L, ["m1", "m2"], 1, lambda n: "give ideas", "x", max_new=3, stats=stats)
        self.assertEqual(caller.counts["m1"], 3)                                # 1 try + 2 retries, not stacked
        self.assertEqual(stats["retries"], 2)
        self.assertFalse(any(e["speaker"] == "m1" and e["kind"] == "msg" for e in room.transcript))
        self.assertEqual([r["reason"] for r in invalid_lines(self.home)], ["structure"] * 3)
        self.assertIn("ONLY the line forms", caller.calls[-1]["prompt"] + caller.calls[-2]["prompt"])


if __name__ == "__main__":
    unittest.main()
