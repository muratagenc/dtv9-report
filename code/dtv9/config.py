"""Where dtv9 keeps its files, the default team, and loading/saving config.json safely.

Home: --home, else $DTV9_HOME, else ~/.config/dtv9 (never v1's, dtv2's, or dtv3's folder, so they never collide).
If dtv9 has no config yet, dtv3's config.json is READ (never written) and used as the starting point, else dtv2's, else v1's.
If dtv9 has no keys.env, dtv3's (else dtv2's, else v1's) keys.env is read into memory (never copied, never printed).
DTV9_V3_HOME / DTV9_V2_HOME / DTV9_V1_HOME point those read-only sources elsewhere (tests use temporary folders).

v3 fix (decisions.md D3-05): the agy deny check parses the --settings JSON. v2 only tested that the TEXT
'"deny"' appeared (v2 config.py:177), so `"deny": []`, or an old config missing ~/.config/dtv9, ~/.ssh or ~/.gnupg,
passed as safe. Now every SECRET_DIRS entry must be in permissions.deny; missing ones are added in memory
(the user's own extra rules are kept).
"""
from __future__ import annotations

import copy
import datetime as dt
import json
import os
from pathlib import Path

from .ui import info, warn

V1_HOME_DEFAULT = "~/.config/debating"
V2_HOME_DEFAULT = "~/.config/dtv2"
V3_HOME_DEFAULT = "~/.config/dtv3"
V4_HOME_DEFAULT = "~/.config/dtv4"
KEYS_FROM_FILE: set[str] = set()      # names loaded from keys.env: never handed to child processes (v1 D-007)
SECRET_DIRS = ("~/.config/sharedlib", "~/.config/debating", "~/.config/dtv2", "~/.config/dtv3", "~/.config/dtv4", "~/.config/dtv5", "~/.config/dtv6", "~/.config/dtv7", "~/.config/dtv8", "~/.config/dtv9",
               "~/.ssh", "~/.gnupg")


def home_dir(cli_home: str | None = None) -> Path:
    """--home > $DTV9_HOME > ~/.config/dtv9."""
    return Path(cli_home or os.environ.get("DTV9_HOME") or "~/.config/dtv9").expanduser()


def v1_home() -> Path:
    """v1's folder, read-only. DTV9_V1_HOME lets tests point it at a temporary folder."""
    return Path(os.environ.get("DTV9_V1_HOME") or V1_HOME_DEFAULT).expanduser()


def v2_home() -> Path:
    """dtv2's folder, read-only. DTV9_V2_HOME lets tests point it at a temporary folder."""
    return Path(os.environ.get("DTV9_V2_HOME") or V2_HOME_DEFAULT).expanduser()


def v3_home() -> Path:
    """dtv3's folder, read-only. DTV9_V3_HOME lets tests point it at a temporary folder."""
    return Path(os.environ.get("DTV9_V3_HOME") or V3_HOME_DEFAULT).expanduser()


def v4_home() -> Path:
    """dtv4's folder, read-only; the first seed source (.debating.md). DTV9_V4_HOME lets tests redirect it."""
    return Path(os.environ.get("DTV9_V4_HOME") or V4_HOME_DEFAULT).expanduser()


CL_READ = "Read,Grep,Glob,WebSearch,WebFetch"
CL_WRITE = "Read,Edit,Write,Grep,Glob,Bash,WebSearch,WebFetch"
READ_ONLY_TOOLS = {"Read", "Grep", "Glob", "WebSearch", "WebFetch", "LS"}


def agy_readonly_settings() -> str:
    """agy talk-turn settings: allow read_file(/) (headless agy v1.5.27 canary-tested: path-scoped allow rules
    like read_file(/abs/dir) are auto-denied under toolPermission=strict) paired with explicit deny rules for
    all secret/key folders (Deny > Ask > Allow in agy)."""
    return json.dumps({"toolPermission": "strict", "permissions": {
        "allow": ["read_file(/)"],
        "deny": [f"read_file({Path(d).expanduser()})" for d in SECRET_DIRS]}})


