# D-5 review resolution (Claude, 2027-01-01 01:38). Reviewers: Grok (review + re-review). Gemini out of quota.

| # | Grok | Resolution |
|---|---|---|
| 1 | unload others' models | FIXED (276dabe; Grok re-review: FIXED) |
| 2 | empty Ollama cannot pull | FIXED (Grok: FIXED) |
| 3 | unload not in finally | FIXED (Grok: FIXED) |
| 4 | size unused in rank | Already in 996dddf; evidence below (the rank key has -(_size_b) after version). No change. |
| 5 | code cues / attachments | FIXED: bare build/test/api removed (276dabe); image files in the project make a vision task (this commit). "python"/"java" kept as code cues on purpose. |
| 6 | pulls default on | DISAGREE, recorded: Murat asked for automatic pull/load/unload (D-5-3, 01:00). Kept on, with: trusted publishers only, 1 pull/session, disk headroom, projector counted; cfg auto_pull_for_task=false turns it off. |
| 7 | MoE installed / RAM for HF | Already handled: parse_model_id gives ACTIVE params for hf.co MoE ids (26B-A4B -> 4B), and the on-disk GiB <= max_single_model_gb (derived from RAM/VRAM by hardware.local_model_budget) is the RAM check for every model. No change. |
| 8 | cost table dropped on error | FIXED: fallback per-member table (calls, cost unknown, error). |
| 9 | local-only round | FIXED (goes on); team_note.local_only is computed from who spoke (api._team_note); warning wording fixed. |
| 10 | solo fact-check | FIXED (Grok: FIXED) |
| new | failed refresh looks fresh | FIXED: 'refreshed' is stamped only when at least one price was read. |
| new | installed_models None | Only caller (fit_local_for_task) handles None. |

Evidence for #4 (dtv9/localmodels.py):
```
    def rank(m: str):
        sp = parse_model_id(m, provider="ollama")
        fam = sp.family if sp else m
        ver = tuple((sp.version if sp else (0,))[:4]) + (0,) * (4 - len((sp.version if sp else (0,))[:4]))
        return (0 if fam == cfam else 1, tuple(-x for x in ver),     # padded: 3.5 ranks above 3 -(_size_b(m) or 0),
                0 if not cands[m][1] else 1, m)
    m = sorted(pool, key=rank)[0]
```
