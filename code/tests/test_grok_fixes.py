"""Claude Code fixes for Grok's b3/b4 review (2026-12-27): G-b3-9 tool hint, G-b3-7/8 /clear + frozen chunks,
G-b4-5 pre-b4 findings rebuilt against the saved project. Fake members only."""
import tempfile
import unittest
from pathlib import Path

from dtv9 import config
from dtv9.api import restore_room
from dtv9.cli import handle_command
from dtv9.prefix import FrozenStore
from dtv9.room import Room


def make_room(home: Path, project: Path) -> Room:
    cfg, _ = config.load_config(home)
    return Room(cfg, project, home, caller=lambda *a, **k: "ok", interactive=False, lock_project=False,
                check_claude_cli=False)


class GrokFixes(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.home, self.proj = base / "home", base / "proj"
        self.home.mkdir()
        self.proj.mkdir()
        (self.proj / "a.py").write_text("x = 1\ny = 2\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tool_hint_back_in_live_prompt(self):          # G-b3-9
        room = make_room(self.home, self.proj)
        room.add("the owner", "brief", human=True)
        name = next(iter(room.agents))
        p = room.assemble(name, "say OK")
        self.assertIn(room._role_hint(name), p)
        self.assertLess(p.find(room.shared_prefix()[:200]), p.find(room._role_hint(name)))

    def test_clear_resets_frozen_head_and_never_reuses_a_chunk_name(self):   # G-b3-7/8
        room = make_room(self.home, self.proj)
        for r in range(3):
            room.round_no = r
            room.add("the owner" if r == 0 else next(iter(room.agents)), f"turn {r}", human=(r == 0))
        room.round_no = 3
        room.freeze_rounds()
        self.assertGreater(room.frozen.upto, 0)
        first = room.frozen.manifest[0]["file"]
        handle_command(room, "/clear")
        self.assertEqual(room.frozen.upto, 0)
        room.add("the owner", "after clear", human=True, round_no=0)
        name = next(iter(room.agents))
        self.assertIn("after clear", room.assemble(name, "say OK"))
        for r in range(1, 4):
            room.round_no = r
            room.add(name, f"new {r}")
        room.round_no = 4
        room.freeze_rounds()
        self.assertTrue(room.frozen.manifest)
        self.assertNotEqual(room.frozen.manifest[0]["file"], first)
        # resume: same directory, manifest lists only the post-clear chunk
        fs = FrozenStore(room.frozen.dir)
        fs.load(room.frozen.manifest)
        self.assertEqual(fs.upto, room.frozen.upto)
        self.assertGreaterEqual(fs.base + len(fs.manifest), 2)

    def test_empty_manifest_after_clear_continues_after_disk_chunks(self):
        d = Path(self.tmp.name) / "fz"
        d.mkdir()
        (d / "chunk-0001.txt").write_text("old")
        fs = FrozenStore(d)
        fs.load([])
        self.assertEqual(fs.base, 1)

    def test_pre_b4_findings_resolve_against_saved_project(self):   # G-b4-5
        room = make_room(self.home, None)
        state = {"transcript": [], "steps_done": ["factcheck"], "project_realpath": str(self.proj),
                 "last_factcheck": {"verified": ["x is 1 (a.py:1)"], "refuted": [], "unchecked": [],
                                    "checker": "grok"}}
        restore_room(room, state)
        self.assertIsNone(room.project)
        self.assertEqual([r["status"] for r in room.findings], ["VERIFIED"])


if __name__ == "__main__":
    unittest.main()


class GrokB7Fixes(unittest.TestCase):
    """Grok G-b7-1 / G-b7-2: standby RAM gate."""
    def setUp(self):
        from dtv9 import standby
        self.sb, self.g = standby, dict(config.TEAM["gemma"])

    def test_missing_loaded_gb_uses_team_default_in_check_ram(self):
        a = dict(self.g); a["loaded_gb"] = None
        empty = lambda url: {"models": []}
        self.assertTrue(self.sb.check_ram(a, {}, fetch=empty, meminfo=lambda: int(9e9))[0])
        self.assertFalse(self.sb.check_ram(a, {}, fetch=empty, meminfo=lambda: int(7e9))[0])
        a["model"] = "other-model"
        ok, why = self.sb.check_ram(a, {}, fetch=empty, meminfo=lambda: int(99e9))
        self.assertFalse(ok); self.assertIn("loaded_gb missing", why)

    def test_already_loaded_gemma_passes(self):
        ps = {"models": [{"name": self.g["model"]}]}
        ok, why = self.sb.ram_gate(self.g, {}, ps=ps, mem_avail=int(4e9))
        self.assertTrue(ok, why)
        ps2 = {"models": [{"name": self.g["model"]}, {"name": "qwen3.5:9b"}]}
        self.assertFalse(self.sb.ram_gate(self.g, {}, ps=ps2, mem_avail=int(99e9))[0])


class GrokB8Fixes(unittest.TestCase):
    """Grok G-b8-1/2/3: re-plan state is persisted; a stopped run stays stopped on --resume."""
    def _room(self):
        from dtv9.plan import Plan, PlanStep, parse_plan

        class R:
            def __init__(s):
                s.plan, s.outcomes, s.saves = Plan(steps=[PlanStep(id="s1", text="x")]), {}, []
            def log(s, *a): pass
            def persist(s): s.saves.append((s.plan.replan_count, s.plan.steps[0].stall_count if s.plan.steps else None))
            def consensus(s):
                s.plan = parse_plan("**Plan:**\n1. new A\n", keep=s.plan)
                return "t"
        return R()

    def test_stall_and_replan_are_persisted(self):
        from dtv9 import api
        r = self._room()
        api._replan_or_stop(r, True)
        self.assertEqual(r.saves[-1], (0, 1))                 # stall 1 on disk (G-b8-3)
        api._replan_or_stop(r, True)
        self.assertEqual(r.saves[-1][0], 1)                   # re-plan count on disk (G-b8-1)

    def test_stop_is_persisted(self):
        from dtv9 import api
        r = self._room()
        while api._replan_or_stop(r, True):
            pass
        self.assertIn("replan_stopped", r.outcomes)
        self.assertTrue(r.saves)

    def test_resume_with_stored_stop_runs_no_fix_loop(self):
        from dtv9 import api

        class R:
            fix_loop_no, project = 0, None
            outcomes = {"built": True, "tests_ok": False, "replan_stopped": "stall"}
            logs = []
            def log(s, *a): s.logs.append(a)
            def build(s, **k): raise AssertionError("fix loop must not run")

        class O:
            build, test, verify_strict, max_fix_loops, allow_test_edits = True, "t", False, 6, False
        r = R()
        api._run_fix_loops(r, O(), False)
        self.assertEqual(r.fix_loop_no, 0)
        self.assertTrue(any("stay stopped" in str(a) for a in r.logs))
