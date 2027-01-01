Hooks loaded with 7 errors. See /hooks or grok inspect.
**FIX FIRST**

1. **`dtv9/localmodels.py` `LocalManager.load` / `unload_mine`:** `load()` always appends the model to `loaded_by_me`, including a model another program already had in Ollama. Session end then sends `keep_alive: 0` and unloads it. Check `/api/ps` (or equivalent) before load; unload only models this session actually brought into RAM. On unload failure, keep the name and retry.

2. **`dtv9/localmodels.py` `fit_local_for_task`:** If `/api/tags` is empty, the function returns and never pulls. A fresh Ollama install cannot get a fitting model. Allow pull when the list is empty (still honor disk budget and the 1-pull cap).

3. **`dtv9/api.py` `_execute`:** Fit/load runs before preflight; unload sits only on the late success path. An early return or exception leaves the model loaded. Put `unload_mine()` in `try`/`finally`. On a model switch, unload the previous model this session loaded so only one local model stays in RAM.

4. **`dtv9/localmodels.py` `choose` rank:** After family and version, order is the model name string. Size is unused, so `llama3.2:1b` beats `llama3.2:3b`. Rank by `-(_size_b(m) or 0)` after version, as the decision requires (“newest, then largest”).

5. **`dtv9/localmodels.py` `task_kind`:** `_CODE_TASK` matches `build`, `test`, `class`, `api`, `function`. Briefs like “Build X” become `code` and can pull a coder. Tighten the patterns (require code-specific cues) and classify from the real task, including attachments for vision.

6. **`dtv9/localmodels.py` pull defaults:** `auto_pull_for_task` and `hf_discovery` default on. A specialty brief can download a multi‑GB top‑download GGUF with no confirm, trust pin, or checksum. Default pull off, or require an explicit allow; pin allowed repos; add projector size into the vision disk/RAM check (`_pick_quant` skips `mmproj`).

7. **`dtv9/localmodels.py` `fits`:** Installed MoE ids (e.g. `26B-A4B`) fail `size > max_local_model_b`, while HF discovery allows a 3× active-param slack. Apply the same MoE rule to installed models. Treat unknown `size_b` as unfit only after catalog/disk checks. Enforce RAM/VRAM for non-catalog HF models, not only exact catalog names.

8. **`dtv9/costs.py` + config:** This commit ships no dated `prices_usd_per_mtok`. API members then show “price unknown,” so D-5-4 is incomplete. Add the table with `as_of` and `source`. `_costs` in `api.py` swallows errors and drops the report; log the failure and still emit a per-member table. Label measured vs estimated tokens in `format_costs`. Keep `total_usd_known` from mixing subscription API-equivalent dollars with real API charges without a split.

9. **`dtv9/room.py` `check_round_answered`:** If an outside member is marked online but silent, a local-only round still stops. D-5-2 says work with whoever actually answered; continue and set `team_note.local_only` when no outside member produced output.

10. **`dtv9/room.py` solo path:** Confirm fact-check and any other multi-member step also run on the lone member (fresh read-only call, labelled). Critic + self-review alone do not cover “every role.”
