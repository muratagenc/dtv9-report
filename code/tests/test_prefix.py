"""b3 pass checks: A1 prompt order, A2 frozen-once chunks, A8 frozen file list, resume from disk bytes.
Fake members only (no AI, no network)."""
from __future__ import annotations

import json
import os
import unittest

import fakes
from dtv9 import prefix
from dtv9.api import restore_room
from dtv9.state import StateError, StateStore


def common_prefix(a: str, b: str) -> int:
    n = min(len(a), len(b))
    i = 0
    while i < n and a[i] == b[i]:
        i += 1
    return i


def cfg(**kw):
    agents = kw.pop("agents", None)
    return fakes.make_cfg(agents, blind_first=False, parallel_critics=False, **kw)


class Base(fakes.TempHome):
    def three_rounds(self, room):
        room.add("Lead", "BRIEF: make the parser faster " + "b" * 200, human=True)
        for _ in range(3):
            room.round()
        return room


class Order(Base):
    def test_a1_section_order(self):
        room = self.three_rounds(self.room(cfg()))
        p = room.debate_prompt("lead", None)
        idx = [p.index(x) for x in ("Research standards", "=== PROJECT ===", prefix.HEAD.strip(), "You are [lead]",
                                    "=== DEBATE SO FAR ===", "=== YOUR TURN, lead ===")]
        self.assertEqual(idx, sorted(idx), idx)
        shared = room.shared_prefix()
        self.assertTrue(p.startswith(shared))
        for leak in ("[lead]", "[m1]", "Leader", "Lead"):    # no names / roster in the shared prefix
            self.assertNotIn(leak, shared)

    def test_a2_previous_round_stays_unfrozen(self):
        room = self.three_rounds(self.room(cfg()))       # round 3 started: rounds 0..1 frozen, round 2 open
        frozen = room.transcript[:room.frozen.upto]
        self.assertTrue(frozen and all(e["round"] <= 1 for e in frozen))
        self.assertTrue(all(e["round"] >= 2 for e in room.transcript[room.frozen.upto:]))
        self.assertEqual(len(room.frozen.manifest), 2)           # round 2 froze round 0, round 3 froze round 1
        before = [(room.frozen.dir / m["file"]).read_bytes() for m in room.frozen.manifest]
        room.round()                                     # round 4: round 2 frozen as a NEW chunk
        self.assertEqual(len(room.frozen.manifest), 3)
        self.assertEqual(sorted(p.name for p in room.frozen.dir.glob("chunk-*.txt")),
                         ["chunk-0001.txt", "chunk-0002.txt", "chunk-0003.txt"])
        self.assertEqual([(room.frozen.dir / m["file"]).read_bytes() for m in room.frozen.manifest[:2]], before)
        self.assertEqual(oct(room.frozen.dir.stat().st_mode & 0o777), "0o700")


class SameMemberPrefix(Base):
    def test_prefix_survives_roster_findings_test_output_and_git_changes(self):
        room = self.three_rounds(self.room(cfg()))
        p1 = room.assemble("lead", "TASK A", findings="findings v1")
        shared = room.shared_prefix()
        head, _ = room.frozen.head(int(room.budget("lead") * 0.6))
        self.assertTrue(head)
        # change roster, findings, test output, git/checkpoint metadata, and the tail
        room.dropped["m2"] = "test"
        room.last_test_output = "FAILED test_x"
        room.add("m1", "a new unfrozen reply")
        room.invalidate_cache()
        (room.project / "new_file.py").write_text("x = 1\n")      # A8: a build adds a file mid-session
        p2 = room.assemble("lead", "TASK B", findings="findings v2 much longer " * 20)
        n = common_prefix(p1, p2)
        self.assertGreaterEqual(n, len(shared) + 1 + len(head))
        self.assertTrue(p2.startswith(shared + "\n" + head))
        self.assertNotIn("new_file.py", shared)                    # file list frozen at session start
        # the first difference is at/after the identity block (roster changed)
        self.assertGreaterEqual(n, p1.index("You are [lead]"))

    def test_negative_control_one_byte_in_frozen_chunk(self):
        room = self.three_rounds(self.room(cfg()))
        p1 = room.debate_prompt("lead", None)
        room.frozen.chunks[0] = "X" + room.frozen.chunks[0][1:]
        p2 = room.debate_prompt("lead", None)
        self.assertLess(common_prefix(p1, p2), len(room.shared_prefix()) + len(prefix.HEAD) + 2)

    def test_identity_appears_once_and_system_is_strippable(self):
        agents = {"lead": fakes.member("claude", label="Leader"), "m1": fakes.member("agy"),
                  "api1": {"type": "api", "enabled": True, "label": "Api", "hands_on": False, "model": "x",
                           "base_url": "http://invalid", "key_name": "K", "timeout": 5}}
        room = self.room(cfg(agents=agents))
        room.add("Lead", "BRIEF", human=True)
        room.round()
        call = [c for c in room.caller.calls if c["name"] == "api1"][0]
        self.assertTrue(call["prompt"].startswith(call["system"]))   # runner.py strips it -> no duplicate
        self.assertEqual(call["prompt"].count("You are [api1]"), 1)