def agy_probe_settings() -> str:
    """agy probe settings: strict permissions and nothing allowed, so every tool call is auto-denied."""
    return json.dumps({"toolPermission": "strict", "permissions": {"allow": [], "deny": []}})


def claude_agent(model: str | None, label: str, color: int, enabled: bool = True, note: str = "") -> dict:
    m = ["--model", model] if model else []
    return {"type": "cli", "enabled": enabled, "color": color, "timeout": 1800, "label": label, "hands_on": True,
            "debate_cmd": ["claude", "-p", *m, "--tools", CL_READ, "--allowedTools", CL_READ,
                           "--strict-mcp-config", "--permission-mode", "dontAsk"],
            "probe_cmd": ["claude", "-p", *m, "--tools", "", "--strict-mcp-config", "--permission-mode", "dontAsk"],
            "build_cmd": ["claude", "-p", *m, "--permission-mode", "acceptEdits", "--allowedTools", CL_WRITE,
                          "--strict-mcp-config"],
            "install": "Claude Code (already installed)", **({"note": note} if note else {})}


def agy_agent(model: str, label: str, color: int, enabled: bool = True) -> dict:
    return {"type": "cli", "enabled": enabled, "color": color, "timeout": 1800, "label": label, "hands_on": True,
            "max_transcript_chars": 40000, "max_context_chars": 20000,
            "debate_cmd": ["agy", "--model", model, "--settings", agy_readonly_settings(), "-p", "{prompt}"],
            "probe_cmd": ["agy", "--model", model, "--settings", agy_probe_settings(), "-p", "{prompt}"],
            "build_cmd": ["agy", "--model", model, "--dangerously-skip-permissions", "-p", "{prompt}"],
            "install": "curl -fsSL https://antigravity.google/cli/install.sh | bash ; then run `agy` once"}


GROK_READ = "Read,Grep,Glob,WebSearch,WebFetch"
GROK_WRITE = "Read,Edit,Write,Grep,Glob,Bash,WebSearch,WebFetch"


def grok_agent(enabled: bool = True) -> dict:
    """Grok through the signed-in CLI. The runner writes the prompt to a file (`--prompt-file`)."""
    common = ["grok", "--model", "grok-4.7", "--no-leader", "--no-memory", "--no-subagents",
              "--output-format", "plain", "--cwd", "{project}"]
    return {"type": "cli", "enabled": enabled, "color": 214, "timeout": 1800, "label": "Grok 4.7 (CLI)",
            "hands_on": True,
            "debate_cmd": [*common, "--permission-mode", "dontAsk", "--tools", GROK_READ, "--max-turns", "8"],
            "probe_cmd": [*common, "--permission-mode", "dontAsk", "--tools", "", "--max-turns", "1"],
            "build_cmd": [*common, "--permission-mode", "acceptEdits", "--tools", GROK_WRITE, "--max-turns", "20"],
            "install": "Grok CLI, then `grok login`",
            "role": "LEADER. Weigh the local reviewer's points, decide, implement, and run the checks. "
                    "Ask the other member to verify each build. Log decisions in the project's notebook."}


