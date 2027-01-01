"""Simple JSON settings store."""
import json
from pathlib import Path

DEFAULTS = {"retries": 3, "timeout": 30}

def load_settings(path: Path) -> dict:
    p = Path(path)
    if not p.exists():
        return dict(DEFAULTS)
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError):
        p.replace(p.with_name(p.name + ".bad"))
        return dict(DEFAULTS)
