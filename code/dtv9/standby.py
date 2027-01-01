"""b7 (design2 §3 + amendments A4, A5, A7, A9): gemma standby seat.

* Seat rule (§3): gemma is `enabled: false` in the config. With `gemma_standby` on, gemma is seated for THIS RUN
  only while a paid (non-local) member that the config enables is dropped / paused / benched; when they are all
  back, gemma is unseated again. Nothing is written to the config.
* A4: while gemma is seated, every other local seat (qwen) is suspended: qwen XOR gemma, never both.
* A5 + A7: before each gemma turn, a fail-closed RAM gate: `/api/ps` must be readable and list NO other model, and
  MemAvailable must be >= gemma's measured LOADED size (`loaded_gb`, ~6.3 GB per /api/ps, not the 13 GB file)
  + `gemma_headroom_gb` (2 GB). Anything unreadable -> skip gemma this turn (kind=skip reason=ram).
  dtv9 never unloads models itself (sharedlib.ollama.free_memory swallows unload errors; fix proposed in
  decisions.md, not made here).
* Reply strip (§3): gemma's prompt asks for `<<<DTV9_REPLY>>>` first; only the text after it is kept.
"""
from __future__ import annotations

import json
import re
import urllib.request
from pathlib import Path
from typing import Callable

MARKER = "<<<DTV9_REPLY>>>"
MARKER_RULE = (f"\n\nOUTPUT FORMAT (required): start your answer with the line {MARKER} and put nothing before it "
               "(no reasoning, no notes). Everything after it is your reply to the team.")
GB = 1_000_000_000                      # /api/ps `size` is bytes; GB here are decimal like Ollama's own display
_THINK = re.compile(r"(?is)<think>.*?</think>")


def standby_name(cfg: dict) -> str | None:
    n = cfg.get("standby_member", "gemma")
    return n if n in (cfg.get("agents") or {}) else None


# -- reply strip -------------------------------------------------------------------------------------------------
def strip_reply(text: str) -> tuple[str, str]:
    """-> (kept text, status). status: marked | unmarked | mid | think_unclosed | empty.
    Rule (§3): keep only the text after the FIRST marker when it opens the reply (leading whitespace allowed) or
    follows an unclosed <think> leak; marker missing -> keep think-stripped text (gemma_leak_unmarked); marker only
    inside the body after real content -> do not cut."""
    t = _THINK.sub("", text or "")
    s = t.lstrip()
    if s.lower().startswith("<think>"):                 # unclosed think: everything up to the marker is the leak
        i = s.find(MARKER)
        if i < 0:
            return s[len("<think>"):].strip(), "think_unclosed"
        kept = s[i + len(MARKER):].strip()
        return kept, ("marked" if kept else "empty")
    if s.startswith(MARKER):
        kept = s[len(MARKER):].strip()
        return kept, ("marked" if kept else "empty")
    if MARKER in s:
        return s.strip(), "mid"
    return s.strip(), "unmarked"


# -- RAM gate (A5/A7, fail closed) -------------------------------------------------------------------------------
def mem_available_bytes(path: Path = Path("/proc/meminfo")) -> int | None:
    try:
        for line in path.read_text(errors="replace").splitlines():
            if line.startswith("MemAvailable:"):
                parts = line.split()
                if len(parts) >= 3 and parts[2].lower() == "kb":
                    return int(parts[1]) * 1024
                return None
    except (OSError, ValueError):
        return None
    return None


def fetch_ps(base_url: str, timeout: float = 3.0) -> dict | None:
    """GET <base>/api/ps (local Ollama). None on any error = unreadable."""
    try:
        with urllib.request.urlopen(base_url.rstrip("/") + "/api/ps", timeout=timeout) as r:  # noqa: S310
            if getattr(r, "status", 200) != 200:
                return None
            data = json.loads(r.read().decode("utf-8", "replace"))
        return data if isinstance(data, dict) else None
    except Exception:  # noqa: BLE001 - fail closed on anything
        return None


