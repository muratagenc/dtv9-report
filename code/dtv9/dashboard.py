"""Hardware & AI-Model Roster Dashboard for dtv9 (CLI text, JSON, standalone HTML, web server & All Bots panel).

Clearly surfaces:
  1. PC Hardware Summary: CPU model/cores/arch/ISA, RAM total/available, GPU(s)/VRAM, NPU(s), TPU(s),
     hardware tier, recommended backend/local-model cap, installed ML frameworks, and weekly self-evolution status.
  2. Online / Paused / Offline Models & Current Roles: every configured model (enabled and disabled) with
     model ID, provider/account, live status (`online` | `paused` | `offline`), active seat role
     (`LEADER` / `ACTING LEADER` / `BACKUP LEADER` / `BUILDER` / `REVIEWER` / `MEMBER` / `DISABLED`),
     configured team role description, hands-on capability, and historical reliability score.
  3. Live Run Progress, Quality KPIs, and Recent Sessions (with latest consensus excerpt).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import shutil
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

from . import evolve, hardware, progress, quality
from .config import atomic_write, home_dir, load_config
from .runner import _AGY_STATE, account_of, agent_ready, agy_signed_in, tool_env, voice_can_build
from .usage import UsageMemory

E = html.escape
_CONSENSUS_RE = re.compile(r"(?s)\[consensus\].*")


_CLAUDE_LABEL_VER_RE = re.compile(r"claude\s+(opus|sonnet|haiku|fable)\s+(\d+(?:\.\d+)?)", re.I)


def extract_model_id(a: dict) -> str:
    """Return a versioned, human-readable model identifier configured for agent dict `a`."""
    t = a.get("type")
    label = str(a.get("label") or "")
    if t == "cli":
        cmd = a.get("debate_cmd") or a.get("build_cmd") or []
        raw_model = ""
        for i, tok in enumerate(cmd):
            if tok in ("--model", "-m") and i + 1 < len(cmd):
                raw_model = str(cmd[i + 1])
                break
            if isinstance(tok, str) and tok.startswith("--model="):
                raw_model = tok.split("=", 1)[1]
                break
        if raw_model:
            # Resolve floating Claude aliases (opus/sonnet/haiku/fable) to versioned IDs when label has version
            if raw_model.lower() in ("opus", "sonnet", "haiku", "fable"):
                m = _CLAUDE_LABEL_VER_RE.search(label)
                if m:
                    return f"claude-{m.group(1).lower()}-{m.group(2).replace('.', '-')}"
            return raw_model
        exe = Path(cmd[0]).name if cmd else "?"
        if exe == "claude" and label:
            return f"claude ({label})"
        return f"{exe} (default)"
    if t == "api":
        if a.get("api") == "ollama":
            mid = str(a.get("model") or "?")
            return mid.split("/")[-1] if "/" in mid else mid
        routes = a.get("routes") or []
        if routes and isinstance(routes[0], dict) and routes[0].get("model"):
            return str(routes[0]["model"])
        return str(a.get("model") or "?")
    if t == "voice":
        return f"voice:{a.get('voice', '?')}"
    return str(a.get("model") or "?")


def extract_provider(a: dict) -> str:
    t = a.get("type")
    if t == "cli":
        cmd = a.get("debate_cmd") or a.get("build_cmd") or ["cli"]
        return f"cli/{Path(cmd[0]).name}"
    if t == "api":
        return "ollama (local)" if a.get("api") == "ollama" else "api"
    if t == "voice":
        return "voice"
    return str(t or "?")


def short_role_title(role_text: str) -> str:
    """Extract the uppercase role headline (e.g. 'RED TEAM', 'OUTSIDE CRITIC') if present."""
    txt = (role_text or "").strip()
    if not txt:
        return "GENERAL MEMBER"
    m = re.match(r"^([A-Z][A-Z0-9 ,/&\-]{1,42})(?:[.:]|\s+on\s|\s+from\s)", txt)
    if m:
        return m.group(1).strip().rstrip(".,:")
    first = txt.split(".", 1)[0].strip()
    return first[:42] + ("…" if len(first) > 42 else "")


def _fmt_until(ts: float, now: float) -> str:
    t = dt.datetime.fromtimestamp(ts)
    cur = dt.datetime.fromtimestamp(now)
    return t.strftime("%H:%M") if t.date() == cur.date() else t.strftime("%b %d %H:%M")


def fast_agent_ready(name: str, a: dict, *, probe_live: bool = False) -> tuple[bool, str]:
    """Fast readiness check for dashboard rendering (avoids blocking 180s on `agy usage` unless probe_live=True)."""
    if a.get("type") == "cli":
        exe = (a.get("debate_cmd") or a.get("build_cmd") or ["?"])[0]
        if not shutil.which(exe, path=tool_env()["PATH"]):
            return False, f"`{exe}` not found"
        if Path(exe).name == "agy":
            if "ok" in _AGY_STATE:
                return _AGY_STATE["ok"]
            if probe_live:
                return agy_signed_in()
            # Fast local sign-in hint: agy binary exists; avoid slow 180s Starlink round-trip on page refresh
            agy_dir = Path.home() / ".gemini" / "antigravity-cli"
            if agy_dir.is_dir():
                return True, "agy CLI ready"
            return True, "agy CLI installed"
        return True, "ok"
    return agent_ready(name, a)


def _agent_can_build(a: dict) -> bool:
    if not a.get("hands_on", True):
        return False
    if a.get("type") == "voice":
        return voice_can_build(a)
    if a.get("type") == "cli":
        return bool(a.get("build_cmd"))
    return bool(a.get("tools", True))


def _collect_sessions(home: Path, *, include_v1: bool = False, limit: int = 8) -> dict:
    dirs: list[tuple[str, Path]] = [("dtv9", Path(home) / "sessions")]
    if include_v1:
        v1 = Path.home() / ".config" / "debating" / "sessions"
        if v1.is_dir() and v1.resolve() != (Path(home) / "sessions").resolve():
            dirs.append(("v1", v1))

    items: list[dict] = []
    for src, d in dirs:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md"), reverse=True)[:limit]:
            try:
                st = f.stat()
            except OSError:
                continue
            items.append({
                "source": src,
                "name": f.stem,
                "path": str(f),
                "size_kb": max(1, st.st_size // 1024) if st.st_size else 0,
                "mtime": st.st_mtime,
                "updated": dt.datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M"),
            })
    items.sort(key=lambda x: -x["mtime"])
    items = items[:limit]

    latest_consensus = ""
    latest_name = ""
    latest_source = ""
    if items:
        top = items[0]
        latest_name = top["name"]
        latest_source = top["source"]
        try:
            txt = Path(top["path"]).read_text(errors="replace")
            m = _CONSENSUS_RE.search(txt)
            latest_consensus = (m.group(0)[:12000] if m else txt[-4000:]).strip()
        except OSError:
            latest_consensus = ""
    return {
        "recent": items,
        "latest_name": latest_name,
        "latest_source": latest_source,
        "latest_consensus": latest_consensus,
    }


def collect_dashboard_data(
    home: Path,
    cfg: dict | None = None,
    *,
    hw: hardware.HardwareProfile | None = None,
    ready_fn: Callable[[str, dict], tuple[bool, str]] | None = None,
    usage_mem: UsageMemory | None = None,
    probe_live: bool = False,
    check_claude_cli: bool = True,
    include_v1_sessions: bool = False,
    now: Callable[[], float] = time.time,
) -> dict:
    """Gather structured hardware, online/paused/offline models & roles, live progress, quality, and sessions."""
    home = Path(home)
    if cfg is None:
        cfg, _ = load_config(home)
    cur = now()
    prof = hw or hardware.detect_hardware()
    tuning = hardware.recommend_hw_tuning(prof)
    local_budget = hardware.local_model_budget(prof)
    evo_state = evolve.load_state(home)
    interval_days = max(1, int(cfg.get("evolve_interval_days", evolve.DEFAULT_INTERVAL_DAYS)))
    last_evo_ts = evo_state.get("last_evolve_ts")
    days_since = round((cur - float(last_evo_ts)) / 86400.0, 1) if last_evo_ts else None
    next_evo_iso = (
        dt.datetime.fromtimestamp(float(last_evo_ts) + interval_days * 86400.0).strftime("%Y-%m-%d")
        if last_evo_ts else "on next weekly run"
    )

    agents = cfg.get("agents") or {}
    mem = usage_mem if usage_mem is not None else UsageMemory(home, now=now)
    from . import probe as _probe
    _ke = _probe.enabled(cfg)                       # b0.1: an expired pause waits for a live probe
    paused_map = mem.seed_paused(agents, account_of, check_claude_cli=check_claude_cli, prune=False, keep_expired=_ke)
    paused_meta = mem.active(prune=False, keep_expired=_ke)

    check_ready = ready_fn or (lambda n, a: fast_agent_ready(n, a, probe_live=probe_live))
    q_scores = quality.member_scores(home)
    q_summary = quality.session_summary(home)

    primary_leader = cfg.get("leader")
    backups = list(cfg.get("leader_backups") or ["gemini", "deepseek", "sonnet", "claude-code-1"])
    pref_builder = cfg.get("builder", "leader")

    raw_rows: dict[str, dict] = {}
    for name, a in agents.items():
        if not isinstance(a, dict):
            continue
        enabled = bool(a.get("enabled", False))
        acct = account_of(name, a)
        until = paused_map.get(acct)
        is_paused = until is not None and (until > cur or _ke)
        ok, why = check_ready(name, a) if enabled else (False, "disabled")
        if not enabled:
            status = "offline"
            note = a.get("note") or ""
            detail = f"disabled ({note})" if note else "disabled in config"
        elif not ok:
            status = "offline"
            detail = why or "not ready"
        elif is_paused:
            status = "paused"
            until_txt = _fmt_until(until, cur)
            meta_reason = (paused_meta.get(acct) or {}).get("reason", "")
            detail = f"out of usage until {until_txt}" + (f" — {meta_reason[:90]}" if meta_reason else "")
        else:
            status = "online"
            detail = "ready" if why in ("ok", "") else why

        can_build = _agent_can_build(a)
        q = q_scores.get(name) or {}
        raw_rows[name] = {
            "id": name,
            "label": a.get("label") or name,
            "model": extract_model_id(a),
            "provider": extract_provider(a),
            "account": acct,
            "enabled": enabled,
            "status": status,                              # "online" | "paused" | "offline"
            "status_detail": detail,
            "paused_until": _fmt_until(until, cur) if is_paused else None,
            "hands_on": bool(a.get("hands_on", True)),
            "can_build": can_build,
            "background": bool(a.get("background", False)),
            "role_title": short_role_title(a.get("role", "")),
            "role_full": (a.get("role") or "").strip(),
            "seat_roles": [],
            "reliability": q.get("reliability"),
            "sessions": int(q.get("sessions") or 0),
            "builds": int(q.get("builds") or 0),
            "first_try_rate": q.get("first_try_rate"),
            "claim_accuracy": q.get("claim_accuracy"),
        }

    online_ids = [n for n, r in raw_rows.items() if r["status"] == "online"]
    # Resolve active leader (matches Room.leader() priority)
    leader_order = ([primary_leader] if primary_leader else []) + [b for b in backups if b != primary_leader]
    active_leader = next(
        (n for n in leader_order if n in online_ids and not raw_rows[n]["background"]),
        next((n for n in leader_order if n in online_ids), None),
    )

    # Resolve active builder
    active_builder: str | None = None
    if pref_builder == "leader":
        if active_leader and raw_rows[active_leader]["can_build"]:
            active_builder = active_leader
        else:
            active_builder = next((n for n in leader_order if n in online_ids and raw_rows[n]["can_build"]), None)
            if not active_builder:
                active_builder = next((n for n in online_ids if raw_rows[n]["can_build"]), None)
    elif pref_builder in online_ids and raw_rows[pref_builder]["can_build"]:
        active_builder = pref_builder
    else:
        active_builder = next((n for n in online_ids if raw_rows[n]["can_build"]), None)

    active_reviewers = [n for n in online_ids if n != active_builder and not raw_rows[n]["background"]]

    for name, r in raw_rows.items():
        seats: list[str] = []
        if name == active_leader:
            seats.append("LEADER" if name == primary_leader else "ACTING LEADER")
        elif name == primary_leader:
            seats.append(f"LEADER ({r['status']})")
        elif name in backups:
            seats.append(f"BACKUP #{backups.index(name) + 1}")
        if name == active_builder:
            seats.append("BUILDER")
        if name in active_reviewers:
            seats.append("REVIEWER")
        if r["background"]:
            seats.append("BACKGROUND")
        if not seats:
            seats.append("MEMBER" if r["status"] == "online" else ("PAUSED" if r["status"] == "paused" else "OFFLINE"))
        r["seat_roles"] = seats
        r["current_role"] = " · ".join(seats)

    # Order: online (active leader -> active builder -> backups -> others), then paused, then offline (enabled first)
    def _sort_key(r: dict) -> tuple:
        st_rank = {"online": 0, "paused": 1, "offline": 2}[r["status"]]
        lead_rank = 0 if r["id"] == active_leader else (1 if r["id"] == primary_leader else 2)
        en_rank = 0 if r["enabled"] else 1
        bg_rank = 1 if r["background"] else 0
        return (st_rank, lead_rank, bg_rank, en_rank, r["id"])

    models_list = sorted(raw_rows.values(), key=_sort_key)
    online_models = [r for r in models_list if r["status"] == "online"]
    paused_models = [r for r in models_list if r["status"] == "paused"]
    offline_models = [r for r in models_list if r["status"] == "offline"]

    prog = progress.read_progress(home)
    live_line = progress.format_live_line(prog)
    live_running = bool(prog and not prog.get("finished") and progress.pid_alive(prog.get("pid")))

    return {
        "generated_at": dt.datetime.fromtimestamp(cur).isoformat(timespec="seconds"),
        "home": str(home),
        "hardware": {
            "profile": prof.to_dict(),
            "tuning": tuning,
            "local_budget": local_budget,
            "evolution": {
                "interval_days": interval_days,
                "days_since_last": days_since,
                "next_due": next_evo_iso,
                "latest_version": evo_state.get("latest_version") or "dtv9",
            },
        },
        "summary": {
            "total_models": len(models_list),
            "online_count": len(online_models),
            "paused_count": len(paused_models),
            "offline_count": len(offline_models),
            "configured_leader": primary_leader,
            "active_leader": active_leader,
            "active_builder": active_builder,
            "active_reviewers": active_reviewers,
        },
        "models": models_list,
        "progress": {
            "running": live_running,
            "status_line": live_line,
            "raw": prog,
        },
        "quality": q_summary,
        "sessions": _collect_sessions(home, include_v1=include_v1_sessions),
    }


def render_text(data: dict) -> str:
    """Crisp terminal dashboard: PC Hardware Summary + Online/Paused/Offline Models & Current Roles."""
    hw = data["hardware"]["profile"]
    tun = data["hardware"]["tuning"]
    lb = data["hardware"].get("local_budget") or {}
    evo = data["hardware"]["evolution"]
    s = data["summary"]

    gpus = ", ".join(
        f"{g['name']} ({g['vram_gb']:.1f} GB)" if g.get("vram_gb") else g["name"]
        for g in (hw.get("gpus") or [])
    ) or "none (CPU only)"
    npus = ", ".join(n["name"] for n in (hw.get("npus") or [])) or "none"
    tpus = ", ".join(t["name"] for t in (hw.get("tpus") or [])) or "none"
    fw_on = [k for k, v in sorted((hw.get("frameworks") or {}).items()) if v]

    lines = [
        "=" * 78,
        f"  dtv9 DASHBOARD   ·   {data['generated_at']}",
        "=" * 78,
        "",
        "PC HARDWARE SUMMARY",
        f"  Tier:        {hw.get('tier')}  (fingerprint {hw.get('fingerprint')})",
        f"  CPU:         {hw.get('cpu_model')} ({hw.get('cpu_cores')} cores, {hw.get('arch')}, "
        f"ISA: {', '.join(hw.get('cpu_flags') or []) or 'base'})",
        f"  Memory:      {hw.get('ram_total_gb', 0):.1f} GB total ({hw.get('ram_avail_gb', 0):.1f} GB available)",
        f"  GPU:         {gpus}",
        f"  NPU / TPU:   NPU={npus}  |  TPU={tpus}",
        f"  Tuning:      {tun.get('backend')}  (max local ~{tun.get('max_local_model_b')}B, "
        f"num_ctx={tun.get('ollama_num_ctx')}, workers={tun.get('max_parallel_workers')})",
        f"  Local Slots: up to {lb.get('max_local_seats', '?')} local models (<= {lb.get('max_single_model_gb', '?')} GB each; "
        f"disk free {lb.get('disk_free_gb', '?')} GB, pullable {lb.get('pullable_gb', '?')} GB)",
        f"  Frameworks:  {', '.join(fw_on) or 'stdlib only'}  (Python {hw.get('python_version')})",
        f"  Self-Evolve: every {evo.get('interval_days')}d  ·  latest={evo.get('latest_version')}  ·  next={evo.get('next_due')}",
        "",
        f"AI MODELS & CURRENT ROLES   "
        f"(online: {s['online_count']} · paused: {s['paused_count']} · offline: {s['offline_count']} / {s['total_models']} total)",
        f"  Active Leader: {s['active_leader'] or 'NONE'} (configured: {s['configured_leader'] or 'none'})  ·  "
        f"Builder: {s['active_builder'] or 'NONE'}  ·  Reviewers: {', '.join(s['active_reviewers']) or 'none'}",
        "",
        f"  {'STATUS':<9}{'MEMBER':<17}{'MODEL':<25}{'CURRENT SEAT':<27}{'TEAM ROLE'}",
        "  " + "-" * 105,
    ]
    for m in data["models"]:
        st = m["status"].upper()
        seat = m["current_role"]
        role = m["role_title"]
        extra = ""
        if m["status"] == "paused" and m.get("paused_until"):
            extra = f" [until {m['paused_until']}]"
        elif m["status"] == "offline":
            extra = f" [{m['status_detail'][:34]}]"
        lines.append(f"  {st:<9}{m['id']:<17}{m['model'][:24]:<25}{seat[:26]:<27}{role}{extra}")

    prog = data["progress"]
    q = data["quality"]
    ft = f"{100 * q['first_try_rate']:.0f}% ({q['first_try_passes']}/{q['total_builds']})" if q.get("first_try_rate") is not None else "-"
    lines += [
        "",
        "LIVE STATUS & QUALITY",
        f"  Progress:    {prog['status_line']}",
        f"  Quality:     {q.get('total_sessions', 0)} sessions · {q.get('total_builds', 0)} builds · first-try pass: {ft}",
    ]
    return "\n".join(lines)


def render_html(data: dict, *, refresh_seconds: int = 30) -> str:
    """Self-contained responsive HTML dashboard (hardware cards + online/paused/offline models & roles)."""
    hw = data["hardware"]["profile"]
    tun = data["hardware"]["tuning"]
    lb = data["hardware"].get("local_budget") or {}
    evo = data["hardware"]["evolution"]
    s = data["summary"]
    prog = data["progress"]
    q = data["quality"]
    sess = data["sessions"]

    gpus_html = ", ".join(
        f"{E(g['name'])} ({g['vram_gb']:.1f} GB VRAM)" if g.get("vram_gb") else E(g["name"])
        for g in (hw.get("gpus") or [])
    ) or "<span class='muted'>None (CPU only)</span>"
    npus_html = ", ".join(E(n["name"]) for n in (hw.get("npus") or [])) or "<span class='muted'>None</span>"
    tpus_html = ", ".join(E(t["name"]) for t in (hw.get("tpus") or [])) or "<span class='muted'>None</span>"
    fw_pills = "".join(
        f"<span class='chip {'on' if ok else 'off'}'>{E(k)}</span>"
        for k, ok in sorted((hw.get("frameworks") or {}).items())
    )

    def _badge(status: str) -> str:
        cls = {"online": "b-on", "paused": "b-pause", "offline": "b-off"}.get(status, "b-off")
        lbl = {"online": "ONLINE", "paused": "PAUSED", "offline": "OFFLINE"}.get(status, status.upper())
        return f"<span class='badge {cls}'>{lbl}</span>"

    model_rows = []
    for m in data["models"]:
        seats_html = "".join(
            f"<span class='seat {'seat-lead' if 'LEADER' in tag else ('seat-build' if tag == 'BUILDER' else '')}'>"
            f"{E(tag)}</span>"
            for tag in m["seat_roles"]
        )
        hands = "Hands-on" if m["can_build"] else "Read-only"
        rel = f"{m['reliability']:.2f}" if m.get("reliability") is not None else "—"
        role_desc = E(m["role_full"]) if m["role_full"] else "<span class='muted'>—</span>"
        row_cls = f"row-{m['status']}"
        model_rows.append(
            f"<tr class='{row_cls}'>"
            f"<td>{_badge(m['status'])}<div class='sub'>{E(m['status_detail'])}</div></td>"
            f"<td><b>{E(m['id'])}</b><div class='sub'>{E(m['label'])}</div></td>"
            f"<td><code>{E(m['model'])}</code><div class='sub'>{E(m['provider'])} · acct: {E(m['account'])}</div></td>"
            f"<td>{seats_html}<div class='sub'>{hands}</div></td>"
            f"<td><b>{E(m['role_title'])}</b><div class='sub role-desc'>{role_desc}</div></td>"
            f"<td class='num'>{rel}<div class='sub'>{m['sessions']} sess</div></td>"
            f"</tr>"
        )

    ft_txt = (f"{100 * q['first_try_rate']:.0f}% ({q['first_try_passes']}/{q['total_builds']})"
              if q.get("first_try_rate") is not None else "—")
    live_cls = "live-on" if prog["running"] else "live-idle"

    sess_items = "".join(
        f"<li><b>{E(x['name'])}</b> <span class='chip on'>{E(x['source'])}</span> "
        f"<span class='muted'>{x['size_kb']} KB · {E(x['updated'])}</span></li>"
        for x in (sess.get("recent") or [])
    ) or "<li class='muted'>No sessions recorded yet.</li>"

    consensus_block = (
        f"<h3>Latest Plan ({E(sess['latest_name'])} · {E(sess['latest_source'])})</h3>"
        f"<pre>{E(sess['latest_consensus'])}</pre>"
        if sess.get("latest_consensus") else ""
    )

    refresh_meta = f"<meta http-equiv='refresh' content='{int(refresh_seconds)}'>" if refresh_seconds > 0 else ""

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">{refresh_meta}
<title>AI Debate Team (dtv9) Dashboard</title>
<style>
  :root {{ --bg:#f5f7fb; --card:#ffffff; --ink:#151c28; --muted:#5d677a; --line:#e3e8f0;
           --green:#15803d; --green-bg:#dcfce7; --amber:#b45309; --amber-bg:#fef3c7;
           --red:#b91c1c; --red-bg:#fee2e2; --blue:#1d4ed8; --blue-bg:#dbeafe; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:20px 26px; font:14px/1.45 system-ui,-apple-system,sans-serif; background:var(--bg); color:var(--ink); }}
  h1 {{ margin:0 0 4px; font-size:22px; }}
  h2 {{ margin:22px 0 10px; font-size:16px; border-bottom:1px solid var(--line); padding-bottom:6px; }}
  h3 {{ margin:16px 0 8px; font-size:14px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
  .top {{ display:flex; justify-content:space-between; align-items:baseline; flex-wrap:wrap; gap:8px; margin-bottom:14px; }}
  .muted {{ color:var(--muted); }}
  .cards {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(170px,1fr)); gap:12px; margin:10px 0 16px; }}
  .card {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; }}
  .card .k {{ font-size:12px; color:var(--muted); text-transform:uppercase; letter-spacing:.04em; }}
  .card .v {{ font-size:20px; font-weight:700; margin-top:3px; }}
  .card .sub {{ font-size:12px; color:var(--muted); margin-top:3px; }}
  .hw-grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px; }}
  .box {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .kv {{ display:grid; grid-template-columns:110px 1fr; gap:6px 10px; font-size:13px; }}
  .kv dt {{ color:var(--muted); font-weight:600; }}
  .kv dd {{ margin:0; }}
  .live {{ padding:10px 14px; border-radius:10px; font-weight:600; margin:10px 0 14px; border:1px solid var(--line); }}
  .live-on {{ background:var(--blue-bg); color:var(--blue); border-color:#93c5fd; }}
  .live-idle {{ background:var(--card); color:var(--ink); }}
  table {{ width:100%; border-collapse:collapse; background:var(--card); border:1px solid var(--line); border-radius:10px; overflow:hidden; }}
  th {{ background:#f0f3f9; text-align:left; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); padding:9px 10px; border-bottom:1px solid var(--line); }}
  td {{ padding:9px 10px; border-bottom:1px solid var(--line); vertical-align:top; }}
  tr:last-child td {{ border-bottom:0; }}
  tr.row-offline {{ opacity:.76; background:#fafbfd; }}
  .sub {{ font-size:12px; color:var(--muted); margin-top:2px; }}
  .role-desc {{ max-width:360px; }}
  .num {{ text-align:right; white-space:nowrap; }}
  .badge {{ display:inline-block; padding:2px 8px; border-radius:999px; font-size:11px; font-weight:700; letter-spacing:.04em; }}
  .b-on {{ background:var(--green-bg); color:var(--green); }}
  .b-pause {{ background:var(--amber-bg); color:var(--amber); }}
  .b-off {{ background:var(--red-bg); color:var(--red); }}
  .seat {{ display:inline-block; padding:2px 7px; margin:0 4px 3px 0; border-radius:6px; font-size:11px; font-weight:600; background:#edf1f7; color:#2b3446; }}
  .seat-lead {{ background:var(--blue-bg); color:var(--blue); }}
  .seat-build {{ background:#ede9fe; color:#5b21b6; }}
  .chip {{ display:inline-block; padding:2px 7px; margin:2px 4px 2px 0; border-radius:6px; font-size:11px; }}
  .chip.on {{ background:#e0f2fe; color:#0369a1; font-weight:600; }}
  .chip.off {{ background:#f1f5f9; color:#94a3b8; }}
  code {{ background:#f1f5f9; padding:1px 5px; border-radius:4px; font-size:12px; }}
  pre {{ background:var(--card); border:1px solid var(--line); padding:12px 14px; border-radius:10px; white-space:pre-wrap; font-size:12.5px; max-height:420px; overflow:auto; }}
  ul {{ margin:6px 0; padding-left:20px; }}
</style></head><body>
<div class="top">
  <div><h1>AI Debate Team (dtv9) Dashboard</h1><span class="muted">Hardware Profile · Online/Offline Models &amp; Active Roles</span></div>
  <div class="muted">Updated {E(data['generated_at'])}</div>
</div>

<div class="live {live_cls}">Live Status: {E(prog['status_line'])}</div>

<div class="cards">
  <div class="card"><div class="k">Models Online</div><div class="v" style="color:var(--green)">{s['online_count']} <span class="muted" style="font-size:13px">/ {s['total_models']}</span></div><div class="sub">Paused: {s['paused_count']} · Offline: {s['offline_count']}</div></div>
  <div class="card"><div class="k">Active Leader</div><div class="v" style="color:var(--blue)">{E(s['active_leader'] or 'NONE')}</div><div class="sub">Configured: {E(s['configured_leader'] or 'none')}</div></div>
  <div class="card"><div class="k">Active Builder</div><div class="v">{E(s['active_builder'] or 'NONE')}</div><div class="sub">Reviewers: {E(', '.join(s['active_reviewers']) or 'none')}</div></div>
  <div class="card"><div class="k">Hardware Tier</div><div class="v">{E(str(hw.get('tier')))}</div><div class="sub">{hw.get('cpu_cores')} cores · {hw.get('ram_total_gb', 0):.1f} GB RAM</div></div>
  <div class="card"><div class="k">Build Quality</div><div class="v">{E(ft_txt)}</div><div class="sub">{q.get('total_sessions', 0)} sessions · avg fix: {q.get('avg_fix_loops') if q.get('avg_fix_loops') is not None else '—'}</div></div>
</div>

<h2>PC Hardware Summary</h2>
<div class="hw-grid">
  <div class="box">
    <dl class="kv">
      <dt>CPU</dt><dd><b>{E(str(hw.get('cpu_model')))}</b><br><span class="muted">{hw.get('cpu_cores')} cores · {E(str(hw.get('arch')))} · ISA: {E(', '.join(hw.get('cpu_flags') or []) or 'base')}</span></dd>
      <dt>Memory</dt><dd><b>{hw.get('ram_total_gb', 0):.1f} GB</b> total ({hw.get('ram_avail_gb', 0):.1f} GB available)</dd>
      <dt>GPU</dt><dd>{gpus_html}</dd>
      <dt>NPU</dt><dd>{npus_html}</dd>
      <dt>TPU</dt><dd>{tpus_html}</dd>
      <dt>OS / Python</dt><dd>{E(str(hw.get('os_name')))} · Python {E(str(hw.get('python_version')))} · ID <code>{E(str(hw.get('fingerprint')))}</code></dd>
    </dl>
  </div>
  <div class="box">
    <dl class="kv">
      <dt>Backend</dt><dd><b>{E(str(tun.get('backend')))}</b></dd>
      <dt>Local Cap</dt><dd>Up to <b>{lb.get('max_local_seats', '?')}</b> seats · ~<b>{tun.get('max_local_model_b')}B</b> (&le;{lb.get('max_single_model_gb', '?')} GB/model) · <code>num_ctx={tun.get('ollama_num_ctx')}</code> · disk free <b>{lb.get('disk_free_gb', '?')} GB</b></dd>
      <dt>Workers</dt><dd>Up to <b>{tun.get('max_parallel_workers')}</b> parallel workers</dd>
      <dt>Self-Evolve</dt><dd>Weekly (every {evo.get('interval_days')}d) + on HW upgrade · Latest: <b>{E(str(evo.get('latest_version')))}</b> · Next: {E(str(evo.get('next_due')))}</dd>
      <dt>ML Stack</dt><dd>{fw_pills}</dd>
    </dl>
  </div>
</div>

<h2>AI Models &amp; Current Roles ({s['online_count']} Online · {s['paused_count']} Paused · {s['offline_count']} Offline)</h2>
<table>
  <thead><tr><th>Status</th><th>Member</th><th>Model / Provider</th><th>Current Seat</th><th>Team Role</th><th class="num">Reliability</th></tr></thead>
  <tbody>{''.join(model_rows)}</tbody>
</table>

<h2>Recent Sessions</h2>
<ul>{sess_items}</ul>
{consensus_block}
</body></html>"""


