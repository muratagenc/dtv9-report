"""D-5-4 follow-up (Murat 2027-01-01 01:17: "well those prices change over time").

Prices are DATA, not code:
- `<home>/prices.json` = {"rows": [...], "refreshed": "YYYY-MM-DD"}; each row {"match", "in", "cache_read", "out",
  "as_of", "source"}. When absent, the dated defaults in config (`prices_usd_per_mtok`) are used.
- `refresh()` re-reads each row's official `source` page, gives the page text to one cloud member (a tool-free
  call; `reader` is injectable) and asks for the current numbers as JSON. Code then checks them: positive numbers,
  and a change larger than MAX_JUMP x (either way) is NOT applied but reported for a human to confirm (a misread
  page must never silently rewrite costs). Rows that could not be read keep their old values and old as_of.
- `stale_days(row)` lets the cost report say how old a price is; older than STALE_DAYS -> "may be stale".
- Runs weekly (`dtv9 prices refresh`, or the session start when the file is older than STALE_DAYS, if
  cfg price_auto_refresh is on).
"""
from __future__ import annotations

import datetime as dt
import html
import json
import re
import urllib.request
from pathlib import Path
from typing import Callable

STALE_DAYS = 7
MAX_JUMP = 5.0
FIELDS = ("in", "cache_read", "out")


def prices_path(home: Path) -> Path:
    return Path(home) / "prices.json"


def load_table(home: Path | None, cfg: dict) -> list[dict]:
    if home:
        try:
            d = json.loads(prices_path(home).read_text())
            if isinstance(d, dict) and isinstance(d.get("rows"), list) and d["rows"]:
                return d["rows"]
        except (OSError, ValueError):
            pass
    return list(cfg.get("prices_usd_per_mtok") or [])


def stale_days(row: dict, today: dt.date | None = None) -> int | None:
    try:
        d = dt.date.fromisoformat(str(row.get("as_of")))
    except ValueError:
        return None
    return ((today or dt.date.today()) - d).days


