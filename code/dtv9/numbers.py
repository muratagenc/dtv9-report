"""dtv9 step 2 (#i6): numbers with provenance. Standard library only, generic (no member/vendor logic).

Two jobs:
1. Parse and compare quantities (`parse_quantities`, `value_in_text`). Decimal arithmetic; a claim matches a
   source when they agree to within half of the claim's last written digit (one-way rounding: a claim of 3.1
   matches a source 3.14159; a claim of 3.14159 does NOT match a source 3.1). Unit conversion happens only when
   BOTH sides state a unit of the same dimension (1.2 mV/K == 0.0012 V/K; 35.5 % == 0.355 ratio). A bare number
   is never converted (a bare 0.355 does not match 35.5 %).
2. Gate declared number records (`check_records`): each record is a dict
   {name, value, unit, source, date, conditions: {tag: value}, derived_from?: name, exempt?: key, transfer_ok?: why}.
   Release is blocked on: missing source/date/unit, unexplained zero or placeholder, a value moved between unlike
   conditions (derived_from a record with different conditions or scope), a unit mismatch (derived value whose
   unit dimension differs, or whose value does not match after conversion).
The tables below are the single source of truth; docs/NUMBERS.md is the prose copy.
Shared-library candidate (house rule 2): the parsing / normalisation / matching half is not dtv9-specific.
"""
from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

# unit -> (dimension, factor to the dimension's base unit). Case-sensitive on purpose (mV vs MV).
UNITS: dict[str, tuple[str, Decimal]] = {
    "%": ("ratio", Decimal("0.01")), "percent": ("ratio", Decimal("0.01")), "ratio": ("ratio", Decimal(1)),
    "fraction": ("ratio", Decimal(1)), "pp": ("ratio_pp", Decimal(1)),
    "ns": ("time", Decimal("1e-9")), "us": ("time", Decimal("1e-6")), "µs": ("time", Decimal("1e-6")),
    "ms": ("time", Decimal("0.001")), "s": ("time", Decimal(1)), "sec": ("time", Decimal(1)),
    "min": ("time", Decimal(60)), "h": ("time", Decimal(3600)),
    "B": ("bytes", Decimal(1)), "KB": ("bytes", Decimal(1000)), "kB": ("bytes", Decimal(1000)),
    "MB": ("bytes", Decimal(10) ** 6), "GB": ("bytes", Decimal(10) ** 9),
    "KiB": ("bytes", Decimal(1024)), "MiB": ("bytes", Decimal(1024) ** 2), "GiB": ("bytes", Decimal(1024) ** 3),
    "mV": ("voltage", Decimal("0.001")), "V": ("voltage", Decimal(1)), "kV": ("voltage", Decimal(1000)),
    "mV/K": ("voltage/temp", Decimal("0.001")), "V/K": ("voltage/temp", Decimal(1)),
    "uV/K": ("voltage/temp", Decimal("1e-6")), "µV/K": ("voltage/temp", Decimal("1e-6")),
    "mA": ("current", Decimal("0.001")), "A": ("current", Decimal(1)),
    "mW": ("power", Decimal("0.001")), "W": ("power", Decimal(1)), "kW": ("power", Decimal(1000)),
    "mm": ("length", Decimal("0.001")), "cm": ("length", Decimal("0.01")), "m": ("length", Decimal(1)),
    "km": ("length", Decimal(1000)),
    "g": ("mass", Decimal(1)), "kg": ("mass", Decimal(1000)), "mg": ("mass", Decimal("0.001")),
    "Hz": ("frequency", Decimal(1)), "kHz": ("frequency", Decimal(1000)), "MHz": ("frequency", Decimal(10) ** 6),
    "GHz": ("frequency", Decimal(10) ** 9),
    "K": ("temperature_abs", Decimal(1)),
    "USD": ("money_usd", Decimal(1)), "$": ("money_usd", Decimal(1)), "cents": ("money_usd", Decimal("0.01")),
    "EUR": ("money_eur", Decimal(1)), "€": ("money_eur", Decimal(1)),
    "count": ("count", Decimal(1)), "tests": ("count", Decimal(1)), "tokens": ("count", Decimal(1)),
}
# Scale words that ARE plain numbers (1e3 == 1000 == 1k): applied to the number itself, not a unit.
SCALES = {"k": Decimal(1000), "M": Decimal(10) ** 6}

