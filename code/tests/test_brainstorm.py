"""Brainstorm core: parsing, duplicates, no self-scoring, ranking, block, and the trio-round changes (2026-12-29)."""
import unittest

from dtv9.brainstorm import Ledger

R1_A = """Here are my ideas:
1. **IDEA:** Append-only log — write each change to a log and compact it nightly.
- IDEA: SQLite store — use an embedded database with WAL mode for durability.
IDEA: nothing here because no dash
"""
R1_B = """IDEA: Write-ahead log -- log first, apply later, replay on crash.
* IDEA: Sharded files — split keys by hash into 16 files."""
R2_A = """IDEA from #i1+#i4: Log with sharding — one append-only log per shard.
SAME: #i3 = #i1
TOP: #i5, #i2"""
R2_C = "SAME: #i3 = #i1"          # carol authored neither idea: her mark merges (alice's own mark alone did not)
R3_B = """SCORE #i1: 4 4 3 — simple and proven
SCORE #i2: 5, 4, 2 — robust but not novel
SCORE #i5: 3/3/5 - novel, more moving parts
SCORE #i4: 5 5 5 — my own idea
TOP: #i2, #i5"""
R3_C = """SCORE #i1: 4 5 3 — easy
SCORE #i2: 4 4 3
SCORE #i5: 4 3 4 — good fit
SCORE #i4: 2 3 3 — sharding alone does not fix durability
SCORE #i9: 5 5 5
TOP: #i1, #i5"""


class Brainstorm(unittest.TestCase):
    def ledger(self):
        L = Ledger()
        self.assertEqual(L.add_turn("alice", 1, R1_A), ["#i1", "#i2"])
        self.assertEqual(L.add_turn("bob", 1, R1_B), ["#i3", "#i4"])
        self.assertEqual(L.add_turn("alice", 2, R2_A), ["#i5"])
        self.assertIsNone(L.ideas["#i3"].same_as)            # alice authored #i1: her mark is only a proposal
        L.add_turn("carol", 2, R2_C)
        L.add_turn("bob", 3, R3_B)
        L.add_turn("carol", 3, R3_C)
        return L

    def test_parse_forms(self):
        L = self.ledger()
        self.assertEqual(L.ideas["#i1"].title, "Append-only log")
        self.assertEqual(L.ideas["#i2"].text, "use an embedded database with WAL mode for durability")
        self.assertEqual(L.ideas["#i3"].title, "Write-ahead log")              # '--' separator
        self.assertEqual(L.ideas["#i5"].parents, ("#i1", "#i4"))
        self.assertEqual(L.malformed, 2)          # "no dash" IDEA line + SCORE on unknown #i9

    def test_duplicates_merge_into_lower_id(self):
        L = self.ledger()
        self.assertEqual(L.ideas["#i3"].same_as, "#i1")
        self.assertEqual(L.ideas["#i1"].authors, ("alice", "bob"))
        self.assertEqual(L.ideas["#i1"].merged_by, ["alice", "carol"])
        self.assertEqual(L.pending_same(), [])
        self.assertEqual(L.canonical("#i3"), "#i1")
        self.assertNotIn("Write-ahead log", L.block())

    def test_no_self_scoring_and_ranking(self):
        L = self.ledger()
        # bob co-authors #i1 after the merge and authored #i4: both of his scores on them are ignored
        self.assertEqual(L.self_scores_ignored, 2)
        ranked, thin = L.ranked(min_raters=2)
        ids = [r["id"] for r in ranked]
        self.assertEqual(ids, ["#i5", "#i2"])      # both 3.667 (11/3 from bob and carol); #i5 has 2 TOP votes, #i2 1
        self.assertEqual([r["id"] for r in thin], ["#i1", "#i4"])   # 1 rater each (carol)
        self.assertEqual(ranked[0]["rank"], 1)
        self.assertEqual(L.ideas["#i5"].top_votes, 2)   # bob + carol; alice's vote for her own idea is ignored
        self.assertEqual(ranked[0]["score"], 3.667)

    def test_top_votes_skip_own_ideas(self):
        L = Ledger()
        L.add_turn("alice", 1, "IDEA: A — a\nIDEA: B — b")
        L.add_turn("bob", 1, "IDEA: C — c")
        L.add_turn("alice", 2, "TOP: #i1, #i3")
        L.add_turn("bob", 2, "TOP: #i1, #i3, #i1")
        self.assertEqual(L.ideas["#i1"].top_votes, 1)          # alice's own vote ignored; bob's duplicate once
        self.assertEqual(L.ideas["#i3"].top_votes, 1)

    def test_block_never_drops_ideas(self):
        L = Ledger()
        for i in range(60):
            L.add_turn("m", 1, f"IDEA: idea {i} — text {i} " + "x" * 40)
        b = L.block(max_bytes=2500)
        for i in range(1, 61):                                   # round-1 ideas stay visible for voting
            self.assertIn(f"#i{i} ", b)
        self.assertNotIn("xxxx", b)                              # texts hidden to fit
        self.assertIn("texts hidden", b)
        small = Ledger()
        small.add_turn("m", 1, "IDEA: A — " + "y" * 500)
        self.assertIn("…", small.block())                        # long text cut, not hidden, when it fits

    def test_max_new_per_turn(self):
        L = Ledger()
        self.assertEqual(len(L.add_turn("m", 1, "\n".join(f"IDEA: t{i} — x" for i in range(9)), max_new=5)), 5)


