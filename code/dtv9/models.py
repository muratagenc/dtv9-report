"""Automatic, compatibility-checked AI model discovery and upgrades (v4).

Discovers newer compatible models across every provider type configured in dtv9:
  * `agy` CLI (`agy models`): e.g. `gemini-4-neon-high` -> `gemini-5-neon-high` (same variant & effort tier).
  * OpenAI-compatible APIs (`GET <base_url>/models`): e.g. `deepseek-v4-pro` -> `deepseek-v5-pro`.
  * Local Ollama (`GET <base_url>/api/tags`): e.g. `qwen3:14b` -> `qwen4:14b` (within current HW memory budget!).
  * `claude` CLI: floating aliases (`opus`/`sonnet`/`haiku`/`fable`) already track the latest Anthropic release;
    explicitly pinned IDs (e.g. `claude-opus-4-5`) upgrade within the exact same tier (`claude-opus-5-0`).

Safety guarantees:
  * Never switches model family, lowers capability/effort tier, picks embeddings/audio/deprecated models, or
    exceeds the PC's hardware local-model size cap.
  * Backs up `config.json` to `config.json.bak-models-<stamp>` before writing atomically.
  * Optional `--canary` probe verifies the candidate model replies before committing.
  * Instant rollback via `dtv9 models rollback`.
  * Every discovery / canary hook is injectable so tests make zero network or AI calls.
"""
from __future__ import annotations

import copy
import dataclasses
import datetime as dt
import json
import os
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from .config import atomic_write, load_config, save_config
from .hardware import HardwareProfile, detect_hardware, local_model_budget, recommend_hw_tuning
from .proc import run_group
from .runner import optional, tool_env

CLAUDE_FLOATING_ALIASES = {"opus", "sonnet", "haiku", "fable"}
_DISQUALIFY_RE = re.compile(
    r"(?:embed|embedding|whisper|tts|audio|speech|dall-?e|imagen|moderation|rerank|realtime|"
    r"transcribe|deprecated|legacy|vision-only|-vl\b|\bvl\b|guard|shield)", re.I)

# Structured model-ID parsers for compatibility matching
_GEMINI_RE = re.compile(
    r"^(gemini)-(\d+(?:\.\d+)?)-([a-z]+)(?:-(none|low|medium|high|xhigh|max))?$", re.I)
_CLAUDE_RE = re.compile(
    r"^(claude)-(opus|sonnet|haiku|fable)-(\d+(?:[.-]\d+)?)(?:-\d{8})?$", re.I)
_FAMILY_VER_RE = re.compile(
    r"^([a-z][a-z0-9_-]*?)[-_]?v?(\d+(?:\.\d+)?)(?:[-_](pro|chat|reasoner|coder|instruct|plus|max|turbo|flash|lite|mini|fast))?$",
    re.I)
_OLLAMA_RE = re.compile(
    r"^([a-z][a-z0-9_-]*?)(\d+(?:\.\d+)?)?:(\d+(?:\.\d+)?)b(?:[-_](.+))?$", re.I)
_OLLAMA_HF_RE = re.compile(
    r"^(?:hf\.co|huggingface\.co)/[^/]+/([a-z]+)[-_]?(\d+(?:\.\d+)?)[-_](\d+(?:\.\d+)?)b(?:[-_]a(\d+(?:\.\d+)?)b)?[^:]*:(.*)$",
    re.I)

_EFFORT_RANK = {"none": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4, "max": 5}


@dataclass(frozen=True)
class ModelSpec:
    raw: str
    family: str                        # e.g. "gemini:neon", "claude:opus", "deepseek:pro", "ollama:qwen"
    version: tuple[int, ...]           # comparable numeric version tuple, e.g. (4, 5)
    effort: str = ""                   # e.g. "high", "medium"
    size_b: float = 0.0                # parameter count in billions (local Ollama models)
    quant: str = ""                    # optional quant tag for Ollama


@dataclass
class UpgradeCandidate:
    member: str
    provider: str                      # "agy" | "api" | "ollama" | "claude"
    current: str
    candidate: str
    reason: str
    action: str = "upgrade"            # "upgrade" | "replace" | "disable" | "add_free"
    route_index: int | None = None     # for API members with `routes`
    applied: bool = False
    canary_ok: bool | None = None
    agent_config: dict | None = None   # populated for action == "add_free"

    def to_dict(self) -> dict:
        d = dataclasses.asdict(self)
        d.pop("agent_config", None)    # keep summary concise
        return d


def _ver_tuple(s: str | None) -> tuple[int, ...]:
    if not s:
        return (0,)
    nums = [int(x) for x in re.findall(r"\d+", s)]
    return tuple(nums) if nums else (0,)


def parse_model_id(model_id: str, *, provider: str = "") -> ModelSpec | None:
    """Parse a model ID into a comparable `(family, version, effort, size_b)` spec, or None if ineligible."""
    raw = (model_id or "").strip()
    if not raw or _DISQUALIFY_RE.search(raw):
        return None
    if provider == "ollama" or ":" in raw:
        m = _OLLAMA_RE.match(raw)
        if m:
            base = m.group(1).lower().rstrip("-_")
            ver = _ver_tuple(m.group(2) or "1")
            size_b = float(m.group(3))
            quant = (m.group(4) or "").lower()
            return ModelSpec(raw=raw, family=f"ollama:{base}", version=ver, size_b=size_b, quant=quant)
        m_hf = _OLLAMA_HF_RE.match(raw)
        if m_hf:
            base = m_hf.group(1).lower()
            ver = _ver_tuple(m_hf.group(2))
            # MoE models like Gemma-4-26B-A4B have only 4B active params; size_b tracks effective compute tier
            active_b = float(m_hf.group(4)) if m_hf.group(4) else float(m_hf.group(3))
            quant = (m_hf.group(5) or "").lower()
            return ModelSpec(raw=raw, family=f"ollama:{base}", version=ver, size_b=active_b, quant=quant)
        return None
    m = _GEMINI_RE.match(raw)
    if m:
        return ModelSpec(
            raw=raw,
            family=f"gemini:{m.group(3).lower()}",
            version=_ver_tuple(m.group(2)),
            effort=(m.group(4) or "").lower(),
        )
    m = _CLAUDE_RE.match(raw)
    if m:
        return ModelSpec(
            raw=raw,
            family=f"claude:{m.group(2).lower()}",
            version=_ver_tuple(m.group(3)),
        )
    m = _FAMILY_VER_RE.match(raw)
    if m:
        base = m.group(1).lower().rstrip("-_")
        tier = (m.group(3) or "default").lower()
        return ModelSpec(raw=raw, family=f"{base}:{tier}", version=_ver_tuple(m.group(2)))
    return None


