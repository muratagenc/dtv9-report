"""`dtv9 metrics` (--home honoured, --json) and `dtv9 doctor` (non-interactive, project checks)."""
import contextlib
import io
import json
import os

import fakes
from dtv9 import cli
from dtv9.doctor import doctor_main, project_checks

LOG = ("\n### opus — Opus [msg] — 2026-12-02T03:23:24 (5.0s)\n\nhello world\n"
       "\n### opus — Opus [consensus] — 2026-12-02T03:24:00 (7.5s)\n\nplan\n"
       "\n### chatgpt — ChatGPT [failed] — 2026-12-02T03:23:23 (1.0s)\n\nexit 1: HTTP 401 token_revoked\n"
       "\n### system [round] — 2026-12-02T03:23:20\n\nround 1: blind wall 12.5s, late=['m1']\n")


class Metrics(fakes.TempHome):
    def run_main(self, argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main(argv)
        return code, out.getvalue()

    def test_metrics_honors_home(self):
        """v2 cli.py:268-271 read only $DTV2_HOME; --home was ignored for `metrics`."""
        other = self.home.parent / "otherhome"
        (other / "sessions").mkdir(parents=True)
        (other / "sessions" / "20261202-032320.md").write_text(LOG)
        (self.home / "sessions").mkdir(exist_ok=True)
        for argv in (["metrics", "--home", str(other)], ["--home", str(other), "metrics"],
                     ["metrics", f"--home={other}"]):
            code, out = self.run_main(argv)
            self.assertEqual(code, 0)
            self.assertIn("20261202-032320.md", out, argv)
        code, out = self.run_main(["metrics"])                                     # $DTV9_HOME: empty
        self.assertNotIn("20261202-032320.md", out)

    def test_metrics_json(self):
        d = self.home / "sessions"
        d.mkdir()
        (d / "20261202-032320.md").write_text(LOG)
        (d / "20261202-032320.state.json").write_text(json.dumps(
            {"phase": "done", "round_no": 1, "fix_loop_no": 0, "result": {"exit_code": 0},
             "stats": {"opus": {"calls": 2, "prompt_bytes": 1000, "output_bytes": 200}}}))
        code, out = self.run_main(["metrics", "--json"])
        self.assertEqual(code, 0)
        j = json.loads(out)
        s = j["sessions"][0]
        self.assertEqual(s["phase_seconds"], {"msg": 5.0, "consensus": 7.5, "failed": 1.0})
        self.assertEqual(s["rounds"][0]["late"], ["m1"])
        self.assertEqual(s["state"]["bytes"]["opus"]["prompt_bytes"], 1000)
        self.assertEqual(j["aggregate"]["failures_by_cause"], {"permanent": 1})
        self.assertGreater(s["reply_bytes"], 0)

    def test_default_text_output_unchanged(self):
        d = self.home / "sessions"
        d.mkdir()
        (d / "20261202-032320.md").write_text(LOG)
        code, out = self.run_main(["metrics"])
        self.assertIn(f"{'session':<22}{'turns':>6}{'failed':>7}{'timed':>6}{'max s':>8}", out)
        self.assertIn("failures by cause: permanent 1", out)
        self.assertIn("independent rounds: 1", out)


class Doctor(fakes.TempHome):
    def test_doctor_subcommand_json_and_project_checks(self):
        (self.home / "config.json").write_text(json.dumps(fakes.make_cfg()))
        (self.project / ".debating.md").write_text("x" * 25000 + "\n<!-- dtv9: no-auto-fix -->\n")
        (self.project / "tests").mkdir()
        (self.project / "tests" / "test_x.py").write_text("")

        class Probe:
            def __init__(self, cfg, home, notes):
                self.cfg, self.home, self.notes = cfg, home, notes
                self.agents, self.benched, self.paused = cfg["agents"], {}, {}
                self.ready = lambda n, a: (True, "ok")

            def is_paused(self, n):
                return False
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor_main(["--no-probe", "--json", str(self.project)], make_room=Probe)
        self.assertEqual(code, 0)
        j = json.loads(out.getvalue())                                              # --json: only JSON
        text = "\n".join(j["lines"])
        self.assertIn("lead", text)
        self.assertIn("25", text)                                                    # rules size reported
        self.assertIn("opted out", text)
        self.assertIn("tests found", text)

    def test_project_checks_any_layout(self):
        cfg = fakes.make_cfg()
        lines = project_checks(self.project, cfg)
        self.assertTrue(any("no .debating.md" in ln for ln in lines))
        self.assertTrue(any("no tests found" in ln for ln in lines))
        self.assertTrue(project_checks(self.project / "missing", cfg)[0].startswith(" ✘"))

    def test_doctor_word_as_project_folder_still_works(self):
        """`dtv9 doctor` is a subcommand only when no folder called `doctor` exists here (like v2's metrics)."""
        cwd = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, cwd)
        (self.project / "doctor").mkdir()
        args = cli.parse_args(["doctor"])
        self.assertEqual(args.project, "doctor")
