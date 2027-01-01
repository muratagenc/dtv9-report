"""b6: reliability-weighted consensus / vote. Fake members and temp homes only."""
from __future__ import annotations

import json
import unittest

import fakes
from dtv9 import quality, sdk
from dtv9.api import Options, execute

READY = lambda n, a: (True, "ok")  # noqa: E731


def _local(**kw):
    a = {"type": "api", "api": "ollama", "enabled": True, "label": kw.pop("label", "Local"),
         "hands_on": False, "model": "qwen-fake"}
    a.update(kw)
    return a


class ClaimWeightMath(unittest.TestCase):
    def test_ungraded_is_one(self):
        self.assertEqual(quality.claim_weight({}), 1.0)
        self.assertEqual(quality.claim_weight(None), 1.0)
        self.assertEqual(quality.claim_weight({"claims_true": 0, "claims_false": 0}), 1.0)

    def test_refuted_weighs_less_than_verified(self):
        good = quality.claim_weight({"claims_true": 3, "claims_false": 0})
        bad = quality.claim_weight({"claims_true": 0, "claims_false": 3})
        self.assertEqual(good, 1.429)
        self.assertEqual(bad, 0.571)
        self.assertLess(bad, 1.0)
        self.assertLess(bad, good)

    def test_one_refutation_moves_below_ungraded(self):
        self.assertEqual(quality.claim_weight({"claims_true": 0, "claims_false": 1}), 0.8)

    def test_local_never_gets_leader_weight(self):
        scores = {"lead": {"claims_true": 10, "claims_false": 0},
                  "qwen": {"claims_true": 10, "claims_false": 0}}
        lead_w = quality.vote_weight("lead", scores, is_local=False)
        local_w = quality.vote_weight("qwen", scores, is_local=True, leader_weight=lead_w)
        self.assertEqual(lead_w, 1.714)
        self.assertEqual(local_w, 0.857)
        self.assertLess(local_w, lead_w)

    def test_local_ungraded_capped_at_half(self):
        self.assertEqual(quality.vote_weight("qwen", {}, is_local=True, leader_weight=1.0), 0.5)


class LoadSafe(fakes.TempHome):
    def test_corrupt_and_empty_jsonl_do_not_crash(self):
        path = self.home / "quality.jsonl"
        path.write_text("")
        self.assertEqual(quality.member_scores(self.home), {})
        path.write_text("{not json\n\n{\"kind\": \"claim_grade\", \"member\": \"m1\", "
                        "\"claims_true\": 0, \"claims_false\": 2}\n")
        scores = quality.member_scores(self.home)
        self.assertEqual(scores["m1"]["claims_false"], 2)
        self.assertLess(quality.claim_weight(scores["m1"]), 1.0)

    def test_claim_grade_records_count(self):
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=0, claims_false=4)
        scores = quality.member_scores(self.home)
        self.assertLess(quality.claim_weight(scores["m1"]), 1.0)