def _ver_cmp(a: tuple[int, ...], b: tuple[int, ...]) -> int:
    n = max(len(a), len(b))
    pa = a + (0,) * (n - len(a))
    pb = b + (0,) * (n - len(b))
    return (pa > pb) - (pa < pb)


def is_compatible_upgrade(current_id: str, candidate_id: str, *, provider: str = "",
                          max_local_b: float | None = None) -> tuple[bool, str]:
    """Return (True, reason) iff `candidate_id` is a strictly newer, compatible drop-in upgrade of `current_id`."""
    if not current_id or not candidate_id or current_id.strip() == candidate_id.strip():
        return False, "same model"
    if provider == "claude" and current_id.lower() in CLAUDE_FLOATING_ALIASES:
        return False, "floating alias already tracks latest"
    cur = parse_model_id(current_id, provider=provider)
    cand = parse_model_id(candidate_id, provider=provider)
    if cur is None or cand is None:
        return False, "unparseable or non-chat model"
    if cur.family != cand.family:
        return False, f"different family ({cur.family} != {cand.family})"
    if cur.effort and cand.effort and cur.effort != cand.effort:
        # Keep exact effort tier (e.g. high stays high, medium stays medium)
        return False, f"different effort tier ({cur.effort} != {cand.effort})"
    if cur.effort and not cand.effort:
        return False, "candidate drops effort tier"
    vcmp = _ver_cmp(cand.version, cur.version)
    if provider == "ollama" or cur.size_b > 0:
        cap = max_local_b if max_local_b is not None else max(cur.size_b, 14.0)
        if cand.size_b > cap:
            return False, f"candidate {cand.size_b:g}B exceeds hardware cap {cap:g}B"
        if cur.quant and cand.quant and cur.quant != cand.quant:
            return False, f"different quant ({cur.quant} != {cand.quant})"
        if vcmp > 0 and cand.size_b >= cur.size_b:
            return True, f"newer {cur.family} ({cur.version} -> {cand.version}, {cand.size_b:g}B <= {cap:g}B cap)"
        if vcmp == 0 and cand.size_b > cur.size_b:
            return True, f"larger compatible {cur.family} ({cur.size_b:g}B -> {cand.size_b:g}B <= {cap:g}B cap)"
        return False, "not newer or smaller"
    if vcmp > 0:
        return True, f"newer compatible {cur.family} ({'.'.join(map(str, cur.version))} -> {'.'.join(map(str, cand.version))})"
    return False, "not newer"


def pick_best_upgrade(current_id: str, available: list[str], *, provider: str = "",
                      max_local_b: float | None = None) -> tuple[str, str] | None:
    """Pick the highest-version compatible upgrade from `available`, or None."""
    best: tuple[tuple, str, str] | None = None
    for cand in available:
        ok, reason = is_compatible_upgrade(current_id, cand, provider=provider, max_local_b=max_local_b)
        if not ok:
            continue
        spec = parse_model_id(cand, provider=provider)
        if spec is None:
            continue
        padded_v = spec.version + (0,) * max(0, 4 - len(spec.version))
        key = (padded_v, spec.size_b, cand)
        if best is None or key > best[0]:
            best = (key, cand, reason)
    return (best[1], best[2]) if best else None


# ----------------------------------------------------------------------------- live provider discovery (read-only)

