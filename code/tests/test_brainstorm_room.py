"""Brainstorm mode in the room: phases, retry, read-only calls, ranked result, synthesis order, and that debate mode is
unchanged when brainstorm is off (result JSON, saved state, CLI)."""
import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fakes  # noqa: E402
from dtv9 import brainstorm, cli  # noqa: E402
from dtv9.api import DebateResult  # noqa: E402

DIVERGE = {"lead": "IDEA: Alpha — first idea\nIDEA: Beta — second idea", "m1": "IDEA: Gamma — third idea",
           "m2": "IDEA: Delta — fourth idea"}
BUILD = {"lead": "SAME: #i2 = #i4", "m1": "IDEA from #i1+#i3: Alpha-Gamma — both together",
         "m2": "IDEA: Epsilon — fifth idea"}


def member(name):
    def fn(prompt, can_write, cwd, n):
        if "BRAINSTORM RESULT" in prompt:
            ids = re.findall(r"^\d+\. (#i\d+)", prompt, re.M)
            return "\n".join(f"## {i}\nfor and against" for i in ids)
        if "(diverge)" in prompt:
            if name == "m2" and "no line in the required form" not in prompt:
                return "I think we should consider several things."        # no valid line: asked again once
            return DIVERGE[name]
        if "(build)" in prompt:
            return BUILD[name]
        if "(vote)" in prompt:
            mine = re.findall(r"#i\d+", prompt.split("(yours:", 1)[1].split(")", 1)[0]) if "(yours:" in prompt else []
            block = prompt.split("=== IDEAS", 1)[1].split("=== BRAINSTORM", 1)[0]
            ids = [i for i in re.findall(r"^(#i\d+)", block, re.M) if i not in mine]
            return "TOP: " + ", ".join(ids[:2])
        if "(score)" in prompt:
            block = prompt.split("=== IDEAS", 1)[1].split("=== BRAINSTORM", 1)[0]
            out = []
            for iid, by in re.findall(r"^(#i\d+)[^\n]*\[by ([^\]]+)\]", block, re.M):
                if name not in [a.strip() for a in by.split(",")]:
                    v = int(iid[2:]) % 5 + 1
                    out.append(f"SCORE {iid}: {v} {v} {v} — reason from {name}")
            return "\n".join(out)
        return "ok"
    return fn