class TrioChanges(unittest.TestCase):
    def test_same_needs_neutral_member_or_two_marks(self):
        L = Ledger()
        L.add_turn("a", 1, "IDEA: X — x")
        L.add_turn("b", 1, "IDEA: Y — y")
        L.add_turn("a", 2, "SAME: #i2 = #i1")                   # a authored #i1: proposal only
        self.assertIsNone(L.ideas["#i2"].same_as)
        self.assertEqual(L.pending_same(), [{"ids": ["#i1", "#i2"], "marked_by": ["a"]}])
        L.add_turn("b", 2, "SAME: #i1 = #i2")                   # second member, same pair (either order)
        self.assertEqual(L.ideas["#i2"].same_as, "#i1")
        self.assertEqual(L.pending_same(), [])

    def test_new_coauthors_lose_their_scores_and_votes(self):
        L = Ledger()
        L.add_turn("a", 1, "IDEA: X — x")
        L.add_turn("b", 1, "IDEA: Y — y")
        L.add_turn("b", 2, "SCORE #i1: 5 5 5\nTOP: #i1")
        L.add_turn("c", 2, "SCORE #i1: 3 3 3\nSAME: #i1 = #i2")   # c is neutral: merges, b becomes co-author
        it = L.ideas["#i1"]
        self.assertEqual(list(it.scores), ["c"])
        self.assertEqual(it.top_voters, [])

    def test_tolerant_ids_and_separators(self):
        L = Ledger()
        L.add_turn("a", 1, "IDEA: One: first\nIDEA: Two – second\nIDEA: Three - third")
        self.assertEqual([L.ideas[i].title for i in L.ideas], ["One", "Two", "Three"])
        L.add_turn("b", 2, "SCORE i1: 4 4 4\nSCORE 2: 3 3 3: fine\nTOP: i1, #3, 2")
        self.assertEqual(L.ideas["#i1"].scores["b"], [4, 4, 4])
        self.assertEqual(L.ideas["#i2"].reasons["b"], "fine")
        self.assertEqual([L.ideas[i].top_votes for i in L.ideas], [1, 1, 1])

    def test_cap_rejects_and_counts(self):
        L = Ledger(max_ideas=3)
        L.add_turn("a", 1, "\n".join(f"IDEA: t{i} — x" for i in range(5)))
        self.assertEqual(len(L.ideas), 3)
        self.assertEqual(L.rejected_over_cap, 2)

    def test_exact_criterion_count(self):
        L = Ledger(criteria=3)
        L.add_turn("a", 1, "IDEA: X — x")
        L.add_turn("b", 2, "SCORE #i1: 4 4\nSCORE #i1: 4 4 4 4")
        self.assertEqual(L.ideas["#i1"].scores, {})
        self.assertEqual(L.wrong_score_count, 2)
        self.assertEqual(L.malformed_by, {"b": 2})

    def test_shortlist_keeps_ties_at_cutoff(self):
        L = Ledger()
        L.add_turn("a", 1, "\n".join(f"IDEA: t{i} — x" for i in range(5)))
        self.assertEqual(L.shortlist(8), L.live())                # small room: one-step converge
        L.add_turn("b", 2, "TOP: #i5, #i4, #i3")
        L.add_turn("c", 2, "TOP: #i5, #i2")
        self.assertEqual(L.shortlist(2), ["#i5", "#i2", "#i3", "#i4"])   # #i2-#i4 tie at 1 vote

    def test_adaptive_rater_floor(self):
        L = Ledger()
        L.add_turn("a", 1, "IDEA: X — x")
        L.add_turn("b", 1, "IDEA: X too — x")
        L.add_turn("c", 2, "SAME: #i1 = #i2")
        L.add_turn("c", 3, "SCORE #i1: 4 4 4")
        self.assertEqual(L.ranked(min_raters=2)[0], [])           # fixed floor: 1 rater is too few
        ranked, _ = L.ranked(min_raters=2, members=3)             # 3 members - 2 authors = 1 possible rater
        self.assertEqual([r["id"] for r in ranked], ["#i1"])

    def test_replay_rebuilds_the_same_ledger(self):
        L = Brainstorm().ledger()
        again = Ledger.replay(L.turns)
        self.assertEqual(again.snapshot(), L.snapshot())
        self.assertEqual(again.ranked(), L.ranked())


if __name__ == "__main__":
    unittest.main()