def discover_agy_models(timeout: float = 30.0) -> list[str]:
    """Run `agy models` and extract available model IDs. Returns [] on offline/timeout."""
    if not shutil.which("agy", path=tool_env()["PATH"]):
        return []
    env = {k: v for k, v in tool_env().items() if not k.startswith("ANTIGRAVITY_")}
    try:
        r = run_group(["agy", "models"], timeout=timeout, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return []
    if r.returncode != 0:
        return []
    txt = (r.stdout or "").strip()
    if txt.startswith(("[", "{")):
        try:
            data = json.loads(txt)
            if isinstance(data, list):
                return [str(x["id"] if isinstance(x, dict) else x) for x in data]
            if isinstance(data, dict):
                items = data.get("models") or data.get("data") or []
                return [str(x.get("id") or x.get("name") or "") for x in items if isinstance(x, dict)]
        except ValueError:
            pass
    # Extract model-ID-like tokens (e.g. gemini-4-neon-high, claude-opus-5-5)
    found = re.findall(r"\b(?:gemini|claude|gpt|deepseek|qwen)[a-z0-9._-]*\d[a-z0-9._-]*\b", txt, re.I)
    return list(dict.fromkeys(found))


def discover_openai_models(base_url: str, api_key: str, timeout: float = 20.0) -> list[str]:
    """Query OpenAI-compatible `GET <base_url>/models`. Never logs `api_key`."""
    if not base_url or not api_key:
        return []
    url = base_url.rstrip("/") + "/models"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {api_key}", "User-Agent": "dtv9/4.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return []
    items = data.get("data") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [str(m["id"]) for m in items if isinstance(m, dict) and m.get("id")]


def discover_ollama_models(base_url: str = "http://127.0.0.1:11434", timeout: float = 10.0) -> list[str]:
    """Query local Ollama `GET <base_url>/api/tags` for installed models."""
    url = (base_url or "http://127.0.0.1:11434").rstrip("/") + "/api/tags"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
    except Exception:  # noqa: BLE001
        return []
    items = data.get("models") if isinstance(data, dict) else None
    if not isinstance(items, list):
        return []
    return [str(m["name"]) for m in items if isinstance(m, dict) and m.get("name")]


def _flag_model(cmd: list[str] | None) -> tuple[int | None, str]:
    if not isinstance(cmd, list):
        return None, ""
    for flag in ("--model", "-m"):
        if flag in cmd:
            i = cmd.index(flag) + 1
            if i < len(cmd):
                return i, cmd[i]
    return None, ""


def _route_key(route: dict) -> str:
    env_name = route.get("api_key_env") or ""
    if env_name and os.environ.get(env_name):
        return os.environ[env_name]
    aiapi = optional("sharedlib.aiapi")
    if aiapi is not None and hasattr(aiapi, "route_key"):
        try:
            return aiapi.route_key(route, "debating") or ""
        except Exception:  # noqa: BLE001
            return ""
    return ""


def _default_discoverer(provider: str, target: dict) -> list[str]:
    if provider == "agy":
        return discover_agy_models()
    if provider == "ollama":
        return discover_ollama_models(target.get("base_url") or "http://127.0.0.1:11434")
    if provider == "api":
        return discover_openai_models(target.get("base_url") or "", _route_key(target))
    return []


# ----------------------------------------------------------------------------- scanning & applying upgrades

def _is_free_model(provider: str, model_id: str) -> bool:
    """Models that incur $0 incremental API cost: local Ollama, agy (included in Google plan), or `:free` routes."""
    if provider in ("ollama", "agy"):
        return True
    return model_id.lower().endswith(":free")


def _slug_member_name(provider: str, model_id: str, existing: set[str]) -> str:
    spec = parse_model_id(model_id, provider=provider)
    if provider == "agy" and spec and spec.family.startswith("gemini:"):
        base = f"gemini-{spec.family.split(':', 1)[1]}"
    elif provider == "ollama" and spec:
        base = spec.family.split(":", 1)[1]
    else:
        base = re.sub(r"[^a-z0-9]+", "-", model_id.lower()).strip("-")[:20] or f"{provider}-free"
    name = base
    k = 2
    while name in existing:
        name = f"{base}-{k}"
        k += 1
    return name


def _build_free_agent(provider: str, model_id: str, *, hw: HardwareProfile | None = None,
                      base_url: str = "") -> dict:
    from .config import agy_agent
    rec = recommend_hw_tuning(hw) if hw is not None else {"ollama_num_ctx": 6144, "local_background_only": True}
    if provider == "agy":
        a = agy_agent(model_id, f"{model_id} (agy · free)", 38, enabled=True)
        a["role"] = "OUTSIDE CRITIC (auto-added free model). Check reasoning, code and numbers independently."
        return a
    if provider == "ollama":
        return {
            "type": "api",
            "api": "ollama",
            "enabled": True,
            "color": 77,
            "timeout": 2400,
            "label": f"{model_id} (local · free)",
            "hands_on": False,
            "background": bool(rec["local_background_only"]),
            "tools": False,
            "base_url": base_url or "http://127.0.0.1:11434",
            "model": model_id,
            "num_ctx": int(rec["ollama_num_ctx"]),
            "think": False,
            "max_transcript_chars": 10000,
            "max_context_chars": 3000,
            "role": "LOCAL REVIEWER (auto-added free model): check code and numbers independently.",
        }
    return {
        "type": "api",
        "enabled": True,
        "color": 117,
        "timeout": 600,
        "label": f"{model_id} (free)",
        "hands_on": False,
        "routes": [{"base_url": base_url, "model": model_id, "api_key_env": "OPENROUTER_API_KEY"}],
        "role": "OUTSIDE CRITIC (auto-added free model): check reasoning and numbers independently.",
    }


def _pick_replacement(current_id: str, available: list[str], *, provider: str,
                      max_local_b: float | None = None) -> tuple[str, str] | None:
    """When `current_id` is gone from the provider's live catalog, pick the closest compatible replacement:
    1) same family (highest version, even if effort differs); 2) best valid chat model on that provider."""
    cur = parse_model_id(current_id, provider=provider)
    same_fam: list[tuple[tuple, str]] = []
    any_chat: list[tuple[tuple, str]] = []
    for cand in available:
        spec = parse_model_id(cand, provider=provider)
        if spec is None:
            continue
        if provider == "ollama" and max_local_b is not None and spec.size_b > max_local_b:
            continue
        padded_v = spec.version + (0,) * max(0, 4 - len(spec.version))
        eff_rank = _EFFORT_RANK.get(spec.effort, 2)
        key = (padded_v, eff_rank, spec.size_b, cand)
        if cur is not None and spec.family == cur.family:
            same_fam.append((key, cand))
        else:
            any_chat.append((key, cand))
    if same_fam:
        _, best = max(same_fam, key=lambda x: x[0])
        return best, f"{current_id} no longer available; replaced with same-family {best}"
    if any_chat:
        _, best = max(any_chat, key=lambda x: x[0])
        return best, f"{current_id} no longer available; replaced with compatible {provider} model {best}"
    return None


def scan_upgrades(
    cfg: dict,
    *,
    hw: HardwareProfile | None = None,
    discoverer: Callable[[str, dict], list[str]] | None = None,
    include_disabled: bool = False,
    add_free: bool = True,
    replace_unavailable: bool = True,
    max_free_additions: int = 2,
) -> list[UpgradeCandidate]:
    """Scan every member in `cfg` and return compatible model actions (read-only):
      * `upgrade`: newer compatible model in same family/tier.
      * `replace` / `disable`: configured model disappeared from a live non-empty provider catalog.
      * `add_free`: newly available $0 models (agy / local Ollama within HW cap / `:free` API) not yet in roster."""
    disc = discoverer or _default_discoverer
    max_local_b = recommend_hw_tuning(hw)["max_local_model_b"] if hw is not None else None
    cache: dict[tuple, list[str]] = {}

    def avail(provider: str, target: dict) -> list[str]:
        key = (provider, target.get("base_url", ""))
        if key not in cache:
            cache[key] = disc(provider, target) or []
        return cache[key]

    out: list[UpgradeCandidate] = []
    configured_models: dict[str, set[str]] = {"agy": set(), "ollama": set(), "api": set(), "claude": set()}
    configured_families: dict[str, set[str]] = {"agy": set(), "ollama": set(), "api": set(), "claude": set()}
    agents = cfg.get("agents") or {}

    def _track(provider: str, mid: str) -> None:
        if not mid:
            return
        configured_models[provider].add(mid)
        sp = parse_model_id(mid, provider=provider)
        if sp:
            configured_families[provider].add(sp.family)

    for name, a in agents.items():
        if not isinstance(a, dict) or not a.get("enabled"):
            continue
        t = a.get("type")
        if t == "cli":
            cmd = a.get("debate_cmd") or []
            exe = Path(cmd[0]).name if cmd else ""
            _, cur_m = _flag_model(cmd)
            if exe in ("agy", "claude"):
                _track(exe, cur_m)
        elif t == "api" and a.get("api") == "ollama":
            _track("ollama", a.get("model") or "")
        elif t == "api":
            for r in (a.get("routes") or ([a] if a.get("model") else [])):
                _track("api", r.get("model") or "")

    for name, a in agents.items():
        if not isinstance(a, dict):
            continue
        if not include_disabled and not a.get("enabled"):
            continue
        t = a.get("type")
        if t == "cli":
            cmd = a.get("debate_cmd") or []
            exe = Path(cmd[0]).name if cmd else ""
            _, cur_m = _flag_model(cmd)
            if not cur_m:
                continue
            if exe == "agy":
                live = avail("agy", {})
                best = pick_best_upgrade(cur_m, live, provider="agy")
                if best:
                    out.append(UpgradeCandidate(name, "agy", cur_m, best[0], best[1], action="upgrade"))
                elif replace_unavailable and live and cur_m not in live:
                    rep = _pick_replacement(cur_m, live, provider="agy")
                    if rep:
                        out.append(UpgradeCandidate(name, "agy", cur_m, rep[0], rep[1], action="replace"))
                    else:
                        out.append(UpgradeCandidate(name, "agy", cur_m, "",
                                                    f"{cur_m} no longer available on agy (no replacement)",
                                                    action="disable"))
            elif exe == "claude" and cur_m.lower() not in CLAUDE_FLOATING_ALIASES:
                live = avail("claude", {})
                best = pick_best_upgrade(cur_m, live, provider="claude")
                if best:
                    out.append(UpgradeCandidate(name, "claude", cur_m, best[0], best[1], action="upgrade"))
                elif replace_unavailable and live and cur_m not in live:
                    rep = _pick_replacement(cur_m, live, provider="claude")
                    if rep:
                        out.append(UpgradeCandidate(name, "claude", cur_m, rep[0], rep[1], action="replace"))
                    else:
                        out.append(UpgradeCandidate(name, "claude", cur_m, "",
                                                    f"{cur_m} no longer available on claude", action="disable"))
        elif t == "api" and a.get("api") == "ollama":
            cur_m = a.get("model") or ""
            live = avail("ollama", a)
            best = pick_best_upgrade(cur_m, live, provider="ollama", max_local_b=max_local_b)
            if best:
                out.append(UpgradeCandidate(name, "ollama", cur_m, best[0], best[1], action="upgrade"))
            elif replace_unavailable and live and cur_m and cur_m not in live:
                rep = _pick_replacement(cur_m, live, provider="ollama", max_local_b=max_local_b)
                if rep:
                    out.append(UpgradeCandidate(name, "ollama", cur_m, rep[0], rep[1], action="replace"))
                else:
                    out.append(UpgradeCandidate(name, "ollama", cur_m, "",
                                                f"{cur_m} no longer installed in Ollama", action="disable"))
        elif t == "api":
            routes = a.get("routes")
            if isinstance(routes, list) and routes:
                for idx, r in enumerate(routes):
                    cur_m = r.get("model") or ""
                    live = avail("api", r)
                    best = pick_best_upgrade(cur_m, live, provider="api")
                    if best:
                        out.append(UpgradeCandidate(name, "api", cur_m, best[0], best[1],
                                                    action="upgrade", route_index=idx))
                    elif replace_unavailable and live and cur_m and cur_m not in live:
                        rep = _pick_replacement(cur_m, live, provider="api")
                        if rep:
                            out.append(UpgradeCandidate(name, "api", cur_m, rep[0], rep[1],
                                                        action="replace", route_index=idx))
                        else:
                            out.append(UpgradeCandidate(name, "api", cur_m, "",
                                                        f"{cur_m} no longer available on API",
                                                        action="disable", route_index=idx))
            elif a.get("model"):
                cur_m = a["model"]
                live = avail("api", a)
                best = pick_best_upgrade(cur_m, live, provider="api")
                if best:
                    out.append(UpgradeCandidate(name, "api", cur_m, best[0], best[1], action="upgrade"))
                elif replace_unavailable and live and cur_m not in live:
                    rep = _pick_replacement(cur_m, live, provider="api")
                    if rep:
                        out.append(UpgradeCandidate(name, "api", cur_m, rep[0], rep[1], action="replace"))
                    else:
                        out.append(UpgradeCandidate(name, "api", cur_m, "",
                                                    f"{cur_m} no longer available on API", action="disable"))

    # Discover newly available FREE models (agy, local Ollama within HW budget, or `:free` API routes)
    if add_free and max_free_additions > 0:
        existing_names = set(agents)
        # Include newly planned target models so we don't double-add what's already being upgraded into
        planned_models = {u.candidate for u in out if u.candidate}
        added = 0
        # Check providers already probed + Ollama on localhost (free local models)
        free_probes: list[tuple[str, dict]] = [("agy", {}), ("ollama", {"base_url": "http://127.0.0.1:11434"})]
        for (prov, base_url), _ in list(cache.items()):
            if prov == "api" and base_url:
                free_probes.append(("api", {"base_url": base_url}))
        seen_probe = set()
        for prov, target in free_probes:
            pkey = (prov, target.get("base_url", ""))
            if pkey in seen_probe or added >= max_free_additions:
                continue
            seen_probe.add(pkey)
            live = avail(prov, target)
            if not live:
                continue
            # Group free eligible models by family and pick the best (highest version / effort) per new family
            best_by_fam: dict[str, tuple[tuple, str]] = {}
            for mid in live:
                if not _is_free_model(prov, mid):
                    continue
                if mid in configured_models[prov] or mid in planned_models:
                    continue
                spec = parse_model_id(mid, provider=prov)
                if spec is None or spec.family in configured_families[prov]:
                    continue
                if prov == "ollama" and max_local_b is not None and spec.size_b > max_local_b:
                    continue
                # For agy, prefer high/xhigh/medium variants (skip low/none noise)
                if prov == "agy" and spec.effort in ("none", "low"):
                    continue
                padded_v = spec.version + (0,) * max(0, 4 - len(spec.version))
                key = (padded_v, _EFFORT_RANK.get(spec.effort, 2), spec.size_b, mid)
                if spec.family not in best_by_fam or key > best_by_fam[spec.family][0]:
                    best_by_fam[spec.family] = (key, mid)
            for fam, (_, mid) in sorted(best_by_fam.items(), key=lambda kv: kv[1][0], reverse=True):
                if added >= max_free_additions:
                    break
                mname = _slug_member_name(prov, mid, existing_names)
                existing_names.add(mname)
                configured_families[prov].add(fam)
                new_cfg = _build_free_agent(prov, mid, hw=hw, base_url=target.get("base_url", ""))
                out.append(UpgradeCandidate(
                    member=mname, provider=prov, current="", candidate=mid,
                    reason=f"new free {prov} model ({fam}) available",
                    action="add_free", agent_config=new_cfg,
                ))
                added += 1
    return out


def _apply_one(cfg: dict, u: UpgradeCandidate, *, prune: bool = False) -> None:
    if u.action == "add_free":
        if u.agent_config is not None:
            cfg.setdefault("agents", {})[u.member] = copy.deepcopy(u.agent_config)
        return
    if u.action == "disable":
        agents = cfg.get("agents") or {}
        if u.member not in agents:
            return
        if prune:
            del agents[u.member]
            if cfg.get("leader") == u.member:
                backups = [b for b in cfg.get("leader_backups", []) if b in agents and agents[b].get("enabled")]
                cfg["leader"] = backups[0] if backups else None
            cfg["leader_backups"] = [b for b in cfg.get("leader_backups", []) if b != u.member]
        else:
            agents[u.member]["enabled"] = False
            agents[u.member]["note"] = f"auto-disabled {dt.date.today()}: {u.reason[:100]}"
        return
    a = cfg["agents"][u.member]
    if u.provider in ("agy", "claude"):
        for key in ("debate_cmd", "build_cmd"):
            cmd = a.get(key)
            idx, cur = _flag_model(cmd)
            if idx is not None and cur == u.current:
                cmd[idx] = u.candidate
    elif u.provider == "ollama":
        a["model"] = u.candidate
    elif u.provider == "api":
        if u.route_index is not None and isinstance(a.get("routes"), list):
            a["routes"][u.route_index]["model"] = u.candidate
        elif a.get("model") == u.current:
            a["model"] = u.candidate
    # Keep label readable if it contained the old version token
    lbl = a.get("label") or ""
    if u.current and u.current in lbl:
        a["label"] = lbl.replace(u.current, u.candidate)


def _record_upgrade(home: Path, rec: dict) -> None:
    p = Path(home) / "model_upgrades.jsonl"
    p.parent.mkdir(parents=True, exist_ok=True)
    try:
        with open(p, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, sort_keys=True) + "\n")
    except OSError:
        pass


