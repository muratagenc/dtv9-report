Hooks loaded with 7 errors. See /hooks or grok inspect.
**Verdict: ADOPT WITH CHANGES.** v2 takes Gemini’s seven points in substance. Freeze `SHA256SUMS` only after the locks below. The remaining holes are spec gaps, not a redesign.

### Gemini’s 7 points
1. **Adopted.** No-exec on S1/S2/S4, B1 re-derivation only, per-arm stripping.
2. **Mostly adopted.** Fresh HOME/TMPDIR/engine home, hidden `bench/` and checkers, S3 wipe. `/tmp` outside TMPDIR and leftover item folders still need an explicit wipe.
3. **Mostly adopted.** ~90 facts, 2048-byte cap, single Opus gets the same `notes.md`. The prompt must name `MEMORY_DIR` for every arm.
4. **Mostly adopted.** Mutation traps, `kind`/`doc_id`, timeout=0, 15/15, closed-context scope. Citation scoring still allows shotgun `doc_ids`.
5. **Adopted as the allowed deviation.** Claim narrowed to constrained plan synthesis.
6. **Adopted.** Shared schema/parser and seeded arm order. S4 must accept `plan.json` as the answer file.
7. **Mostly adopted.** Tango, 4×30, 8/8/7/7, contiguous seeds, no filtering, 0.3–0.7 freeze, single@k. CI sidedness and token accounting are still loose.

### Numbered changes
1. **S2 citations:** score 1 only if given `doc_ids` equal the gold set (or gold plus at most one extra). Citing all 4–8 docs currently satisfies `gold ⊆ given`.
2. **S3 interface:** every arm’s prompt must say that only `MEMORY_DIR/notes.md` survives, the 2048-byte cap, and the truncation rule (keep a defined prefix, log excess). Session 1–2 tasks must not reveal session-3 keys.
3. **Isolation:** wipe `/tmp` and any path outside the item work folder between items and S3 sessions. Confirm gold, seeds, and other items’ folders are unreadable. Allow writing only the required output (`answer.json` or S4 `plan.json`).
4. **Stats lock:** one-sided Tango 95% lower bound `> 0` (α=0.05), plus point `≥ +10 pp`, all 4 skills. Define tokens as input+output+reasoning+cache, labelled measured vs estimated. Cost gate = median of per-item `dtv9/dtv8` ratios `≤ 1.5` for tokens and wall time.
5. **Comparators:** pre-register `dtv9` vs `dtv8` as the pass gate. Report single@k as a second gate only if that is intended. State that no-exec is the test condition for every arm, including `dtv8`.

### Questions
1. **Still gameable/unfair:** shotgun S2 citations; S3 if only `dtv9` is told about `notes.md`; `/tmp` or cross-item reads; S4 write path. `dtv8` “as released” on S3 is fair only if it receives the same `notes.md` prompt.
2. **S4 narrowing:** acceptable for a first paper if the paper claims constrained plan synthesis only and B4 replanning stays in unit tests. S4 still overlaps S1 search; keep the narrowed claim in the abstract.
3. **single@k:** fair for S1/S2 if `k` is frozen from dev medians before release. Cap `k≤5` under-matches when `dtv9` uses `>5×` tokens; raise the cap or state the residual. S3/S4 `single@1` is the right shape (notes / no gold checker), but it is not budget-matched; say so, or give single a self-check loop up to `dtv9`’s dev-median tokens without exposing the checker.