def serve(home: Path, host: str = "127.0.0.1", port: int = 8774, *, probe_live: bool = False) -> None:
    """Serve the live dtv9 dashboard over HTTP (read-only)."""
    home = Path(home)

    class Handler(BaseHTTPRequestHandler):
        def _send(self, code: int, content_type: str, body: str) -> None:
            raw = body.encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:  # noqa: N802
            if self.path == "/health":
                self._send(200, "application/json", json.dumps({"ok": True}))
                return
            data = collect_dashboard_data(home, probe_live=probe_live, include_v1_sessions=True)
            if self.path.startswith("/api/dashboard"):
                self._send(200, "application/json", json.dumps(data, indent=1))
            else:
                self._send(200, "text/html; charset=utf-8", render_html(data))

        def log_message(self, fmt: str, *args) -> None:  # quiet stdlib server logs
            pass

    srv = ThreadingHTTPServer((host, int(port)), Handler)
    print(f"dtv9 dashboard listening on http://{host}:{port}/  (Ctrl-C to stop)", flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


def dashboard_main(argv: list[str]) -> int:
    """`dtv9 dashboard [text|html|json|serve] [--home DIR] [--port 8774] [--out FILE] [--probe]`."""
    import argparse

    ap = argparse.ArgumentParser(prog="dtv9 dashboard",
                                 description="show or serve the dtv9 hardware + online/offline models dashboard")
    ap.add_argument("action", nargs="?", choices=("text", "html", "json", "serve"), default="text")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8774)
    ap.add_argument("--out", metavar="FILE", help="write rendered HTML/JSON/text output to FILE")
    ap.add_argument("--probe", action="store_true", help="run live agy auth check (slower on Starlink)")
    args = ap.parse_args(argv)
    home = home_dir(args.home)

    if args.action == "serve":
        serve(home, host=args.host, port=args.port, probe_live=args.probe)
        return 0

    data = collect_dashboard_data(home, probe_live=args.probe, include_v1_sessions=True)
    if args.action == "json":
        out = json.dumps(data, indent=2)
    elif args.action == "html":
        out = render_html(data)
    else:
        out = render_text(data)

    if args.out:
        p = Path(args.out).expanduser()
        atomic_write(p, out)
        print(f"Wrote dtv9 dashboard ({args.action}) to {p}")
    else:
        print(out)
    return 0
