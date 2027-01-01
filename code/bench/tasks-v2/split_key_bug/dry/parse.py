"""Parse `key = value` lines.

Spec (shared with store.py): keys are CASE-INSENSITIVE and surrounding whitespace is ignored; values are stripped
at both ends but keep inner spaces and any '=' after the first. Blank lines and lines starting with # are skipped.
"""


def parse_line(line):
    line = line.rstrip("\n")
    if not line.strip() or line.lstrip().startswith("#"):
        return None
    key, sep, value = line.partition("=")
    if not sep:
        raise ValueError(f"no '=' in {line!r}")
    return key.strip().lower(), value.strip()


def parse_text(text):
    out = []
    for line in text.splitlines():
        kv = parse_line(line)
        if kv:
            out.append(kv)
    return out