class OverBudget(Base):
    def test_frozen_head_survives_over_budget_renderer(self):
        room = self.three_rounds(self.room(cfg(max_transcript_chars=20000)))
        head, _ = room.frozen.head(12000)
        self.assertTrue(head)
        for i in range(80):
            room.add("m1", f"huge unfrozen point {i} " + "z" * 1500)
        p = room.debate_prompt("lead", None)
        self.assertTrue(p.startswith(room.shared_prefix() + "\n" + head))
        tail = p.split("=== DEBATE SO FAR ===", 1)[1].split("=== YOUR TURN", 1)[0]
        self.assertLess(len(tail), 20000)
        self.assertIn("earlier conversation omitted", tail)

    def test_prompt_bytes_ceiling_shrinks_only_the_tail(self):
        agents = {"lead": fakes.member("claude", label="Leader"),
                  "m1": fakes.member("agy", debate_cmd=["agy", "-p", "{prompt}"], build_cmd=["agy", "{prompt}"],
                                     max_transcript_chars=400000)}
        room = self.three_rounds(self.room(cfg(agents=agents)))
        for i in range(200):
            room.add("m2x", "é" * 1500)                       # 2-byte chars: chars != bytes
        p = room.debate_prompt("m1", None)
        self.assertLessEqual(len(p.encode("utf-8")), 118_000)
        head, _ = room.frozen.head(int(400000 * 0.6))
        self.assertTrue(p.startswith(room.shared_prefix() + "\n" + head))

    def test_epoch_only_jumps_forward_and_keeps_the_brief(self):
        st = prefix.FrozenStore(self.home / "x.frozen")
        st.chunks = ["a" * 100] * 10
        starts = []
        for n in range(1, 11):
            sub = prefix.FrozenStore(self.home / "y")
            sub.chunks = st.chunks[:n]
            starts.append(sub.epoch_start(350))
        self.assertEqual(starts, sorted(starts))
        self.assertGreater(starts[-1], 0)
        room = self.three_rounds(self.room(cfg(max_transcript_chars=1200)))
        for _ in range(3):
            room.round()
        p = room.debate_prompt("lead", None)
        self.assertIn("BRIEF: make the parser faster", p)        # pins of chunks outside the epoch return in the tail


class LongRun(Base):
    """Plan step 4 (dispute 1, D-b3-3): 30 rounds with fake members. The epoch start never moves back, cache misses
    (the previous shared+frozen head is not a byte prefix of the next prompt) happen only at epoch jumps and stay few,
    and no prompt exceeds the member's ceiling."""

    def test_thirty_rounds_epochs_misses_and_ceiling(self):
        agents = {"lead": fakes.member("claude", label="Leader"),
                  "m1": fakes.member("agy", debate_cmd=["agy", "-p", "{prompt}"], build_cmd=["agy", "{prompt}"])}
        room = self.room(cfg(agents=agents, max_transcript_chars=6000))
        room.add("Lead", "BRIEF: long run " + "b" * 200, human=True)
        stats = {n: {"starts": [], "misses": 0, "prev": None, "jumps": 0} for n in agents}
        for r in range(30):
            room.add("m1", f"extra point in round {r} " + "y" * 400)
            room.round()
            for n, s in stats.items():
                cap = int(room.budget(n) * float(room.cfg.get("frozen_share", 0.6)))
                start = room.frozen.epoch_start(cap)
                head, _ = room.frozen.head(cap)
                p = room.debate_prompt(n, None)
                stable = room.shared_prefix() + "\n" + head
                self.assertTrue(p.startswith(stable), (n, r))
                if s["starts"] and start != s["starts"][-1]:
                    s["jumps"] += 1
                if s["prev"] is not None and not p.startswith(s["prev"]):
                    s["misses"] += 1
                s["starts"].append(start)
                s["prev"] = stable
                ceiling = room._ceiling(n)
                if ceiling:
                    self.assertLessEqual(len(p.encode("utf-8")), ceiling, (n, r))
        self.assertGreaterEqual(len(room.frozen.manifest), 25)
        for n, s in stats.items():
            self.assertEqual(s["starts"], sorted(s["starts"]), n)          # never moves backwards
            self.assertGreater(s["jumps"], 0, n)                         # the epoch path was exercised
            self.assertEqual(s["misses"], s["jumps"], n)                  # a miss ONLY at an epoch jump
            self.assertLessEqual(s["misses"], 10, (n, s["misses"]))       # small vs 30 rounds
        self.stats = {n: (s["misses"], s["starts"][-1]) for n, s in stats.items()}