class BrainstormRoom(fakes.TempHome):
    def run_bs(self, **cfg):
        caller = fakes.FakeCaller({n: member(n) for n in ("lead", "m1", "m2")})
        room = self.room(fakes.make_cfg(**cfg), caller=caller)
        out = brainstorm.run(room, "How do we make the store durable?", rounds=3)
        return room, caller, out

    def test_full_session(self):
        room, caller, out = self.run_bs()
        self.assertTrue(all(c["can_write"] is False for c in caller.calls))      # read-only throughout
        self.assertEqual(out["retries"], 1)                                      # m2's empty diverge turn
        self.assertEqual(sorted(room.brainstorm_ledger.ideas), ["#i1", "#i2", "#i3", "#i4", "#i5", "#i6"])
        self.assertEqual(out["pending_same"], [{"ids": ["#i2", "#i4"], "marked_by": ["lead"]}])   # own idea: proposal
        ranked = [r["id"] for r in out["ideas"]]
        self.assertTrue(ranked)
        scores = [r["score"] for r in out["ideas"]]
        self.assertEqual(scores, sorted(scores, reverse=True))
        self.assertTrue(out["synthesis_order_ok"])
        self.assertEqual(room.last_plan, out["synthesis"])
        self.assertEqual(out["rounds_completed"], 3)
        self.assertIn("brainstorm_turns", room.snapshot())

    def test_vote_step_when_many_ideas(self):
        room, caller, out = self.run_bs(brainstorm_shortlist=3)
        votes = [c for c in caller.calls if "(vote)" in c["prompt"]]
        self.assertEqual(len(votes), 3)                                         # one TOP call per member
        self.assertEqual(out["rounds_completed"], 4)                            # diverge, build, vote, score

    def test_cap_is_fair_in_a_big_room(self):
        agents = {n: fakes.member("claude", label=n) for n in ["lead"] + [f"m{i}" for i in range(1, 9)]}

        def five(name):
            def fn(prompt, can_write, cwd, n):
                if "(diverge)" in prompt:
                    return "\n".join(f"IDEA: {name} idea {j} — text" for j in range(5))
                return "SAME: #i1 = #i2"
            return fn
        for cap, want_each in ((None, 5), (30, 3)):
            caller = fakes.FakeCaller({n: five(n) for n in agents})
            cfg = fakes.make_cfg(agents=agents, **({"brainstorm_max_ideas": cap} if cap else {}))
            room = self.room(cfg, caller=caller)
            out = brainstorm.run(room, "q", rounds=3)
            per = {}
            for it in room.brainstorm_ledger.ideas.values():
                per[it.author] = per.get(it.author, 0) + 1
            self.assertEqual(set(per.values()), {want_each}, (cap, per))     # every member gets the same quota
            self.assertEqual(out["rejected_over_cap"], 0)
            room.close()                              # releases the project lock before the next room

    def test_failed_retry_does_not_reread_first_reply(self):
        """release review 2026-12-29: a retry that fails must not ingest the first reply twice. Since step 4 a reply
        with no valid line is rejected, so it is never ingested at all."""
        base = member("m2")

        def m2(prompt, can_write, cwd, n):
            if "(diverge)" in prompt:
                if "no line in the required form" in prompt:
                    raise RuntimeError("usage limit reached, try again at 5pm")
                return "I think we should consider several things."
            return base(prompt, can_write, cwd, n)
        caller = fakes.FakeCaller({"lead": member("lead"), "m1": member("m1"), "m2": m2})
        room = self.room(fakes.make_cfg(), caller=caller)
        brainstorm.run(room, "q", rounds=3)
        turns = [t for t in room.brainstorm_ledger.turns if t[0] == "m2" and t[1] == 1]
        self.assertEqual(len(turns), 0)

    def test_full_list_round_asks_for_no_new_ideas(self):
        room, caller, out = self.run_bs(brainstorm_max_ideas=4)
        builds = [c["prompt"] for c in caller.calls if "(build)" in c["prompt"]]
        self.assertTrue(builds and all("do NOT add new ideas" in b for b in builds))
        self.assertFalse(any("up to 0" in b or "up to 1 NEW" in b for b in builds))

    def test_order_check(self):
        self.assertTrue(brainstorm.order_ok("## #i3 x\n## #i12 y\n## #i1 z", ["#i3", "#i12", "#i1"]))
        self.assertFalse(brainstorm.order_ok("## #i12 y\n## #i3 x", ["#i3", "#i12"]))
        self.assertFalse(brainstorm.order_ok("## #i1 only", ["#i1", "#i2"]))
        self.assertFalse(brainstorm.order_ok("## #i12 only", ["#i1"]))         # #i1 is not a prefix match of #i12


class OffMeansUnchanged(fakes.TempHome):
    def test_result_json_has_no_brainstorm_key(self):
        d = DebateResult(ok=True, exit_code=0).to_dict()
        self.assertNotIn("brainstorm", d)
        d2 = DebateResult(ok=True, exit_code=0, brainstorm={"ideas": []}).to_dict()
        self.assertIn("brainstorm", d2)

    def test_state_has_no_brainstorm_key(self):
        room = self.room()
        self.assertNotIn("brainstorm_turns", room.snapshot())

    def test_cli_defaults_and_refusals(self):
        a = cli.parse_args(["proj", "--ask", "q"])
        self.assertFalse(a.brainstorm)
        self.assertEqual(a.rounds, 1)
        b = cli.parse_args(["proj", "--ask", "q", "--brainstorm"])
        self.assertEqual(b.rounds, 3)
        for extra in (["--build"], ["--verify"], ["--test", "pytest"], ["--rounds", "2"], ["--consensus"]):
            with self.assertRaises(SystemExit):
                cli.parse_args(["proj", "--ask", "q", "--brainstorm", *extra])
        with self.assertRaises(SystemExit):
            cli.parse_args(["proj", "--brainstorm"])


if __name__ == "__main__":
    unittest.main()