class VoteWeights(fakes.TempHome):
    def _cfg(self, **over):
        agents = {
            "lead": fakes.member("claude", label="Leader"),
            "m1": fakes.member("agy", label="Member one"),
            "m2": fakes.member("codex", label="Member two"),
        }
        return fakes.make_cfg(agents, **over)

    def test_flag_off_tally_identical_even_with_grades(self):
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=0, claims_false=4)
        b = {"lead": lambda *a: "VOTE: Plan B",
             "m1": lambda *a: "VOTE: Plan B",
             "m2": lambda *a: "VOTE: A"}
        res = sdk.vote("Pick one", ["A", "Plan B"], cfg=self._cfg(), caller=fakes.FakeCaller(b),
                       ready=READY, home=self.home)
        self.assertEqual(res.tally, {"A": 1, "Plan B": 2})
        self.assertEqual(res.winner, "Plan B")
        self.assertIsNone(res.weighted_tally)
        self.assertIsNone(res.vote_weights)
        dumped = res.to_dict()
        self.assertNotIn("weighted_tally", dumped)
        self.assertNotIn("vote_weights", dumped)
        self.assertTrue(all(isinstance(v, int) for v in res.tally.values()))

    def test_flag_on_refuted_member_weighs_less_and_can_lose_a_tie(self):
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=3, claims_false=0)
        quality.record_claim_grade(self.home, session="s", member="m2",
                                   claims_true=0, claims_false=4)
        b = {"lead": lambda *a: "no vote",
             "m1": lambda *a: "VOTE: A",
             "m2": lambda *a: "VOTE: Plan B"}
        off = sdk.vote("Pick one", ["A", "Plan B"], cfg=self._cfg(), caller=fakes.FakeCaller(b),
                       ready=READY, home=self.home)
        self.assertEqual(off.tally, {"A": 1, "Plan B": 1})
        self.assertIsNone(off.winner)
        on = sdk.vote("Pick one", ["A", "Plan B"], cfg=self._cfg(), caller=fakes.FakeCaller(b),
                      ready=READY, home=self.home, quality_weights=True)
        self.assertEqual(on.tally, {"A": 1, "Plan B": 1})          # integer tally unchanged
        self.assertLess(on.vote_weights["m2"], on.vote_weights["m1"])
        self.assertGreater(on.weighted_tally["A"], on.weighted_tally["Plan B"])
        self.assertEqual(on.winner, "A")

    def test_equal_weights_still_tie(self):
        b = {"lead": lambda *a: "VOTE: A", "m1": lambda *a: "VOTE: Plan B",
             "m2": lambda *a: "no vote"}
        res = sdk.vote("?", ["A", "Plan B"], cfg=self._cfg(), caller=fakes.FakeCaller(b),
                       ready=READY, home=self.home, quality_weights=True)
        self.assertEqual(res.vote_weights["lead"], 1.0)
        self.assertEqual(res.vote_weights["m1"], 1.0)
        self.assertEqual(res.weighted_tally, {"A": 1.0, "Plan B": 1.0})
        self.assertIsNone(res.winner)

    def test_empty_jsonl_flag_on_matches_counts(self):
        b = {"lead": lambda *a: "VOTE: Plan B",
             "m1": lambda *a: "VOTE: Plan B",
             "m2": lambda *a: "VOTE: A"}
        res = sdk.vote("Pick one", ["A", "Plan B"], cfg=self._cfg(), caller=fakes.FakeCaller(b),
                       ready=READY, home=self.home, quality_weights=True)
        self.assertEqual(res.vote_weights, {"lead": 1.0, "m1": 1.0, "m2": 1.0})
        self.assertEqual(res.weighted_tally, {"A": 1.0, "Plan B": 2.0})
        self.assertEqual(res.winner, "Plan B")

    def test_local_perfect_record_cannot_outweigh_leader(self):
        agents = {
            "lead": fakes.member("claude", label="Leader"),
            "qwen": _local(),
            "m2": fakes.member("codex", label="Member two"),
        }
        cfg = fakes.make_cfg(agents, leader="lead")
        quality.record_claim_grade(self.home, session="s", member="qwen",
                                   claims_true=10, claims_false=0)
        quality.record_claim_grade(self.home, session="s", member="lead",
                                   claims_true=10, claims_false=0)
        b = {"lead": lambda *a: "VOTE: A",
             "qwen": lambda *a: "VOTE: Plan B",
             "m2": lambda *a: "no vote"}
        res = sdk.vote("?", ["A", "Plan B"], members=["lead", "qwen", "m2"], cfg=cfg,
                       caller=fakes.FakeCaller(b), ready=READY, home=self.home,
                       quality_weights=True)
        self.assertLess(res.vote_weights["qwen"], res.vote_weights["lead"])
        self.assertEqual(res.winner, "A")

    def test_backup_leader_sets_the_local_cap(self):
        """Configured leader absent: cap uses the backup who actually leads, not the absent leader."""
        agents = {
            "lead": fakes.member("claude", label="Leader"),
            "m1": fakes.member("agy", label="Member one"),
            "qwen": _local(),
        }
        cfg = fakes.make_cfg(agents, leader="lead", leader_backups=["m1"])
        quality.record_claim_grade(self.home, session="s", member="lead",
                                   claims_true=10, claims_false=0)
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=0, claims_false=4)
        quality.record_claim_grade(self.home, session="s", member="qwen",
                                   claims_true=10, claims_false=0)
        b = {"m1": lambda *a: "VOTE: A", "qwen": lambda *a: "VOTE: Plan B"}
        res = sdk.vote("?", ["A", "Plan B"], members=["m1", "qwen"], cfg=cfg,
                       caller=fakes.FakeCaller(b), ready=READY, home=self.home,
                       quality_weights=True)
        self.assertEqual(res.vote_weights["m1"], 0.5)
        self.assertEqual(res.vote_weights["qwen"], 0.25)  # 0.5 * backup leader 0.5
        self.assertLess(res.vote_weights["qwen"], res.vote_weights["m1"])
        self.assertEqual(res.winner, "A")


