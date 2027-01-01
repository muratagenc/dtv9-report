# dtv9 step 4 live gate: pre-registration (written 2026-12-30 22:30, BEFORE any run)

Decided: Murat (PhoneLink 460 "10", 462 "GO"). Boss review: Claude + Grok (Gemini out of quota, 96 h).
Code: dtv9 at 56e9bfb (step 4 trio fixes c872585, bench variants 0dd6686, 1d fixes 56e9bfb).

- Arms: A = dtv9 (round_deadline 0 = off), B = dtv9@deadline (round_deadline 120 s, quorum_share 0.5).
  Both: late_wait 60, reply validation ON (reply_retries 2), same team, same tasks.
  Config files (outside repo, sha256): config-A-off.json f10f9949..., config-B-deadline.json d9622eea...
  120 s = between the fast members' p90 (sonnet 29, haiku 37, opus 116) and the slow seats' medians
  (grok 121, gemini-carbon 234) in ~/.config/dtv8/quality.jsonl (1185 talk calls).
- Members off in BOTH arms: gemini, gemini-hydrogen, gemini-carbon (quota), deepseek (no balance), qwen (local, RAM).
- Tasks: LiveCodeBench hard tier (tasks-lcb-hard, SHA256SUMS frozen), first 10 in tier order:
  lcb_abc387_f lcb_abc388_e lcb_abc388_f lcb_abc388_g lcb_abc389_e lcb_abc389_f lcb_abc390_f lcb_abc391_e lcb_abc392_f lcb_abc394_e
- 1 repeat; engine order rotates per task (bench default); timeout 3600 s per run; bootstrap seed default.
- Pass (PLAN-dtv9.md, unchanged): 0 invalid replies accepted; <= 2 retries per reply; paired wall-time 95% CI
  entirely below 0 (B faster); quality CI lower bound >= -0.02. Wide CI -> report INCONCLUSIVE (Murat).
- Wall time = the bench's per-run wall_s (includes the session-end late_wait).
- Known limits (recorded, not fixed): members have web search in both arms (2025 AtCoder problems may be
  findable); no single-model calibration of this tier yet (both arms could score 0/10); n=10 is small.
- Audit after the run: grep transcripts for accepted tool markup / empty replies (validator not trusted alone).
