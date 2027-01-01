"""b2 (design2 §1a): per-call token accounting, JSON peel before the empty/exit/limit checks, kind=call lines,
progress totals; plus the b2 extras (session file modes, G79, G83). Fake processes only: no real AI calls."""
import json
import os
import stat
import subprocess
import threading
import unittest
from pathlib import Path
from unittest import mock

import fakes
from dtv9 import progress as progress_mod
from dtv9 import quality, runner
from dtv9.limits import check_reply, is_limit_error
from dtv9.session import SessionLog

LIMIT = "You've hit your limit · resets 1:12am (Dec 17)"
USAGE = {"input_tokens": 11, "cache_creation_input_tokens": 2200, "cache_read_input_tokens": 3300,
         "output_tokens": 44}


def envelope(result="the answer", usage=USAGE, is_error=False, **extra) -> str:
    env = {"type": "result", "subtype": "success", "is_error": is_error, "num_turns": 3, "usage": usage, **extra}
    if result is not None:
        env["result"] = result
    return json.dumps(env)


def fake_run(stdout: str, rc: int = 0, stderr: str = "", seen=None):
    def run_group(cmd, **kw):
        if seen is not None:
            seen.append(cmd)
        return subprocess.CompletedProcess(cmd, rc, stdout, stderr)
    return run_group


class CliRunner:
    """Runs the REAL Runner/_run_cli_once with run_group faked (claude_cli disabled -> run_group path)."""

    def __init__(self, stdout, rc=0, stderr="", seen=None):
        self.patches = [mock.patch.object(runner, "optional", lambda m: None),
                        mock.patch.object(runner, "run_group", fake_run(stdout, rc, stderr, seen))]

    def __enter__(self):
        for p in self.patches:
            p.start()

    def __exit__(self, *a):
        for p in self.patches:
            p.stop()


