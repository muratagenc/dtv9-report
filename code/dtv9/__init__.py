"""dtv9: version 5 of the debate team tool (a terminal debate room for you + several AI models).

Pure Python standard library. Shared helpers (claude_cli, sharedlib) are used when installed and skipped
cleanly when not. 100% drop-in CLI parity with v1 `debating`, `dtv2`, and `dtv3`, plus:
  * persistent cross-step & cross-run usage-limit memory (never retries an out-of-usage account);
  * preflight readiness checks before burning credits (warns/waits/fails if nobody can lead, build, or review);
  * evidence-backed claims + pre-consensus fact-checking (--fact-check);
  * quality & accuracy tracking across sessions (`dtv9 quality`, --quality-weights);
  * pre-debate repro/test execution (--pretest);
  * task-matched effort tiers (--effort small|medium|full|auto);
  * live progress reporting (`dtv9 status`, All Bots console progress.json) & phone alerts (--notify);
  * reproducible benchmark harness comparing engines on identical tasks (`dtv9 bench`).
See README.md for how to use it and decisions.md for why it is built this way.
"""
__version__ = "5.0.0-dev"