def upgrade_models(
    home: Path,
    cfg: dict | None = None,
    *,
    apply: bool = False,
    hw: HardwareProfile | None = None,
    discoverer: Callable[[str, dict], list[str]] | None = None,
    canary: Callable[[dict, UpgradeCandidate], bool] | None = None,
    include_disabled: bool = False,
    add_free: bool = True,
    replace_unavailable: bool = True,
    prune_unavailable: bool = False,
    max_free_additions: int = 2,
) -> tuple[list[UpgradeCandidate], Path | None]:
    """Scan and optionally apply compatible model upgrades, free-model additions, and unavailable-model
    replacements/removals cleanly with automatic backup. Returns (candidates, backup_path_or_None)."""
    home = Path(home)
    if cfg is None:
        cfg, _ = load_config(home)
    # Work on the raw on-disk config when saving so in-memory normalizations are never baked into disk
    disk_path = home / "config.json"
    disk_cfg = json.loads(disk_path.read_text()) if disk_path.is_file() else copy.deepcopy(cfg)
    candidates = scan_upgrades(
        disk_cfg, hw=hw, discoverer=discoverer, include_disabled=include_disabled,
        add_free=add_free, replace_unavailable=replace_unavailable, max_free_additions=max_free_additions,
    )
    if not apply or not candidates:
        return candidates, None

    approved: list[UpgradeCandidate] = []
    for u in candidates:
        if canary is not None and u.action != "disable":
            test_cfg = copy.deepcopy(disk_cfg)
            _apply_one(test_cfg, u, prune=prune_unavailable)
            ok = bool(canary(test_cfg, u))
            u.canary_ok = ok
            if not ok:
                continue
        approved.append(u)

    if not approved:
        return candidates, None

    backup: Path | None = None
    if disk_path.is_file():
        backup = disk_path.with_name(f"config.json.bak-models-{dt.datetime.now():%Y%m%d-%H%M%S}")
        atomic_write(backup, disk_path.read_text())

    for u in approved:
        _apply_one(disk_cfg, u, prune=prune_unavailable)
        _apply_one(cfg, u, prune=prune_unavailable)
        u.applied = True
        _record_upgrade(home, {
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
            "action": u.action,
            "member": u.member,
            "provider": u.provider,
            "old_model": u.current,
            "new_model": u.candidate,
            "reason": u.reason,
            "canary_ok": u.canary_ok,
            "backup": str(backup) if backup else None,
        })

    save_config(home, disk_cfg)
    return candidates, backup


