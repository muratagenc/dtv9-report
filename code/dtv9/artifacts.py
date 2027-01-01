"""dtv9 step 3 (#i44): declared artifact fields must bind to a verified team-memory claim.

Schema fields only (PLAN-dtv9.md). A JSON schema names which numeric fields of a result/config file
must be evidenced. Each such field binds by an explicit ledger id (foreign key), not by "some verified
claim contains this number" — that would let a verified `0 tests skipped` launder a `0 USD` cost.

A pass means: the field is bound to a live, unmasked, resolver-backed `verified` claim whose text and
cited span carry the value, with matching unit and required conditions. It does **not** mean the claim
is true (`verified` = the value was found at the cite; see docs/NUMBERS.md).

Fail closed on: unbound value, OPEN/unverified/expired/forged claim, unit or scope mismatch, missing
unit or scope, unexplained zero/placeholder, missing declared artifact, malformed schema.
Allow-list is per field path with `structural: year|port|index|count` and a range — never by name.

Opt-in: no ARTIFACTS.json -> no check (same as NUMBERS.json). Standard library only. Generic.
Shared-library candidate later: the JSON path walker. The ledger bind stays in dtv9.
"""
from __future__ import annotations

import json
import math
import re
from decimal import Decimal
from pathlib import Path

from . import numbers
from .memory import MemoryStore, resolve_path_line

SCHEMA_FILE = "ARTIFACTS.json"
STRUCTURAL = {
    "year": (1900, 2100),
    "port": (1, 65535),
    "index": (0, None),
    "count": (0, None),
}
_TOKEN = re.compile(r"[A-Za-z_][\w]*|\[\d+\]|\[\*\]")
_SCOPE_TOK = re.compile(r"[A-Za-z0-9]+(?:[._/+-][A-Za-z0-9]+)*")
_HOWS_OK = ("value found at ", "value found in ", "value and date found in page ")


def load_json(path: Path):
    """Load JSON keeping written decimal digits (0.0 stays 0.0, not a binary float)."""
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


def _fail(field: str, reason: str) -> dict:
    return {"field": field, "reason": reason}


def _norm_unit(unit: str | None, aliases: dict) -> str | None:
    if not unit:
        return None
    u = str(unit).strip()
    if u in numbers.UNITS:
        return u
    mapped = aliases.get(u) or aliases.get(u.lower())
    if mapped and mapped in numbers.UNITS:
        return mapped
    hits = [k for k in numbers.UNITS if k.lower() == u.lower()]
    return hits[0] if len(hits) == 1 else u


def _walk(obj, path: str) -> list[tuple[str, object]]:
    """Resolve a dotted path with optional [i] / [*]. Returns [(concrete_path, value), ...]."""
    raw = (path or "").strip()
    tokens = _TOKEN.findall(raw)
    rebuilt = ""
    for t in tokens:
        rebuilt += t if t.startswith("[") or not rebuilt else f".{t}"
    if not tokens or rebuilt != raw:
        return []
    cur: list[tuple[str, object]] = [("", obj)]
    for tok in tokens:
        nxt: list[tuple[str, object]] = []
        for prefix, node in cur:
            if tok.startswith("["):
                idx = tok[1:-1]
                label = f"{prefix}{tok}" if prefix else tok
                if not isinstance(node, list):
                    nxt.append((label, _MISSING))
                elif idx == "*":
                    if not node:
                        nxt.append((f"{prefix}[*]" if prefix else "[*]", _EMPTY))
                    else:
                        for i, item in enumerate(node):
                            nxt.append((f"{prefix}[{i}]" if prefix else f"[{i}]", item))
                else:
                    i = int(idx)
                    if i < 0 or i >= len(node):
                        nxt.append((label, _MISSING))
                    else:
                        nxt.append((label, node[i]))
            else:
                label = f"{prefix}.{tok}" if prefix else tok
                if not isinstance(node, dict) or tok not in node:
                    nxt.append((label, _MISSING))
                else:
                    nxt.append((label, node[tok]))
        cur = nxt
    return cur


class _Missing:
    pass


class _Empty:
    pass


_MISSING, _EMPTY = _Missing(), _Empty()


