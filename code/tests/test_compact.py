"""b5 (design2 §2 + A2/A4): local compactor with a FAKE Ollama only (no model loads, no network)."""
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from dtv9 import compact, prefix

LONG = ("The parser fails on empty input, see dtv9/room.py:120. "
        "It does not retry after a timeout. "
        "We measured 37 retries in 12 rounds [unverified]. "
        + "This is filler prose that the summary may drop while keeping every checked fact intact. " * 30)


class Busy(Exception):
    pass


class FakeOllama:
    def __init__(self, seated=("qwen3.5:9b",), reply="Parser summary.", busy=False):
        self.seated, self.reply, self.busy = list(seated), reply, busy
        self.calls, self.events, self.waits = [], [], []

    @contextmanager
    def turn(self, wait_s=1800, every=2):
        self.waits.append(wait_s)
        if self.busy:
            raise Busy("busy")
        self.events.append("lock")
        yield
        self.events.append("unlock")

    def loaded(self, base=None):
        self.events.append("ps")
        return list(self.seated)

    @staticmethod
    def same(a, b):
        return a.split(":")[0] == b.split(":")[0] and (a.split(":") + ["latest"])[1] == (b.split(":") + ["latest"])[1]

    def chat_message(self, model, messages, **kw):
        self.calls.append((model, kw))
        self.events.append("chat")
        if isinstance(self.reply, Exception):
            raise self.reply
        return {"content": self.reply}


def cfg(**kw):
    return {"compact": True, "compactor_model": "qwen3.5:9b", **kw}


def entry(text=LONG, rnd=1, speaker="opus"):
    return {"speaker": speaker, "kind": "msg", "text": text, "round": rnd}