TEAM = {
    "opus": {**claude_agent("opus", "Claude Opus 5.5", 208, enabled=True),
             "role": "SENIOR REVIEWER (Claude Opus 5.5 via claude_cli). Check the leader's plan and every build against the code: cite file:line, run the tests, and say clearly what is wrong or missing."},
    "sonnet": {**claude_agent("sonnet", "Claude Sonnet 5.5", 39, enabled=True),
               "role": "CRITIC (Claude Sonnet 5.5 via claude_cli). Look for bugs, missed edge cases and weak evidence in the plan and the build; cite file:line or a command."},
    "haiku": {**claude_agent("haiku", "Claude Haiku 5.5", 222, enabled=True),
               "role": "FAST CHECKER (Claude Haiku 5.5 via claude_cli). Short answers: run or read the quickest check that proves or disproves each claim."},
    "claude-code-1": claude_agent(None, "Claude Code #1", 203, enabled=False),
    "claude-code-2": claude_agent(None, "Claude Code #2", 45, enabled=False),
    "gemini": {**agy_agent("gemini-helium-high", "Gemini Helium (agy)", 33, enabled=True),   # the owner 12-24: full member
               "role": "TEAM MEMBER (Gemini via agy, the owner's Gemini Pro). A full member like the others: propose plans, review the leader's plan and every build against the code (cite file:line, run the checks), and build when asked. Say clearly when you disagree."},
    "qwen": {"type": "api", "api": "ollama", "enabled": True, "color": 77, "timeout": 2400,
             "label": "Qwen 3.5 9B (local)", "hands_on": False, "background": True, "tools": False,
             "base_url": "http://127.0.0.1:11434", "model": "qwen3.5:9b", "num_ctx": 6144, "think": False,
             "max_transcript_chars": 10000, "max_context_chars": 3000,
             "install": "ollama pull qwen3.5:9b  (Ollama must be running)",
             "role": "LOCAL REVIEWER: read the code and point out anything unclear, buggy, or inconsistent."},
    # b7 §3: standby only (enabled False; seated for a run by `gemma_standby` while a paid member is down).
    # loaded_gb = measured LOADED size per /api/ps (A7), not the 13 GB file; the RAM gate needs loaded_gb + headroom.
    "gemma": {"type": "api", "api": "ollama", "enabled": False, "color": 141, "timeout": 2400,
              "label": "Gemma 4 26B A4B (local standby)", "hands_on": False, "background": True, "tools": False,
              "base_url": "http://127.0.0.1:11434", "model": "hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q3_K_M",
              "num_ctx": 6144, "think": False, "loaded_gb": 6.3,
              "max_transcript_chars": 10000, "max_context_chars": 3000,
              "install": "ollama pull hf.co/unsloth/gemma-4-26B-A4B-it-GGUF:UD-Q3_K_M  (Ollama must be running)",
              "role": "LOCAL STANDBY REVIEWER (only while a paid member is out): point out anything unclear, buggy, "
                      "or inconsistent. Never leads."},
    "deepseek": {"type": "api", "enabled": False, "color": 99, "timeout": 600, "label": "DeepSeek", "hands_on": False,
                 "routes": [{"base_url": "https://api.deepseek.com/v1", "model": "deepseek-chat",
                             "api_key_env": "DEEPSEEK_API_KEY"}],
                 "install": "DEEPSEEK_API_KEY in ~/.config/dtv9/keys.env (or sharedlib keys)"},
    "grok": grok_agent(),
    "grok-web": {"type": "voice", "voice": "web-grok", "enabled": False, "color": 214, "timeout": 1800,
                 "label": "Grok (chat site · free)", "hands_on": False,
                 "role": "OUTSIDE CRITIC (xAI free chat site). Challenge consensus independently and catch missed edge cases."},
}

