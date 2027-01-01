"""b3 option A (boss trio 2026-12-28): D8 encode-at-freeze. Start probes decide once; frozen rounds use checked D8;
transcript/log stay English; every encoding goes to the sidecar; any failure -> English."""
import json
import re

import fakes
from dtv9 import lang

try:
    from d8lang import atoms
except ImportError:      # pragma: no cover
    atoms = None

LONG = ("I reviewed parser.py:40 and the streaming reader does not cap memory; on the 50 MB sample it used 900 MB. "
        "We may need chunks of 4096 lines. ") * 6          # > 800 chars, has cites, numbers, a negation, a hedge


def fake_encoder(prompt, *a):
    """A deterministic 'model' that writes valid, shorter D8 for any message (keeps atoms, NOT and hedges)."""
    if "=== MESSAGE\n" not in prompt:
        return reader(prompt)
    text = prompt.split("=== MESSAGE\n", 1)[1]
    body = "note " + " ".join(atoms.extract(text)) + " NOT" * atoms.negations(text) + " may" * atoms.hedges(text)
    return json.dumps({"d8": body})


def reader(prompt, *a):
    if "Read these D8 memory items" in prompt:
        return '{"unsettled": ["#f1", "#m9"], "verified_cite": "config.py:31-35", "retry_raised_by": "m1", "cap_seconds": 60}'
    return LONG


def bad_reader(prompt, *a):
    if "Read these D8 memory items" in prompt:
        return '{"unsettled": ["#f1"], "verified_cite": "config.py:31-35", "retry_raised_by": "m1", "cap_seconds": 60}'
    return LONG


class FrozenD8(fakes.TempHome):
    def mk(self, behaviours=None, **over):
        if atoms is None:
            self.skipTest("d8lang not installed")
        cfg = fakes.make_cfg(**{"lang": True, "lang_frozen": True, "lang_encoder": "m1", "_target_rounds": 4, **over})
        caller = fakes.FakeCaller(behaviours or {"lead": reader, "m1": fake_encoder, "m2": reader})
        r = self.room(cfg=cfg, caller=caller)
        r.compactor._background = False           # deterministic: probes and encodes run when pumped
        return r, caller

    def test_probes_pass_frozen_rounds_in_d8_transcript_english(self):
        r, caller = self.mk()
        self.assertIsInstance(r.compactor, lang.FrozenEncoder)
        for _ in range(3):
            r.round()
            r.compactor.pump()
        self.assertEqual(r.compactor.state, "on", r.compactor.why)
        head, _ = r.frozen.head(10 ** 9)
        self.assertIn(lang.D8_MARK, head)                                   # round 1 frozen at round 3, in D8
        self.assertIn("parser.py:40", head)                                 # atoms survive
        self.assertNotIn(LONG.strip()[:60], head.split(lang.D8_MARK, 1)[1][:200])
        self.assertTrue(all(e["text"] == LONG for e in r.transcript if e.get("kind") == "msg"
                            and e["speaker"] in ("m2",)))                  # transcript never edited
        side = r.session.path.with_suffix(".d8.jsonl")
        rows = [json.loads(x) for x in side.read_text().splitlines()]
        self.assertTrue(rows and all(row["en"] and row["d8"] and row["ok"] for row in rows))
        self.assertNotIn("[D8]", r.session.path.read_text())               # human log stays English
        calls = [c["name"] for c in caller.calls if "Read these D8 memory items" in c["prompt"]]
        self.assertEqual(sorted(calls), ["lead", "m1", "m2"])               # every active member read-back probed

    def test_resume_past_round_one_still_decides(self):
        """release review 2026-12-29 (Gemini): a resumed room starts at round >= 2; start() must still run, else
        _decided is never set and the first encode waits forever."""
        r, caller = self.mk()
        r.round_no = 2                            # as restored by --resume
        r.round()
        self.assertTrue(r.compactor._decided.is_set())
        self.assertIn(r.compactor.state, ("on", "off"))

    def test_short_session_stays_off(self):
        r, caller = self.mk(_target_rounds=2)
        r.round()
        self.assertEqual(r.compactor.state, "off")
        self.assertIn("planned rounds 2 < 3", r.compactor.why)
        self.assertFalse(any("D8 language" in c["prompt"] for c in caller.calls))   # no probe calls at all

    def test_readback_failure_turns_it_off_and_freezes_english(self):
        r, _ = self.mk({"lead": reader, "m1": fake_encoder, "m2": bad_reader})
        for _ in range(3):
            r.round()
            r.compactor.pump()
        self.assertEqual(r.compactor.state, "off")
        self.assertIn("read-back probe failed for m2", r.compactor.why)
        head, _ = r.frozen.head(10 ** 9)
        self.assertNotIn(lang.D8_MARK, head)

    def test_bad_encoder_turns_it_off(self):
        r, _ = self.mk({"lead": reader, "m1": lambda p, *a: "sorry, cannot" if "=== MESSAGE" in p else reader(p),
                        "m2": reader})
        r.round()
        self.assertEqual(r.compactor.state, "off")
        self.assertIn("encoder m1 failed the probe: reply_not_json", r.compactor.why)

    def test_compact_and_lang_frozen_are_exclusive(self):
        r, _ = self.mk(compact=True)
        self.assertIsInstance(r.compactor, lang.FrozenEncoder)
        self.assertTrue(any("compact is ignored" in n for n in r.notes))

    def test_terse_control_arm(self):
        def terse_enc(prompt, *a):
            if '{"terse": "..."}' not in prompt:
                return reader(prompt)
            text = prompt.split("=== MESSAGE\n", 1)[1]
            return json.dumps({"terse": "Short: " + " ".join(atoms.extract(text)) + " not" * atoms.negations(text)
                               + " may" * atoms.hedges(text)})
        r, caller = self.mk({"lead": reader, "m1": terse_enc, "m2": reader}, lang=False, lang_frozen_form="terse")
        for _ in range(3):
            r.round()
            r.compactor.pump()
        self.assertEqual(r.compactor.state, "on", r.compactor.why)
        head, _ = r.frozen.head(10 ** 9)
        self.assertIn(lang.TERSE_MARK, head)
        self.assertNotIn("D8 LANGUAGE", r.shared_prefix())                  # no codebook in the terse arm
        self.assertFalse(any("Read these D8 memory items" in c["prompt"] for c in caller.calls))

    def test_target_rounds_read_at_decision_time(self):
        r, _ = self.mk(_target_rounds=None)
        r.cfg["_target_rounds"] = 2                                         # one-shot sets it after the room exists
        r.round()
        self.assertIn("planned rounds 2 < 3", r.compactor.why)

    def test_readback_grader(self):
        self.assertTrue(lang.readback_ok(reader("Read these D8 memory items")))
        self.assertFalse(lang.readback_ok(bad_reader("Read these D8 memory items")))
        self.assertFalse(lang.readback_ok("no json"))
        self.assertTrue(lang.readback_ok('{"unsettled": ["f1", "m9"], "verified_cite": "config.py:31-35", '
                                         '"retry_raised_by": "m1", "cap_seconds": 60}'))   # ids without # (live 23:32)
        self.assertFalse(lang.readback_ok('{"unsettled": ["f1", "f2"], "verified_cite": "config.py:31-35", '
                                          '"retry_raised_by": "m1", "cap_seconds": 60}'))
        self.assertTrue(lang.readback_ok("Sure:\n" + reader("Read these D8 memory items").replace("60", "60.0")))


if __name__ == "__main__":
    import unittest
    unittest.main()
