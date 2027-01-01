"""Backlog 2: a member that missed rounds gets a catch-up note (who spoke, consensus/build/system first lines)."""
import fakes


class CatchUp(fakes.TempHome):
    def mk(self, **over):
        r = self.room(cfg=fakes.make_cfg(**over))
        r.transcript.clear()
        return r

    def say(self, r, rnd, who, text, kind="msg", human=False):
        r.transcript.append({"speaker": who, "kind": kind, "text": text, "round": rnd, "human": human, "pin": False})

    def test_member_back_after_missing_rounds_gets_note(self):
        r = self.mk()
        self.say(r, 1, "lead", "round one lead"); self.say(r, 1, "m1", "round one m1"); self.say(r, 1, "m2", "m2 r1")
        self.say(r, 2, "lead", "round two lead"); self.say(r, 2, "m2", "m2 r2")
        self.say(r, 2, "lead", "Plan: use a heap\nmore", kind="consensus")
        self.say(r, 3, "lead", "round three lead"); self.say(r, 3, "m2", "m2 r3")
        self.say(r, 3, "system", "lead UNDID changes to checkpoint #2", kind="system")
        r.round_no = 4
        note = r.catch_up("m1")
        self.assertIn("since your last turn (round 1): 2, 3", note)
        self.assertIn("round 2: spoke: lead, m2", note)
        self.assertIn("consensus: Plan: use a heap", note)
        self.assertNotIn("more", note)                               # first line only
        self.assertIn("UNDID", note)
        self.assertEqual(r.catch_up("m2"), "")                       # spoke every round: no note
        self.assertIn("=== CATCH-UP", r.assemble("m1", "TASK"))     # reaches the real prompt
        self.assertNotIn("=== CATCH-UP", r.assemble("m2", "TASK"))

    def test_late_joiner_and_round_one(self):
        r = self.mk()
        r.round_no = 1
        self.assertEqual(r.catch_up("m1"), "")
        self.say(r, 1, "lead", "x"); self.say(r, 2, "lead", "y")
        r.round_no = 3
        self.assertIn("since the start: 1, 2", r.catch_up("m1"))

    def test_capped_and_switchable(self):
        r = self.mk(catchup_max_bytes=400)
        for i in range(1, 30):
            self.say(r, i, "lead", f"msg {i}")
            self.say(r, i, "lead", f"decision {i} " + "z" * 100, kind="consensus")
        r.round_no = 30
        note = r.catch_up("m1")
        self.assertLessEqual(len(note.encode()), 400)
        self.assertIn("=== CATCH-UP", note)
        self.assertIn("Read them before you answer", note)
        r.cfg["catchup"] = False
        self.assertEqual(r.catch_up("m1"), "")


if __name__ == "__main__":
    import unittest
    unittest.main()
