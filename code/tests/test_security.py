"""Security fixes: JSON-parsed agy deny rules (D3-05) and fd-jailed writes (D3-09)."""
import json
import os
from pathlib import Path

import fakes
from dtv9.config import agy_missing_denies, agy_reads_everything, normalize_agent, secret_denies
from dtv9.doctor import config_warnings
from dtv9.workspace import Workspace


def agy(settings) -> list:
    return ["agy", "--model", "gemini-4-neon-high", "--settings",
            settings if isinstance(settings, str) else json.dumps(settings), "-p", "{prompt}"]


class AgyDeny(fakes.TempHome):
    def test_agy_empty_deny_hardened(self):
        """v2 config.py:177 only looked for the TEXT '"deny"', so "deny": [] passed as safe."""
        cmd = agy({"toolPermission": "strict", "permissions": {"allow": ["read_file(/)"], "deny": []}})
        self.assertTrue(agy_reads_everything(cmd))
        self.assertEqual(len(agy_missing_denies(cmd)), len(secret_denies()))
        notes = normalize_agent("gemini", {"debate_cmd": cmd})
        self.assertTrue(notes)
        st = json.loads(cmd[4])
        self.assertEqual(st["permissions"]["allow"], ["read_file(/)"])          # agy needs it (canary)
        for d in secret_denies():
            self.assertIn(d, st["permissions"]["deny"])
        self.assertFalse(agy_reads_everything(cmd))

    def test_old_config_missing_some_denies_is_completed_keeping_user_rules(self):
        home = Path("~").expanduser()
        partial = [f"read_file({home}/.config/sharedlib)", f"read_file({home}/.config/debating)",
                   f"read_file({home}/.config/dtv2)", "read_file(/srv/private)"]     # dtv9/.ssh/.gnupg missing
        cmd = agy({"toolPermission": "strict", "permissions": {"allow": ["read_file(/)"], "deny": partial}})
        missing = agy_missing_denies(cmd)
        self.assertEqual(sorted(m.rsplit("/", 1)[-1] for m in missing), [".gnupg)", ".ssh)", "dtv3)", "dtv4)", "dtv5)", "dtv6)", "dtv7)", "dtv8)", "dtv9)"])
        normalize_agent("gemini", {"debate_cmd": cmd})
        deny = json.loads(cmd[4])["permissions"]["deny"]
        self.assertIn("read_file(/srv/private)", deny)                         # user's extra rule kept
        self.assertFalse(agy_missing_denies(cmd))

    def test_unexpanded_tilde_does_not_count(self):
        cmd = agy({"permissions": {"allow": ["read_file(/)"], "deny": ["read_file(~/.ssh)"]}})
        self.assertIn(f"read_file({Path('~/.ssh').expanduser()})", agy_missing_denies(cmd))

    def test_unparseable_settings_replaced_with_safe_default(self):
        cmd = ["agy", "--settings", "{not json read_file(/)", "-p", "{prompt}"]
        normalize_agent("g", {"debate_cmd": cmd})
        self.assertFalse(agy_missing_denies(cmd))

    def test_default_team_is_already_safe(self):
        from dtv9.config import agy_agent                 # built now, so ~ expands to this test's HOME
        self.assertFalse(agy_missing_denies(agy_agent("gemini-4-neon-high", "Gemini", 33)["debate_cmd"]))

    def test_doctor_message_is_accurate(self):
        cmd = agy({"permissions": {"allow": ["read_file(/)"], "deny": []}})
        ws = " ".join(config_warnings({"agents": {"gemini": {"debate_cmd": cmd}}}))
        self.assertIn("whole disk", ws)
        self.assertIn("not denied", ws)
        self.assertNotIn("narrows it to the project", ws)                     # v2's stale claim (doctor.py:26)


class WriteJail(fakes.TempHome):
    def ws(self):
        w = Workspace(self.project, "api", {"read_cap_chars": 1000, "confirm_commands": True})
        w.can_write = True
        return w

    def test_write_symlink_swap_refused(self):
        """A symlink swapped in AFTER the path check (simulated by calling _write directly) is never written
        through; the outside file keeps its contents."""
        outside = self.project.parent / "victim.txt"
        outside.write_text("precious")
        os.symlink(outside, self.project / "swap.txt")
        with self.assertRaises(OSError):                                        # O_NOFOLLOW: ELOOP
            self.ws()._write(self.project / "swap.txt", "pwned")
        self.assertEqual(outside.read_text(), "precious")

    def test_write_through_swapped_parent_dir_refused_and_cleaned(self):
        outdir = self.project.parent / "outdir"
        outdir.mkdir()
        os.symlink(outdir, self.project / "sub")
        with self.assertRaises(ValueError):
            self.ws()._write(self.project / "sub" / "new.txt", "pwned")
        self.assertFalse((outdir / "new.txt").exists())                          # created outside -> removed
        (outdir / "old.txt").write_text("keep")
        with self.assertRaises(ValueError):
            self.ws()._write(self.project / "sub" / "old.txt", "pwned")
        self.assertEqual((outdir / "old.txt").read_text(), "keep")              # never truncated

    def test_tool_writes_still_work_and_replace_is_jailed(self):
        w = self.ws()
        self.assertEqual(w.run("write_file", {"path": "d/a.txt", "content": "hello wörld"}), "ok")
        self.assertEqual((self.project / "d" / "a.txt").read_text(), "hello wörld")
        self.assertEqual(w.run("replace_in_file", {"path": "d/a.txt", "old_text": "hello", "new_text": "bye"}), "ok")
        self.assertEqual((self.project / "d" / "a.txt").read_text(), "bye wörld")
        (self.project / "d" / "a.txt").write_text("x" * 10)
        w.run("write_file", {"path": "d/a.txt", "content": "y"})
        self.assertEqual((self.project / "d" / "a.txt").read_text(), "y")       # truncated, not appended
        self.assertTrue(w.run("write_file", {"path": "keys.env", "content": "K=1"}).startswith("error"))