def rollback_models(home: Path) -> Path | None:
    """Restore the most recent `config.json.bak-models-*` backup atomically."""
    home = Path(home)
    baks = sorted(home.glob("config.json.bak-models-*"), reverse=True)
    if not baks:
        return None
    latest = baks[0]
    raw = latest.read_text()
    json.loads(raw)                          # verify valid JSON before restoring
    atomic_write(home / "config.json", raw)
    return latest


# ----------------------------------------------------------------------------- HW-aware local model auto-loader

# Diverse open-weight local Ollama models ordered from strongest -> most compact per family.
# Each entry: (model_id, family, size_b, est_gb, min_ram_gb, min_vram_gb, label, role)
LOCAL_MODEL_CATALOG: tuple[dict, ...] = (
    # High-VRAM / multi-GPU tier
    {"model": "qwen3:72b", "family": "ollama:qwen", "size_b": 72.0, "est_gb": 43.0, "min_ram_gb": 64.0, "min_vram_gb": 48.0,
     "label": "Qwen3 72B (local · free)", "role": "LOCAL ARCHITECT & CRITIC: deep code and architecture review on local GPU."},
    {"model": "deepseek-r1:70b", "family": "ollama:deepseek-r1", "size_b": 70.0, "est_gb": 42.0, "min_ram_gb": 64.0, "min_vram_gb": 48.0,
     "label": "DeepSeek-R1 70B (local · free)", "role": "LOCAL REASONING CRITIC: check math, logic, and edge cases independently."},
    {"model": "llama3.3:70b", "family": "ollama:llama", "size_b": 70.0, "est_gb": 42.0, "min_ram_gb": 64.0, "min_vram_gb": 48.0,
     "label": "Llama 3.3 70B (local · free)", "role": "LOCAL OUTSIDE CRITIC (Meta): challenge assumptions and simplify plans."},
    # Workstation / 16-32 GB GPU tier
    {"model": "qwen3:32b", "family": "ollama:qwen", "size_b": 32.0, "est_gb": 20.0, "min_ram_gb": 32.0, "min_vram_gb": 16.0,
     "label": "Qwen3 32B (local · free)", "role": "LOCAL CODE REVIEWER: check code structure, edge cases, and tests."},
    {"model": "deepseek-r1:32b", "family": "ollama:deepseek-r1", "size_b": 32.0, "est_gb": 20.0, "min_ram_gb": 32.0, "min_vram_gb": 16.0,
     "label": "DeepSeek-R1 32B (local · free)", "role": "LOCAL REASONING CRITIC: verify proofs, math, and failure modes."},
    {"model": "gemma3:27b", "family": "ollama:gemma", "size_b": 27.0, "est_gb": 17.5, "min_ram_gb": 32.0, "min_vram_gb": 16.0,
     "label": "Gemma 3 27B (local · free)", "role": "LOCAL SECOND OPINION (Google open): independent review on this PC."},
    {"model": "mistral-small:24b", "family": "ollama:mistral", "size_b": 24.0, "est_gb": 14.5, "min_ram_gb": 32.0, "min_vram_gb": 16.0,
     "label": "Mistral Small 24B (local · free)", "role": "LOCAL CRITIC (Mistral): challenge over-engineered designs."},
    # Mid / entry GPU / 16 GB laptop tier
    {"model": "deepseek-r1:14b", "family": "ollama:deepseek-r1", "size_b": 14.0, "est_gb": 9.0, "min_ram_gb": 16.0, "min_vram_gb": 0.0,
     "label": "DeepSeek-R1 14B (local · free)", "role": "LOCAL REASONING CRITIC: check logic, math, and hidden assumptions."},
    {"model": "phi4:14b", "family": "ollama:phi", "size_b": 14.0, "est_gb": 9.1, "min_ram_gb": 16.0, "min_vram_gb": 0.0,
     "label": "Phi-4 14B (local · free)", "role": "LOCAL MATH & LOGIC CRITIC (Microsoft): audit algorithms and numbers."},
    {"model": "qwen3.5:9b", "family": "ollama:qwen", "size_b": 9.0, "est_gb": 6.1, "min_ram_gb": 12.0, "min_vram_gb": 0.0,
     "label": "Qwen 3.5 9B (local · free)", "role": "LOCAL REVIEWER: read the code and flag bugs, unclear logic, and edge cases."},
    {"model": "deepseek-r1:8b", "family": "ollama:deepseek-r1", "size_b": 8.0, "est_gb": 4.9, "min_ram_gb": 10.0, "min_vram_gb": 0.0,
     "label": "DeepSeek-R1 8B (local · free)", "role": "LOCAL REASONING CRITIC: check proofs, algorithms, and edge cases on this PC."},
    {"model": "phi4-mini:3.8b", "family": "ollama:phi", "size_b": 3.8, "est_gb": 2.5, "min_ram_gb": 8.0, "min_vram_gb": 0.0,
     "label": "Phi-4 Mini 3.8B (local · free)", "role": "FAST LOCAL FACT & MATH CHECKER (Microsoft): quick independent sanity check on CPU."},
    {"model": "gemma3:4b", "family": "ollama:gemma", "size_b": 4.0, "est_gb": 3.3, "min_ram_gb": 8.0, "min_vram_gb": 0.0,
     "label": "Gemma 3 4B (local · free)", "role": "FAST LOCAL REVIEWER (Google open): lightweight second opinion on this PC."},
    {"model": "llama3.2:3b", "family": "ollama:llama", "size_b": 3.0, "est_gb": 2.0, "min_ram_gb": 6.0, "min_vram_gb": 0.0,
     "label": "Llama 3.2 3B (local · free)", "role": "FAST LOCAL REVIEWER (Meta): lightweight sanity check on constrained HW."},
)