class OutOfOrder(Base):
    """Plan step 5 (dispute 2): a late reply tagged with an older round must never rewrite a frozen chunk."""

    def test_late_reply_tagged_old_round_never_rewrites(self):
        room = self.three_rounds(self.room(cfg()))            # rounds 0..1 frozen in 2 chunks
        before = {m["file"]: (room.frozen.dir / m["file"]).read_bytes() for m in room.frozen.manifest}
        upto = room.frozen.upto
        room.add("m1", "LATE reply to round 0", round_no=0)    # appended after round-2/3 entries
        room.round()                                           # round 4: freezes round 2 (late reply stays open)
        room.round()                                           # round 5: freezes round 3 + the late reply
        after = {m["file"]: (room.frozen.dir / m["file"]).read_bytes() for m in room.frozen.manifest}
        for f, b in before.items():
            self.assertEqual(after[f], b, f)                    # no frozen file rewritten
        late = [i for i, e in enumerate(room.transcript) if e["text"] == "LATE reply to round 0"][0]
        self.assertGreater(late, upto)
        self.assertLessEqual(late + 1, room.frozen.upto)       # frozen later, in a NEW chunk, in transcript order
        new = "".join(room.frozen.chunks[len(before):])
        self.assertIn("LATE reply to round 0", new)
        self.assertNotIn("LATE reply to round 0", "".join(room.frozen.chunks[:len(before)]))


class WriteOnce(Base):
    def test_existing_chunk_with_other_bytes_is_never_overwritten(self):
        d = self.home / "s.frozen"
        prefix._write_once(d / "chunk-0001.txt", b"one")
        prefix._write_once(d / "chunk-0001.txt", b"one")         # identical: adopted (crash before sidecar)
        with self.assertRaises(prefix.FrozenError):
            prefix._write_once(d / "chunk-0001.txt", b"two")
        self.assertEqual((d / "chunk-0001.txt").read_bytes(), b"one")
        self.assertEqual(list(d.glob("*.tmp*")), [])


class Resume(Base):
    def saved(self):
        room = self.three_rounds(self.room(cfg(), lock_project=False))
        room.persist()
        st, _ = StateStore.for_log(room.log_path).load()
        return room, st

    def test_resume_reads_frozen_bytes_from_disk(self):
        room, st = self.saved()
        self.assertTrue(st["frozen"])
        # rewrite a frozen entry's text in the SIDECAR transcript: a re-render would show it, disk bytes must win
        st["transcript"][0]["text"] = "TAMPERED-IN-SIDECAR"
        r2 = self.room(cfg(), lock_project=False)
        restore_room(r2, st)
        self.assertEqual(r2.frozen.chunks, room.frozen.chunks)
        p = r2.debate_prompt("lead", None)
        self.assertIn("BRIEF: make the parser faster", p)
        self.assertNotIn("TAMPERED-IN-SIDECAR", p.split("=== DEBATE SO FAR ===")[0])
        self.assertEqual(r2.frozen_files, room.frozen_files)

    def test_corrupt_truncated_or_missing_chunk_refuses(self):
        room, st = self.saved()
        f = room.frozen.dir / st["frozen"][0]["file"]
        good = f.read_bytes()
        for bad in (good[:-5], b"X" + good[1:], None):
            if bad is None:
                f.unlink()
            else:
                f.write_bytes(bad)
            with self.assertRaises(StateError):
                restore_room(self.room(cfg(), lock_project=False), json.loads(json.dumps(st)))
            if bad is None:
                f.write_bytes(good)

    def test_old_sidecar_without_frozen_keys(self):
        room, st = self.saved()
        st.pop("frozen"), st.pop("frozen_files")
        r2 = self.room(cfg(), lock_project=False)
        restore_room(r2, st)
        self.assertEqual(r2.frozen.manifest, [])


if __name__ == "__main__":
    unittest.main()
