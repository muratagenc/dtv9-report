Hooks loaded with 7 errors. See /hooks or grok inspect.
**FIX FIRST**

1. **FIXED.** `load()` checks `/api/ps` first. A model already in RAM, or one whose residency is unknown, is left off `loaded_by_me`. A failed unload stays listed for the next `unload_mine()`. A switch unloads the prior model this session owns.

2. **FIXED.** Unreachable Ollama returns `None` and skips. An empty `{}` continues, and `choose()` can return `needs_pull`.

3. **FIXED.** `execute()` calls `_unload_local()` in `finally`. `load()` unloads the previous model this session loaded.

4. **NOT FIXED.** The rank key is unchanged in this patch. Claude’s “already handled” claim cannot be checked: the old `choose()` sort is absent here, and the earlier review found size unused after family and version.

5. **NOT FIXED.** Bare `build` / `test` / `api` no longer match. `fit_local_for_task` still calls `task_kind(task_text)` only, so image attachments never select vision. Bare `python` and `java` still count as code.

6. **NOT FIXED.** The publisher allowlist and projector GiB in the vision fit are in. `auto_pull_for_task` and `hf_discovery` still default on, and a multi-GB pull still needs no confirm.

7. **NOT FIXED.** `fits()` is unchanged. The patch does not show the MoE rule on installed ids, unknown `size_b`, or RAM/VRAM checks for non-catalog HF models. Same gap as #4: “already handled” is unconfirmed.

8. **NOT FIXED.** The dated table, measured vs estimated labels, and billed vs subscription split are in. `_costs` logs the error, then still `return None`, so the per-member table is dropped.

9. **NOT FIXED.** A silent outside member no longer stops a local-only round. The diff never sets `team_note.local_only`, and the warning still says no outside member is online.

10. **FIXED.** With one active member, fact-check runs as a separate labelled call.

**New bugs:** `refresh()` stamps `as_of` and `refreshed` even when the reader returns no valid prices, so a failed read looks current for 7 days and `needs_refresh` stays false. `installed_models()` now returns `None` on failure; any caller that still expects a dict will throw.
