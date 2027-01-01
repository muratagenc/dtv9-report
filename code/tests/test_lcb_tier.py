"""Step 1d: LCB tier - safe decoding, selection, sandboxed verifier, bench wiring. Invented fixtures only; no LCB
data, no model calls."""
import base64
import io
import json
import os
import pickle
import tempfile
import unittest
import zlib
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import importlib.util

from dtv9 import bench, lcb

_spec = importlib.util.spec_from_file_location("lcb_tier", bench.REPO_ROOT / "tools" / "lcb_tier.py")
lcb_tier = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lcb_tier)

SANDBOX = lcb.sandbox_status()


def enc(obj_pickle: bytes) -> str:
    return base64.b64encode(zlib.compress(obj_pickle)).decode()


class EvilReduce:
    def __reduce__(self):
        return (os.system, ("echo PWNED",))


def row(qid, difficulty="hard", starter="", content="Read n, print n+1.", tests=None, date="2025-02-01"):
    tests = tests or [{"input": "1\n", "output": "2\n", "testtype": "stdin"}]
    return {"question_id": qid, "question_title": f"T{qid}", "question_content": content, "platform": "atcoder",
            "contest_id": "x", "contest_date": date, "starter_code": starter, "difficulty": difficulty,
            "public_test_cases": json.dumps(tests[:1]),
            "private_test_cases": enc(pickle.dumps(json.dumps(tests[1:] or tests))), "metadata": "{}"}


class Decode(unittest.TestCase):
    def test_pickled_str_decodes(self):
        tests = [{"input": "3\n", "output": "4\n"}]
        for proto in range(0, pickle.HIGHEST_PROTOCOL + 1):
            self.assertEqual(lcb.decode_private_tests(enc(pickle.dumps(json.dumps(tests), protocol=proto))), tests)

    def test_class_references_refused(self):
        for payload in (pickle.dumps(EvilReduce()), pickle.dumps(EvilReduce(), protocol=0),
                        b"cos\nsystem\n(S'echo PWNED'\ntR.",              # GLOBAL + REDUCE, hand-written
                        pickle.dumps([1, 2]), pickle.dumps({"a": 1})):     # containers: not a str either
            with self.assertRaises(lcb.UnsafePickle):
                lcb.safe_unpickle_str(payload)

    def test_find_class_raises_even_without_allowlist(self):
        with self.assertRaises(lcb.UnsafePickle):
            lcb._NoClassUnpickler(io.BytesIO(pickle.dumps(EvilReduce()))).load()

    def test_zlib_cap(self):
        bomb = base64.b64encode(zlib.compress(b"\0" * (2 * 1024 * 1024))).decode()
        with self.assertRaises(ValueError):
            lcb.decode_private_tests(bomb, cap=1024 * 1024)

    def test_plain_json_accepted(self):
        self.assertEqual(lcb.decode_private_tests('[{"input": "1", "output": "2"}]'), [{"input": "1", "output": "2"}])


class Selection(unittest.TestCase):
    def rows(self):
        return [row(f"q{i:03d}") for i in range(20)] + [
            row("f1", starter="class Solution:\n    def f(self): pass"), row("e1", difficulty="easy"),
            row("m1", content="If there are multiple solutions, print any of them."), row("old", date="2024-12-01")]

    def test_deterministic_and_order_independent(self):
        a, ca = lcb.select_rows(self.rows(), difficulty="hard", n=5, seed=0)
        b, _ = lcb.select_rows(list(reversed(self.rows())), difficulty="hard", n=5, seed=0)
        self.assertEqual([r["question_id"] for r in a], [r["question_id"] for r in b])
        c, _ = lcb.select_rows(self.rows(), difficulty="hard", n=5, seed=1)
        self.assertNotEqual([r["question_id"] for r in a], [r["question_id"] for r in c])
        self.assertEqual((ca["skipped_functional"], ca["skipped_multi_answer"], ca["pool"]), (1, 1, 21))

    def test_case_insensitive_and_construction_skipped(self):
        rows = [row("a1"), row("ci", content="Print X. The judge is case-insensitive."),
                row("cons", content="Otherwise, print such a placement in the following format:")]
        chosen, c = lcb.select_rows(rows, difficulty="hard", n=5, seed=0)
        self.assertEqual([r["question_id"] for r in chosen], ["a1"])
        self.assertEqual(c["skipped_multi_answer"], 2)

    def test_after_filter(self):
        _, c = lcb.select_rows(self.rows(), difficulty="hard", n=5, seed=0, after="2025-01-01")
        self.assertEqual(c["skipped_before_date"], 1)

    def test_functional_detection(self):
        self.assertTrue(lcb.is_functional(row("x", starter="def f(): pass")))
        r = row("y")
        r["metadata"] = json.dumps({"func_name": "solve"})
        self.assertTrue(lcb.is_functional(r))
        self.assertFalse(lcb.is_functional(row("z")))


