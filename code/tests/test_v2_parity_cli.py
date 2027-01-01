"""CLI parity with v1 `debating`: flags, defaults, exit codes, the `transcript:` line, REPL commands."""
import contextlib
import io
import os
import unittest
from unittest import mock

import fakes
from dtv9 import cli
from dtv9.cli import handle_command, parse_args


def run_main(argv, caller=None, cfg=None, ready=None):
    """cli.main with a fake room factory (fake members; temp home from TempHome env)."""
    caller = caller or fakes.FakeCaller()
    made = {}

    def make_room(cfg_loaded, project, home, **kw):
        from dtv9.room import Room
        from dtv9.runner import LimitGate
        use = cfg or cfg_loaded
        for k in ("mode", "wait_on_limit"):
            if k in cfg_loaded:
                use[k] = cfg_loaded[k]
        r = Room(use, project, home, caller=caller, ready=ready or (lambda n, a: (True, "ok")),
                 gate=LimitGate(sleep=lambda s: None, notify=lambda m: None), wait_link=lambda: None, poll=0.01, **kw)
        made["room"] = r
        return r
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = cli.main(argv, make_room=make_room)
    return code, out.getvalue(), made.get("room")


class Flags(fakes.TempHome):
    def test_v1_flags_and_defaults(self):
        a = parse_args(["proj", "--ask", "@b.md", "--rounds", "3", "--consensus", "--build", "--test", "pytest",
                        "--off", "x,y", "--as-name", "Q", "--parallel", "--wait-on-limit"])
        self.assertEqual((a.project, a.ask, a.rounds, a.test, a.off, a.as_name), ("proj", "@b.md", 3, "pytest", "x,y", "Q"))
        self.assertTrue(a.consensus and a.build and a.parallel and a.wait_on_limit)
        d = parse_args([])
        self.assertEqual((d.rounds, d.off, d.as_name, d.verify, d.home), (1, "", "", False, None))

    def test_bad_flag_combinations(self):
        for argv in (["--build"], ["--consensus"], ["--test", "x"], ["--ask", "x", "--rounds", "0"]):
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
                parse_args(argv)
            self.assertEqual(e.exception.code, 2, argv)


class OneShot(fakes.TempHome):
    def brief(self, text="Do the thing"):
        p = self.project / "brief.md"
        p.write_text(text)
        return "@" + str(p)

    def test_ok_prints_transcript_line(self):
        code, out, room = run_main([str(self.project), "--ask", self.brief()], cfg=fakes.make_cfg())
        self.assertEqual(code, 0)
        self.assertIn(f"  transcript: {room.log_path}", out)
        self.assertRegex(room.log_path.name, r"^\d{8}-\d{6}\.md$")

    def test_unreadable_brief_is_2(self):
        code, _, _ = run_main([str(self.project), "--ask", "@/nonexistent/brief.md"], cfg=fakes.make_cfg())
        self.assertEqual(code, 2)

    def test_nobody_ready_is_2(self):
        code, _, _ = run_main([str(self.project), "--ask", "hi"], cfg=fakes.make_cfg(),
                              ready=lambda n, a: (False, "missing"))
        self.assertEqual(code, 2)

    def test_failed_consensus_skips_build_exit_1(self):
        def fail(p, cw, cwd, n):
            raise RuntimeError("crash")
        caller = fakes.FakeCaller({n: fail for n in ("lead", "m1", "m2")})
        code, _, room = run_main([str(self.project), "--ask", "hi", "--build"], caller, fakes.make_cfg())
        self.assertEqual(code, 3)          # 2026-12-24: everyone keeps failing -> all dropped -> no team -> stop
        log = room.log_path.read_text()
        self.assertNotIn("[build]", log)                                 # nobody built
        self.assertFalse(any("Implement the agreed plan" in c["prompt"] for c in caller.calls))
        self.assertIn("NO TEAM", log)

    def test_test_fail_is_1_and_pass_is_0(self):
        code, _, _ = run_main([str(self.project), "--ask", "hi", "--test", "exit 3"], cfg=fakes.make_cfg())
        self.assertEqual(code, 1)
        code, _, _ = run_main([str(self.project), "--ask", "hi", "--test", "true"], cfg=fakes.make_cfg())
        self.assertEqual(code, 0)

    def test_rounds_2plus_are_sequential_followups(self):
        caller = fakes.FakeCaller()
        run_main([str(self.project), "--ask", "hi", "--rounds", "3"], caller, fakes.make_cfg())
        blind = [c for c in caller.calls if "INDEPENDENT ROUND" in c["prompt"]]
        self.assertEqual(len(blind), 2)                                  # m1 + m2 in round 1 only
        self.assertEqual(len(caller.calls), 9)

    def test_verify_flag(self):
        caller = fakes.FakeCaller()
        _, _, room = run_main([str(self.project), "--ask", "hi", "--build", "--verify"], caller, fakes.make_cfg())
        self.assertEqual(room.transcript[-1]["kind"], "verify")

    def test_off_unknown_warns(self):
        with mock.patch("dtv9.cli.warn") as w:
            run_main([str(self.project), "--ask", "hi", "--off", "nobody"], cfg=fakes.make_cfg())
        self.assertTrue(any("nobody" in str(c) for c in w.call_args_list))


class Repl(fakes.TempHome):
    def test_commands(self):
        room = self.room()
        with contextlib.redirect_stdout(io.StringIO()):
            handle_command(room, "/rond")
            self.assertEqual(room.round_no, 0)                           # typo runs nothing
            handle_command(room, "/wait on")
            self.assertTrue(room.cfg["wait_on_limit"])
            handle_command(room, "/blind off")
            self.assertFalse(room.cfg["blind_first"])
            handle_command(room, "/hands off")
            self.assertFalse(room.cfg["hands_on"])
            handle_command(room, "/trust on")
            self.assertFalse(room.cfg["confirm_commands"])
            handle_command(room, "/off m1")
            self.assertNotIn("m1", room.active())
            handle_command(room, "/leader m2")
            self.assertEqual(room.leader(), "m2")
            self.assertFalse(handle_command(room, "/quit"))
            for cmd in ("/help", "/who", "/agents", "/checkpoints", "/log", "/clear", "/mode parallel",
                        "/builder rotate", "/moderator leader", "/redo"):
                self.assertTrue(handle_command(room, cmd), cmd)

    def test_build_command_needs_consensus_unless_forced(self):
        room = self.room()
        with contextlib.redirect_stdout(io.StringIO()):
            handle_command(room, "/build")
            self.assertEqual(room.caller.calls, [])
            handle_command(room, "/build force")
        self.assertTrue(room.caller.calls[-1]["can_write"])

    def test_metrics_subcommand(self):
        os.environ["DTV9_HOME"] = str(self.home)
        (self.home / "sessions").mkdir(exist_ok=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(["metrics"]), 0)
        self.assertIn("member", out.getvalue())


if __name__ == "__main__":
    unittest.main()
