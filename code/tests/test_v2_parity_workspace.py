import os
import unittest

import fakes
from dtv9.workspace import COMMAND_TIMEOUT, WRITE_TOOLS, Workspace


class WorkspaceTools(fakes.TempHome):
    def ws(self, **cfg):
        return Workspace(self.project, "api-member", {"read_cap_chars": 1000, "confirm_commands": True, **cfg})

    def test_line_range(self):
        (self.project / "a.txt").write_text("".join(f"line {i}\n" for i in range(1, 101)))
        out = self.ws().read_file("a.txt", 10, 12)
        self.assertIn("lines 10-12 of 100", out)
        self.assertIn("line 11\n", out)
        self.assertNotIn("line 13\n", out)

    def test_long_file_says_how_to_continue(self):
        (self.project / "big.txt").write_text("".join(f"{i:05d} " + "x" * 50 + "\n" for i in range(1, 2001)))
        out = self.ws().read_file("big.txt")
        self.assertLessEqual(len(out), 1200)
        self.assertIn("continue with start_line=", out)

    def test_single_line_char_cap(self):
        (self.project / "min.js").write_text("a" * 200_000)
        out = self.ws().read_file("min.js")
        self.assertLess(len(out), 1300)
        self.assertIn("cut at 1000 characters", out)

    def test_jail(self):
        ws = self.ws()
        outside = self.project.parent / "secret.txt"
        outside.write_text("secret")
        os.symlink(outside, self.project / "link.txt")
        for bad in ("../secret.txt", str(outside), "link.txt"):
            self.assertTrue(ws.run("read_file", {"path": bad}).startswith("error"), bad)
        (self.project / "keys.env").write_text("X=1")
        self.assertTrue(ws.run("read_file", {"path": "keys.env"}).startswith("error"))

    def test_search_files(self):
        (self.project / "m.py").write_text("def alpha():\n    return 1\n")
        (self.project / "n.txt").write_text("alpha beta\n")
        ws = self.ws()
        self.assertIn("m.py:1: def alpha():", ws.search_files(r"def \w+"))
        self.assertEqual(ws.search_files("alpha", glob="*.txt"), "n.txt:1: alpha beta")
        self.assertTrue(ws.search_files("(").startswith("error"))

    def test_one_timeout_everywhere(self):
        desc = next(t for t in WRITE_TOOLS if t["function"]["name"] == "run_command")["function"]["description"]
        self.assertIn(f"{COMMAND_TIMEOUT // 60} minutes", desc)

    def test_discussion_turn_cannot_write(self):
        out = self.ws().run("write_file", {"path": "x.txt", "content": "hi"})
        self.assertIn("discussion-only", out)
        self.assertFalse((self.project / "x.txt").exists())

    def test_command_needs_ok(self):
        ws = Workspace(self.project, "m", {"confirm_commands": True}, confirm=lambda q: "n")
        ws.can_write = True
        self.assertIn("declined", ws.run("run_command", {"command": "touch made"}))
        self.assertFalse((self.project / "made").exists())


if __name__ == "__main__":
    unittest.main()