# Zero / constant exemptions: (dimension or unit, exempt key) pairs that may legitimately be 0 or fixed.
# A record is exempt only if its `exempt` field names a key here AND its unit's dimension is listed for it.
EXEMPT: dict[str, set[str]] = {
    "count_zero": {"count"},                      # e.g. 0 failures, 0 skipped tests, 0 refuted claims
    "free_tier_cost": {"money_usd", "money_eur"}, # a cost that is 0 because the plan is free (state the plan)
    "physical_constant": {"voltage/temp", "temperature_abs", "length", "mass", "frequency", "time", "ratio"},
    "baseline_zero": {"ratio", "ratio_pp", "time"},   # a delta against itself, a defined origin
}
# Values that look like placeholders when they show up without an exemption.
PLACEHOLDERS = {Decimal(0), Decimal(-1), Decimal(999), Decimal(9999), Decimal(99999), Decimal("1e9"),
                Decimal(12345)}

_NUM = re.compile(r"(?<![\w.])([-+]?\d+(?:,\d{3})*(?:\.\d+)?(?:[eE][-+]?\d+)?)(?![\d])"
                  r"(?:\s?(k|M)(?![A-Za-z]))?")
_UNIT_AFTER = re.compile(r"\s?(%|[A-Za-zµ$€]+(?:/[A-Za-z]+)?)")
_CURRENCY_BEFORE = re.compile(r"([$€])\s?$")


