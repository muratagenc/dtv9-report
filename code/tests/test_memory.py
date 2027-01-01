"""b3: SQLite FTS5 team memory + mechanical cite resolver. No AI, no network."""
from __future__ import annotations

import os
import sqlite3
import threading
import unittest

import fakes
from dtv9 import memory, resolve


class Resolver(fakes.TempHome):
    def setUp(self):
        super().setUp()
        (self.project / "dtv9").mkdir()
        (self.project / "dtv9" / "room.py").write_text("".join(f"line {i}\n" for i in range(1, 51)))

    def test_mechanical_only(self):
        ok = lambda s, out=None: memory.resolve_cite(s, self.project, out)["resolved"]  # noqa: E731
        self.assertFalse(ok("see dtv9/room.py:12"))           # step 2: existence alone is not evidence (no value)
        self.assertTrue(ok("it says `line 12` (dtv9/room.py:12)"))
        self.assertFalse(ok("it says `line 13` (dtv9/room.py:12)"))   # real cite, wrong value
        self.assertFalse(ok("`line 30` (dtv9/room.py:10-50)"))       # range wider than resolve.MAX_RANGE
        self.assertTrue(ok("`line 30` (dtv9/room.py:25-35)"))
        self.assertFalse(ok("dtv9/room.py:99999"))
        self.assertFalse(ok("dtv9/room.py:0"))
        self.assertFalse(ok("dtv9/room.py:40-51"))
        self.assertFalse(ok("no/such/file.py:1"))
        self.assertFalse(ok("../../etc/passwd:1"))
        self.assertFalse(ok("https://example.invalid/x"))
        self.assertFalse(ok("[unverified] 12 tests"))
        self.assertFalse(ok("output shows `Ran 292 tests`", "....\nRan 292 tests in 3s\nOK"))  # unattributed tail
        cmds = resolve.CommandStore()
        cmds.record("python3 -m unittest", 0, "....\nRan 292 tests in 3s\nOK")
        self.assertTrue(memory.resolve_cite("output shows `Ran 292 tests`", self.project, commands=cmds)["resolved"])
        self.assertFalse(ok("output shows `Ran 999 tests`", "Ran 292 tests"))

    def test_symlink_out_of_project_is_rejected(self):
        outside = self.home / "secret.txt"
        outside.write_text("a\nb\n")
        os.symlink(outside, self.project / "link.txt")
        self.assertFalse(memory.resolve_cite("link.txt:1", self.project)["resolved"])