class Restore(unittest.TestCase):
    def test_dropped_cite_number_tag_negation_restored_once_in_order(self):
        out = compact.restore(LONG, "The parser has a bug.")
        self.assertIsNotNone(out)
        for s in ("The parser fails on empty input, see dtv9/room.py:120.", "It does not retry after a timeout.",
                  "We measured 37 retries in 12 rounds [unverified]."):
            self.assertEqual(out.count(s), 1, s)
        self.assertLess(out.index("dtv9/room.py:120"), out.index("37 retries"))

    def test_sentence_already_kept_is_not_duplicated(self):
        s = "It does not retry after a timeout."
        out = compact.restore(LONG, "Parser fails, dtv9/room.py:120. " + s + " 37 retries in 12 rounds [unverified].")
        self.assertEqual(out.count(s), 1)

    def test_number_token_is_whole_token(self):
        self.assertFalse(compact._has("we saw 120 items", "12"))
        self.assertFalse(compact._has("ratio 1.25", "1.2"))
        self.assertTrue(compact._has("ratio 1.2.", "1.2"))
        out = compact.restore(LONG, "Parser bug, 120 retries, no timeout retry.")
        self.assertIn("37 retries in 12 rounds", out)

    def test_ninety_percent_rule_after_restore(self):
        orig = "A plain sentence about facts. " * 10
        n = len(orig)
        self.assertIsNotNone(compact.restore(orig, "x" * (int(0.9 * n) - 1)))
        self.assertIsNone(compact.restore(orig, "x" * -(-9 * n // 10)))      # ceil(0.9n) -> rejected
        # restore itself can push it over the line: a short summary of a fact-dense text -> full text
        dense = "File a.py:1 has 3 bugs. File b.py:2 has 4 bugs. Not fixed."
        self.assertIsNone(compact.restore(dense, "Bugs."))

    def test_empty_and_think_only_reply_rejected(self):
        self.assertIsNone(compact.restore(LONG, ""))
        self.assertIsNone(compact.restore(LONG, "<think>long musing</think>  "))
        self.assertNotIn("musing", compact.restore(LONG, "<think>musing</think>Parser bug."))

    def test_rephrased_negation_flip_is_NOT_caught(self):
        """Documented limitation (deepseek): a flip that keeps the negation count equal passes the guard."""
        orig = "The build passes. The lint is not clean. " + "Filler prose here for size only. " * 20
        out = compact.restore(orig, "The build is not green. The lint is clean.")
        self.assertIsNotNone(out)
        self.assertNotIn("The lint is not clean.", out)

    def test_negation_heavy_turn_cost_measured(self):
        """Plan step 3: a realistic review turn where 7/14 sentences carry a negation and the summary drops most
        negations. Negation restore re-adds every negated sentence (measured: 14.5% -> 56.3% of the original),
        so compaction still lands, but at ~4x the summary size (decisions D-b5-7)."""
        sents = [
            "I read the freeze path and the compactor wiring before writing this.",
            "The hook does not run when compact is off, see dtv9/room.py:695.",
            "Freeze still happens one round late, which is what A2 expects.",
            "There is no blocking wait at freeze time, so the critical path is unchanged.",
            "The worker never retries a busy lock; it records a skip instead.",
            "I could not find a test for a resume after a summary was accepted but not frozen.",
            "That case is safe because the entry just freezes as full text.",
            "The restore guard keeps 12 cites in my sample and drops none.",
            "It does not catch a rephrased flip, and the docstring says so.",
            "The 90% rule runs after restore, which is the right order.",
            "Nothing in the transcript is edited; only frozen chunk bytes differ.",
            "I would not lower the 180 s timeout without a live measurement.",
            "The manifest records how many entries were compacted per chunk.",
            "Overall I see no blocking defect, and I recommend committing after the README note.",
        ]
        orig = " ".join(sents) + " " + " ".join(sents).replace("I ", "We ")
        summary = ("Hook off when compact off (dtv9/room.py:695). Freeze one round late per A2, no blocking wait. "
                   "Busy lock is never retried. Restore guard keeps 12 cites. Flip not caught (documented). "
                   "90% rule after restore. Transcript untouched. Keep 180 s timeout. No blocking defect; commit.")
        out = compact.restore(orig, summary)
        self.assertIsNotNone(out)
        ratio = len(out) / len(orig)
        self.assertLess(len(summary) / len(orig), 0.2)
        self.assertTrue(0.45 < ratio < 0.65, ratio)            # measured 0.563
        for s in compact.sentences(orig):
            if compact._NEG_RE.search(s):
                self.assertIn(s, out)
        # every sentence negated -> restore re-adds everything -> 90% rule -> full text
        all_neg = " ".join(f"Point {chr(65 + i)} does not hold for the {w} path in this design, as far as I checked it."
                           for i, w in enumerate(["parser", "freeze", "resume", "lock", "queue", "render",
                                                  "manifest", "config", "worker", "guard", "prompt", "chunk",
                                                  "session", "summary", "transcript", "roster", "limits",
                                                  "verify", "bench", "doctor", "memory", "plan", "usage"]))
        self.assertGreater(len(all_neg), compact.MIN_CHARS)
        self.assertIsNone(compact.restore(all_neg, "Short summary without negations."))


class Compactor(unittest.TestCase):
    def mk(self, **kw):
        ol = FakeOllama(**kw)
        return compact.Compactor(cfg(), ollama=ol, background=False), ol

    def test_off_by_default_never_touches_ollama(self):
        ol = FakeOllama()
        c = compact.Compactor({"compactor_model": "qwen3.5:9b"}, ollama=ol, background=False)
        self.assertFalse(c.enabled)
        self.assertFalse(c.submit(entry()))
        c.pump()
        self.assertEqual(ol.events, [])
        from dtv9.config import DEFAULT_CONFIG
        self.assertFalse(DEFAULT_CONFIG["compact"])
        self.assertEqual(DEFAULT_CONFIG["compactor_model"], "qwen3.5:9b")
        self.assertFalse(compact.Compactor({"compact": True, "compactor_model": ""}).enabled)

    def test_happy_path_wait0_seat_check_inside_lock_nonexclusive(self):
        c, ol = self.mk()
        e = entry()
        c.submit(e)
        c.pump()
        self.assertEqual(ol.waits, [0])
        self.assertEqual(ol.events, ["lock", "ps", "chat", "unlock"])     # /api/ps read INSIDE the turn lock
        self.assertFalse(ol.calls[0][1]["exclusive"])                     # no 2nd lock, no free_memory
        self.assertIn("num_predict", ol.calls[0][1]["options"])
        self.assertTrue(c.take(e).startswith("Parser summary."))

    def test_busy_skips_without_retry(self):
        c, ol = self.mk(busy=True)
        c.submit(entry())
        c.pump()
        self.assertEqual(ol.waits, [0])
        self.assertEqual(ol.calls, [])
        self.assertIsNone(c.take(entry()))
        self.assertIn("Busy", c.skips[-1])

    def test_no_swap_skips(self):
        for seated in ([], ["gemma3:12b"], ["qwen3.5:9b", "gemma3:12b"], ["qwen3.5:27b"]):
            c, ol = self.mk(seated=seated)
            c.submit(entry())
            c.pump()
            self.assertEqual(ol.calls, [], seated)
            self.assertIsNone(c.take(entry()), seated)

    def test_failures_fall_back_to_full_text_and_never_raise(self):
        for reply in (TimeoutError("slow"), "", None, "<think>x</think>", "x" * len(LONG)):
            c, ol = self.mk(reply=reply)
            c.submit(entry())
            c.pump()
            self.assertIsNone(c.take(entry()), repr(reply)[:30])

    def test_short_and_non_msg_turns_not_queued(self):
        c, ol = self.mk()
        self.assertFalse(c.submit(entry(text="short")))
        self.assertFalse(c.submit({**entry(), "kind": "build"}))

    def test_records_call_and_skip(self):
        recs = []
        ol = FakeOllama(seated=[])
        c = compact.Compactor(cfg(), ollama=ol, background=False, record=lambda **kw: recs.append(kw))
        c.submit(entry())
        c.pump()
        self.assertEqual(recs[-1]["kind"], "skip")
        ol.seated = ["qwen3.5:9b"]
        c.submit(entry(text=LONG + " x"))
        c.pump()
        self.assertIn("call", [r["kind"] for r in recs])


class BackgroundWorker(unittest.TestCase):
    def test_worker_runs_exits_when_idle_and_restarts(self):
        import time
        ol = FakeOllama()
        c = compact.Compactor(cfg(), ollama=ol)          # background=True (real thread, fake Ollama)
        c.idle_s = 0.05
        e1, e2 = entry(rnd=1), entry(rnd=2)
        c.submit(e1)
        for _ in range(200):
            if c._worker is None:
                break
            time.sleep(0.01)
        self.assertIsNone(c._worker)                     # exited after idle, state reset under _wlock
        c.submit(e2)                                     # must start a fresh worker, not orphan the job
        for _ in range(200):
            if c._worker is None:
                break
            time.sleep(0.01)
        self.assertEqual(len(ol.calls), 2)
        self.assertIsNotNone(c.take(e1))
        self.assertIsNotNone(c.take(e2))


class FreezeOnce(unittest.TestCase):
    """A2: the frozen bytes are decided once; a late summary never changes them."""

    def tr(self):
        return [entry(rnd=1), {"speaker": "Lead", "kind": "msg", "text": "ok", "round": 1}, entry(text="r2", rnd=2)]

    def test_late_summary_does_not_change_frozen_bytes(self):
        with tempfile.TemporaryDirectory() as d:
            ol = FakeOllama()
            c = compact.Compactor(cfg(), ollama=ol, background=False)
            tr = self.tr()
            c.submit(tr[0])                      # queued, not yet run
            st = prefix.FrozenStore(Path(d))
            self.assertTrue(st.freeze(tr, 3, c.take))
            before = (Path(d) / "chunk-0001.txt").read_bytes()
            self.assertEqual(before, prefix.chunk_text(tr[:2])[0].encode())
            c.pump()                             # summary arrives after the freeze
            self.assertEqual(ol.calls, [])       # job dropped before even calling the model
            self.assertIsNone(c.take(tr[0]))
            self.assertEqual((Path(d) / "chunk-0001.txt").read_bytes(), before)
            st2 = prefix.FrozenStore(Path(d))
            st2.load(st.manifest)               # resume: same bytes, hash ok
            self.assertEqual(st2.chunks, st.chunks)

    def test_ready_summary_becomes_the_frozen_form(self):
        with tempfile.TemporaryDirectory() as d:
            c = compact.Compactor(cfg(), ollama=FakeOllama(), background=False)
            tr = self.tr()
            c.submit(tr[0])
            c.pump()
            st = prefix.FrozenStore(Path(d))
            st.freeze(tr, 3, c.take)
            txt = st.chunks[0]
            self.assertIn(compact.MARK, txt)
            self.assertIn("Parser summary.", txt)
            self.assertNotIn("filler prose", txt)
            self.assertIn("[Lead]\nok\n", txt)   # mixed per entry
            self.assertEqual(st.manifest[0]["compacted"], 1)
            self.assertEqual(tr[0]["text"], LONG)          # transcript never edited
            head, _ = st.head(10 ** 9)
            self.assertTrue(head.endswith(txt))


class RoomWiring(unittest.TestCase):
    def test_room_queues_member_turns_and_freezes_with_summary(self):
        from dtv9.room import Room
        r = Room.__new__(Room)
        r.compactor = compact.Compactor(cfg(), ollama=FakeOllama(), background=False)
        r.cfg = {"agents": {"opus": {}}}
        r.round_no = 1
        r.transcript, r.member_secs = [], {}
        r.log = lambda *a, **k: None
        r.persist = lambda: None
        r.add("opus", LONG)
        r.add("Lead", LONG)                       # human turns are not compacted
        self.assertEqual(r.compactor._q.qsize(), 1)
        r.compactor.pump()
        with tempfile.TemporaryDirectory() as d:
            r.frozen = prefix.FrozenStore(Path(d))
            r.round_no = 3
            r.freeze_rounds()
            self.assertIn("Parser summary.", r.frozen.chunks[0])
            self.assertEqual(r.frozen.chunks[0].count(compact.MARK), 1)


if __name__ == "__main__":
    unittest.main()