class Peel(unittest.TestCase):
    def test_peel_unit(self):
        text, usage, err = runner.peel_cli_json(envelope())
        self.assertEqual(text, "the answer")
        self.assertEqual(usage, {**USAGE, "num_turns": 3})
        self.assertFalse(err)

    def test_flag_added_to_claude_only_and_never_overrides(self):
        cmd, _ = runner.build_command(fakes.member("claude"), "p", False, Path("/tmp"))
        self.assertEqual(cmd[-2:], ["--output-format", "json"])
        cmd, _ = runner.build_command(fakes.member("claude"), "p", True, Path("/tmp"))       # build_cmd too
        self.assertIn("json", cmd)
        a = fakes.member("claude", debate_cmd=["claude", "-p", "--output-format", "stream-json"])
        cmd, _ = runner.build_command(a, "p", False, Path("/tmp"))
        self.assertEqual(cmd.count("--output-format"), 1)
        self.assertIn("stream-json", cmd)
        for prog in ("agy", "codex", "grok"):
            cmd, _ = runner.build_command(fakes.member(prog), "p", False, Path("/tmp"))
            self.assertNotIn("json", cmd)

    def test_non_claude_stdout_untouched_even_if_json(self):
        a = fakes.member("codex")
        with CliRunner(envelope()):
            out = runner.run_cli(a, "p", False, Path("/tmp"))
        self.assertEqual(out, envelope())          # never sniff JSON: only the flagged Claude path peels
        self.assertIsNone(runner.take_usage())

    # §1a test 4
    def test4_is_error_limit_raises_limit_error(self):
        with CliRunner(envelope(LIMIT, is_error=True), rc=1):
            with self.assertRaises(RuntimeError) as cm:
                runner.run_cli(fakes.member("claude"), "p", False, Path("/tmp"))
        self.assertTrue(is_limit_error(str(cm.exception)))
        self.assertEqual(cm.exception.output, LIMIT)               # err.output is the peeled text, not JSON

    def test4_is_error_exit0_also_raises(self):
        with CliRunner(envelope(LIMIT, is_error=True), rc=0):
            with self.assertRaises(RuntimeError) as cm:
                runner.run_cli(fakes.member("claude"), "p", False, Path("/tmp"))
        self.assertTrue(str(cm.exception).startswith("exit 1: "))

    # §1a tests 5 and 6
    def test5_6_limit_text_in_result_fails_check_after_peel(self):
        long_env = envelope(LIMIT, pad="x" * 500)
        self.assertGreater(len(long_env), 400)
        for env in (envelope(LIMIT), long_env):
            check_reply(env)                                           # the raw envelope slips through...
            with CliRunner(env):
                r = runner.Runner(fakes.make_cfg({"c": fakes.member("claude")}))
                with self.assertRaises(RuntimeError) as cm:            # ...the peeled result does not
                    r("c", "p", system="", can_write=False, cwd=Path("/tmp"))
            self.assertTrue(is_limit_error(str(cm.exception)), str(cm.exception))

    # §1a test 7
    def test7_empty_result_is_empty_reply(self):
        with CliRunner(envelope("")):
            with self.assertRaises(RuntimeError) as cm:
                runner.run_cli(fakes.member("claude"), "p", False, Path("/tmp"))
        self.assertIn("returned an empty reply", str(cm.exception))

    # §1a test 10
    def test10_missing_or_nonstring_result_is_failure_not_empty(self):
        for env in (envelope(None), envelope(["a"]), envelope(None, subtype="error_max_turns")):
            with CliRunner(env):
                with self.assertRaises(RuntimeError) as cm:
                    runner.run_cli(fakes.member("claude"), "p", False, Path("/tmp"))
            self.assertNotIn("empty reply", str(cm.exception))
            self.assertIn("no text `result`", str(cm.exception))

    def test_parallel_threads_keep_their_own_usage(self):
        got = {}

        def worker(name, n):
            u = {k: n for k in runner.USAGE_FIELDS}
            runner._usage_tls.info = {"claude": True, "usage": u}
            threading.Event().wait(0.05)                     # let the other thread overwrite a shared slot
            got[name] = runner.take_usage()
        ts = [threading.Thread(target=worker, args=(f"m{n}", n)) for n in (1, 2)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(got["m1"]["usage"]["input_tokens"], 1)
        self.assertEqual(got["m2"]["usage"]["input_tokens"], 2)


class RoomAccounting(fakes.TempHome):
    """The Room with the REAL Runner (process faked) for Claude, a FakeCaller-like caller for the rest."""

    def calls(self):
        return [r for r in quality.load_records(self.home) if r.get("kind") == "call"]

    def claude_room(self):
        cfg = fakes.make_cfg({"c": fakes.member("claude", label="Claude"), "o": fakes.member("codex")})
        cfg["leader"], cfg["leader_backups"] = "c", ["o"]
        return self.room(cfg=cfg, caller=runner.Runner(cfg))

    # §1a tests 1 and 8
    def test1_8_usage_logged_separately_transcript_has_result(self):
        before = quality.member_scores(self.home)
        result = "Ünïcode answer ✓"
        room = self.claude_room()
        with CliRunner(envelope(result)):
            text, _ = room.call("c", "the prompt", "readonly")
        self.assertEqual(text, result)                                   # transcript gets `result`, not JSON
        (rec,) = self.calls()
        self.assertEqual(rec["usage"], {**USAGE, "num_turns": 3})          # four ints kept separate
        for k in runner.USAGE_FIELDS:
            self.assertIsInstance(rec["usage"][k], int)
        self.assertEqual(rec["output_bytes"], len(result.encode("utf-8")))     # test 8: bytes of result
        self.assertNotIn("est_tokens", rec)
        self.assertEqual(room.stats["c"]["cache_read_input_tokens"], 3300)
        self.assertEqual(quality.member_scores(self.home), before)        # session counts unchanged

    # §1a test 2
    def test2_plain_text_claude_ok_usage_missing(self):
        room = self.claude_room()
        with CliRunner("plain reply"):
            text, _ = room.call("c", "p", "readonly")
        self.assertEqual(text, "plain reply")
        (rec,) = self.calls()
        self.assertIsNone(rec["usage"])
        self.assertEqual(room.stats["c"]["usage_missing"], 1)

    # §1a test 9
    def test9_truncated_json_falls_back_to_raw(self):
        trunc = envelope("a long enough reply to look real")[:-20]
        room = self.claude_room()
        with CliRunner(trunc):
            text, _ = room.call("c", "p", "readonly")
        self.assertEqual(text, trunc.strip())              # raw text, stripped exactly as today
        (rec,) = self.calls()
        self.assertIn("usage", rec)
        self.assertIsNone(rec["usage"])

    # plan item 2a (synthesis §3.2): pins the CURRENT rule until the Lead decides (Q2): a truncated envelope is
    # accepted as the raw reply, passes check_reply, usage null. If the Lead picks "fail + retry", change this test.
    def test_truncated_envelope_raw_reply_passes_check_reply(self):
        trunc = '{"type":"result","subtype":"success","is_error":false,"result":"half an ans'
        with CliRunner(trunc):
            r = runner.Runner(fakes.make_cfg({"c": fakes.member("claude")}))
            text = r("c", "p", system="", can_write=False, cwd=Path("/tmp"))
            info = runner.take_usage()
        self.assertEqual(text, trunc)
        self.assertEqual(check_reply(text), trunc)
        self.assertEqual(info, {"claude": True, "usage": None})

    # plan item 2b: the `--output-format=json` form is not double-injected AND is peeled (usage recorded)
    def test_equals_form_json_flag_is_peeled(self):
        a = fakes.member("claude", debate_cmd=["claude", "-p", "--output-format=json"])
        seen = []
        with CliRunner(envelope(), seen=seen):
            out = runner.run_cli(a, "p", False, Path("/tmp"))
            info = runner.take_usage()
        self.assertEqual(sum(x.startswith("--output-format") for x in seen[0]), 1)
        self.assertEqual(out, "the answer")
        self.assertEqual(info["usage"], {**USAGE, "num_turns": 3})
        b = fakes.member("claude", debate_cmd=["claude", "-p", "--output-format=stream-json"])
        with CliRunner(envelope()):
            self.assertEqual(runner.run_cli(b, "p", False, Path("/tmp")), envelope())   # not json: untouched
            self.assertIsNone(runner.take_usage()["usage"])

    # plan item 2c: grok (`--output-format plain`) through the REAL Runner: untouched, est_tokens, no usage
    def test_grok_plain_passthrough_gets_est_tokens(self):
        cfg = fakes.make_cfg({"c": fakes.member("claude"),
                              "g": fakes.member("grok", debate_cmd=["grok", "-p", "--output-format", "plain"])})
        cfg["leader"], cfg["leader_backups"] = "c", ["g"]
        room = self.room(cfg=cfg, caller=runner.Runner(cfg))
        reply = envelope("looks like JSON but grok is never peeled")
        seen = []
        with CliRunner(reply, seen=seen):
            text, _ = room.call("g", "y" * 100, "readonly")
        self.assertEqual(text, reply)
        self.assertEqual(seen[0].count("--output-format"), 1)
        self.assertIn("plain", seen[0])
        (rec,) = self.calls()
        self.assertNotIn("usage", rec)
        self.assertEqual(rec["est_tokens"], (rec["prompt_bytes"] + rec["output_bytes"]) // 4)
        self.assertEqual(rec["output_bytes"], len(reply.encode("utf-8")))

    # §1a test 3
    def test3_non_claude_records_bytes_and_est_tokens(self):
        room = self.room(caller=fakes.FakeCaller({"m2": lambda p, w, c, n: "x" * 400}))
        room.call("m2", "y" * 100, "readonly")
        (rec,) = self.calls()
        self.assertEqual((rec["prompt_bytes"], rec["output_bytes"]), (100, 400))
        self.assertEqual(rec["est_tokens"], 125)
        self.assertIn("[hypothesis]", rec["est_label"])
        self.assertNotIn("usage", rec)

    def test_failed_call_logged_not_ok(self):
        room = self.room(caller=fakes.FakeCaller({"m2": lambda p, w, c, n: (_ for _ in ()).throw(
            RuntimeError("could not run codex: nope"))}))
        with self.assertRaises(RuntimeError):
            room.call("m2", "p", "readonly")
        self.assertFalse(self.calls()[-1]["ok"])

    def test_progress_running_totals(self):
        p = progress_mod.DebateProgress(self.home, session="t", project="p")
        p.add_call(prompt_bytes=10, output_bytes=20, usage=USAGE)
        p.add_call(prompt_bytes=4, output_bytes=4, est_tokens=2)
        d = json.loads((self.home / "progress.json").read_text())
        self.assertEqual(d["tokens"]["calls"], 2)
        self.assertEqual(d["tokens"]["cache_read_input_tokens"], 3300)
        self.assertEqual(d["tokens"]["est_tokens"], 2)

    def test_skip_writer(self):
        quality.record_skip(self.home, member="m1", reason="nothing new", round_no=2)
        (rec,) = [r for r in quality.load_records(self.home) if r.get("kind") == "skip"]
        self.assertEqual((rec["member"], rec["reason"], rec["round"]), ("m1", "nothing new", 2))


class Extras(fakes.TempHome):
    def test_session_file_and_dir_are_private(self):
        old = os.umask(0o022)
        try:
            log = SessionLog(self.home / "sessions")
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(log.path).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(log.path.parent).st_mode), 0o700)

    def test_existing_session_tightened_on_resume(self):
        d = self.home / "sessions"
        d.mkdir(mode=0o755)
        os.chmod(d, 0o755)
        f = d / "20260101-000000.md"
        f.write_text("x")
        os.chmod(f, 0o644)
        SessionLog.open_existing(f)
        self.assertEqual(stat.S_IMODE(os.stat(f).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o700)

    def test_state_sidecar_is_0600(self):
        from dtv9.state import StateStore
        old = os.umask(0o022)
        try:
            s = StateStore(self.home / "x.state.json")
            s.save({"a": 1})
        finally:
            os.umask(old)
        self.assertEqual(stat.S_IMODE(os.stat(self.home / "x.state.json").st_mode), 0o600)

    def test_g83_clear_resets_b1_fields(self):
        from dtv9 import cli
        room = self.room()
        room.last_test_output, room.last_reviewer, room.last_builder = "out", "m1", "lead"
        cli.handle_command(room, "/clear")
        self.assertIsNone(room.last_test_output)
        self.assertIsNone(room.last_reviewer)
        self.assertIsNone(room.last_builder)


class Crash(BaseException):
    pass


class G79(fakes.TempHome):
    def test_failed_checker_not_marked_done_and_rerun_on_resume(self):
        import contextlib
        import io
        from dtv9 import cli
        from dtv9.room import Room
        from dtv9.runner import LimitGate
        from dtv9.state import StateStore
        (self.home / "config.json").write_text(json.dumps(fakes.make_cfg(blind_first=False)))
        fc = {"fail": True, "runs": 0}

        def any_member(prompt, can_write, cwd, n):
            if "UNCHECKED: [member]" in prompt:
                fc["runs"] += 1
                if fc["fail"]:
                    raise RuntimeError("exit 2: checker crashed")
                return "VERIFIED: [m1] fine (a.txt:1)"
            if "synthesis" in prompt:
                if fc["fail"]:
                    raise Crash()                               # interrupted run -> resume
                return "Consensus plan: ok."
            return f"reply {n}"
        caller = fakes.FakeCaller({k: any_member for k in ("lead", "m1", "m2")})

        def run(argv):
            def make_room(cfg, project, home, **kw):
                return Room(cfg, project, home, caller=caller, ready=lambda n, a: (True, "ok"),
                            gate=LimitGate(sleep=lambda s: None, notify=lambda m: None), wait_link=lambda: None,
                            poll=0.01, **kw)
            with contextlib.redirect_stdout(io.StringIO()):
                return cli.main(argv, make_room=make_room)
        with self.assertRaises(Crash):
            run([str(self.project), "--ask", "audit", "--rounds", "1", "--fact-check", "--consensus"])
        md = sorted((self.home / "sessions").glob("*.md"))[-1]
        st, _ = StateStore.for_log(md).load()
        self.assertGreaterEqual(fc["runs"], 1)
        self.assertNotIn("factcheck", st["steps_done"])
        fc["fail"], before = False, fc["runs"]
        self.assertEqual(run(["--resume", "latest"]), 0)
        st, _ = StateStore.for_log(md).load()
        self.assertGreater(fc["runs"], before)                 # the check really ran again
        self.assertIn("factcheck", st["steps_done"])


if __name__ == "__main__":
    unittest.main()
