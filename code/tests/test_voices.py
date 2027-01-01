"""claude_cli voices code paths (untested in v2, v2_ref/decisions.md:237), with a FAKE claude_cli.voices module.
Nothing here imports the real claude_cli."""
import datetime as dt
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from unittest import mock

import fakes
from dtv9.runner import Runner, account_of, agent_ready


@dataclass(frozen=True)
class FakeVoice:
    name: str
    build: bool = False


class FakeVoiceOut(RuntimeError):
    pass


def fake_voices(out=None, installed=True, boom=None, voices=None):
    m = types.ModuleType("claude_cli.voices")
    m.VOICES = voices if voices is not None else {"opus": FakeVoice("opus", build=True), "gem": FakeVoice("gem")}
    m.VoiceOut = FakeVoiceOut
    m.calls = []

    def out_until(name):
        if boom:
            raise boom
        return (out, "limit until later") if out else (None, "")
    m.out_until = out_until
    m.installed = lambda v: (installed, "claude CLI")

    def ask(name, prompt, *, system=None, mode="read", cwd=None, timeout=None, seat="voices"):
        m.calls.append({"name": name, "prompt": prompt, "system": system, "mode": mode, "seat": seat})
        if name == "gem" and prompt == "go out":
            raise FakeVoiceOut("Gemini is out until 14:30: limit")
        return types.SimpleNamespace(text=f"voice {name} says hi")
    m.ask = ask
    pkg = types.ModuleType("claude_cli")
    pkg.voices = m
    return {"claude_cli": pkg, "claude_cli.voices": m}


VOICE = {"type": "voice", "voice": "opus", "enabled": True, "label": "Opus voice", "timeout": 5}


class Ready(fakes.TempHome):
    def test_not_installed(self):
        with mock.patch.dict(sys.modules, {"claude_cli": None, "claude_cli.voices": None}):
            self.assertEqual(agent_ready("v", VOICE), (False, "claude_cli not installed"))

    def test_unknown_out_installed(self):
        with mock.patch.dict(sys.modules, fake_voices()):
            self.assertEqual(agent_ready("v", {**VOICE, "voice": "nope"}), (False, "unknown voice nope"))
            self.assertEqual(agent_ready("v", VOICE), (True, "ok"))
        with mock.patch.dict(sys.modules, fake_voices(out=dt.datetime(2030, 1, 1))):
            self.assertEqual(agent_ready("v", VOICE), (False, "limit until later"))
        with mock.patch.dict(sys.modules, fake_voices(installed=False)):
            self.assertEqual(agent_ready("v", VOICE), (False, "not ready: claude CLI"))

    def test_broken_voices_state_never_crashes(self):
        with mock.patch.dict(sys.modules, fake_voices(boom=ValueError("bad state file"))):
            ok, why = agent_ready("v", VOICE)
        self.assertFalse(ok)
        self.assertIn("voice check failed", why)

    def test_account_grouping(self):
        self.assertEqual(account_of("v", VOICE), "voice:opus")


class Calls(fakes.TempHome):
    def test_runner_strips_system_and_uses_debate_team_seat(self):
        cfg = fakes.make_cfg({"v": dict(VOICE)})
        mods = fake_voices()
        with mock.patch.dict(sys.modules, mods):
            out = Runner(cfg)("v", "SYS\n\nthe question", system="SYS", can_write=False, cwd=self.project)
            Runner(cfg)("v", "SYS build it", system="SYS", can_write=True, cwd=self.project)
        calls = mods["claude_cli.voices"].calls
        self.assertEqual(out, "voice opus says hi")
        self.assertEqual((calls[0]["prompt"], calls[0]["system"], calls[0]["mode"], calls[0]["seat"]),
                         ("the question", "SYS", "read", "debate-team"))
        self.assertEqual(calls[1]["mode"], "build")                    # opus voice can build

    def test_read_only_voice_never_builds(self):
        cfg = fakes.make_cfg({"g": {**VOICE, "voice": "gem"}})
        mods = fake_voices()
        with mock.patch.dict(sys.modules, mods):
            Runner(cfg)("g", "x", system="S", can_write=True, cwd=self.project)
        self.assertEqual(mods["claude_cli.voices"].calls[0]["mode"], "read")

    def test_voice_out_becomes_limit_error(self):
        from dtv9.limits import is_limit_error
        cfg = fakes.make_cfg({"g": {**VOICE, "voice": "gem"}})
        with mock.patch.dict(sys.modules, fake_voices()):
            with self.assertRaises(RuntimeError) as e:
                Runner(cfg)("g", "go out", system="S", can_write=False, cwd=self.project)
        self.assertTrue(is_limit_error(str(e.exception)))

    def test_room_voice_prompt_has_no_tool_instructions_and_can_build_rules(self):
        agents = {"lead": fakes.member("claude"), "v": dict(VOICE), "g": {**VOICE, "voice": "gem"}}
        with mock.patch.dict(sys.modules, fake_voices()):
            room = self.room(fakes.make_cfg(agents))
            ctx = room.context_block("v")
            self.assertNotIn("You can call list_files", ctx)            # v2 room.py:361-366 said they could
            self.assertIn("Base your reply on the project files shown above", ctx)
            self.assertTrue(room.can_build("v"))
            self.assertFalse(room.can_build("g"))
        with mock.patch.dict(sys.modules, {"claude_cli": None, "claude_cli.voices": None}):
            self.assertFalse(room.can_build("v"))
