#!/usr/bin/env python3
"""Build the dtv9 `lcb` bench tier from a LiveCodeBench JSONL file (step 1d). Stdlib only.

  python3 tools/lcb_tier.py --src ~/swhouse/data/benchmarks/livecodebench/test6.jsonl \
      [--out ~/swhouse/data/dtv9-bench/tasks-lcb-hard] --difficulty hard --n 30 --seed 0 [--after YYYY-MM-DD]

Selection: stdin/stdout problems of the difficulty (functional/starter-code problems and "any valid answer" /
float-tolerance problems skipped and counted), sorted by question_id, ordered by sha256(f"{seed}:{question_id}"),
first n. Private tests are decoded only for the chosen rows (safe decoder, dtv9/lcb.py). Writes per problem:
`<id>/task.json` (statement as the brief), `<id>/files/` (empty work seed), `<id>/gold/tests.json` (public+private
tests, never copied to engines), plus manifest.json and SHA256SUMS. The output folder must be OUTSIDE the repo:
the problem text and tests are third-party data for private evaluation only. Exit 2 if fewer than n qualify.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from dtv9 import bench, lcb  # noqa: E402

BRIEF = """Solve this competitive programming problem in Python 3.

Write a complete program to the file solution.py in the project folder. It must read the input from standard input
and print the answer to standard output, exactly in the format the problem asks. Only the Python standard library is
available; there is no network. Each test has a time limit of about {timeout:g} seconds.

PROBLEM: {title}

{content}
"""


def build(src: Path, out: Path, *, difficulty: str, n: int, seed: int, after: str = "",
          allow_multi: bool = False) -> dict:
    if bench.inside_repo(out):
        raise SystemExit(f"lcb_tier: --out {out} is inside the repo; third-party problems and tests must stay "
                         f"outside {bench.REPO_ROOT}")
    rows = []
    with src.open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                rows.append(json.loads(line))
    chosen, counts = lcb.select_rows(rows, difficulty=difficulty, n=n, seed=seed, after=after,
                                     allow_multi=allow_multi)
    if len(chosen) < n:
        raise SystemExit(f"lcb_tier: only {len(chosen)} problems qualify (need {n}); counts {counts}")
    if out.exists():
        if not (out / "manifest.json").is_file():
            raise SystemExit(f"lcb_tier: {out} exists and is not an lcb tier folder; refusing to overwrite")
        shutil.rmtree(out)
    out.mkdir(parents=True)
    tasks = []
    for r in chosen:
        qid = str(r["question_id"])
        tid = "lcb_" + "".join(c if c.isalnum() or c in "_-" else "_" for c in qid)
        pub = json.loads(r.get("public_test_cases") or "[]")
        priv = lcb.decode_private_tests(r.get("private_test_cases") or "[]")
        tests = [{"input": t.get("input", ""), "output": t.get("output", "")}
                 for t in [*pub, *priv] if isinstance(t, dict)]
        d = out / tid
        (d / "files").mkdir(parents=True)
        (d / "files" / ".keep").write_text("")
        (d / "gold").mkdir()
        (d / "gold" / "tests.json").write_text(json.dumps(tests))
        spec = {"id": tid, "title": f"LCB {r.get('platform', '')} {qid}", "kind": lcb.KIND, "build": True,
                "brief": BRIEF.format(timeout=lcb.TEST_TIMEOUT_S, title=r.get("question_title", ""),
                                      content=r.get("question_content", "")),
                "question_id": qid, "platform": r.get("platform"), "contest_id": r.get("contest_id"),
                "contest_date": r.get("contest_date"), "difficulty": r.get("difficulty"), "n_tests": len(tests)}
        (d / "task.json").write_text(json.dumps(spec, indent=1))
        tasks.append({"id": tid, "question_id": qid, "contest_date": r.get("contest_date"),
                      "platform": r.get("platform"), "n_tests": len(tests)})
    manifest = {"source": str(src), "source_sha256": bench.sha256_file(src),
                "selection": {"difficulty": difficulty, "n": n, "seed": seed, "after": after or None,
                              "allow_multi_answer": allow_multi,
                              "rule": "filter (difficulty, after, stdin-only, no multi-answer) -> sort question_id "
                                      "-> order by sha256(f'{seed}:{question_id}') -> first n"},
                "counts": counts, "tasks": tasks,
                "license": "LiveCodeBench data: private evaluation only; never commit problem text or tests"}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1))
    bench.write_sha256sums(out)
    return manifest


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--src", required=True, type=Path)
    ap.add_argument("--out", type=Path, default=lcb.DEFAULT_LCB_DIR)
    ap.add_argument("--difficulty", default="hard")
    ap.add_argument("--n", type=int, default=30)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--after", default="", help="only contests on/after YYYY-MM-DD (contamination split)")
    ap.add_argument("--allow-multi-answer", action="store_true",
                    help="keep 'any valid answer' / float-tolerance problems (the exact checker may fail them)")
    a = ap.parse_args(argv)
    m = build(a.src.expanduser().resolve(), a.out.expanduser().resolve(), difficulty=a.difficulty, n=a.n,
              seed=a.seed, after=a.after, allow_multi=a.allow_multi_answer)
    print(json.dumps({"out": str(a.out), "counts": m["counts"], "tasks": len(m["tasks"]),
                      "source_sha256": m["source_sha256"][:16]}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
