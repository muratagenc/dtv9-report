"""b8: typed plan filled from the consensus, stall / budget re-plan (cap REPLAN_CAP), fake members only."""
import unittest
from pathlib import Path

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakes  # noqa: E402
from dtv9 import api, plan as planmod  # noqa: E402
from dtv9.plan import Plan, PlanStep, parse_plan  # noqa: E402

CONSENSUS = """1. **Done so far**: nothing
4. **Plan**:
1. **opus**: edit evolve.py
2. run the tests
5. **Risks & unknowns**: none
"""


class StubRoom:
    def __init__(self, plan=None):
        self.plan, self.outcomes, self.logs, self.consensus_calls = plan, {}, [], 0

    def log(self, *a):
        self.logs.append(a)

    def consensus(self):
        self.consensus_calls += 1
        self.plan = parse_plan("**Plan:**\n1. new step A\n2. new step B\n", keep=self.plan)
        return "text"


class ParsePlan(unittest.TestCase):
    def test_plan_section_only_and_counters_kept(self):
        p = parse_plan(CONSENSUS, keep=Plan(call_budget=10, calls_used=4, replan_count=1))
        self.assertEqual([s.text for s in p.steps], ["**opus**: edit evolve.py", "run the tests"])
        self.assertEqual((p.call_budget, p.calls_used, p.replan_count), (10, 4, 1))
        self.assertEqual(parse_plan("no plan here").steps, [])

    def test_room_consensus_fills_typed_plan(self):
        th = fakes.TempHome()
        th.setUp()
        try:
            caller = fakes.FakeCaller(default=CONSENSUS)
            room = th.room(fakes.make_cfg(hands_on=False), caller=caller)
            room.add("Lead", "q", human=True)
            room.consensus()
            self.assertIsNotNone(room.plan)
            self.assertEqual(len(room.plan.steps), 2)
            room.consensus()                                          # second consensus: plan exists while calling
            self.assertGreaterEqual(room.plan.calls_used, 1)          # Room.call counts calls; counters carried
            self.assertEqual(room.snapshot()["plan"]["steps"][0]["id"], "s1")
        finally:
            th.tearDown()


class StallReplan(unittest.TestCase):
    def test_stall_replans_once_then_stops(self):
        room = StubRoom(Plan(steps=[PlanStep(id="s1", text="fix it")]))
        stop_at = next(i for i in range(10) if not api._replan_or_stop(room, True))   # terminates: no hang
        self.assertEqual(room.consensus_calls, 1)                      # exactly one re-plan
        self.assertEqual(room.plan.replan_count, planmod.REPLAN_CAP)
        self.assertEqual(stop_at, 3)                                  # 2 fails -> re-plan, 2 more fails -> stop
        self.assertIn("failed 2 times", room.outcomes["replan_stopped"])
        self.assertEqual([s.text for s in room.plan.steps], ["new step A", "new step B"])

    def test_stall_count_reset_after_replan(self):
        room = StubRoom(Plan(steps=[PlanStep(id="s1", text="x")]))
        api._replan_or_stop(room, True)
        self.assertTrue(api._replan_or_stop(room, True))              # re-planned
        self.assertTrue(all(s.stall_count == 0 for s in room.plan.steps))
        self.assertTrue(api._replan_or_stop(room, True))              # one fail on the new plan: keep going

    def test_success_marks_step_done_and_never_replans(self):
        room = StubRoom(Plan(steps=[PlanStep(id="s1", text="x"), PlanStep(id="s2", text="y")]))
        self.assertTrue(api._replan_or_stop(room, False))
        self.assertEqual([s.status for s in room.plan.steps], ["done", "open"])
        self.assertEqual(room.consensus_calls, 0)

    def test_no_plan_gets_implicit_step(self):
        room = StubRoom(None)
        self.assertTrue(api._replan_or_stop(room, True))
        self.assertEqual(len(room.plan.steps), 1)

    def test_budget_rule_and_zero_budget_is_off(self):
        self.assertIsNone(Plan(steps=[PlanStep(id="s1", text="x")]).replan_reason())   # 0 >= 0.7*0 must not fire
        self.assertIsNone(Plan(call_budget=10, calls_used=6).replan_reason())
        self.assertIn("7/10", Plan(call_budget=10, calls_used=7).replan_reason())
        room = StubRoom(Plan(call_budget=10, calls_used=7, steps=[PlanStep(id="s1", text="x")]))
        self.assertTrue(api._replan_or_stop(room, True))              # budget -> the one re-plan
        self.assertFalse(api._replan_or_stop(room, True))             # still over budget, cap reached -> stop
        self.assertEqual(room.consensus_calls, 1)

    def test_replan_count_survives_resume(self):
        p = Plan(steps=[PlanStep(id="s1", text="x")], replan_count=planmod.REPLAN_CAP)
        room = StubRoom(Plan.from_dict(p.to_dict()))
        api._replan_or_stop(room, True)
        self.assertFalse(api._replan_or_stop(room, True))             # no second re-plan after --resume
        self.assertEqual(room.consensus_calls, 0)


