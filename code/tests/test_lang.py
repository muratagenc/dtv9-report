"""b2 + backlog 4: the lang flag. Off = byte-identical prompts; on = D8 codebook in the shared prefix, team memory and
findings written as D8 memory lines by code (always valid D8); no d8lang library = English, doctor warns."""
from unittest import mock

import fakes
from dtv9 import lang

try:
    from d8lang import codebook, codec
except ImportError:      # pragma: no cover
    codebook = codec = None

FINDINGS = [{"status": "OPEN", "claim": "retry has no cap", "cite": "client.py:140", "raised_by": "m1", "round": 2,
             "seq": 1},
            {"status": "VERIFIED", "claim": "config read once", "cite": "config.py:31-35", "raised_by": "m2",
             "round": 2, "seq": 2}]


class Lang(fakes.TempHome):
    def mk(self, **over):
        r = self.room(cfg=fakes.make_cfg(**over))
        r.transcript.clear()
        r.findings, r.findings_round = [dict(f) for f in FINDINGS], 2
        st = r.memory_store()
        st.add("fact", "backoff doubles each retry", "open", cite="client.py:140", session="s1")
        st.add("decision", "cap the backoff at 60 seconds", "open", session="s1")
        r.transcript.append({"speaker": "human", "kind": "msg", "text": "fix the backoff retry cap", "round": 1,
                             "human": True, "pin": False})
        return r

    def test_off_is_byte_identical(self):
        b = self.mk(lang=False)                               # one room per test: a room holds the project lock
        p = b.assemble("m1", "TASK")
        del b.cfg["lang"]                                     # key absent == lang off
        b._mem_cache.clear()
        self.assertEqual(b.assemble("m1", "TASK"), p)
        self.assertNotIn("D8", p)
        self.assertIn("- [OPEN] retry has no cap | cite: client.py:140", p)     # English findings
        self.assertIn("(fact; session s1; check: -) backoff doubles each retry", p)  # English memory

    def test_on_renders_valid_d8(self):
        if codebook is None:
            self.skipTest("d8lang not installed")
        r = self.mk(lang=True)
        pre = r.shared_prefix()
        self.assertIn(codebook.system_prompt(), pre)
        self.assertEqual(pre, r.shared_prefix())                            # stable bytes (cacheable)
        fb = r.findings_block()
        self.assertIn("#f1 claim retry has no cap | st open | by m1 | cite client.py:140 | src round 2", fb)
        self.assertIn("#f2 claim config read once | st verified", fb)
        mb = r.memory_block()
        self.assertRegex(mb, r"#m\d+ claim backoff doubles each retry \| st open \| cite client.py:140 \| src s1")
        self.assertRegex(mb, r"#m\d+ choose cap the backoff at 60 seconds")
        d8_lines = [ln for ln in (fb + "\n" + mb).splitlines() if ln.startswith("#")]
        self.assertEqual(len(d8_lines), 4)
        self.assertEqual(codec.check("\n".join(d8_lines)), [])                  # every line is valid D8
        p = r.assemble("m1", "TASK")
        self.assertLess(p.index("=== END D8 ==="), p.index("#f1 claim"))        # codebook before its use

    def test_missing_library_stays_english_and_doctor_warns(self):
        with mock.patch.object(lang, "d8lang", None):
            r = self.mk(lang=True)
            self.assertFalse(lang.enabled(r.cfg))
            self.assertNotIn("D8", r.assemble("m1", "TASK"))
            import io
            from contextlib import redirect_stdout, redirect_stderr
            from dtv9 import doctor
            with mock.patch("dtv9.runner.agent_ready", return_value=(True, "ok")), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                lines = doctor.run_doctor(r, probe_versions=False)
            self.assertTrue(any("d8lang library is not installed" in ln for ln in lines))


if __name__ == "__main__":
    import unittest
    unittest.main()