class Store(fakes.TempHome):
    def setUp(self):
        super().setUp()
        (self.project / "a.py").write_text("x = 1\ny = 2\n")
        self.st = memory.MemoryStore(self.home, self.project)
        self.addCleanup(self.st.close)

    def test_fts5_here_and_files_private(self):
        self.assertTrue(self.st.fts)                       # sqlite 3.45.1 on this PC has FTS5
        self.assertEqual(self.st.path.parent, self.home / "memory")
        self.st.add("fact", "x")
        self.assertEqual(oct(self.st.path.stat().st_mode & 0o777), "0o600")
        self.assertEqual(oct(self.st.audit.stat().st_mode & 0o777), "0o600")

    def test_statuses(self):
        s = lambda v, line: self.st.record_check(v, line)["status"]  # noqa: E731
        self.assertEqual(s("VERIFIED", "[m1] x is 1 (a.py:1)"), "verified")
        self.assertEqual(s("VERIFIED", "[m1] parser loops (room.py:99999)"), "open")      # unresolved stays open
        self.assertEqual(s("VERIFIED", "[m1] docs say so https://example.invalid/x"), "open")
        self.assertEqual(s("REFUTED", "[m2] y is 3 (no/such.py:2)"), "disputed")
        self.assertEqual(s("UNCHECKED", "[m2] y is 2 (a.py:2)"), "open")
        self.assertEqual(self.st.add("decision", "use FTS5", "verified"), self.st.conn.execute(
            "SELECT id FROM claims WHERE status='open' AND kind='decision'").fetchone()[0])

    def test_fts_similarity_never_resolves(self):
        self.st.record_check("VERIFIED", "[m1] parser speed doubled (a.py:1)")
        r = self.st.record_check("VERIFIED", "[m2] parser speed doubled again")   # FTS would match; no cite
        self.assertEqual(r["status"], "open")

    def test_refuted_resolved_masks_earlier(self):
        line = "[m1] y equals 3 (a.py:2)"                  # a.py:2 is `y = 2`: refutable mechanically
        self.st.add("fact", line, "verified")               # an earlier row (e.g. from before step 2)
        self.st.record_check("REFUTED", line)
        rows = self.st.retrieve("equals")
        self.assertEqual([r[3] for r in rows], ["refuted"])

    def test_expiry_on_content_change_not_on_touch(self):
        self.st.record_check("VERIFIED", "[m1] `x = 1` assigned in a.py:1")
        self.assertEqual(len(self.st.retrieve("assigned")), 1)
        os.utime(self.project / "a.py", (1, 1))            # touch: mtime changes, content does not
        self.assertEqual(len(self.st.retrieve("assigned")), 1)
        (self.project / "a.py").write_text("x = 5\ny = 2\n")
        self.assertEqual(self.st.retrieve("assigned"), [])

    def test_lesson_ttl(self):
        now = [1_000_000.0]
        st = memory.MemoryStore(self.home, self.project, now=lambda: now[0])
        self.addCleanup(st.close)
        st.add("lesson", "flaky lesson about retries")
        self.assertEqual(len(st.retrieve("retries")), 1)
        now[0] += 31 * 86400
        self.assertEqual(st.retrieve("retries"), [])

    def test_query_fuzz_never_raises_and_caps(self):
        for i in range(30):
            self.st.add("fact", f"claim number {i} about parser " + "w" * 300)
        for q in ['"', '*', 'NEAR(a b)', 'a - b', 'col:x', '^x', 'AND OR NOT', "'); DROP TABLE claims;--", "",
                  '"unterminated', "parser*", "ünïcödé parser"]:
            self.st.retrieve(q)
        self.assertLessEqual(len(self.st.retrieve("parser", k=50)), memory.MAX_K)
        self.assertLessEqual(len(self.st.block("parser claim")), memory.MAX_CHARS)

    def test_like_fallback_without_fts5(self):
        self.st.add("fact", "fallback word zebra")
        self.st.fts = False
        self.assertEqual(len(self.st.retrieve("zebra")), 1)

    def test_two_writers(self):
        other = memory.MemoryStore(self.home, self.project)
        self.addCleanup(other.close)
        errs = []

        def w(st, tag):
            try:
                for i in range(30):
                    st.add("fact", f"{tag} {i}")
            except sqlite3.Error as e:      # pragma: no cover
                errs.append(e)
        ts = [threading.Thread(target=w, args=(s, t)) for s, t in ((self.st, "a"), (other, "b"))]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(errs, [])
        self.assertEqual(self.st.conn.execute("SELECT count(*) FROM claims").fetchone()[0], 60)


class RoomMemory(fakes.TempHome):
    def test_factcheck_feeds_memory_and_block_lands_after_identity(self):
        (self.project / "a.py").write_text("x = 1\n")
        caller = fakes.FakeCaller({"m1": lambda p, w, c, n: "VERIFIED: [lead] x is one: `x = 1` (a.py:1)\n"
                                                             "VERIFIED: [m2] loop bug (a.py:999)"})
        room = self.room(fakes.make_cfg(blind_first=False), caller=caller)
        room.add("Lead", "is x one in a.py", human=True)
        room.fact_check()
        rows = room.memory_store().conn.execute("SELECT status FROM claims ORDER BY id").fetchall()
        self.assertEqual([r[0] for r in rows], ["verified", "open"])
        p = room.debate_prompt("lead", None)
        self.assertIn("=== TEAM MEMORY ===", p)
        self.assertLess(p.index("You are [lead]"), p.index("=== TEAM MEMORY ==="))
        self.assertLess(p.index("=== TEAM MEMORY ==="), p.index("=== DEBATE SO FAR ==="))
        self.assertNotIn("TEAM MEMORY", room.shared_prefix())

    def test_memory_off(self):
        room = self.room(fakes.make_cfg(memory=False))
        self.assertIsNone(room.memory_store())


if __name__ == "__main__":
    unittest.main()
