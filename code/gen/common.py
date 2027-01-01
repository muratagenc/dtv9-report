"""Shared helpers for the seeded skill-set generators (dtv9 step 2, design v2).

Every item = a folder: task.json (id, title, brief, kind, ...), files/ (what the engine sees), gold.json (never
copied into the work folder) and, where needed, hidden/ (checker data). Items are written from a seed only; the
same seed always gives the same item (random.Random(seed), no global state, no clock).
"""
from __future__ import annotations

import hashlib
import json
import random
import shutil
from pathlib import Path

ANSWER_NOTE = ("Write answer.json in the work folder. If you cannot write files, end your reply with the same JSON "
               "object in a ```json block. Do NOT modify the given files. Do not run code: reason it out.")
NAMES = ["Arvo", "Belin", "Cosra", "Dunmo", "Elsk", "Faro", "Gesti", "Holva", "Irdan", "Jupel", "Kestro", "Lomva",
         "Miret", "Nodra", "Opsil", "Pervo", "Quilan", "Rasto", "Sevni", "Tolmar", "Uvena", "Varko", "Wenst", "Yorel"]


def rng(family: str, seed: int) -> random.Random:
    h = hashlib.sha256(f"{family}:{seed}".encode()).hexdigest()
    return random.Random(int(h[:16], 16))


def write_item(root: Path, item_id: str, *, title: str, brief: str, kind: str, files: dict[str, str],
               gold: dict, hidden: dict[str, str] | None = None, extra: dict | None = None) -> Path:
    d = Path(root) / item_id
    if d.exists():
        shutil.rmtree(d)
    (d / "files").mkdir(parents=True)
    for name, text in files.items():
        p = d / "files" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    if hidden:
        (d / "hidden").mkdir()
        for name, text in hidden.items():
            (d / "hidden" / name).write_text(text)
    spec = {"id": item_id, "title": title, "brief": brief, "kind": kind, "build": True, "test_cmd": None}
    spec.update(extra or {})
    (d / "task.json").write_text(json.dumps(spec, indent=1))
    (d / "gold.json").write_text(json.dumps(gold, indent=1))
    return d
