"""Transcript compatibility with v1 consumers (hub.py, v1 metrics.py), session file names, metrics,
/doctor warnings, missing shared libraries, the project lock."""
import datetime as dt
import importlib.util
import re
import sys
import unittest
from pathlib import Path
from unittest import mock

import fakes
from dtv9 import metrics
from dtv9.doctor import config_warnings
from dtv9.projectlock import ProjectLock
from dtv9.runner import account_of, agent_ready, api_route
from dtv9.session import SessionLog

V1_METRICS = Path(__file__).resolve().parent.parent / "v1_ref" / "metrics.py"
V1_HEAD = re.compile(r"^### (\S+) — .*?\[([a-z0-9_-]+)\] — (\S+)(?: \(([0-9.]+)s\))?\s*$")   # v1 metrics.py:16


class Transcript(fakes.TempHome):
    def test_headings_match_v1_metrics_regex(self):
        room = self.room()
        room.add("Lead", "q", human=True)
        room.round()
        room.consensus()
        text = room.log_path.read_text()
        heads = [ln for ln in text.splitlines() if ln.startswith("### ")]
        member_heads = [h for h in heads if V1_HEAD.match(h)]
        self.assertTrue(any("[consensus]" in h for h in member_heads))
        self.assertTrue(any(V1_HEAD.match(h).group(4) for h in member_heads))     # timed
        self.assertRegex(text, r"(?s)\[consensus\].*")                           # what hub.py extracts
        self.assertIn("round 1: blind wall", text)

    def test_v1_metrics_reads_dtv2_logs(self):
        if not V1_METRICS.exists():
            self.skipTest("v1_ref/metrics.py not present")
        sys.dont_write_bytecode = True                     # never write into v1_ref/
        spec = importlib.util.spec_from_file_location("v1_metrics_ro", V1_METRICS)
        v1m = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(v1m)
        room = self.room()
        room.add("Lead", "q", human=True)
        room.round()
        turns = v1m.parse(room.log_path.read_text())
        self.assertEqual(sorted(t["member"] for t in turns), ["lead", "m1", "m2"])
        self.assertEqual(len(v1m.rounds(room.log_path.read_text())), 1)

    def test_same_second_gets_next_second_not_suffix(self):
        sessions = self.home / "s"
        t = dt.datetime(2026, 12, 16, 3, 15, 0)
        times = iter([t, t, t + dt.timedelta(seconds=1)])
        a = SessionLog(sessions, clock=lambda: t)
        b = SessionLog(sessions, clock=lambda: next(times), sleep=lambda s: None)
        self.assertEqual(a.path.name, "20261216-031500.md")
        self.assertEqual(b.path.name, "20261216-031501.md")
        # hub.py: sorted(glob("*.md"), reverse=True)[0] is the newest
        self.assertEqual(sorted(sessions.glob("*.md"), reverse=True)[0], b.path)

    def test_metrics_failure_causes(self):
        log = self.home / "x.md"
        log.write_text("\n### chatgpt — ChatGPT [failed] — 2026-12-02T03:23:23 (1.0s)\n\nexit 1: HTTP 401 token_revoked\n"
                       "\n### opus — Opus [failed] — 2026-12-02T03:23:23 (2.0s)\n\nYou've hit your usage limit\n"
                       "\n### opus — Opus [msg] — 2026-12-02T03:23:24 (5.0s)\n\nhello\n")
        turns = metrics.parse(log.read_text())
        self.assertEqual([t["cause"] for t in turns], ["permanent", "limit", None])
        self.assertEqual(metrics.summarize(turns)["opus"]["median"], 5.0)


class DoctorAndLibs(fakes.TempHome):
    def test_allowedtools_mismatch_warns(self):
        cfg = {"agents": {"opus": {"debate_cmd": ["claude", "-p", "--tools", "Read,Grep", "--allowedTools", "WebSearch",
                                                  "--permission-mode", "dontAsk"]}}}
        self.assertTrue(any("Grep, Read" in w for w in config_warnings(cfg)))

    def test_agy_whole_disk_and_stale_note_warn(self):
        cfg = {"_note_no_api": "no AI APIs at all", "leader_backups": ["deepseek"],
               "agents": {"gemini": {"debate_cmd": ["agy", "--settings", '{"allow":["read_file(/)"]}']},
                          "deepseek": {"type": "api", "enabled": True, "hands_on": False}}}
        ws = " ".join(config_warnings(cfg))
        self.assertIn("whole disk", ws)
        self.assertIn("out of date", ws)
        self.assertIn("hands-off", ws)

    def test_missing_sharedlib_not_ready(self):
        a = {"type": "api", "enabled": True, "routes": [{"base_url": "x", "model": "m", "api_key_env": "K"}]}
        o = {"type": "api", "api": "ollama", "model": "q", "base_url": "http://127.0.0.1:1"}
        with mock.patch.dict(sys.modules, {"sharedlib": None, "sharedlib.aiapi": None, "sharedlib.ollama": None}):
            self.assertIsNone(api_route(a))
            self.assertEqual(agent_ready("d", a), (False, "sharedlib not installed (needed for API members)"))
            self.assertFalse(agent_ready("q", o)[0])
            self.assertEqual(account_of("d", a), "K")

    def test_doctor_runs_without_crashing(self):
        from dtv9.doctor import run_doctor
        room = self.room()
        with mock.patch("dtv9.doctor.say"), mock.patch("dtv9.doctor.warn"), mock.patch("dtv9.doctor.info"):
            lines = run_doctor(room, probe_versions=False)
        self.assertEqual(len([ln for ln in lines if "[on ]" in ln]), 3)


class Lock(fakes.TempHome):
    def test_second_run_on_same_project_is_refused_fast(self):
        a, b = ProjectLock(self.home, self.project), ProjectLock(self.home, self.project)
        self.assertTrue(a.try_acquire())
        self.assertFalse(b.acquire(0))
        self.assertEqual(b.holder().get("project"), str(self.project.resolve()))
        a.release()
        self.assertTrue(b.try_acquire())
        b.release()
        self.assertTrue(str(a.path).startswith(str(self.home)))          # lock lives in DTV9_HOME, not the project


if __name__ == "__main__":
    unittest.main()