class ConsensusPrompt(fakes.TempHome):
    def test_flag_off_consensus_has_no_track_record(self):
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=2, claims_false=0)
        caller = fakes.FakeCaller()
        r = self.room(cfg=fakes.make_cfg(), caller=caller)
        execute(r, Options(rounds=1, consensus=True), "ship")
        cons = [c for c in caller.calls if "Write the team's synthesis" in c["prompt"]]
        self.assertTrue(cons)
        self.assertFalse(any("Historical member track record" in c["prompt"] for c in cons))

    def test_flag_on_consensus_writer_sees_claim_weights(self):
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=0, claims_false=3)
        agents = {
            "lead": fakes.member("claude", label="Leader"),
            "m1": fakes.member("agy", label="Member one"),
            "m2": fakes.member("codex", label="Member two"),
        }
        cfg = fakes.make_cfg(agents, leader="lead", moderator="m2", quality_weights=True)
        caller = fakes.FakeCaller({
            "m2": lambda p, w, c, n: "Consensus plan: keep going.",
        })
        r = self.room(cfg=cfg, caller=caller)
        execute(r, Options(rounds=1, consensus=True, quality_weights=True), "ship")
        cons = [c for c in caller.calls if c["name"] == "m2" and "Write the team's synthesis" in c["prompt"]]
        self.assertEqual(len(cons), 1)
        self.assertIn("Historical member track record", cons[0]["prompt"])
        self.assertIn("vote weight", cons[0]["prompt"])
        self.assertIn("Majority vote is not a truth test", cons[0]["prompt"])
        self.assertIn("[m1] vote weight 0.571", cons[0]["prompt"])

    def test_moderator_sees_block_on_debate_turns_too(self):
        """Identity-wide on purpose: assemble() always includes identity(), same as the leader since v4."""
        quality.record_claim_grade(self.home, session="s", member="m1",
                                   claims_true=0, claims_false=3)
        agents = {
            "lead": fakes.member("claude", label="Leader"),
            "m1": fakes.member("agy", label="Member one"),
            "m2": fakes.member("codex", label="Member two"),
        }
        cfg = fakes.make_cfg(agents, leader="lead", moderator="m2", quality_weights=True)
        r = self.room(cfg=cfg, caller=fakes.FakeCaller())
        self.assertIn("Historical member track record", r.debate_prompt("m2", None))
        self.assertIn("Historical member track record", r.debate_prompt("lead", None))
        self.assertNotIn("Historical member track record", r.debate_prompt("m1", None))

    def test_quality_block_stays_out_of_shared_prefix(self):
        quality.record_claim_grade(self.home, session="s", member="lead",
                                   claims_true=1, claims_false=0)
        cfg = fakes.make_cfg(quality_weights=True)
        r = self.room(cfg=cfg, caller=fakes.FakeCaller())
        p = r.debate_prompt("lead", None)
        shared = r.shared_prefix()
        self.assertTrue(p.startswith(shared))
        self.assertNotIn("Historical member track record", shared)
        self.assertIn("Historical member track record", p)
        self.assertGreater(p.index("Historical member track record"), p.index(shared[:20]))
