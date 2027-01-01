# dtv9 step 4 live gate: RESULT (written 2026-12-31 01:10, after all 20 runs; prereg gate4-prereg-20261230.md)

Run: 2026-12-30 22:28:40 .. 2026-12-31 01:06:58, 10 LCB-hard tasks x 2 arms, out: ~/swhouse/data/dtv9-bench/gate4-20261230/out

| Criterion (prereg) | Observed | Verdict |
|---|---|---|
| 0 invalid replies accepted | validator: 0 invalid; audit: 0 tool-markup lines in 20 transcripts | PASS |
| <= 2 retries per reply | no re-ask events logged (validator never triggered live, so retries are untested live) | PASS (not exercised) |
| paired wall time, B faster, 95% CI entirely below 0 | B 435 s vs A 508 s mean (-73 s, -14 %); CI of B-A = [-183, +14] s, includes 0 | NOT MET -> INCONCLUSIVE |
| quality CI lower bound >= -0.02 | 9/10 vs 9/10, 0 discordant tasks (both failed abc392_f) | no harm seen, but uninformative |

**Overall: INCONCLUSIVE** (prereg: wide CI -> report INCONCLUSIVE, Murat decides). The deadline arm was faster on average
(7 of 10 pairs), but n = 10 cannot exclude no difference. Quality is at ceiling on this tier.

Confounds (both arms within a pair mostly alike, but the team was not the planned one):
- Grok's weekly limit hit ~00:15: grok/grok-4.6 out in both arms from lcb_abc389_e (pairs 5-10 without Grok).
- Fable failed in 17 of 20 sessions: "Fable 5.2 isn't included in your plan" (9) and "All Claude accounts are out of
  usage (...@fable)" (8). Effective team: opus, sonnet, haiku (+ Grok in pairs 1-4).
- Gemini, deepseek, qwen off by design. Web search on in both arms; LCB Jan-Apr 2025 likely inside member cutoffs
  (Gemini review 12-31) -> quality comparison weak by design.

Follow-ups (for resume, dtv9 paused until Grok is back): fix fable seat (plan/model access) or drop it from the
default team; tougher, post-cutoff tasks (plan v2); if the deadline matters, a larger n run on the new task set.