def _as_number(value) -> tuple[Decimal | None, str | None]:
    if isinstance(value, bool) or value is None:
        return None, f"value {value!r} is not a JSON number"
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None, f"value {value} is not finite"
        return value, None
    if isinstance(value, int):
        return Decimal(value), None
    if isinstance(value, float):
        if not math.isfinite(value):
            return None, f"value {value} is not finite"
        return Decimal(str(value)), None
    return None, f"value {value!r} is not a JSON number"


def _ledger_id(artifact, field: dict, concrete: str):
    bind = field.get("ledger") or field.get("bind")
    if bind:
        found = _walk(artifact, bind if "[*]" not in str(bind) else _star_to_index(bind, concrete))
        if not found or found[0][1] is _MISSING:
            return None
        return found[0][1]
    # sibling: last name + _ledger, on the same parent object
    parent_path, _, leaf = concrete.rpartition(".")
    if not leaf:
        leaf = concrete
        parent_path = ""
    leaf = re.sub(r"\[\d+\]$", "", leaf)
    sib = f"{parent_path}.{leaf}_ledger" if parent_path else f"{leaf}_ledger"
    found = _walk(artifact, sib)
    if found and found[0][1] is not _MISSING:
        return found[0][1]
    return None


def _star_to_index(bind: str, concrete: str) -> str:
    ids = re.findall(r"\[(\d+)\]", concrete)
    out, i = bind, 0
    while "[*]" in out and i < len(ids):
        out = out.replace("[*]", f"[{ids[i]}]", 1)
        i += 1
    return out


def _cited_span(project: Path, row: dict) -> str:
    cite = row.get("cite") or row.get("text") or ""
    ok, _, path = resolve_path_line(project, cite)
    if ok and path is not None:
        from .memory import _PATH_LINE
        m = _PATH_LINE.search(cite)
        if m:
            a = int(m.group(2))
            b = int(m.group(3) or a)
            try:
                lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                return ""
            return "\n".join(lines[a - 1:b])
    return ""


def _resolver_backed(row: dict) -> bool:
    how = str(row.get("how") or "")
    if row.get("path") and row.get("file_sha"):
        return True
    if row.get("is_url"):
        return True
    return any(how.startswith(p) for p in _HOWS_OK)


def _quantity(value: Decimal, unit: str | None) -> dict:
    written = format(value, "f")
    text = written + (f" {unit}" if unit else "")
    qs = numbers.parse_quantities(text)
    if qs:
        return qs[0]
    ui = numbers.unit_info(unit)
    return {"written": written, "value": value, "unit": unit, "dim": ui[0] if ui else None,
            "base": value * ui[1] if ui else None, "tol": numbers.half_ulp(written),
            "tol_base": (numbers.half_ulp(written) * ui[1]) if ui else None}


def _value_matches(artifact_q: dict, text: str, *, exact_zero: bool) -> bool:
    found = numbers.parse_quantities(text)
    if exact_zero:
        for s in found:
            if artifact_q.get("dim") and s.get("dim") and artifact_q["dim"] != s["dim"]:
                continue
            raw = s["base"] if artifact_q.get("dim") and s.get("dim") else s["value"]
            want = artifact_q["base"] if artifact_q.get("dim") and s.get("dim") else artifact_q["value"]
            if raw == 0 and want == 0:
                return True
        return False
    return any(numbers.matches(artifact_q, s) for s in found)


def _unit_ok(schema_unit: str, text: str, value: Decimal) -> tuple[bool, str]:
    ui = numbers.unit_info(schema_unit)
    if ui is None:
        return False, f"unknown unit {schema_unit!r}"
    q = _quantity(value, schema_unit)
    compatible = []
    for s in numbers.parse_quantities(text):
        if value == 0 and s.get("value") == 0:
            compatible.append(s)
        elif numbers.matches(q, s):
            compatible.append(s)
    if not compatible:
        return False, f"value {value} not found with unit {schema_unit}"
    stated = [s for s in compatible if s.get("unit")]
    if not stated:
        return False, f"unit missing at cite (schema requires {schema_unit})"
    if not any(s.get("dim") == ui[0] for s in stated):
        return False, f"unit mismatch: schema {schema_unit} vs cite {stated[0].get('unit')}"
    return True, ""


def _scope_tokens(text: str) -> set[str]:
    return {t.lower() for t in _SCOPE_TOK.findall(text or "")}