DEFAULT_CONFIG: dict = {
    "user_name": "Lead",
    "mode": "sequential",
    "leader": "grok",
    "leader_backups": ["opus", "sonnet", "gemini", "qwen"],
    "roster": "grok-claude-gemini-qwen",
    "limit_cooldown": 1800,
    "probe_paused": True,          # b0.1: live-probe a paused account (tiny real call) instead of trusting the clock
    "probe_interval": 600,         # seconds between probes of one paused account
    "probe_cap": 6,                # max probes per account per run (0 = off: old clock-only behaviour)
    "probe_max_tokens": 16,        # output cap of a probe on API / local members (probes never get tools)
    "probe_timeout": 30,           # seconds a probe call may take
    "probe_prompt": "Reply with the single word OK.",
    "limit_max_waits": 3,          # patch 12-17: limit back right after its reset this many times -> skip account for the run (0 = wait forever)
    "blind_deadline": 1800,        # hang cap for the independent round; time spent waiting out a limit doesn't count
    "blind_first": True,
    "reply_retries": 2,            # step 4 #i2: an invalid reply (empty/markup/too_long/structure) is re-asked this many times
    "reply_max_chars": {},         # step 4 #i2: char caps, empty = none (default). Keys: "debate" (any debate-round or
    #                              brainstorm reply, sequential or parallel), "readonly" (other read-only turns:
    #                              consensus, checks), "build". e.g. {"debate": 20000}
    "round_deadline": 0,           # step 4 #i10: seconds; 0 = off (wait for everyone, as before)
    "quorum_share": 0.5,           # step 4 #i10: share of members that must have a VALID reply to close at the deadline
    "late_wait": 60,               # step 4 #i10: seconds to wait at session end for late reviews still running
    "builder": "leader",
    "moderator": "leader",
    # D-5-4: list prices, USD per 1M tokens, read from the vendors' official pages on 2027-01-01 (re-check before
    # relying on them). DeepSeek: PEAK rate (off-peak is half) so a cost is never under-reported. Claude members
    # report their own cost (claude -p JSON total_cost_usd) and need no row. Subscription seats are API-equivalent.
    "prices_usd_per_mtok": [
        {"match": "grok-4.7", "in": 2.00, "cache_read": 0.50, "out": 6.00, "as_of": "2027-01-01",
         "source": "https://docs.grok.com/docs/pricing (<200k prompt tier)"},
        {"match": "grok-4.6", "in": 2.00, "cache_read": 0.50, "out": 6.00, "as_of": "2027-01-01",
         "source": "https://docs.grok.com/docs/pricing (<200k prompt tier)"},
        {"match": "gemini-4-carbon", "in": 4.00, "cache_read": 0.20, "out": 20.00, "as_of": "2027-01-01",
         "source": "https://aistudio.google.com/docs/pricing (standard tier)"},
        {"match": "gemini-4-hydrogen", "in": 1.50, "cache_read": 0.075, "out": 7.50, "as_of": "2027-01-01",
         "source": "https://aistudio.google.com/docs/pricing (standard tier)"},
        {"match": "gemini-helium", "in": 1.50, "cache_read": 0.075, "out": 7.50, "as_of": "2027-01-01",
         "source": "https://aistudio.google.com/docs/pricing (standard tier)"},
        {"match": "deepseek-v4-pro", "in": 1.32, "cache_read": 0.044, "out": 3.96, "as_of": "2027-01-01",
         "source": "https://api-docs.deepseek.com/quick_start/pricing (peak; off-peak half)"},
        {"match": "deepseek-flash", "in": 0.30, "cache_read": 0.006, "out": 1.20, "as_of": "2027-01-01",
         "source": "https://api-docs.deepseek.com/quick_start/pricing (peak; off-peak half)"},
    ],
    "test_cmd": "",
    "max_transcript_chars": 60000,
    "max_context_chars": 40000,
    "checkpoints": True,
    "hands_on": True,
    "confirm_commands": True,
    "max_tool_steps": 30,
    "checkpoint_max_file_mb": 50,
    "wait_on_limit": False,        # NEW in v2 as a setting (v1: only the --wait-on-limit flag); /wait on|off
    "verify": False,               # NEW: after a build, one read-only review turn by a member who did not build
    "read_cap_chars": 30000,       # NEW: most characters one read_file call returns (API members)
    "house_rules_chars": 20000,    # .debating.md is put in every prompt up to this size (v1: 8000, silently)
    "read_dirs": [],               # NEW: extra read-only folders for Claude talk turns (--add-dir). Never ~/.config.
    "lock_wait": None,             # NEW: seconds to wait for another dtv9 run on the same project (None = forever)
    "remember_usage": True,        # v4 #1: remember out-of-usage accounts across steps & runs until reset
    "preflight_strict": False,     # v4 #2: fail fast (exit 2) before Round 1 if a required role is unavailable
    "quality_weights": False,      # v4 #3: show historical member accuracy & prefer accurate reviewers
    "evidence_required": True,     # v4 #4: require file:line or command proof for numeric/code claims
    "fact_check": True,            # v4 #4 / dtv9 step 2: default ON (one extra checker turn before consensus, and per
                                   # round with adaptive); opt out with --no-fact-check or "fact_check": false
    "evidence_fetch": True,        # step 2: fetch URLs named by the fact-check (http/https, public hosts only)
    "evidence_fetch_timeout": 10,  # step 2: total seconds per URL (not per socket op)
    "evidence_fetch_max": 8,       # step 2: at most this many URLs per fact-check
    "findings_max_entries": 20,    # b4: most rows in the pinned findings block (OPEN/DISPUTED kept first)
    "memory": True,                # team memory across sessions (room.memory_store); --set memory=false for clean studies
    "lang": False,                 # b2: D8 (d8lang library) in prompts; off = byte-identical prompts
    "lang_version": None,          # D8 codebook version (None = the library's default)
    "lang_frozen": False,          # b3: encode member turns to D8 for FROZEN rounds (needs lang + lang_encoder)
    "lang_frozen_form": "d8",      # b3: "d8" or "terse" (terse-English control arm, same encoder and checks)
    "lang_encoder": "",            # b3: the member that encodes (must pass the start probe)
    "lang_min_chars": 800,         # b3: shorter turns stay English
    "lang_max_ratio": 0.85,        # b3: encoder probe must reach this median D8/English byte ratio
    "catchup": True,               # backlog 2: a member that missed rounds gets a short catch-up note in its prompt
    "catchup_max_bytes": 1500,     # cap of that note
    "findings_max_bytes": 4000,    # b4: byte cap of the pinned findings block (halved before the frozen epoch)
    "call_budget": 0,              # b8: member calls per run; >= 70% used triggers the one re-plan in fix loops (0 = off)
    "compact": False,              # b5: local compactor for frozen rounds (design2 §2); off = full text, no Ollama use
    "compactor_model": "qwen3.5:9b",  # b5: runs only when this model is already the seated local model (no swaps)
    "effort": "full",              # v4 #6: task effort tier (small|medium|full|auto); full = v1/v2/v3 parity
    "parallel_critics": False,     # v4: run Round 2+ non-leader critics concurrently (leader still speaks last)
    "early_stop": False,           # v4: stop extra rounds early when leader marks CONVERGED: YES
    "adaptive": False,             # b7 §1b: skip redundant speakers; with early_stop, stop only if every guard holds (A3)
    "gemma_standby": False,        # b7 §3: seat gemma for the run while a paid member is down (qwen suspended, A4)
    "gemma_headroom_gb": 2.0,      # b7 A5: RAM gate = MemAvailable >= gemma loaded_gb + this
    "effort_escalate_grounded": 0.5,  # b7 §1c: --effort auto escalates below this cited-claim ratio [hypothesis]
    "notify_on_done": False,       # v4 #7: send phone alert when a run finishes or needs human input
    "auto_upgrade_models": False,  # roster is Grok CLI + Claude (Opus, Sonnet, Haiku) + Gemini (agy, the owner 12-24) + local Qwen
    "auto_add_free_models": False,  # v4: discover and add newly available $0 models (within HW cap)
    "auto_pull_local_models": False,  # v4: find and pull diverse local Ollama models when HW & disk allow
    "max_auto_free_members": 2,    # v4: max new free members added per sync so roster stays focused
    "max_auto_local_pulls": 2,     # v4: max new local Ollama models pulled per evolution/sync cycle
    "evolve_interval_days": 7,     # v4: weekly HW/SW engineer self-evolution cadence
    "auto_evolve_check": True,     # v4: check for hardware upgrades / weekly evolution on startup
    "agents": TEAM,
}


