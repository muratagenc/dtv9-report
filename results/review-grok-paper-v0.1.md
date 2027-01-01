Hooks loaded with 7 errors. See /hooks or grok inspect.
**FIX FIRST**

The notes support the fixture results, the 9/9 ceiling smoke, and the inconclusive deadline test. They do not support several product, process, and benchmark claims, and two gate-4 caveats are missing.

1. “the suite has 777 unit tests, all passing” → “the suite had 661 tests, all passing, at step 2 (2026-12-30); a later count is not in these notes.”

2. “a claim is `verified` only if code resolves its evidence: the cited file line exists and contains the value, or a command output stored in this run contains it” → add the plan’s third check: “or a URL fetched this run contains the value and the date.”

3. “Each change was built in its own step, with tests … and reviewed by at least two of the three ‘boss’ models” → “Each built step was tested and reviewed by Claude; the plan was reviewed by Grok and Gemini (both CHANGES, all applied).”

4. Abstract “New in dtv9:” list, and the table rows Team size, Local model, and Cost → mark these as described in the report and not evidenced in the notes, or cut them until the notes cover them. Same for §2.1, the 1.5× cost goal, and all of §3 (four-skill design, n = 30, Tango rule, “all 12 changes were adopted”).

5. “The first live run of the harness scored 9/9 correct” → add: “Step 1 gate still open: a live single-model run on v2 is still required (target pass rate 0.3–0.7, unverified).”

6. “These are fixture results; the catch rate on real builds has not been measured.” → add: “Binding is not truth. Live OPEN rate on real fact-checks is unmeasured. Unseen schemas from a non-builder are still outstanding.”

7. Gate-4 “Quality not lower” row and “The team was degraded … in both arms alike.” → “Quality 9/10 vs 9/10 at ceiling, uninformative; LCB Jan–Apr 2025 likely inside member cutoffs; web search on in both arms. Team not the planned one: Grok out from pair 5; Fable failed in 17 of 20 sessions; arms mostly alike, not identical.”

8. “The deadline stays off by default.” → delete, or “Default deadline setting is not stated in the notes.”

9. “Costs use list prices read on 2027-01-01” and “local models $0” → drop until a dated price note is attached.

10. “every number here comes from code, logs or graders” → “Fixture, smoke, and gate-4 numbers come from the notes; other figures in this draft are not sourced there.”