class Compare(unittest.TestCase):
    def test_whitespace_and_numbers(self):
        self.assertTrue(lcb.outputs_match("1 2  \n3\n\n", "1 2\n3"))
        self.assertTrue(lcb.outputs_match("1.50\n", "1.5\n"))
        self.assertFalse(lcb.outputs_match("1.5001\n", "1.5\n"))
        self.assertFalse(lcb.outputs_match("Yes\n", "No\n"))
        self.assertFalse(lcb.outputs_match("1\n2\n", "1\n"))


class TierBuild(unittest.TestCase):
    def test_build_out_of_repo_and_refuse_in_repo(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src.jsonl"
            tests = [{"input": "1\n", "output": "2\n"}, {"input": "41\n", "output": "42\n"}]
            src.write_text("\n".join(json.dumps(row(f"q{i}", tests=tests)) for i in range(4))
                           + "\n" + json.dumps(row("f", starter="def f(): pass")) + "\n")
            out = Path(td) / "tier"
            m = lcb_tier.build(src, out, difficulty="hard", n=3, seed=0)
            self.assertEqual(len(m["tasks"]), 3)
            self.assertEqual(m["counts"]["skipped_functional"], 1)
            self.assertEqual(bench.check_sha256sums(out), [])
            t = bench.load_tasks(out, "lcb")
            self.assertEqual(len(t), 3)
            work = Path(td) / "work"
            work.mkdir()
            t[0].setup(work)
            self.assertFalse(any("gold" in p.parts or p.name == "tests.json" for p in work.rglob("*")))
            self.assertNotIn("41", t[0].brief)                    # private tests are not in the brief
            with self.assertRaises(SystemExit):
                lcb_tier.build(src, bench.REPO_ROOT / "bench" / "tmp-lcb", difficulty="hard", n=3, seed=0)
            self.assertFalse((bench.REPO_ROOT / "bench" / "tmp-lcb").exists())
            with self.assertRaises(SystemExit):                    # too few qualify
                lcb_tier.build(src, Path(td) / "t2", difficulty="hard", n=10, seed=0)


def fixture_task(td: Path) -> Path:
    d = td / "task"
    (d / "gold").mkdir(parents=True)
    (d / "gold" / "tests.json").write_text(json.dumps(
        [{"input": "1\n", "output": "2\n"}, {"input": "41\n", "output": "42\n"}]))
    return d


@unittest.skipUnless(SANDBOX == "bwrap", "bwrap sandbox not available here")
class VerifierSandbox(unittest.TestCase):
    def run_sol(self, code, transcript="", timeout=2.0):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            task = fixture_task(td)
            work = td / "work"
            work.mkdir()
            if code is not None:
                (work / "solution.py").write_text(code)
            return lcb.verify_lcb(task, work, transcript, timeout=timeout)

    def test_correct_passes_wrong_fails(self):
        ok, d = self.run_sol("print(int(input()) + 1)\n")
        self.assertTrue(ok, d)
        ok, d = self.run_sol("n = int(input())\nprint(2 if n == 1 else 0)\n")
        self.assertFalse(ok)
        self.assertIn("test 1 wrong answer", d)
        self.assertNotIn("42", d)                                 # no test content in details

    def test_python_block_fallback(self):
        ok, d = self.run_sol(None, "text\n```python\nprint(int(input()) + 1)\n```\n")
        self.assertTrue(ok, d)

    def test_timeout_enforced(self):
        ok, d = self.run_sol("while True:\n    pass\n", timeout=1.0)
        self.assertFalse(ok)
        self.assertIn("TLE", d)

    def test_no_network_no_home_no_env(self):
        code = ("import os, socket\n"
                "home = os.path.expanduser('~')\n"
                "s = socket.socket()\n"
                "try:\n    s.connect(('1.1.1.1', 53)); net = 'NET'\nexcept OSError:\n    net = 'nonet'\n"
                f"real = os.path.isdir({str(Path.home())!r} + '/swhouse')\n"
                "leak = os.environ.get('LCB_SECRET_CANARY')\n"
                "input()\nprint(2 if (net == 'nonet' and not real and leak is None) else 0)\n")
        with mock.patch.dict(os.environ, {"LCB_SECRET_CANARY": "x"}):
            with tempfile.TemporaryDirectory() as td:
                td = Path(td)
                task = fixture_task(td)
                (task / "gold" / "tests.json").write_text(json.dumps([{"input": "1\n", "output": "2\n"}]))
                work = td / "work"
                work.mkdir()
                (work / "solution.py").write_text(code)
                ok, d = lcb.verify_lcb(task, work, "", timeout=3.0)
        self.assertTrue(ok, d)


class VerifierFailsClosed(unittest.TestCase):
    def test_refuses_without_sandbox(self):
        with tempfile.TemporaryDirectory() as td:
            td = Path(td)
            task = fixture_task(td)
            work = td / "work"
            work.mkdir()
            (work / "solution.py").write_text("print(int(input()) + 1)\n")
            ok, d = lcb.verify_lcb(task, work, "", mode="none")
        self.assertFalse(ok)
        self.assertIn("REFUSED", d)


class BenchWiring(unittest.TestCase):
    def test_lcb_not_in_all_and_dry_refused(self):
        self.assertNotIn("lcb", bench.tier_names("all"))
        self.assertEqual(bench.tier_names("lcb"), ["lcb"])
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(bench.bench_main(["--tier", "lcb", "--mode", "dry"]), 2)
        self.assertIn("no reference solutions", err.getvalue())

    def test_live_refuses_in_repo_and_missing(self):
        with mock.patch.dict(os.environ, {"DTV9_BENCH_LCB_DIR": str(bench.REPO_ROOT / "bench")}):
            self.assertIn("inside the repo", bench._lcb_preflight("live", None, []))
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {"DTV9_BENCH_LCB_DIR": str(Path(td) / "nope")}):
                self.assertIn("missing", bench._lcb_preflight("live", None, []))
                self.assertIn("inside the repo", bench._lcb_preflight("live", None, [str(bench.REPO_ROOT)]))

    def test_config_key_wins(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = Path(td) / "config.json"
            cfg.write_text(json.dumps({"bench_lcb_dir": str(Path(td) / "x")}))
            self.assertEqual(lcb.lcb_dir(cfg), Path(td) / "x")

    def test_preflight_hides_tier_from_build_shells(self):
        from dtv9 import runner
        with tempfile.TemporaryDirectory() as td:
            d = Path(td) / "tier"
            d.mkdir()
            (d / "SHA256SUMS").write_text("")
            (d / "manifest.json").write_text(json.dumps({"source": str(Path(td) / "src" / "x.jsonl")}))
            (Path(td) / "src").mkdir()
            with mock.patch.dict(os.environ, {"DTV9_BENCH_LCB_DIR": str(d), "DTV9_BUILD_HIDE_DIRS": ""}), \
                    mock.patch.object(lcb, "sandbox_status", return_value="bwrap"):
                self.assertEqual(bench._lcb_preflight("live", None, []), "")
                hidden = runner.build_hidden_dirs(["grok"])
        self.assertIn(d.resolve(), hidden)
        self.assertIn((Path(td) / "src").resolve(), hidden)


if __name__ == "__main__":
    unittest.main()
