#!/usr/bin/env bash
# b2 live cache probe (design2 §1a). NOT run by tests or by the team build: Claude Code runs it by hand later.
# Two identical `claude -p --output-format json --tools ""` calls; prints only the usage fields, num_turns,
# promptCacheRequested (if present) and whether call 2's cache_read_input_tokens rose. Never prints env or keys.
set -euo pipefail
out_dir="${1:-$(mktemp -d /tmp/dtv9-cache-probe.XXXXXX)}"
chmod 700 "$out_dir"
prompt="Cache probe $(date +%Y%m%d). Reply with the single word OK. $(printf 'padding line for a cacheable prefix. %.0s' {1..300})"
for i in 1 2; do
  printf '%s' "$prompt" | claude -p --output-format json --tools "" > "$out_dir/call$i.json"
done
python3 - "$out_dir" <<'PY'
import json, sys, pathlib
d = pathlib.Path(sys.argv[1]); keys = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens",
                                       "output_tokens")
rows = []
for i in (1, 2):
    env = json.loads((d / f"call{i}.json").read_text())
    u = env.get("usage") or {}
    row = {k: u.get(k) for k in keys}
    row.update(num_turns=env.get("num_turns"), is_error=env.get("is_error"),
               promptCacheRequested=env.get("promptCacheRequested", "(absent)"))
    rows.append(row); print(f"call {i}: {json.dumps(row)}")
a, b = rows[0]["cache_read_input_tokens"] or 0, rows[1]["cache_read_input_tokens"] or 0
print(f"cache_read rose on call 2: {b > a} ({a} -> {b})")
PY
