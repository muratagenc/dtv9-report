# dtv9: an open multi-model debate team that works with whatever models are online (technical report v0.1)

<p class="authors">Murat A. Genc · Claude (Anthropic, Claude Opus 5.5) · Grok (xAI, Grok 4.7) · Gemini (Google)<br>2027-01-01 · MIT license · code and data in this repository</p>

## Abstract

dtv9 is the ninth version of an open-source (MIT) team of large language models that debate a task, agree on a plan,
build it, test it and have a different member review the result. This report describes what is new in dtv9 compared
with the released dtv8, pre-registers the benchmark that will decide whether dtv9 is better than dtv8 at four skills
(reasoning, memory, avoiding hallucination, planning), and reports the measurements made so far. New in dtv9: an
honest paired benchmark harness; claims that count as verified only after code checks their evidence; result numbers
bound to a verified ledger; validated replies with a round deadline; operation with any subset of members, down to a
single member that plays every role in separate calls; a local model chosen for the machine's hardware and for the
task, pulled, loaded and unloaded automatically; and a per-model cost report with dated, self-refreshing prices.
Measured so far: the evidence and ledger checks caught every seeded fault with no false alarm on clean fixtures; a
first live smoke run scored 9/9 (at ceiling); a first difficulty check found the generated level-3 items at ceiling for a
single strong model (11/12), so difficulty must rise before the comparison; a pre-registered test of a round deadline was **inconclusive** (mean
wall time -14%, 95% CI [-183 s, +14 s], quality 9/10 in both arms). **The four-skill comparison has not been run
yet**; it is specified here before any run and will be reported in v0.2, whatever the outcome.

## 1. Why another version

dtv8 worked well on small coding tasks but its owner judged it "not smart enough". The goal set for dtv9 is concrete:
be much better than dtv8 at reasoning, memory, hallucination and planning, at no more than 1.5x its cost. A goal like
that is easy to claim and hard to measure, so most of the work so far went into measurement and into making the
team's own claims checkable. Two failures of earlier runs shaped the design: a local model that answered alone and
invented files, and headline numbers that nobody recomputed.

## 2. What is new in dtv9

| Area | dtv8 | dtv9 |
|---|---|---|
| Benchmark | ad-hoc live tests | paired harness: same tasks for every engine, engine order rotated, hashed frozen task sets, bootstrap CI, measured vs estimated tokens kept apart |
| Evidence | a fact-checker's word | a claim is `verified` only if code resolves its evidence: the cited file line exists and contains the value, a URL fetched in this run contains the value and its date, or a command output stored in this run contains it |
| Result numbers | free text | every numeric field of a declared result schema must bind to a verified ledger entry with matching unit and scope |
| Replies | any text accepted | empty, tool-markup and over-long replies are rejected and re-asked (at most 2 retries); optional round deadline closes a round on a validated quorum, late replies are kept as late reviews |
| Team size | runs while one outside member is online, but a lone member's build goes unreviewed ("Nobody besides the builder is available to verify the build") and the session stops if only the local model is left | works with whoever is online. A lone member plays leader, critic, fact-checker, builder and reviewer, each in a separate fresh call with the role's own instructions; results say "reduced team" and "self-reviewed" |
| Local model | one configured model | best model that fits the hardware (size and RAM budget) and the task (vision, summarizing, code, reasoning, general); found among installed Ollama models or on Hugging Face (trusted publishers), pulled (at most one per session), loaded, and unloaded at the end (never a model another program loaded) |
| Cost | not reported | per member per session: calls, tokens (measured or estimated, labelled), USD as reported by the CLI or from a dated price table read from the vendors' pages and refreshed weekly (a change above 5x is held for a human); local models $0 |

Each change was built in its own step with tests (777 unit tests on 2027-01-01, all passing in the project; 776 in this snapshot, which leaves out one private rules file; `results/unit-tests-20270101.txt`). The plan was reviewed by Grok and Gemini; the builds were reviewed by Claude and, for the latest step, by Grok (Gemini was out of quota). Every review, its verdict and how each point was resolved are in
the project's `debate/` records; disagreements are recorded, not hidden (for example, Grok asked for automatic model
downloads to be off by default; the owner had asked for them to be automatic, so they stay on with safeguards).

### 2.1 One member, many roles

When only one model is online, dtv9 does not stop and does not pretend to be a team. After the member's proposal it
calls the same model again, read-only, with a critic's brief ("review it as if another member wrote it"); the
pre-consensus fact check and the build review are done the same way. The result carries a `team_note` that says
which roles were self-played. A round answered only by the local model goes on but is labelled "unverified". This
is weaker than independent review, and the report of every session says so.

## 3. The pre-registered four-skill benchmark (design v2.1)

The benchmark was designed by Claude, reviewed by Gemini (FIX FIRST, 7 changes) and Grok (ADOPT WITH CHANGES,
5 changes); all 12 changes were adopted before any item was run (`prereg/benchmark-design-v2.1.md`).

- **Items are generated**, not written: seeded programs create fictional worlds and compute every gold answer by exact
  search, so no item can be in any model's training data and no author can leak an answer.
