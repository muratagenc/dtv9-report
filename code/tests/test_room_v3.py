"""Room changes in v3: pinned leader syntheses (D3-13), the real build checkpoint id, fsynced log, quiet workers."""
import contextlib
import io
import shutil
import unittest
from unittest import mock

import fakes
from dtv9.render import MAX_PINS, render_transcript
from dtv9.ui import quiet_scope

HAS_GIT = shutil.which("git") is not None


class Pinning(fakes.TempHome):
    def test_leader_synthesis_survives_budget(self):
        """v2 cut old entries newest-first, so Round 1's assignments vanished by Round 3."""
        def lead(p, cw, cwd, n):
            return f"ROUND-{n}-ASSIGNMENTS: claude-code-1 checks X" + " s" * 300
        room = self.room(fakes.make_cfg(blind_first=False, max_transcript_chars=4000), fakes.FakeCaller({"lead": lead}))
        room.add("Lead", "brief", human=True)
        room.round()
        for i in range(40):
            room.add("m1", f"filler {i} " + "f" * 300)
        text = room.render_transcript()
        self.assertIn("ROUND-1-ASSIGNMENTS", text)
        self.assertLess(len(text), 6000)
        pins = [e for e in room.transcript if e.get("pin")]
        self.assertEqual([e["speaker"] for e in pins], ["lead"])
        self.assertEqual(pins[0]["round"], 1)

    def test_md_heading_kind_unchanged_for_pinned(self):
        room = self.room(fakes.make_cfg(blind_first=False))
        room.round()
        room.consensus()
        log = room.log_path.read_text()
        self.assertIn("[msg]", log)
        self.assertNotIn("pin", "".join(ln for ln in log.splitlines() if ln.startswith("### ")))

    def test_pins_are_capped(self):
        tr = [{"speaker": "lead", "kind": "msg", "text": f"PIN{i} " + "x" * 2000, "pin": True} for i in range(10)]
        tr.append({"speaker": "m1", "kind": "msg", "text": "newest"})
        text = render_transcript(tr, 3000)
        self.assertNotIn("PIN0 ", text)                                         # oldest pins can still go
        self.assertIn(f"PIN{10 - MAX_PINS} ", text)
        self.assertLess(len(text), 3000 + 600)


@unittest.skipUnless(HAS_GIT, "git needed for checkpoints")
class BuildCheckpoint(fakes.TempHome):
    def test_build_cp_is_the_real_checkpoint(self):
        """v2 room.py:850 guessed count()+1 BEFORE the turn; v3 stores what checkpoint() returned."""
        room = self.room()
        room.last_plan = "plan"
        room.checkpoint("an unrelated earlier turn")
        self.assertTrue(room.build())
        n = room.last_build_cp
        self.assertEqual(room.cps.label(n), "before lead's build")
        self.assertEqual(room.snapshot()["build_cp"], n)


class Durability(fakes.TempHome):
    def test_log_is_fsynced(self):
        room = self.room()
        with mock.patch("dtv9.session.os.fsync") as fs:
            room.add("Lead", "q", human=True)
        self.assertTrue(fs.called)

    def test_quiet_reaches_worker_threads(self):
        out = io.StringIO()
        cfg = fakes.make_cfg(mode="parallel", hands_on=False)

        def chatty(p, cw, cwd, n):
            from dtv9.ui import warn
            warn("WORKER SPEAKS")                                               # runs on a MemberCall thread
            return "ok"
        room = self.room(cfg, fakes.FakeCaller({"m1": chatty}))
        with contextlib.redirect_stdout(out), quiet_scope(True):
            room.add("Lead", "q", human=True)
            room.round()
        self.assertEqual(out.getvalue(), "")


class ActingLeaderPrompt(fakes.TempHome):
    """2026-12-16 live test: a hands-off acting leader got 'implement it yourself' AND 'DISCUSSANT: do NOT modify'."""
    def test_hands_off_leader_gets_no_conflicting_orders(self):
        room = self.room(fakes.make_cfg(blind_first=False))
        lead = room.leader()
        with mock.patch.object(type(room), "agent_hands_on", lambda self, n: False):
            p = room.debate_prompt(lead, None)
        self.assertIn("DISCUSSANT", p)
        self.assertNotIn("implement the decision in the project yourself", p)
        self.assertIn("exact steps", p)

    def test_hands_on_leader_still_implements(self):
        room = self.room(fakes.make_cfg(blind_first=False))
        lead = room.leader()
        with mock.patch.object(type(room), "agent_hands_on", lambda self, n: True):
            p = room.debate_prompt(lead, None)
        self.assertIn("implement the decision in the project yourself", p)
        self.assertNotIn("DISCUSSANT", p)
