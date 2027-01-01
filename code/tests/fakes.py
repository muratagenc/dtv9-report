"""Fake members and temporary homes for tests. NOTHING here calls an AI, the network, or real ~/.config.
Ported from v2_ref/tests/fakes.py: module names dtv2 -> dtv9, env vars DTV2_* -> DTV9_*, plus DTV9_V2_HOME and HOME."""
from __future__ import annotations

import copy
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from dtv9.config import DEFAULT_CONFIG  # noqa: E402
from dtv9.room import Room  # noqa: E402
from dtv9.runner import LimitGate  # noqa: E402


def member(cmd: str = "claude", **kw) -> dict:
    a = {"type": "cli", "enabled": True, "label": kw.pop("label", "Fake"), "hands_on": True,
         "debate_cmd": [cmd, "-p"], "build_cmd": [cmd, "-p"], "probe_cmd": [cmd, "-p"], "timeout": 5}
    # probe_cmd: as a loaded config has it (config.normalize backfills it for known CLIs)
    a.update(kw)
    return a


def make_cfg(agents: dict | None = None, **over) -> dict:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["agents"] = agents if agents is not None else {
        "lead": member("claude", label="Leader"),
        "m1": member("agy", label="Member one"),
        "m2": member("codex", label="Member two"),
    }
    cfg["leader"] = "lead"
    cfg["fact_check"] = False      # step 2 flipped the product default ON; earlier tests opt in explicitly
    cfg["evidence_fetch"] = False  # no network in tests (FetchStore takes a fake opener where needed)
    cfg["local_fit_for_task"] = False  # D-5-3: tests never touch the real Ollama / Hugging Face
    cfg["leader_backups"] = [n for n in cfg["agents"] if n != "lead"]
    cfg.update(over)
    return cfg


class FakeCaller:
    """behaviours[name] = function(prompt, can_write, cwd, n) -> text (or raise). n = 1 for the first call."""

    def __init__(self, behaviours: dict | None = None, default: str = "ok, my reply"):
        self.behaviours = behaviours or {}
        self.default = default
        self.calls: list[dict] = []
        self.counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def __call__(self, name, prompt, *, system, can_write, cwd):
        with self._lock:
            self.counts[name] = self.counts.get(name, 0) + 1
            n = self.counts[name]
            self.calls.append({"name": name, "prompt": prompt, "system": system, "can_write": can_write, "cwd": cwd})
        fn = self.behaviours.get(name)
        if fn is None:
            return f"{self.default} ({name})"
        return fn(prompt, can_write, cwd, n)

    def names(self) -> list[str]:
        return [c["name"] for c in self.calls]


ENV_KEYS = ("DTV9_HOME", "DTV9_V1_HOME", "DTV9_V2_HOME", "DTV9_V3_HOME", "DTV9_V4_HOME", "HOME")


class TempHome(unittest.TestCase):
    """Each test gets a temporary DTV9_HOME, temporary 'v1'/'dtv2'/'dtv3' homes, a temporary project folder, and a
    temporary HOME (so ~ expands inside the temp folder: no test can reach the real ~/.config)."""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        base = Path(self._td.name)
        self.home, self.v1home, self.project = base / "home", base / "v1home", base / "proj"
        self.v2home, self.v3home, self.fakehome = base / "v2home", base / "v3home", base / "userhome"
        self.v4home = base / "v4home"
        for p in (self.home, self.v1home, self.project, self.v2home, self.v3home, self.v4home, self.fakehome):
            p.mkdir()
        self._env = {k: os.environ.get(k) for k in ENV_KEYS}
        os.environ["DTV9_HOME"] = str(self.home)
        os.environ["DTV9_V1_HOME"] = str(self.v1home)
        os.environ["DTV9_V2_HOME"] = str(self.v2home)
        os.environ["DTV9_V3_HOME"] = str(self.v3home)
        os.environ["DTV9_V4_HOME"] = str(self.v4home)
        os.environ["HOME"] = str(self.fakehome)

    def tearDown(self):
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._td.cleanup()

    def room(self, cfg=None, caller=None, project=True, interactive=False, sleep=None, **kw) -> Room:
        cfg = cfg or make_cfg()
        caller = caller or FakeCaller()
        gate = LimitGate(sleep=sleep or (lambda s: None), notify=lambda m: None)
        r = Room(cfg, self.project if project else None, self.home, caller=caller,
                 ready=kw.pop("ready", lambda n, a: (True, "ok")), interactive=interactive, gate=gate,
                 wait_link=kw.pop("wait_link", lambda: None), poll=0.01, **kw)
        self.addCleanup(r.close)
        return r
