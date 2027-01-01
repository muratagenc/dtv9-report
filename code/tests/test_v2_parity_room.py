"""Room behaviour: blind rounds, pinning, budgets, build rules, prompts, PROPOSE UNDO, restore-before-retry."""
import shutil
import unittest
from unittest import mock

import fakes

HAS_GIT = shutil.which("git") is not None


class Rounds(fakes.TempHome):
    def test_blind_only_after_human_message(self):
        room = self.room()
        room.add("Lead", "question", human=True)
        room.round()
        self.assertIn("INDEPENDENT ROUND", room.caller.calls[0]["prompt"])
        room.caller.calls.clear()
        room.add("Lead", "Round 2: answer each other", human=True, blind=False)
        room.round()
        self.assertFalse(any("INDEPENDENT ROUND" in c["prompt"] for c in room.caller.calls))
        self.assertEqual(room.caller.names()[-1], "lead")

    def test_as_name_still_pinned_and_blind(self):
        """v1 pinned and blinded by speaker NAME, so --as-name broke both."""
        room = self.room(fakes.make_cfg(max_transcript_chars=2000))
        room.add("excession-queue", "THE ORIGINAL TASK " + "t" * 300, human=True)
        for i in range(30):
            room.add("m1", f"filler {i} " + "f" * 200)
        self.assertIn("THE ORIGINAL TASK", room.render_transcript())
        room.add("excession-queue", "follow-up", human=True)
        room.round()
        self.assertIn("INDEPENDENT ROUND", room.caller.calls[0]["prompt"])

    def test_leader_only_edits(self):
        room = self.room()
        room.round()
        writes = {c["name"]: c["can_write"] for c in room.caller.calls}
        self.assertEqual(writes, {"m1": False, "m2": False, "lead": True})

    def test_prompts_have_rules_and_standards(self):
        (self.project / ".debating.md").write_text("NEVER TRADE BEFORE 9AM")
        room = self.room()
        room.round()
        (self.project / ".debating.md").write_text("RULES CHANGED")
        room.round()
        first, last = room.caller.calls[0]["prompt"], room.caller.calls[-1]["prompt"]
        self.assertIn("NEVER TRADE BEFORE 9AM", first)
        self.assertIn("RULES CHANGED", last)                        # re-read every turn
        self.assertIn("Steelman an opposing view", last)
        self.assertIn("NEVER invent a citation", last)

    def test_house_rules_truncation_is_announced(self):
        (self.project / ".debating.md").write_text("R" * 50)
        room = self.room(fakes.make_cfg(house_rules_chars=10))
        self.assertIn("house rules continue", room.house_rules())

    def test_per_agent_budget_in_consensus_and_build(self):
        cfg = fakes.make_cfg()
        cfg["agents"]["lead"]["max_transcript_chars"] = 1500
        room = self.room(cfg)
        for i in range(60):
            room.add("m1", f"point {i} " + "p" * 300)
        room.consensus()
        room.build()
        for c in room.caller.calls:
            section = c["prompt"].split("=== DEBATE SO FAR ===")[1].split("===")[0]
            self.assertLess(len(section), 2500)


class Building(fakes.TempHome):
    def test_build_needs_plan_when_required(self):
        room = self.room()
        self.assertFalse(room.build(require_plan=True))
        self.assertEqual(room.caller.calls, [])

    def test_build_skips_hands_off_backups(self):
        def fail(p, cw, cwd, n):
            raise RuntimeError("crashed")
        cfg = fakes.make_cfg()
        cfg["agents"]["m1"]["hands_on"] = False
        cfg["leader_backups"] = ["m1", "m2"]
        room = self.room(cfg, fakes.FakeCaller({"lead": fail}))
        room.last_plan = "plan"
        self.assertTrue(room.build())
        self.assertEqual(room.caller.names(), ["lead", "m2"])
        self.assertTrue(room.caller.calls[-1]["can_write"])

    def test_mid_edit_net_drop_hands_off_not_retries(self):   # trio 2026-12-28 D
        from dtv9.limits import slow_link_error
        msg = "Connection reset by peer"
        self.assertTrue(slow_link_error(msg))
        target = self.project / "half.txt"

        def lead_dies_mid_edit(p, w, c, n):
            target.write_text("half-edited")
            raise RuntimeError(msg)
        cfg = fakes.make_cfg()
        cfg["leader_backups"] = ["m1", "m2"]
        room = self.room(cfg, fakes.FakeCaller({"lead": lead_dies_mid_edit}))
        room.last_plan = "plan"
        self.assertTrue(room.build())
        self.assertEqual(room.caller.names(), ["lead", "m1"])    # no second try by the same writer
        self.assertFalse(target.exists())                        # backup built on the restored files

    def test_mid_edit_net_drop_retries_when_no_backup(self):
        msg = "Connection reset by peer"
        target = self.project / "half.txt"

        def flaky(p, w, c, n):
            if n == 1:
                target.write_text("half-edited")
                raise RuntimeError(msg)
            return "done"
        cfg = fakes.make_cfg({"lead": fakes.member("claude", label="Leader")})   # D-5-2: an online non-backup
        cfg["leader_backups"] = []                                  # member WOULD take over; here nobody else exists
        room = self.room(cfg, fakes.FakeCaller({"lead": flaky}))
        room.last_plan = "plan"
        self.assertTrue(room.build())
        self.assertEqual(room.caller.names(), ["lead", "lead"])  # nobody to hand to: old rollback + retry

    def test_explicit_hands_off_builder_refused(self):
        cfg = fakes.make_cfg()
        cfg["agents"]["m1"]["hands_on"] = False
        room = self.room(cfg)
        room.last_plan = "plan"
        room.build("m1")
        self.assertNotIn("m1", room.caller.names())

    def test_verify_is_not_the_builder(self):
        room = self.room()
        room.last_plan = "plan"
        room.build()
        room.verify()
        self.assertEqual(room.caller.calls[-1]["name"] != "lead", True)
        self.assertFalse(room.caller.calls[-1]["can_write"])
        self.assertEqual(room.transcript[-1]["kind"], "verify")


