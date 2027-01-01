"""D-5-4 (Murat 2027-01-01): "dtv9 must also report how much did a session cost for each cloud model, local model is
free".

Per member of one session (from room.stats, filled by Room._log_call):
- billing: `local` (Ollama on this PC: always $0), `subscription` (a CLI seat such as claude / agy / grok: no extra
  charge per call; the API-equivalent price is shown so sessions can be compared), `api` (pay per token).
- usd: 1) the CLI's own reported cost (claude -p JSON total_cost_usd), labelled "reported"; 2) else tokens x the
  config price table `prices_usd_per_mtok` (entries: {"match": substring of member/model, "in", "out",
  "cache_read", "cache_write", "as_of", "source"}), labelled "estimate (price table as_of ...)"; byte-estimated
  tokens make it "rough"; 3) else None with "price unknown" - never a guessed number.
"""
from __future__ import annotations

from pathlib import Path

SUBSCRIPTION_CMDS = {"claude", "agy", "gemini", "grok", "codex"}


def billing_of(name: str, a: dict) -> str:
    if a.get("api") == "ollama" or a.get("account") == "local" or str(a.get("voice") or "").startswith("local"):
        return "local"
    if a.get("type") == "cli":
        cmd = (a.get("debate_cmd") or a.get("build_cmd") or [name])[0]
        if Path(str(cmd)).name in SUBSCRIPTION_CMDS:
            return "subscription"
    if a.get("type") == "voice":
        return "subscription"
    return "api"


def model_id(a: dict) -> str:
    """The model a member runs: `model`, the `--model X` of its CLI command, or its first API route's model."""
    if a.get("model"):
        return str(a["model"])
    cmd = [str(x) for x in (a.get("debate_cmd") or a.get("build_cmd") or [])]
    for i, x in enumerate(cmd):
        if x == "--model" and i + 1 < len(cmd):
            return cmd[i + 1]
        if x.startswith("--model="):
            return x.split("=", 1)[1]
    for r in a.get("routes") or []:
        if isinstance(r, dict) and r.get("model"):
            return str(r["model"])
    return ""


def _price_for(name: str, a: dict, table) -> dict | None:
    model = model_id(a)
    for p in table or []:
        m = str(p.get("match") or "")
        if m and (m == name or m in model or m in name):
            return p
    return None


def _stale(p: dict) -> str:
    from .pricing import STALE_DAYS, stale_days
    age = stale_days(p)
    return f", {age} days old: may be stale" if age is not None and age >= STALE_DAYS else ""


def member_cost(name: str, a: dict, st: dict, table=None) -> dict:
    bill = billing_of(name, a)
    inp = int(st.get("input_tokens", 0))
    cw = int(st.get("cache_creation_input_tokens", 0))
    cr = int(st.get("cache_read_input_tokens", 0))
    out = int(st.get("output_tokens", 0))
    measured = bool(inp or cw or cr or out)
    est = 0 if measured else (int(st.get("prompt_bytes", 0)) + int(st.get("output_bytes", 0))) // 4
    row = {"member": name, "model": model_id(a) or None, "billing": bill, "calls": int(st.get("calls", 0)), "input_tokens": inp,
           "cache_write_tokens": cw, "cache_read_tokens": cr, "output_tokens": out,
           "est_tokens": est or None, "usd": None, "usd_source": ""}
    if bill == "local":
        row.update(usd=0.0, usd_source="local model (free)")
        return row
    if isinstance(st.get("cost_usd"), (int, float)):
        row.update(usd=round(float(st["cost_usd"]), 4), usd_source="reported by the CLI")
    else:
        p = _price_for(name, a, table)
        if p:
            per = 1_000_000.0
            if measured:
                usd = (inp * float(p.get("in", 0)) + cw * float(p.get("cache_write", p.get("in", 0)))
                       + cr * float(p.get("cache_read", p.get("in", 0))) + out * float(p.get("out", 0))) / per
                src = f"estimate (price as_of {p.get('as_of', '?')}{_stale(p)})"
            else:                                  # bytes/4 split evenly: rough, labelled
                usd = (est / 2 * float(p.get("in", 0)) + est / 2 * float(p.get("out", 0))) / per
                src = f"rough estimate from bytes (price as_of {p.get('as_of', '?')}{_stale(p)})"
            row.update(usd=round(usd, 4), usd_source=src)
        else:
            row["usd_source"] = "price unknown (add it to prices_usd_per_mtok)"
    if bill == "subscription":
        row["usd_source"] += "; covered by subscription (API-equivalent)"
    return row


def session_costs(room) -> dict:
    agents = getattr(room, "agents", {}) or {}
    from .pricing import load_table
    table = load_table(getattr(room, "home", None), getattr(room, "cfg", {}) or {})   # prices.json first (dated)
    rows = [member_cost(n, agents.get(n, {}), st, table)
            for n, st in sorted((getattr(room, "stats", {}) or {}).items())
            if n in agents and int(st.get("calls", 0)) > 0]
    known = [r["usd"] for r in rows if r["usd"] is not None]
    api_usd = sum(r["usd"] for r in rows if r["usd"] is not None and r["billing"] == "api")
    sub_usd = sum(r["usd"] for r in rows if r["usd"] is not None and r["billing"] == "subscription")
    return {"members": rows,
            "total_usd_known": round(sum(known), 4),
            "extra_charge_usd": round(api_usd, 4),          # what was actually billed per token (api members)
            "subscription_api_equivalent_usd": round(sub_usd, 4),   # covered by subscriptions (Grok review #8)
            "unknown_price": [r["member"] for r in rows if r["usd"] is None]}


def format_costs(c: dict) -> str:
    if not c or not c.get("members"):
        return ""
    lines = ["Session cost per member:"]
    for r in c["members"]:
        tok = (f"{r['input_tokens'] + r['cache_write_tokens'] + r['cache_read_tokens']:,} in / {r['output_tokens']:,} out"
               + " (measured)" if r["est_tokens"] is None else f"~{r['est_tokens']:,} tokens (estimated from bytes)")
        usd = "?" if r["usd"] is None else f"${r['usd']:.4f}"
        lines.append(f"  {r['member'] + (' (' + r['model'] + ')' if r.get('model') else ''):<34} {r['billing']:<12} {r['calls']:>3} calls  {tok:<34} {usd:>10}  {r['usd_source']}")
    lines.append(f"  actually billed per token (api) ${c['extra_charge_usd']:.4f}; covered by subscriptions "
                 f"(API-equivalent) ${c.get('subscription_api_equivalent_usd', 0):.4f}; local $0"
                 + (f"; price unknown: {', '.join(c['unknown_price'])}" if c["unknown_price"] else ""))
    return "\n".join(lines)