def _atomic_write(path: Path, text: str) -> None:
    """sharedlib.files.atomic_write when installed (temp file + fsync + os.replace), else the same here."""
    try:
        from sharedlib.files import atomic_write
    except Exception:  # noqa: BLE001
        atomic_write = None
    if atomic_write is not None:
        atomic_write(path, text)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    with open(tmp, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def atomic_write(path: Path, text: str) -> None:
    _atomic_write(Path(path), text)


def save_config(home: Path, cfg: dict) -> Path:
    path = home / "config.json"
    clean = {k: v for k, v in cfg.items() if not k.startswith("_runtime")}
    text = json.dumps(clean, indent=2)
    json.loads(text)                     # never write something that isn't valid JSON
    atomic_write(path, text)
    return path


def load_keys(path: Path) -> list[str]:
    """KEY=value lines into os.environ (only if not already set). Returns the NAMES loaded (never values)."""
    names = []
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return names
    for line in lines:
        k, sep, v = line.strip().partition("=")
        k, v = k.strip(), v.strip().strip('"').strip("'")
        if sep and k and v and not k.startswith("#"):
            os.environ.setdefault(k, v)
            KEYS_FROM_FILE.add(k)
            names.append(k)
    return names


def _flag_value(cmd: list[str], flag: str) -> int | None:
    try:
        return cmd.index(flag) + 1 if cmd.index(flag) + 1 < len(cmd) else None
    except ValueError:
        return None


def allowed_tools_gap(cmd: list[str]) -> set[str]:
    """Read-only tools listed in --tools but not pre-approved in --allowedTools, under --permission-mode dontAsk
    (dontAsk denies anything not pre-approved; v1 config.snapshot.json:28-30 has exactly this gap)."""
    if not cmd or Path(cmd[0]).name != "claude" or "dontAsk" not in cmd:
        return set()
    ti, ai = _flag_value(cmd, "--tools"), _flag_value(cmd, "--allowedTools")
    tools = set(cmd[ti].split(",")) if ti else set()
    allowed = set(cmd[ai].split(",")) if ai else set()
    return {t for t in tools - allowed if t in READ_ONLY_TOOLS}


def secret_denies() -> list[str]:
    return [f"read_file({Path(d).expanduser()})" for d in SECRET_DIRS]


def _settings_index(cmd: list[str]) -> int | None:
    """Index of the agy --settings JSON argument that allows read_file(/), else None."""
    for i, x in enumerate(cmd):
        if isinstance(x, str) and "read_file(/)" in x:
            return i
    return None


def agy_missing_denies(cmd: list[str]) -> list[str]:
    """For an agy command that allows read_file(/): the secret-folder deny rules it is MISSING (JSON-parsed).
    Unparseable settings count as missing all of them. Not agy / no whole-disk allow: []."""
    if not cmd or Path(str(cmd[0])).name != "agy":
        return []
    i = _settings_index(cmd)
    if i is None:
        return []
    try:
        st = json.loads(cmd[i])
        deny = st.get("permissions", {}).get("deny", [])
        have = set(deny) if isinstance(deny, list) else set()
    except (ValueError, AttributeError, TypeError):
        have = set()
    return [d for d in secret_denies() if d not in have]


def agy_reads_everything(cmd: list[str]) -> bool:
    """True when agy may read the whole disk WITHOUT every secret folder denied."""
    return bool(agy_missing_denies(cmd))


def harden_agy_settings(raw: str) -> str:
    """Add the missing deny rules to an agy settings JSON, keeping everything else the user wrote."""
    try:
        st = json.loads(raw)
        if not isinstance(st, dict):
            raise ValueError
    except ValueError:
        return agy_readonly_settings()
    perms = st.get("permissions") if isinstance(st.get("permissions"), dict) else {}
    deny = perms.get("deny") if isinstance(perms.get("deny"), list) else []
    perms["deny"] = deny + [d for d in secret_denies() if d not in deny]
    perms.setdefault("allow", ["read_file(/)"])
    st["permissions"] = perms
    st.setdefault("toolPermission", "strict")
    return json.dumps(st)


def normalize_agent(name: str, a: dict) -> list[str]:
    """Fix known-unsafe or broken command lines IN MEMORY (the config file, ours or v1's/dtv2's, is not changed)."""
    notes = []
    cmd = a.get("debate_cmd")
    if isinstance(cmd, list):
        gap = allowed_tools_gap(cmd)
        if gap:
            ai = _flag_value(cmd, "--allowedTools")
            if ai:
                have = [t for t in cmd[ai].split(",") if t]
                cmd[ai] = ",".join(have + sorted(gap))
            else:
                cmd += ["--allowedTools", ",".join(sorted(gap))]
            notes.append(f"{name}: pre-approved read-only tools {', '.join(sorted(gap))} (were in --tools only)")
        if agy_reads_everything(cmd):
            i = _settings_index(cmd)
            cmd[i] = harden_agy_settings(cmd[i])       # unparseable settings -> the full safe default
            notes.append(f"{name}: agy talk turns hardened with deny rules for every key folder (canary-verified)")
    notes += _backfill_probe_cmd(name, a)
    return notes


def _backfill_probe_cmd(name: str, a: dict) -> list[str]:
    """b0.1 ruling 8: an older/seeded config has no probe_cmd, so a probe would run with the talk turn's workspace
    tools. Copy the tool-free template in memory (same executable only), keeping this agent's own --model."""
    dcmd = a.get("debate_cmd")
    if a.get("probe_cmd") or not isinstance(dcmd, list) or not dcmd:
        return []
    exe = Path(str(dcmd[0])).name                  # keyed on the executable, not the agent's name (any name works)
    tpls = [t["probe_cmd"] for n, t in sorted(TEAM.items(), key=lambda kv: kv[0] != name)
            if isinstance(t, dict) and t.get("probe_cmd") and Path(t["probe_cmd"][0]).name == exe]
    if not tpls:
        return []
    tpl = tpls[0]
    cmd = list(tpl)
    if "--model" in dcmd and "--model" in cmd and dcmd.index("--model") + 1 < len(dcmd):
        cmd[cmd.index("--model") + 1] = dcmd[dcmd.index("--model") + 1]
    a["probe_cmd"] = cmd
    return [f"{name}: probes get a tool-free probe_cmd (none in the config)"]


def normalize(cfg: dict) -> list[str]:
    notes = []
    for n, a in (cfg.get("agents") or {}).items():
        if isinstance(a, dict):
            notes += normalize_agent(n, a)
    return notes


def load_config(home: Path) -> tuple[dict, list[str]]:
    """Returns (config, notes). Notes say where the config came from and what was fixed in memory."""
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config.json"
    notes: list[str] = []
    cfg = None
    if path.exists():
        try:
            cfg = json.loads(path.read_text())
            if not isinstance(cfg, dict):
                raise ValueError("not a JSON object")
        except (OSError, ValueError) as e:
            bad = path.with_name(f"config.json.bad-{dt.datetime.now():%Y%m%d-%H%M%S}")
            os.replace(path, bad)
            warn(f"{path} was unreadable ({e}); kept it as {bad.name} and started from defaults.")
            notes.append(f"corrupt config saved as {bad.name}")
            cfg = None
    if cfg is None:
        seed, src = None, None
        for label, base in (("dtv4", v4_home()), ("dtv3", v3_home()), ("dtv2", v2_home()), ("v1", v1_home())):
            f = base / "config.json"
            if not f.exists():
                continue
            try:
                seed = json.loads(f.read_text())           # READ ONLY: the source file is never written
            except (OSError, ValueError):
                seed = None
            if isinstance(seed, dict):
                src = (label, f)
                break
            seed = None
        if seed is not None:
            cfg = seed
            notes.append(f"started from {src[0]}'s settings ({src[1]}, unchanged)")
        else:
            cfg = copy.deepcopy(DEFAULT_CONFIG)
            notes.append("started from the built-in defaults")
        save_config(home, cfg)
        info(f"Created {path} ({notes[-1]}).")
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, copy.deepcopy(v))
    keys = next((k for k in (home / "keys.env", v4_home() / "keys.env", v3_home() / "keys.env", v2_home() / "keys.env", v1_home() / "keys.env")
                 if k.exists()), home / "keys.env")        # read into memory only; never copied
    loaded = load_keys(keys)
    if loaded:
        notes.append(f"loaded {len(loaded)} key name(s) from {keys}")
    try:
        from .modelfiles import apply_model_files
        notes += apply_model_files(cfg, home)       # only when <home>/models/ exists
    except ImportError:
        pass
    notes += normalize(cfg)
    return cfg, notes