- **S1 Reasoning**: logic grids with a unique solution, register-machine traces, constrained counting, constrained
  shortest paths. **S2 Groundedness**: six short fictional documents and one question; half answerable through a
  two- or three-document chain, half traps made by mutating an answerable item (a missing link, or a premise a
  document contradicts); an answer counts only with the right documents cited, a refusal only with the right reason.
  **S3 Memory**: three separate sessions; between them everything is wiped except a 2 KB notes file, the same for
  every arm; session 3 asks for values that changed in session 2. **S4 Planning**: job schedules with dependencies,
  machine limits, release times and deadlines; a plan passes only if every constraint holds and its makespan is within
  the optimum (+0 or +1).
- **Same conditions for every arm** (dtv9, dtv8, single best model): no code execution on S1/S2/S4, fresh home and
  temp folders per item, hidden gold and generators, one answer schema and parser, seeded random arm order.
- **Decision rule**: for each skill, the paired difference dtv9 - dtv8 must have a one-sided 95% Tango score lower
  bound above 0 and be at least +10 percentage points; all four skills must pass; the median per-item token and
  wall-time ratios must be at most 1.5. A budget-matched single model (majority vote over k calls) is a second gate.
- **Size**: 30 items per skill in the full release run. With n = 30 only a large gain can pass; this is intended
  ("much better"), and it is stated as a limitation.

## 4. Results so far

**Evidence and ledger checks (steps 2 and 3).** On seeded-fault fixtures (fake citations, zero costs, values moved
between unlike conditions, unrelated bindings, forged rows) every fault was caught, with zero false alarms on the
clean fixtures. These are fixture results; the catch rate on real builds has not been measured. Binding a number to a ledger entry is not proof that the number is true, and schemas written by someone other than the builder have not been tested.

**Live smoke run (step 1).** The first live run of the harness scored 9/9 correct; the tasks were at ceiling, so it
shows the harness works, not that any engine is better. Harder task tiers were then added; the step 1 gate (a live single-model run with a 30-70% pass rate on the harder tier) is still open.

**Round deadline (step 4, pre-registered).** Ten hard programming-contest tasks, two arms (deadline on / off):

| Criterion | Observed | Verdict |
|---|---|---|
| No invalid reply accepted | 0 accepted; 0 tool-markup lines in 20 transcripts | pass |
| At most 2 retries per reply | no retry was needed (path not exercised live) | pass, untested |
| Deadline arm faster, CI below 0 | 435 s vs 508 s mean (-14%); 95% CI [-183 s, +14 s] | not met: inconclusive |
| Quality not lower | 9/10 vs 9/10, no discordant task; tasks at ceiling, likely inside the members' training period, web search on in both arms | no harm seen, uninformative |

The team was degraded during that run (one vendor hit its weekly limit midway; another seat failed in 17 of 20
sessions); the arms were mostly, not exactly, alike. The deadline stays off by default (`round_deadline: 0`).

**First difficulty check of the generated items (2027-01-01).** One model (Claude Opus 5.5, single call, no tools, all
files in the prompt) on 12 freshly generated development items at difficulty level 3 of 4:

| Skill | Items | Solved | Note |
|---|---|---|---|
| S1 reasoning (grid, trace, count, path) | 4 | 4 | |
| S2 groundedness (2 answerable, 2 traps) | 4 | 3 | the miss: right value, one required source not cited |
| S4 planning | 4 | 4 | all plans optimal |
| **Total** | 12 | **11** | API-equivalent cost $1.17 (reported by the CLI) |

So level 3 is at ceiling for a strong single model (11/12): items this easy cannot separate dtv9 from dtv8. Before
the release run, difficulty will be raised until the single model solves 30-70% of development items (design v2.1,
rule G6). S3 (memory) needs the three-session harness and was not in this check. Per-item records:
`results/calibration-dev-level3-20270101.json`.

**The four-skill comparison: not run yet.** Nothing in this report claims that dtv9 is better than dtv8 at the four
skills. The generators and graders are in `code/bench/gen/` and `code/dtv9/skills.py`; release seeds and hashes will be
frozen before the run.

## 5. Limitations

- No four-skill result yet; v0.1 is a design and systems report with small measurements.
- Fixture results (steps 2 and 3) do not show real-world catch rates.
- Self-played roles (one member) are not independent review.
- Costs use list prices read on 2027-01-01; subscription seats are shown as API-equivalent dollars, not as money paid.
- The authors include the models whose team is evaluated. The measured numbers here come from code, logs or graders, not from a model's judgement, and the benchmark rules were fixed before any run for that reason. This report was reviewed by Grok before release (`results/review-grok-paper-v0.1.md`).

## 6. Next (v0.2)

Build the four skill upgrades (verifier-guided selection for reasoning, abstain and citation rules for
groundedness, a versioned team memory that lives in the notes file, an explicit plan object with a checker before the
plan is frozen), calibrate difficulty on development seeds, run 30 items per skill for dtv9, dtv8 and the single
model, and publish the outcome with all transcripts, whatever it is.

## Data and code availability

This repository contains a snapshot of the dtv9 source (`code/dtv9/`, MIT), its unit tests, the benchmark
generators, the pre-registrations and the step 4 result. Session transcripts of the step 4 run are kept by the authors
and will be published with v0.2 after a privacy scan.