class SeqCaller(fakes.FakeCaller):
    """Every call (any member) returns the next text; the last one repeats."""
    def __init__(self, texts):
        super().__init__()
        self.texts = list(texts)

    def __call__(self, name, prompt, *, system, can_write, cwd):
        super().__call__(name, prompt, system=system, can_write=can_write, cwd=cwd)
        return self.texts.pop(0) if len(self.texts) > 1 else self.texts[0]


OLD = "4. **Plan**:\n1. old step one\n2. old step two\n5. **Risks**: none\n"
NEW = "4. **Plan**:\n1. NEW step alpha\n5. **Risks**: none\n"


class RealRoomReplan(unittest.TestCase):
    """Plan items 2-3 of the b8 synthesis: a real Room (fake members) swaps in the NEW consensus steps on re-plan,
    and the opt-in cfg call_budget makes the 70% budget rule reachable outside unit stubs."""

    def setUp(self):
        self.th = fakes.TempHome()
        self.th.setUp()

    def tearDown(self):
        self.th.tearDown()

    def _room(self, texts, **cfg):
        room = self.th.room(fakes.make_cfg(hands_on=False, **cfg), caller=SeqCaller(texts))
        room.add("Lead", "q", human=True)
        return room

    def test_replan_steps_come_from_new_consensus(self):
        room = self._room([OLD, NEW])
        room.consensus()
        self.assertEqual([s.text for s in room.plan.steps], ["old step one", "old step two"])
        self.assertTrue(api._replan_or_stop(room, True))
        self.assertTrue(api._replan_or_stop(room, True))              # 2nd stall -> real consensus() re-plan
        self.assertEqual([s.text for s in room.plan.steps], ["NEW step alpha"])
        self.assertEqual(room.plan.replan_count, 1)
        self.assertEqual(room.outcomes["replans"], 1)
        self.assertIn("NEW step alpha", room.last_plan)               # what the next fix build reads (room.py build)
        self.assertTrue(all(s.stall_count == 0 for s in room.plan.steps))

    def test_no_replan_when_no_fix_loop_left(self):
        room = self._room([OLD, NEW])
        room.consensus()
        n = len(room.caller.calls)
        api._replan_or_stop(room, True, loops_left=False)
        self.assertTrue(api._replan_or_stop(room, True, loops_left=False))
        self.assertEqual(len(room.caller.calls), n)                   # no wasted consensus call
        self.assertEqual(room.plan.replan_count, 0)

    def test_cfg_call_budget_reaches_plan_and_fires(self):
        self.assertEqual(fakes.make_cfg()["call_budget"], 0)          # default: budget rule off
        room = self._room([OLD, NEW], call_budget=1)
        room.consensus()
        self.assertEqual(room.plan.call_budget, 1)
        self.assertIsNone(room.plan.replan_reason())                  # 0/1 used: under 70%
        room.consensus()                                              # plan exists -> Room.call counts this call
        self.assertEqual(room.plan.calls_used, 1)                    # counted only once a plan exists
        self.assertIn("calls used", room.plan.replan_reason())
        self.assertTrue(api._replan_or_stop(room, True))              # budget -> the one re-plan
        self.assertEqual(room.plan.replan_count, 1)

    def test_bad_cfg_budget_is_off(self):
        room = self._room([OLD], call_budget="lots")
        room.consensus()
        self.assertEqual(room.plan.call_budget, 0)


if __name__ == "__main__":
    unittest.main()