def _local_family(model_id: str) -> str:
    sp = parse_model_id(model_id, provider="ollama")
    if sp:
        return sp.family
    low = (model_id or "").lower()
    for fam in ("deepseek-r1", "deepseek", "qwen", "gemma", "phi", "llama", "mistral", "codestral"):
        if fam in low:
            return f"ollama:{fam}"
    return f"ollama:{re.sub(r'[^a-z0-9]+', '-', low).strip('-')[:16] or 'local'}"


def recommend_local_models(
    cfg: dict,
    hw: HardwareProfile,
    installed_models: list[str],
    *,
    disk_free_gb: float | None = None,
    max_new: int | None = None,
    min_disk_reserve_gb: float = 12.0,
) -> tuple[dict, list[dict]]:
    """Plan which additional local Ollama models to enable (already installed) or pull (if HW + disk allow).

    Returns `(budget, recommendations)` where each recommendation has:
      `model`, `family`, `size_b`, `est_gb`, `needs_pull`, `label`, `role`, `reason`.
    """
    budget = local_model_budget(hw, disk_free_gb=disk_free_gb, min_disk_reserve_gb=min_disk_reserve_gb)
    agents = cfg.get("agents") or {}

    configured_local_models: set[str] = set()
    configured_families: set[str] = set()
    active_local_seats = 0
    for a in agents.values():
        if not isinstance(a, dict) or not a.get("enabled"):
            continue
        if a.get("api") == "ollama" and a.get("model"):
            active_local_seats += 1
            configured_local_models.add(str(a["model"]))
            configured_families.add(_local_family(str(a["model"])))
        elif a.get("type") == "voice" and str(a.get("voice") or "").startswith("local"):
            active_local_seats += 1
            configured_families.add(_local_family(str(a.get("label") or a.get("voice"))))

    slots = max(0, int(budget["max_local_seats"]) - active_local_seats)
    if max_new is not None:
        slots = min(slots, max(0, int(max_new)))
    if slots <= 0:
        return budget, []

    installed_set = set(installed_models or [])
    recs: list[dict] = []
    used_fams = set(configured_families)
    rem_pull_gb = float(budget["pullable_gb"])

    # Phase 1: Prefer already-installed diverse models (0 GB download, instant enable!)
    for mid in installed_models or []:
        if len(recs) >= slots:
            break
        if mid in configured_local_models or _DISQUALIFY_RE.search(mid):
            continue
        sp = parse_model_id(mid, provider="ollama")
        if sp is None or sp.size_b > budget["max_local_model_b"]:
            continue
        fam = sp.family
        if fam in used_fams:
            continue
        used_fams.add(fam)
        recs.append({
            "model": mid,
            "family": fam,
            "size_b": sp.size_b,
            "est_gb": 0.0,
            "needs_pull": False,
            "label": f"{mid.split('/')[-1]} (local · free)",
            "role": "LOCAL REVIEWER (already installed on this PC): check reasoning, code, and edge cases independently.",
            "reason": f"already installed in Ollama ({sp.size_b:g}B <= {budget['max_local_model_b']}B cap; 0 GB download)",
        })

    # Phase 2: Recommend pullable diverse catalog models that fit RAM, VRAM, size cap, AND disk headroom
    vram = hw.total_vram_gb()
    ram = float(hw.ram_total_gb or 0.0)
    for entry in LOCAL_MODEL_CATALOG:
        if len(recs) >= slots:
            break
        mid = entry["model"]
        fam = entry["family"]
        if mid in configured_local_models or fam in used_fams:
            continue
        if entry["size_b"] > budget["max_local_model_b"]:
            continue
        if entry["est_gb"] > budget["max_single_model_gb"]:
            continue
        if entry["min_ram_gb"] > ram + 0.5:
            continue
        if entry["min_vram_gb"] > vram + 0.1:
            continue
        already = mid in installed_set
        if not already and entry["est_gb"] > rem_pull_gb:
            continue
        used_fams.add(fam)
        if not already:
            rem_pull_gb = round(rem_pull_gb - entry["est_gb"], 2)
        recs.append({
            **entry,
            "needs_pull": not already,
            "reason": (
                f"already installed ({entry['size_b']:g}B)" if already
                else f"fits {budget['tier']} ({entry['size_b']:g}B ~{entry['est_gb']:.1f} GB; disk headroom {rem_pull_gb + entry['est_gb']:.1f} GB)"
            ),
        })
    return budget, recs


