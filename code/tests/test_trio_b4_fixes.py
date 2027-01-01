"""Boss-trio review of step 4 (Claude + Grok + Gemini, 2026-12-30, debate/trio-b4-review-20261230/synthesis.md).
One test per agreed fix. Fake members only; no AI calls."""
from __future__ import annotations

import threading
import unittest

import fakes
from test_reply_step4 import SMOKE_MARKUP


def slow_caller(release: threading.Event, who: str, extra: dict | None = None) -> fakes.FakeCaller:
    def fn(p, cw, cwd, n):
        release.wait(5)
        return "slow but fine"
    return fakes.FakeCaller({who: fn, **(extra or {})})


class Quorum(fakes.TempHome):
    def parallel(self, caller, **over):
        kw = dict(mode="parallel", hands_on=False, round_deadline=0.05, quorum_share=0.5)
        kw.update(over)
        room = self.room(fakes.make_cfg(**kw), caller)
        room.add("Lead", "q", human=True)
        return room

    def test_invalid_leader_reply_does_not_unblock_quorum(self):
        # fix 1: the leader's call ENDED (invalid) but gave no valid reply -> the round must not close on quorum
        release = threading.Event()
        self.addCleanup(release.set)
        caller = slow_caller(release, "m2", {"lead": lambda p, cw, cwd, n: SMOKE_MARKUP})
        room = self.parallel(caller, quorum_share=0.3)                 # m1 alone would meet the share
        threading.Timer(0.4, release.set).start()
        room.round()
        self.assertEqual(room.late_pending, {})                          # waited for everyone
        self.assertTrue(any(e["speaker"] == "m2" and not e.get("late") for e in room.transcript))

    def test_straggler_finishing_in_the_closed_round_gets_no_credit(self):
        # fix 2: round_no is unchanged after a quorum close; a late success must still not enter round_ok
        release = threading.Event()
        self.addCleanup(release.set)
        room = self.parallel(slow_caller(release, "m2"))
        room.round()
        self.assertIn("m2", room.late_pending)
        mc = room.late_pending["m2"][0]
        self.assertEqual(room.round_no, 1)
        release.set()
        mc.finished.wait(5)
        self.assertNotIn("m2", room.round_ok)


class Retries(fakes.TempHome):
    def test_hands_on_turn_without_file_changes_is_re_asked(self):
        # fix 6 (Q1): a writing turn that only talked is re-asked; one that edited is not (test_reply_step4)
        caller = fakes.FakeCaller({"lead": lambda p, cw, cwd, n: SMOKE_MARKUP if n == 1 else "plain answer"})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        room.agent_hands_on = lambda n: True
        self.assertEqual(room.turn("lead", "q", "debate", "msg", "lead"), "plain answer")
        self.assertEqual(caller.counts["lead"], 2)

    def test_structure_note_stays_on_after_a_later_empty_reply(self):
        # fix 8: structure -> empty -> the third prompt still carries the retry note
        replies = {1: "no lines", 2: "", 3: "SCORE ok"}
        caller = fakes.FakeCaller({"m1": lambda p, cw, cwd, n: replies[n]})
        room = self.room(fakes.make_cfg(blind_first=False), caller)
        room.call("m1", "q", "readonly", require=(r"^SCORE ",), retry_note="\nNOTE")
        self.assertTrue(caller.calls[-1]["prompt"].endswith("\nNOTE"))

    def test_counters_survive_parallel_failures(self):
        # fix 5: counters are written under a lock from worker threads
        room = self.room(fakes.make_cfg(blind_first=False), fakes.FakeCaller({}))
        threads = [threading.Thread(target=lambda: [room._record_invalid("m1", "x", "empty", 1, 1)
                                                    for _ in range(200)]) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(room.invalid_counts["empty"], 1600)


class BrainstormProbe(fakes.TempHome):
    def test_probe_parses_with_the_member_name(self):
        # fix 3: the structure check parses like the real ingest (member's own name, tidied text)
        from dtv9 import brainstorm
        seen: list[str] = []
        real = brainstorm.Ledger.add_turn

        def spy(self, author, *a, **k):
            seen.append(author)
            return real(self, author, *a, **k)
        brainstorm.Ledger.add_turn = spy
        self.addCleanup(setattr, brainstorm.Ledger, "add_turn", real)
        caller = fakes.FakeCaller({"m1": lambda p, cw, cwd, n: "IDEA: a title - some text"})
        room = self.room(fakes.make_cfg(), caller)
        brainstorm._phase(room, brainstorm.Ledger(), ["m1"], 1, lambda n: "give ideas", "x", max_new=3, stats={})
        self.assertNotIn("", seen)
        self.assertIn("m1", seen)


class Result(fakes.TempHome):
    def test_result_is_built_after_late_reviews(self):
        # fix 4: result_from() itself collects late reviews, so every path (cli, api, sdk) includes them
        from dtv9.api import result_from
        release = threading.Event()
        self.addCleanup(release.set)
        room = self.room(fakes.make_cfg(mode="parallel", hands_on=False, round_deadline=0.05, quorum_share=0.5),
                         slow_caller(release, "m2"))
        room.add("Lead", "q", human=True)
        room.round()
        threading.Timer(0.2, release.set).start()
        res = result_from(room, 0)
        self.assertIn("m2", [e["speaker"] for e in res.entries])


class RulesFile(unittest.TestCase):
    def test_team_rules_point_at_dtv9(self):
        # fix 7 (Q4)
        from pathlib import Path
        text = (Path(__file__).resolve().parents[1] / ".debating.md").read_text()
        self.assertIn("Work only in ~/swhouse/projects/dtv9", text)
        self.assertNotIn("Work only in ~/swhouse/projects/dtv8", text)


if __name__ == "__main__":
    unittest.main()