def to_decimal(x) -> Decimal | None:
    try:
        return Decimal(str(x).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return None


def unit_info(unit: str | None) -> tuple[str, Decimal] | None:
    if not unit:
        return None
    return UNITS.get(unit.strip())


def half_ulp(written: str) -> Decimal:
    """Half of the last written digit of a decimal as written: '3.1' -> 0.05, '1.20e3' -> 5.
    Plain integers ('120', '33') are exact (tolerance 0): a claim of 33 does not match 33.1."""
    d = to_decimal(written)
    if d is None or re.fullmatch(r"[-+]?\d+", str(written).strip()):
        return Decimal(0)
    return Decimal(5) * Decimal(10) ** (d.as_tuple().exponent - 1)


def parse_quantities(text: str) -> list[dict]:
    """Every number in `text` as {written, value, unit, base, dim, tol}. Unknown trailing words are not units."""
    out = []
    for m in _NUM.finditer(text or ""):
        written, scale = m.group(1), m.group(2)
        v = to_decimal(written)
        if v is None:
            continue
        tol = half_ulp(written.replace(",", ""))
        if scale:
            v, tol = v * SCALES[scale], tol * SCALES[scale]
        unit = None
        um = _UNIT_AFTER.match(text, m.end())
        if um and um.group(1) in UNITS:
            unit = um.group(1)
        else:
            cm = _CURRENCY_BEFORE.search(text[:m.start()])
            if cm:
                unit = cm.group(1)
        ui = unit_info(unit)
        out.append({"written": written, "value": v, "unit": unit, "dim": ui[0] if ui else None,
                    "base": v * ui[1] if ui else None, "tol": tol, "tol_base": tol * ui[1] if ui else None})
    return out


def matches(claim: dict, source: dict) -> bool:
    """One-way rounding match. Both units stated -> same dimension required, compare in base units.
    Otherwise (one or both bare) -> compare the raw numbers, never convert (a bare 0.355 is not 35.5 %).
    Known limit: a unit written away from the number (`k = 1.2  # mV/K`) is not attached, so that side is bare."""
    cu, su = claim.get("dim"), source.get("dim")
    if cu and su:
        if cu != su:
            return False
        return abs(claim["base"] - source["base"]) <= claim["tol_base"]
    return abs(claim["value"] - source["value"]) <= claim["tol"]


def value_in_text(claim: dict, text: str) -> bool:
    return any(matches(claim, s) for s in parse_quantities(text))


def same_unit_kind_different_value(claim: dict, text: str) -> bool:
    """For REFUTED: the text holds a number of the same dimension (or both bare) that does NOT match."""
    found = parse_quantities(text)
    if any(matches(claim, s) for s in found):
        return False
    return any((s.get("dim") == claim.get("dim")) for s in found)


# ------------------------------------------------------------------ declared number records (#i6 gate)
def _norm_conditions(r: dict) -> dict:
    c = r.get("conditions") or {}
    return {str(k).strip().lower(): str(v).strip().lower() for k, v in c.items()}


def check_record(r: dict, by_name: dict[str, dict] | None = None) -> list[str]:
    """Problems with one declared number (empty list = OK)."""
    name = r.get("name") or "?"
    why = []
    for f in ("source", "date", "unit"):
        if not str(r.get(f) or "").strip():
            why.append(f"{name}: missing {f}")
    v = to_decimal(r.get("value"))
    if v is None:
        why.append(f"{name}: value {r.get('value')!r} is not a number")
        return why
    ui = unit_info(r.get("unit"))
    if r.get("unit") and ui is None:
        why.append(f"{name}: unknown unit {r.get('unit')!r} (add it to numbers.UNITS)")
    if v in PLACEHOLDERS:
        ex = r.get("exempt")
        if not ex:
            why.append(f"{name}: value {v} looks like a zero/default placeholder and has no exemption")
        elif ex not in EXEMPT:
            why.append(f"{name}: unknown exemption {ex!r}")
        elif ui is None or ui[0] not in EXEMPT[ex]:
            why.append(f"{name}: exemption {ex!r} does not cover unit {r.get('unit')!r}")
    parent_name = r.get("derived_from")
    if parent_name:
        p = (by_name or {}).get(parent_name)
        if p is None:
            why.append(f"{name}: derived_from {parent_name!r} is not a declared number")
        else:
            pc, rc = _norm_conditions(p), _norm_conditions(r)
            if pc != rc and not str(r.get("transfer_ok") or "").strip():
                diff = sorted(k for k in set(pc) | set(rc) if pc.get(k) != rc.get(k))
                why.append(f"{name}: value moved from {parent_name!r} under different conditions "
                           f"({', '.join(f'{k}: {pc.get(k)!r} -> {rc.get(k)!r}' for k in diff)}) without transfer_ok")
            pu = unit_info(p.get("unit"))
            if ui and pu:
                if ui[0] != pu[0]:
                    why.append(f"{name}: unit {r.get('unit')!r} ({ui[0]}) does not match {parent_name!r} unit "
                               f"{p.get('unit')!r} ({pu[0]})")
                else:
                    pv = to_decimal(p.get("value"))
                    if pv is not None and "scale" not in r:
                        tol = half_ulp(str(r.get("value"))) * ui[1]
                        if abs(v * ui[1] - pv * pu[1]) > tol:
                            why.append(f"{name}: {r.get('value')} {r.get('unit')} != {p.get('value')} "
                                       f"{p.get('unit')} after unit conversion (unit mismatch)")
    return why


def check_records(records: list[dict]) -> tuple[bool, list[str]]:
    by_name = {r.get("name"): r for r in records if isinstance(r, dict) and r.get("name")}
    why: list[str] = []
    for r in records:
        if not isinstance(r, dict):
            why.append(f"not a number record: {r!r}"[:120])
            continue
        why += check_record(r, by_name)
    return not why, why
