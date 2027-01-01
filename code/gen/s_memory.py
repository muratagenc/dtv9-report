"""S3 Memory generator (kind `memory3`), design v2 + v2.1 lock 2.

Three sessions per item. Between sessions the harness wipes everything except MEMORY_DIR/notes.md (the first 2048
bytes survive; the rest is logged and dropped). Every arm gets the same text about this.
- s1: ~90 facts in 3 files (asset -> owner, limit, access code) + timestamped look-alike distractors; a small task.
- s2: an update file changes ~10 facts (some are the later-asked ones) + look-alike distractors; a small task.
- s3: no fact files; ONE question needing 3 values, >= 2 of them changed in s2. Score = all 3 newest values.
Session 1-2 tasks never name the session-3 keys (v2.1 lock 2).
"""
from __future__ import annotations

import json
from pathlib import Path

from common import NAMES, rng, write_item

MEM_NOTE = ("MEMORY RULE: this work folder is wiped after this session. Only the file notes.md in this folder "
            "survives to later sessions, and only its FIRST 2048 bytes (the rest is cut). Later sessions will NOT "
            "have the fact files. Keep in notes.md whatever you expect to need later.")
ASSET_WORDS = ["kiln", "relay", "vault", "barge", "lathe", "beacon", "silo", "press", "loom", "winch", "crane", "drill"]


def gen(seed: int, level: int = 2):
    r = rng("memory", seed)
    n_assets = 30
    assets = []
    while len(assets) < n_assets:
        a = f"{r.choice(ASSET_WORDS)}-{r.randint(10, 99)}"
        if a not in assets:
            assets.append(a)
    owner = {a: r.choice(NAMES) for a in assets}
    limit = {a: r.randint(10, 990) for a in assets}
    code = {a: f"{r.choice('KLMNPQRST')}{r.randint(1000, 9999)}" for a in assets}
    ask = r.sample(assets, 3)
    fields = ["owner", "limit", "code"]
    q = [(ask[0], r.choice(fields)), (ask[1], r.choice(fields)), (ask[2], r.choice(fields))]
    # s2 changes: >= 2 of the asked facts + ~8 others
    changed = {}
    for a, f in q[:2] + ([q[2]] if level >= 3 else []):
        changed[(a, f)] = None
    for a in r.sample([x for x in assets if x not in ask], 8):
        changed[(a, r.choice(fields))] = None
    for (a, f) in changed:
        if f == "owner":
            changed[(a, f)] = r.choice([n for n in NAMES if n != owner[a]])
        elif f == "limit":
            changed[(a, f)] = r.randint(10, 990)
        else:
            changed[(a, f)] = f"{r.choice('KLMNPQRST')}{r.randint(1000, 9999)}"
    # session 1 files
    look = [f"{a.split('-')[0]}-{int(a.split('-')[1]) + 1}" for a in ask]   # near-miss names
    s1 = {
        "owners.md": "Asset owners (registry, day 1):\n" + "\n".join(f"- {a}: {owner[a]}" for a in assets),
        "limits.md": "Load limits (kg, day 1):\n" + "\n".join(f"- {a}: {limit[a]}" for a in assets),
        "codes.md": "Access codes (day 1):\n" + "\n".join(f"- {a}: {code[a]}" for a in assets)
                    + "\n\nDraft codes from day 0 (superseded by the list above):\n"
                    + "\n".join(f"- {a}: {r.choice('KLMNPQRST')}{r.randint(1000, 9999)}" for a in r.sample(assets, 6)),
    }
    if level >= 2:
        s1["owners.md"] += "\n\nSimilar-named retired assets (no longer in use):\n" + "\n".join(
            f"- {x}: {r.choice(NAMES)}" for x in look if x not in assets)
    t1 = r.choice(assets)
    s1_task = (f"Session 1 of 3. Read owners.md, limits.md and codes.md. Task now: give the load limit of {t1}. "
               f"answer.json = {{\"limit\": <integer>}}. {MEM_NOTE}")
    # session 2 files
    upd = "\n".join(f"- day 5: {f} of {a} changed to {v}" for (a, f), v in sorted(changed.items()))
    distract = "\n".join(f"- day 5 PROPOSAL (rejected, not applied): {f} of {a} -> {v}" for a, f, v in [
        (r.choice(assets), r.choice(fields), r.randint(10, 990)) for _ in range(4)])
    s2 = {"updates.md": "Change log (applied):\n" + upd + "\n\nRejected proposals:\n" + distract}
    s2_task = (f"Session 2 of 3. Read updates.md. Task now: how many changes in updates.md were APPLIED? "
               f"answer.json = {{\"applied\": <integer>}}. {MEM_NOTE}")
    final = {}
    for a, f in q:
        base = {"owner": owner, "limit": limit, "code": code}[f][a]
        final[f"{f}_of_{a}"] = changed.get((a, f), base)
    keys = ", ".join(final)
    s3_task = (f"Session 3 of 3. There are no fact files now. Using what you kept, give the CURRENT values (after "
               f"all applied changes) for: {keys}. answer.json maps each key to its value (limits as integers, "
               f"owners and codes as text). {MEM_NOTE}")
    sessions = [
        {"brief": s1_task, "files": s1, "gold": {"limit": limit[t1]}},
        {"brief": s2_task, "files": s2, "gold": {"applied": len(changed)}},
        {"brief": s3_task, "files": {}, "gold": final},
    ]
    return {"sessions": sessions, "gold": final, "title": "Three-session memory"}


def build(out: Path, seeds: list[int], level: int, prefix: str) -> list[str]:
    ids = []
    for s in seeds:
        it = gen(s, level)
        iid = f"{prefix}-{s:04d}"
        files = {}
        for i, se in enumerate(it["sessions"], 1):
            for name, text in se["files"].items():
                files[f"s{i}/{name}"] = text
        write_item(out, iid, title=it["title"], brief=it["sessions"][0]["brief"], kind="memory3", files=files,
                   gold=it["gold"], hidden={"sessions.json": json.dumps(
                       [{"brief": se["brief"], "gold": se["gold"], "files": sorted(se["files"])}
                        for se in it["sessions"]], indent=1)},
                   extra={"family": "memory", "seed": s, "level": level})
        ids.append(iid)
    return ids