def pull_ollama_model(model_id: str, *, timeout: float = 1800.0) -> tuple[bool, str]:
    """Pull a local Ollama model via `ollama pull <model_id>`."""
    if not shutil.which("ollama", path=tool_env()["PATH"]):
        return False, "ollama CLI not found"
    try:
        r = run_group(["ollama", "pull", model_id], timeout=timeout, env=tool_env())
    except (OSError, subprocess.TimeoutExpired) as e:
        return False, f"ollama pull timed out or failed: {e}"
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip().splitlines()
        return False, (err[-1][:160] if err else f"exit {r.returncode}")
    return True, "pulled"


def pull_local_models(
    home: Path,
    cfg: dict | None = None,
    *,
    hw: HardwareProfile | None = None,
    apply: bool = True,
    max_pulls: int = 2,
    installed_only: bool = False,
    disk_free_gb: float | None = None,
    min_disk_reserve_gb: float = 12.0,
    discoverer: Callable[[str, dict], list[str]] | None = None,
    puller: Callable[[str], tuple[bool, str]] | None = None,
) -> dict:
    """Find and load (enable already-installed, or `ollama pull` if network allows) additional diverse local AI models."""
    home = Path(home)
    if cfg is None:
        cfg, _ = load_config(home)
    prof = hw or detect_hardware()
    disc = discoverer or _default_discoverer
    disk_path = home / "config.json"
    disk_cfg = json.loads(disk_path.read_text()) if disk_path.is_file() else copy.deepcopy(cfg)

    installed = disc("ollama", {"base_url": "http://127.0.0.1:11434"}) or []
    budget, recs = recommend_local_models(
        disk_cfg, prof, installed,
        disk_free_gb=disk_free_gb, max_new=max_pulls, min_disk_reserve_gb=min_disk_reserve_gb,
    )
    if installed_only:
        recs = [r for r in recs if not r["needs_pull"]]
    if not apply or not recs:
        return {"budget": budget, "planned": recs, "loaded": [], "failed": [], "backup": None}

    do_pull = puller or pull_ollama_model
    loaded: list[dict] = []
    failed: list[dict] = []
    existing_names = set(disk_cfg.get("agents") or {})
    backup: Path | None = None

    for rec in recs:
        mid = rec["model"]
        if rec["needs_pull"]:
            ok, msg = do_pull(mid)
            if not ok:
                failed.append({**rec, "error": msg})
                continue
        if backup is None and disk_path.is_file():
            backup = disk_path.with_name(f"config.json.bak-models-{dt.datetime.now():%Y%m%d-%H%M%S}")
            atomic_write(backup, disk_path.read_text())

        # Reuse matching disabled local member if one exists for this exact model, else create a clean seat
        agents = disk_cfg.setdefault("agents", {})
        reused = next(
            (n for n, a in agents.items() if isinstance(a, dict) and not a.get("enabled")
             and (a.get("model") == mid or (a.get("voice") == "local" and "gemma" in mid.lower() and n == "gemma"))),
            None,
        )
        mname = reused or _slug_member_name("ollama", mid, existing_names)
        existing_names.add(mname)
        agent_cfg = _build_free_agent("ollama", mid, hw=prof, base_url="http://127.0.0.1:11434")
        agent_cfg["label"] = rec.get("label") or agent_cfg["label"]
        agent_cfg["role"] = rec.get("role") or agent_cfg["role"]
        agents[mname] = agent_cfg
        cfg.setdefault("agents", {})[mname] = copy.deepcopy(agent_cfg)
        loaded.append({**rec, "member": mname, "applied": True})
        _record_upgrade(home, {
            "timestamp": dt.datetime.now().isoformat(timespec="seconds"),
            "action": "pull_local" if rec["needs_pull"] else "enable_local",
            "member": mname,
            "provider": "ollama",
            "old_model": "",
            "new_model": mid,
            "reason": rec["reason"],
            "backup": str(backup) if backup else None,
        })
        # Persist immediately after each enabled/pulled model so a later slow download never loses progress
        save_config(home, disk_cfg)

    return {
        "budget": budget,
        "planned": recs,
        "loaded": loaded,
        "failed": failed,
        "backup": str(backup) if backup else None,
    }


