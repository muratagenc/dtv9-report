"""v3 compatibility with every consumer of the transcripts and every project layout.

  * sharedlib/hub.py:123-128 (copied here as constants; never imported): `sorted(d.glob("*.md"), reverse=True)`
    then `re.search(r"(?s)\\[consensus\\].*", latest)`. The sidecars (.state.json, .state.json.prev, .lock) must
    never match *.md, and the consensus heading must be written exactly once.
  * v1 metrics.py:16 heading regex (copied) and dtv2's metrics.parse, loaded READ-ONLY from v2_ref/ (no bytecode
    written into v2_ref/): both must parse dtv9 logs exactly as v3's own metrics does.
  * no new heading kinds (the v1/v2 parsers are frozen).
  * cross-project .debating.md: a 10 KB file (excession-sized) is included in full; a file over the budget is cut
    WITH a warning; Python and non-Python projects get a profile line; nothing in the project is written.
"""
import contextlib
import importlib.util
import io
import json
import re
import sys
from pathlib import Path

import fakes
from dtv9 import cli, metrics

ROOT = Path(__file__).resolve().parent.parent
V2_PKG = ROOT / "v2_ref" / "dtv2"
HUB_CONSENSUS = re.compile(r"(?s)\[consensus\].*")                                  # hub.py:128
V1_HEAD = re.compile(r"^### (\S+) — .*?\[([a-z0-9_-]+)\] — (\S+)(?: \(([0-9.]+)s\))?\s*$")   # v1 metrics.py:16
V2_KINDS = {"msg", "consensus", "build", "verify", "test", "system", "limit", "round", "failed", "interrupted",
            "undo"}


def hub_latest(sessions: Path):
    files = sorted(sessions.glob("*.md"), reverse=True)[:8] if sessions.exists() else []   # hub.py:124
    return files


def load_v2_metrics():
    """dtv2's metrics module from v2_ref/, imported without writing any bytecode into v2_ref/."""
    name = "dtv2_ref_readonly"
    if f"{name}.metrics" in sys.modules:
        return sys.modules[f"{name}.metrics"]
    old = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location(name, V2_PKG / "__init__.py",
                                                      submodule_search_locations=[str(V2_PKG)])
        pkg = importlib.util.module_from_spec(spec)
        sys.modules[name] = pkg
        spec.loader.exec_module(pkg)
        return importlib.import_module(f"{name}.metrics")
    finally:
        sys.dont_write_bytecode = old