def page_text(url: str, timeout: float = 30.0, limit: int = 60000) -> str:
    req = urllib.request.Request(url.split(" ")[0], headers={"User-Agent": "dtv9-pricing"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read().decode("utf-8", "replace")
    raw = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", raw)
    txt = html.unescape(re.sub(r"(?s)<[^>]+>", " ", raw))
    return re.sub(r"\s+", " ", txt)[:limit]


def _ask_prompt(rows: list[dict], text: str) -> str:
    want = ", ".join(r["match"] for r in rows)
    return ("Do NOT use any tools. Below is the text of an official AI model pricing page. For each model id in "
            f"[{want}] give the CURRENT standard price in USD per 1 million tokens for input, cached input and "
            "output, for the default/standard tier (short prompts; peak rate if there are peak/off-peak rates). "
            "Use only numbers written on the page; use null when the page does not show one. Reply with ONLY a "
            'JSON object like {"<model id>": {"in": 1.0, "cache_read": 0.1, "out": 5.0}}.\n\n=== PAGE ===\n' + text)


def _parse_json(reply: str) -> dict:
    m = re.search(r"\{.*\}", reply or "", re.S)
    if not m:
        return {}
    try:
        d = json.loads(m.group(0))
    except ValueError:
        return {}
    return d if isinstance(d, dict) else {}


def refresh(home: Path, cfg: dict, reader: Callable[[str], str], *, fetch: Callable[[str], str] | None = None,
            today: dt.date | None = None) -> dict:
    """-> {"updated": [...], "unchanged": [...], "held": [(match, field, old, new)], "failed": [(match, why)]}."""
    fetch = fetch or page_text
    today = today or dt.date.today()
    rows = [dict(r) for r in load_table(home, cfg)]
    report = {"updated": [], "unchanged": [], "held": [], "failed": []}
    by_src: dict[str, list[dict]] = {}
    for r in rows:
        src = str(r.get("source") or "").split(" ")[0]
        if src.startswith("http"):
            by_src.setdefault(src, []).append(r)
        else:
            report["failed"].append((r.get("match"), "no source URL"))
    for src, group in by_src.items():
        try:
            got = _parse_json(reader(_ask_prompt(group, fetch(src))))
        except Exception as e:  # noqa: BLE001
            report["failed"] += [(r["match"], f"page/reader failed: {e}") for r in group]
            continue
        for r in group:
            new = got.get(r["match"])
            if not isinstance(new, dict):
                report["failed"].append((r["match"], "not found on page"))
                continue
            changed, held = False, False
            for f in FIELDS:
                v = new.get(f)
                if not isinstance(v, (int, float)) or isinstance(v, bool) or v <= 0:
                    continue
                old = r.get(f)
                if isinstance(old, (int, float)) and old > 0 and not (1 / MAX_JUMP <= v / old <= MAX_JUMP):
                    report["held"].append((r["match"], f, old, v))
                    held = True
                    continue
                if old != v:
                    r[f] = float(v)
                    changed = True
            if not held:
                r["as_of"] = today.isoformat()           # read and checked today (changed or not)
            (report["updated"] if changed else report["unchanged"]).append(r["match"])
    prices_path(home).parent.mkdir(parents=True, exist_ok=True)
    prev = {}
    try:
        prev = json.loads(prices_path(home).read_text())
    except (OSError, ValueError):
        pass
    read_ok = bool(report["updated"] or report["unchanged"])
    # Grok re-review: a refresh that read nothing must not look fresh (needs_refresh stays true)
    stamp = today.isoformat() if read_ok else (prev.get("refreshed") if isinstance(prev, dict) else None)
    prices_path(home).write_text(json.dumps({"rows": rows, "refreshed": stamp}, indent=1))
    return report


def needs_refresh(home: Path | None, today: dt.date | None = None) -> bool:
    if not home:
        return False
    try:
        d = json.loads(prices_path(home).read_text())
        last = dt.date.fromisoformat(str(d.get("refreshed")))
    except (OSError, ValueError):
        return True
    return ((today or dt.date.today()) - last).days >= STALE_DAYS


def default_reader(cfg: dict, member: str | None = None) -> Callable[[str], str]:
    """One tool-free read-only call to a cloud member (cfg price_reader, default the first enabled claude/agy/grok
    CLI member). The page text is in the prompt; the member never browses."""
    from .runner import Runner
    agents = cfg.get("agents") or {}
    name = member or cfg.get("price_reader")
    if not name:
        for n, a in agents.items():
            cmd = (a.get("debate_cmd") or [""])[0] if isinstance(a, dict) else ""
            if a.get("enabled") and a.get("type") == "cli" and Path(str(cmd)).name in ("claude", "agy", "grok"):
                name = n
                break
    if not name:
        raise RuntimeError("no cloud member to read the pricing pages")
    run = Runner(cfg)
    return lambda prompt: run(name, prompt, system="You extract numbers from pages. Tools are not needed.",
                              can_write=False, cwd=Path.home())


def prices_main(home: Path, argv: list[str]) -> int:
    """`dtv9 prices` shows the table with each row's age; `dtv9 prices refresh [--member NAME]` re-reads the pages."""
    from .config import load_config
    cfg, _ = load_config(home)
    if argv[:1] == ["refresh"]:
        member = argv[argv.index("--member") + 1] if "--member" in argv else None
        rep = refresh(home, cfg, default_reader(cfg, member))
        for k in ("updated", "unchanged"):
            print(f"{k}: {', '.join(rep[k]) or '-'}")
        for m, f, old, new in rep["held"]:
            print(f"HELD (change > {MAX_JUMP:g}x, confirm by hand in {prices_path(home)}): {m} {f} {old} -> {new}")
        for m, why in rep["failed"]:
            print(f"failed: {m}: {why} (old price kept)")
        return 1 if rep["held"] or rep["failed"] else 0
    for r in load_table(home, cfg):
        age = stale_days(r)
        flag = " (may be stale)" if age is not None and age >= STALE_DAYS else ""
        print(f"{r['match']:<20} in {r.get('in')} cached {r.get('cache_read')} out {r.get('out')}  "
              f"as_of {r.get('as_of')}{flag}  {r.get('source', '')}")
    return 0