def _scope_ok(conditions: dict, text: str) -> tuple[bool, str]:
    if not conditions:
        return True, ""
    if not (text or "").strip():
        return False, "scope missing: cited span unavailable"
    tokens = _scope_tokens(text)
    missing, mismatch = [], []
    for k, v in conditions.items():
        key, val = str(k).strip().lower(), str(v).strip().lower()
        if not val:
            missing.append(key)
            continue
        # Whole tokens only: `invented-cell-a` must not match `invented-cell-ab`.
        if val not in tokens:
            if key and key in tokens:
                mismatch.append(f"{key}={v}")
            else:
                missing.append(f"{key}={v}")
    if mismatch:
        return False, "scope mismatch: " + ", ".join(mismatch)
    if missing:
        return False, "scope missing: " + ", ".join(missing)
    return True, ""


def _structural_ok(field: dict, value: Decimal, concrete: str) -> list[dict]:
    kind = field.get("structural")
    if kind not in STRUCTURAL:
        return [_fail(concrete, f"unknown structural kind {kind!r}")]
    lo, hi = STRUCTURAL[kind]
    if "min" in field:
        lo = field["min"]
    if "max" in field:
        hi = field["max"]
    if value != value.to_integral_value():
        return [_fail(concrete, f"structural {kind} must be an integer")]
    n = int(value)
    if lo is not None and n < int(lo):
        return [_fail(concrete, f"structural {kind} {n} < min {lo}")]
    if hi is not None and n > int(hi):
        return [_fail(concrete, f"structural {kind} {n} > max {hi}")]
    return []


def check_field(artifact, field: dict, concrete: str, value, *, store: MemoryStore | None,
                project: Path, aliases: dict) -> list[dict]:
    why: list[dict] = []
    if value is _EMPTY:
        return [_fail(concrete, "empty array where values are required")]
    if value is _MISSING:
        return [_fail(concrete, "declared field missing from artifact")]
    num, err = _as_number(value)
    if err:
        return [_fail(concrete, err)]
    if field.get("structural"):
        return _structural_ok(field, num, concrete)

    unit = _norm_unit(field.get("unit"), aliases)
    if not unit:
        why.append(_fail(concrete, "unit missing: schema must declare a unit (fail closed)"))
    elif numbers.unit_info(unit) is None:
        why.append(_fail(concrete, f"unknown unit {unit!r}"))

    conditions = field.get("conditions") if isinstance(field.get("conditions"), dict) else None
    if conditions is None and field.get("scope_optional") is not True:
        why.append(_fail(concrete, "scope missing: schema must declare conditions (fail closed)"))
        conditions = {}

    rid = _ledger_id(artifact, field, concrete)
    if rid is None or rid == "":
        why.append(_fail(concrete, "unbound value: no ledger id"))
        _placeholder(field, num, unit, concrete, why)
        return why
    if store is None:
        why.append(_fail(concrete, "ledger missing"))
        return why
    row = store.lookup(rid)
    if row is None:
        why.append(_fail(concrete, f"ledger id {rid!r} not found"))
        return why
    if row.get("masked"):
        why.append(_fail(concrete, f"ledger id {rid} is masked"))
    if not row.get("live"):
        why.append(_fail(concrete, f"ledger id {rid} is not live (cited file changed or claim expired)"))
    status = str(row.get("status") or "").lower()
    if status != "verified":
        why.append(_fail(concrete, f"bound to {status or 'unknown'} claim #{rid}, not verified"))
    if status == "verified" and not _resolver_backed(row):
        why.append(_fail(concrete, f"ledger id {rid} is verified without resolver evidence (forged or hand-inserted)"))

    claim_text = row.get("text") or ""
    span = _cited_span(project, row)
    span_empty = not (span or "").strip()
    # Unit and scope come from the cited span. Fall back to the claim text only when
    # there is no span (command/URL cite, or the file could not be read). A member-written
    # claim must not override a readable source line (D1).
    evidence = claim_text if span_empty else span
    exact_zero = num == 0
    q = _quantity(num, unit)
    if not _value_matches(q, claim_text, exact_zero=exact_zero):
        why.append(_fail(concrete, f"claim #{rid} text does not contain value {num} (unrelated or stale bind)"))
    if unit and numbers.unit_info(unit):
        ok, reason = _unit_ok(unit, evidence, num)
        if not ok:
            why.append(_fail(concrete, reason))
    if conditions:
        ok, reason = _scope_ok(conditions, evidence)
        if not ok:
            why.append(_fail(concrete, reason))
        elif span_empty:
            why.append({"field": concrete,
                        "reason": "scope self-declared: cited span unavailable; unit/scope taken from claim text",
                        "warning": True})
    elif span_empty and unit:
        why.append({"field": concrete,
                    "reason": "scope self-declared: cited span unavailable; unit taken from claim text",
                    "warning": True})
    _placeholder(field, num, unit, concrete, why)
    return why