class Transcripts(fakes.TempHome):
    def full_run(self, extra=()):
        from dtv9.room import Room
        from dtv9.runner import LimitGate

        def make_room(cfg, project, home, **kw):
            return Room(fakes.make_cfg(), project, home, caller=fakes.FakeCaller(), ready=lambda n, a: (True, "ok"),
                        gate=LimitGate(sleep=lambda s: None, notify=lambda m: None), wait_link=lambda: None,
                        poll=0.01, **kw)
        with contextlib.redirect_stdout(io.StringIO()):
            code = cli.main([str(self.project), "--ask", "q", "--rounds", "2", "--build", "--verify", "--test",
                             "true", *extra], make_room=make_room)
        self.assertEqual(code, 0)
        return sorted((self.home / "sessions").glob("*.md"))[-1]

    def test_hub_glob_and_consensus_regex(self):
        md = self.full_run()
        sessions = self.home / "sessions"
        self.assertTrue((sessions / (md.stem + ".state.json")).exists())
        files = hub_latest(sessions)
        self.assertEqual(files, [md])                                                # sidecars never match *.md
        self.assertRegex(md.name, r"^\d{8}-\d{6}\.md$")
        m = HUB_CONSENSUS.search(files[0].read_text(errors="replace"))
        self.assertTrue(m)
        self.assertTrue(m.group(0).startswith("[consensus] — "))                    # starts AT the heading

    def test_consensus_header_written_once(self):
        md = self.full_run()
        heads = [ln for ln in md.read_text().splitlines() if ln.startswith("### ") and "[consensus]" in ln]
        self.assertEqual(len(heads), 1)

    def test_no_new_heading_kinds(self):
        md = self.full_run()
        kinds = {re.search(r"\[([a-z0-9_-]+)\] — ", ln).group(1) for ln in md.read_text().splitlines()
                 if ln.startswith("### ")}
        self.assertTrue(kinds <= V2_KINDS, kinds - V2_KINDS)

    def test_v1_and_v2_parsers_read_dtv9_logs(self):
        md = self.full_run()
        text = md.read_text()
        parsed = metrics.parse(text)
        members = {m.group(1) for m in map(V1_HEAD.match, text.splitlines()) if m}
        self.assertTrue({"lead", "m1", "m2"} <= members)
        self.assertTrue(any(t["kind"] == "consensus" for t in parsed))
        self.assertTrue(metrics.rounds(text))
        if (V2_PKG / "__init__.py").is_file():
            v2m = load_v2_metrics()
            self.assertEqual(v2m.parse(text), parsed)                               # golden: identical
            self.assertEqual(v2m.rounds(text), metrics.rounds(text))
            self.assertFalse((V2_PKG / "__pycache__").exists())                     # nothing written to v2_ref

    def test_stdout_transcript_line_and_json_modes(self):
        from dtv9.room import Room
        from dtv9.runner import LimitGate

        def make_room(cfg, project, home, **kw):
            return Room(fakes.make_cfg(), project, home, caller=fakes.FakeCaller(), ready=lambda n, a: (True, "ok"),
                        gate=LimitGate(sleep=lambda s: None, notify=lambda m: None), wait_link=lambda: None,
                        poll=0.01, **kw)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main([str(self.project), "--ask", "q"], make_room=make_room)
        self.assertRegex(out.getvalue(), r"(?m)^  transcript: .+\.md$")             # v1/v2 contract unchanged
        out = io.StringIO()
        rj = self.home / "r.json"
        with contextlib.redirect_stdout(out):
            code = cli.main([str(self.project), "--ask", "q", "--json", "--result-json", str(rj)], make_room=make_room)
        d = json.loads(out.getvalue())                                               # ONLY JSON on stdout
        self.assertEqual((code, d["exit_code"], d["ok"]), (0, 0, True))
        self.assertEqual(json.loads(rj.read_text())["transcript_path"], d["transcript_path"])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.main([str(self.project), "--ask", "q", "--result-json", str(rj)], make_room=make_room)
        self.assertIn("transcript: ", out.getvalue())                                # --result-json keeps stdout

    def test_json_on_unreadable_brief_is_exit_2(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = cli.main([str(self.project), "--ask", "@/nonexistent/brief.md", "--json"],
                            make_room=lambda cfg, p, h, **kw: __import__("dtv9.room").room.Room(
                                fakes.make_cfg(), p, h, caller=fakes.FakeCaller(), ready=lambda n, a: (True, "ok"),
                                **kw))
        self.assertEqual(code, 2)
        self.assertEqual(json.loads(out.getvalue())["exit_code"], 2)


class Projects(fakes.TempHome):
    def test_excession_sized_rules_included_in_full(self):
        rules = "# excession house rules\n" + ("Rule line with details. " * 420)        # ~10 KB
        self.assertGreater(len(rules), 10_000)
        (self.project / ".debating.md").write_text(rules)
        room = self.room()
        hr = room.house_rules()
        self.assertIn(rules, hr)
        self.assertNotIn("house rules continue", hr)

    def test_rules_over_budget_are_cut_with_warning(self):
        (self.project / ".debating.md").write_text("R" * 25_000 + "TAIL-MARKER")
        hr = self.room().house_rules()
        self.assertIn("house rules continue", hr)
        self.assertNotIn("TAIL-MARKER", hr)

    def test_python_and_non_python_profiles(self):
        from dtv9.workspace import profile_line, project_profile
        (self.project / "tests").mkdir()
        (self.project / "tests" / "test_a.py").write_text("")
        (self.project / "app.py").write_text("")
        (self.project / "BOARD.md").write_text("# board")
        pr = project_profile(self.project)
        self.assertEqual((pr["languages"], pr["has_tests"], pr["has_board"]), (["Python"], True, True))
        other = self.project.parent / "webapp"
        other.mkdir()
        (other / "index.js").write_text("")
        (other / "main.go").write_text("")
        line = profile_line(other)
        self.assertIn("JavaScript", line)
        self.assertIn("tests folder/files: none found", line)

    def test_project_is_never_written_by_read_only_runs(self):
        (self.project / ".debating.md").write_text("rules")
        before = sorted(p.name for p in self.project.rglob("*"))
        room = self.room(fakes.make_cfg(hands_on=False))
        room.add("Lead", "q", human=True)
        room.round()
        room.consensus()
        self.assertEqual(sorted(p.name for p in self.project.rglob("*")), before)
        self.assertFalse((self.project / ".git").exists())


class BadProject(__import__("unittest").TestCase):
    def test_missing_project_folder_exits_2_before_any_debate(self):
        from dtv9 import cli
        made = []
        rc = cli.main(["/nonexistent/folder", "--ask", "hi", "--home", __import__("tempfile").mkdtemp()],
                      make_room=lambda *a, **k: made.append(1))
        self.assertEqual(rc, 2)
        self.assertEqual(made, [])          # no room, no members called