class Undo(fakes.TempHome):
    def test_propose_undo_anchored_and_never_prompts_one_shot(self):
        room = self.room(interactive=False)
        with mock.patch("dtv9.room.ask", side_effect=AssertionError("must not prompt")), \
                mock.patch.object(room, "undo", side_effect=AssertionError("must not undo")) as u:
            room.maybe_proposed_undo("m1", "as he wrote PROPOSE UNDO #3 earlier")
            room.maybe_proposed_undo("m1", "My reason.\nPROPOSE UNDO #3\n")
            u.assert_not_called()
        self.assertIn("proposed rolling back to checkpoint #3", room.log_path.read_text())

    def test_propose_undo_interactive_line_start(self):
        room = self.room(interactive=True)
        with mock.patch.object(room, "undo") as u:
            room.maybe_proposed_undo("m1", "quoted: PROPOSE UNDO #2")
            u.assert_not_called()
            room.maybe_proposed_undo("m1", "PROPOSE UNDO #2 because tests broke")
            u.assert_called_once_with("2")

    def test_undo_round_before_any_round(self):
        room = self.room()
        with mock.patch("dtv9.room.warn") as w:
            room.undo("round")
        w.assert_called_with("Nothing to undo in the last round.")


@unittest.skipUnless(HAS_GIT, "git needed for checkpoints")
class RestoreBeforeRetry(fakes.TempHome):
    def test_dirty_retry_restores_and_keeps_partial(self):
        (self.project / "keep.txt").write_text("original")

        def leader(p, cw, cwd, n):
            if n == 1:
                (cwd / "half.txt").write_text("half done")
                (cwd / "keep.txt").write_text("mangled")
                raise RuntimeError("The read operation timed out")
            assert not (cwd / "half.txt").exists(), "retry must start on the restored files"
            assert (cwd / "keep.txt").read_text() == "original"
            return "done properly"
        room = self.room(fakes.make_cfg(blind_first=False), fakes.FakeCaller({"lead": leader}))
        room.round()
        self.assertIn("done properly", [e["text"].split("\n")[0] for e in room.transcript])
        labels = [lbl for _, _, lbl in room.cps.list(20)]
        self.assertTrue(any(lbl.startswith("partial: lead") for lbl in labels))
        self.assertIsNone(room.redo_cp)                           # not the human's undo stack

    def test_failover_restores_checkpoint(self):
        def leader(p, cw, cwd, n):
            (cwd / "broken.txt").write_text("x")
            raise RuntimeError("segfault")

        def backup(p, cw, cwd, n):
            assert not (cwd / "broken.txt").exists(), "backup must start on the restored files"
            return "backup decides"
        room = self.room(fakes.make_cfg(blind_first=False), fakes.FakeCaller({"lead": leader, "m1": backup}))
        room.round()
        self.assertIn("backup decides", [e["text"] for e in room.transcript])

    def test_venv_variants_excluded(self):
        (self.project / ".venv312" / "lib").mkdir(parents=True)
        (self.project / ".venv312" / "lib" / "big.py").write_text("x")
        (self.project / "env").mkdir()
        (self.project / "env" / "pyvenv.cfg").write_text("home = /usr")
        (self.project / "env" / "site.py").write_text("x")
        (self.project / "real.py").write_text("x")
        room = self.room()
        n = room.checkpoint("test")
        files = room.cps.files(n)
        self.assertIn("real.py", files)
        self.assertFalse([f for f in files if f.startswith((".venv312", "env/"))])
        self.assertNotIn(str(self.project), str(room.cps.dir))      # stored outside the project
        self.assertFalse((self.project / ".git").exists())

    def test_undo_round_after_build_before_any_round(self):
        """v1 crashed here ('Room' object has no attribute 'round_no') once a /build checkpoint existed."""
        room = self.room()
        room.last_plan = "plan"
        room.build()
        self.assertTrue(room.turn_cps)
        with mock.patch("dtv9.room.warn") as w:
            room.undo("round")
        w.assert_called_with("Nothing to undo in the last round.")

    def test_undo_after_clear(self):
        (self.project / "a.txt").write_text("v1")

        def leader(p, cw, cwd, n):
            (cwd / "a.txt").write_text("v2")
            return "changed a.txt"
        room = self.room(fakes.make_cfg(blind_first=False), fakes.FakeCaller({"lead": leader}))
        room.round()
        room.transcript.clear()
        with mock.patch("dtv9.room.ask", return_value="y"):
            room.undo("")
        self.assertEqual((self.project / "a.txt").read_text(), "v1")
        room.redo()
        self.assertEqual((self.project / "a.txt").read_text(), "v2")


if __name__ == "__main__":
    unittest.main()