def ram_gate(agent: dict, cfg: dict, *, ps: dict | None, mem_avail: int | None) -> tuple[bool, str]:
    """True only when every input is readable and fits. Another model loaded -> no (even qwen within keep_alive)."""
    if not isinstance(ps, dict) or not isinstance(ps.get("models"), list):
        return False, "ram: /api/ps unreadable"
    others = [str(m.get("name") or m.get("model") or "?") if isinstance(m, dict) else repr(m)[:40]
              for m in ps["models"]
              if not isinstance(m, dict) or (m.get("name") or m.get("model")) != agent.get("model")]
    if others:
        return False, f"ram: other model loaded ({', '.join(others)[:80]})"
    if any(isinstance(m, dict) and (m.get("name") or m.get("model")) == agent.get("model") for m in ps["models"]):
        return True, "ok (already loaded)"   # Grok G-b7-2: A5 is a PRE-load check; loaded RAM is no longer "available"
    if mem_avail is None:
        return False, "ram: MemAvailable unreadable"
    try:
        need = int((float(agent["loaded_gb"]) + float(cfg.get("gemma_headroom_gb", 2.0))) * GB)
    except (KeyError, TypeError, ValueError):
        return False, "ram: loaded_gb missing on the standby member"
    if mem_avail < need:
        return False, f"ram: MemAvailable {mem_avail / GB:.2f} GB < needed {need / GB:.2f} GB"
    return True, "ok"


def check_ram(agent: dict, cfg: dict, *, fetch: Callable[[str], dict | None] | None = None,
              meminfo: Callable[[], int | None] | None = None) -> tuple[bool, str]:
    if agent.get("loaded_gb") is None:     # Grok G-b7-1: configs installed before b7 lack loaded_gb; use the TEAM
        from .config import TEAM           # default for the SAME model only (ram_gate itself stays fail-closed)
        d = next((t for t in TEAM.values() if t.get("model") == agent.get("model") and t.get("loaded_gb")), None)
        if d:
            agent = {**agent, "loaded_gb": d["loaded_gb"]}
    ps = (fetch or fetch_ps)(agent.get("base_url", "http://127.0.0.1:11434"))
    return ram_gate(agent, cfg, ps=ps, mem_avail=(meminfo or mem_available_bytes)())


# -- seat rule (§3 + A4) -----------------------------------------------------------------------------------------
def paid_member_down(room, gname: str) -> list[str]:
    """Config-enabled non-local members that are dropped / paused / benched right now."""
    out = []
    for n, a in room.agents.items():
        if n == gname or not a.get("enabled") or room.is_local(n):
            continue
        if n in room.dropped or room.is_paused(n) or room.account(n) in room.benched:
            out.append(n)
    return out


def update_seat(room) -> bool | None:
    """Turn gemma ON/OFF for this run. Returns the new state (None = feature off / no gemma)."""
    g = standby_name(room.cfg)
    if not g or not room.cfg.get("gemma_standby"):
        room.standby_on = False
        return None
    down = paid_member_down(room, g)
    on = bool(down) and g not in room.dropped
    # b7 plan step 2: a REQUIRED local member (e.g. qwen in required_members) is never suspended for gemma.
    # A4 stays qwen XOR gemma, so gemma simply is not seated; logged once per state change.
    req_local = [n for n in (room.cfg.get("required_members") or [])
                 if n != g and n in room.agents and room.agents[n].get("enabled") and room.is_local(n)]
    if on and req_local:
        on = False
        if room.standby_on or getattr(room, "_standby_blocked", None) != tuple(req_local):
            room.log("system", "system", f"standby: {g} not seated ({', '.join(down)} down) because local "
                                         f"member(s) {', '.join(req_local)} are required (A4: qwen XOR gemma)")
        room._standby_blocked = tuple(req_local)
    if on != room.standby_on:
        room.standby_on = on
        room.invalidate_cache(ready=True, context=True)
        msg = (f"standby: {g} seated ({', '.join(down)} down); local seat(s) suspended (A4)" if on
               else f"standby: {g} unseated (paid members back); local seat restored")
        room.log("system", "system", msg)
    return on