def _placeholder(field: dict, num: Decimal, unit: str | None, concrete: str, why: list[dict]) -> None:
    if num not in numbers.PLACEHOLDERS:
        return
    ex = field.get("exempt")
    ui = numbers.unit_info(unit) if unit else None
    if not ex:
        why.append(_fail(concrete, f"value {num} looks like a zero/default placeholder and has no exemption"))
    elif ex not in numbers.EXEMPT:
        why.append(_fail(concrete, f"unknown exemption {ex!r}"))
    elif ui is None or ui[0] not in numbers.EXEMPT[ex]:
        why.append(_fail(concrete, f"exemption {ex!r} does not cover unit {unit!r}"))


def load_schema(target: Path) -> tuple[dict | None, list[dict]]:
    p = Path(target) / SCHEMA_FILE
    if not p.is_file():
        return None, []
    try:
        data = load_json(p)
    except (OSError, ValueError) as e:
        return None, [_fail(SCHEMA_FILE, f"malformed schema: {e}")]
    if not isinstance(data, dict) or not isinstance(data.get("artifacts"), list):
        return None, [_fail(SCHEMA_FILE, "schema must be an object with an artifacts list")]
    return data, []


def check_artifacts(target: Path, store: MemoryStore | None = None, *,
                    home: Path | None = None) -> tuple[bool, list[dict]]:
    """Check declared artifacts under `target`. (True, []) if there is no ARTIFACTS.json (opt-in)."""
    target = Path(target)
    schema, why = load_schema(target)
    if schema is None:
        return (not why), why
    own_store = False
    if store is None and home is not None:
        try:
            store = MemoryStore(Path(home), target)
            own_store = True
        except OSError as e:
            return False, [_fail("ledger", f"ledger missing: {e}")]
    aliases = schema.get("unit_aliases") or {}
    failures: list[dict] = list(why)
    try:
        for spec in schema["artifacts"]:
            if not isinstance(spec, dict) or not spec.get("file"):
                failures.append(_fail(SCHEMA_FILE, "artifact entry missing file"))
                continue
            rel = spec["file"]
            path = (target / rel).resolve()
            try:
                path.relative_to(target.resolve())
            except ValueError:
                failures.append(_fail(rel, "artifact path escapes the target"))
                continue
            if not path.is_file():
                failures.append(_fail(rel, "declared artifact missing"))
                continue
            try:
                artifact = load_json(path)
            except (OSError, ValueError) as e:
                failures.append(_fail(rel, f"artifact is not readable JSON: {e}"))
                continue
            fields = spec.get("fields")
            if not isinstance(fields, list) or not fields:
                failures.append(_fail(rel, "schema declares no fields"))
                continue
            for field in fields:
                if not isinstance(field, dict) or not field.get("path"):
                    failures.append(_fail(rel, "field missing path"))
                    continue
                hits = _walk(artifact, field["path"])
                if not hits:
                    failures.append(_fail(f"{rel}:{field['path']}", "path did not resolve"))
                    continue
                for concrete, value in hits:
                    label = f"{rel}:{concrete}"
                    failures.extend(check_field(artifact, field, label, value, store=store,
                                                project=target, aliases=aliases))
    finally:
        if own_store and store is not None:
            store.close()
    real = [f for f in failures if not f.get("warning")]
    return not real, failures


def format_failures(failures: list[dict]) -> str:
    real = [f for f in failures if not f.get("warning")]
    notes = [f for f in failures if f.get("warning")]
    lines = ["Artifact-to-ledger check failed (binding is not truth: a verified id means the value was "
             "found at the cite, not that the claim is correct):"]
    for f in real[:40]:
        lines.append(f"- {f.get('field')}: {f.get('reason')}")
    if len(real) > 40:
        lines.append(f"+{len(real) - 40} more")
    for f in notes[:10]:
        lines.append(f"- note {f.get('field')}: {f.get('reason')}")
    return "\n".join(lines)
