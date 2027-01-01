"""Step 4 gate support: the same engine under two configs (`dtv9@label` + --variant). No AI calls."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from dtv9 import bench


class Variants(unittest.TestCase):
    def test_label_maps_to_base_engine(self):
        self.assertEqual(bench.base_engine("dtv9@deadline"), "dtv9")
        self.assertEqual(bench._engine_cmd("dtv9@deadline"), bench._engine_cmd("dtv9"))
        self.assertEqual(bench.common_caps(["dtv9", "dtv9@deadline"]), bench.ENGINE_CAPS["dtv9"])

    def test_each_side_gets_its_own_config_and_is_paired(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            a, b = d / "a.json", d / "b.json"
            a.write_text(json.dumps({"round_deadline": 0}))
            b.write_text(json.dumps({"round_deadline": 120}))
            seen = {}

            def runner(eng, task, work, home):
                seen[(eng, task.id)] = json.loads((home / "config.json").read_text())["round_deadline"]
                return bench._dry_runner(eng, task, work, home)
            res = bench.run_benchmark(["dtv9", "dtv9@deadline"], bench.BUILTIN_TASKS[:2], runner=runner,
                                      out=d / "out", config=a, variants={"dtv9@deadline": b})
            self.assertEqual({v for (e, _), v in seen.items() if e == "dtv9"}, {0})
            self.assertEqual({v for (e, _), v in seen.items() if e == "dtv9@deadline"}, {120})
            self.assertEqual((res["pairs"][0]["a"], res["pairs"][0]["b"]), ("dtv9", "dtv9@deadline"))
            self.assertIn("dtv9@deadline", res["variants"])

    def test_label_without_variant_is_refused(self):
        with self.assertRaises(ValueError):
            bench.run_benchmark(["dtv9", "dtv9@x"], bench.BUILTIN_TASKS[:1], runner=lambda *a: None)
        self.assertEqual(bench.bench_main(["--engines", "dtv9,dtv9@x"]), 2)


if __name__ == "__main__":
    unittest.main()