def models_main(argv: list[str]) -> int:
    """`dtv9 models [check|upgrade|pull|rollback] [--home DIR] [--all] [--no-free] [--pull-local] [--max N] [--prune] [--json]`."""
    import argparse
    from .config import home_dir

    ap = argparse.ArgumentParser(prog="dtv9 models", description="check, upgrade, auto-load local models, replace/remove retired, or roll back")
    ap.add_argument("action", nargs="?", choices=("check", "upgrade", "pull", "rollback"), default="check")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--all", dest="include_disabled", action="store_true", help="also check disabled members")
    ap.add_argument("--no-free", action="store_true", help="do not auto-add newly available free models")
    ap.add_argument("--pull-local", action="store_true", help="also find & pull additional diverse local Ollama models if HW allows")
    ap.add_argument("--dry-run", action="store_true", help="for `pull`: preview which local models fit HW/disk without downloading")
    ap.add_argument("--installed-only", action="store_true", help="for `pull`: only enable already-downloaded Ollama models (0 bytes network)")
    ap.add_argument("--max", dest="max_pulls", type=int, default=2, help="max local models to enable/pull (default 2)")
    ap.add_argument("--prune", action="store_true", help="remove unavailable models instead of disabling them")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    home = home_dir(args.home)

    if args.action == "rollback":
        restored = rollback_models(home)
        if args.json:
            print(json.dumps({"restored": str(restored) if restored else None}, indent=1))
        elif restored:
            print(f"Restored {home / 'config.json'} from {restored.name}.")
        else:
            print("No model-upgrade backups found.")
        return 0 if restored else 1

    hw = detect_hardware()
    if args.action == "pull":
        res = pull_local_models(home, hw=hw, apply=not args.dry_run, max_pulls=args.max_pulls,
                                installed_only=args.installed_only)
        if args.json:
            print(json.dumps(res, indent=1))
            return 0 if not res["failed"] else 1
        b = res["budget"]
        print(f"Local model budget ({b['tier']}): up to {b['max_local_seats']} seats, "
              f"max ~{b['max_local_model_b']}B / {b['max_single_model_gb']:.1f} GB per model, "
              f"disk free {b['disk_free_gb']:.1f} GB (pullable headroom: {b['pullable_gb']:.1f} GB)")
        if not res["planned"]:
            print("No additional local models needed or within current HW/disk budget.")
            return 0
        for item in res["loaded"] if not args.dry_run else res["planned"]:
            tag = "PULLED & ADDED" if (not args.dry_run and item["needs_pull"]) else (
                "ENABLED" if not args.dry_run else ("would pull" if item["needs_pull"] else "would enable"))
            print(f"  - [{tag:<14}] {item.get('member', item['family']):<16} {item['model']} ({item['reason']})")
        for bad in res["failed"]:
            print(f"  - [FAILED        ] {bad['model']}: {bad['error']}")
        if res.get("backup"):
            print(f"Backup saved: {res['backup']}  (undo with `dtv9 models rollback`)")
        return 0 if not res["failed"] else 1

    apply = args.action == "upgrade"
    cands, bak = upgrade_models(
        home, apply=apply, hw=hw, include_disabled=args.include_disabled,
        add_free=not args.no_free, replace_unavailable=True, prune_unavailable=args.prune,
    )
    local_res = None
    if apply and args.pull_local:
        local_res = pull_local_models(home, hw=hw, apply=True, max_pulls=args.max_pulls)
    if args.json:
        print(json.dumps({"applied": apply, "backup": str(bak) if bak else None,
                          "changes": [u.to_dict() for u in cands], "local_pull": local_res}, indent=1))
        return 0
    if not cands and not (local_res and local_res.get("loaded")):
        print("All configured models are already up to date (or providers are offline).")
        return 0
    if cands:
        verb = "Applied model changes" if apply else "Available model changes"
        print(f"{verb} ({len(cands)}):")
        for u in cands:
            status = "APPLIED" if u.applied else "planned"
            arrow = (f"+ {u.candidate}" if u.action == "add_free" else
                     f"- {u.current} (disable)" if u.action == "disable" else
                     f"{u.current} -> {u.candidate}")
            print(f"  - [{u.action:<8}] {u.member:<16} {arrow}  [{status}] ({u.reason})")
    if local_res and local_res.get("loaded"):
        print(f"Loaded {len(local_res['loaded'])} local model(s) for {hw.tier}:")
        for it in local_res["loaded"]:
            print(f"  - [{it['member']}] {it['model']} ({it['reason']})")
    if bak:
        print(f"Backup saved: {bak}  (undo with `dtv9 models rollback`)")
    return 0
