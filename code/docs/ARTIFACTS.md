# Artifact-to-ledger check (dtv9 step 3: #i44)

The code is the source of truth: `dtv9/artifacts.py`. This page is the prose copy.

## What the check proves

A declared numeric field **passes** only when all of these hold:

1. The artifact JSON has the field, and the value is a finite JSON number (not a bool, string, NaN, or Infinity).
2. The field binds to a team-memory ledger id (`dtv9/memory.py`) by an explicit foreign key (`ledger` / `bind` path, or a sibling `<name>_ledger`).
3. That row is `verified`, unmasked, still live (`_live`: cited file hash unchanged), and carries resolver evidence (`path`+`file_sha`, a URL, or a command `how`). A hand-inserted `verified` row fails.
4. The claim text contains the artifact value. Zero is matched exactly (`0.0` does not match `0.04`; `numbers.half_ulp("0.0")` is 0.05, so the step-2 rounding rule is not used for zero).
5. The cited span states a unit of the same dimension as the schema unit (`numbers.UNITS`; optional `unit_aliases` in the schema). The claim text is used for unit/scope only when the cited span is empty (command or URL cite, or the file cannot be read); that fallback is marked `scope self-declared`. A readable span is never overridden by the claim text.
6. Every schema `conditions` value appears in the cited span as a whole token (`invented-cell-a` does not match `invented-cell-ab`). A missing `conditions` key on the schema fails closed.
7. A zero or placeholder (`numbers.PLACEHOLDERS`) has a `numbers.EXEMPT` key whose dimension matches the unit, **and** a verified bind.

A pass means **bound to a verified id**. It does **not** mean the claim is true.

## Allow-list

Only a field marked `structural: year|port|index|count` skips the ledger bind, and then only after a range check (defaults: year 1900–2100, port 1–65535, index/count ≥ 0; schema may set `min`/`max`). Names containing "year", "count", or "index" are not exempt.

## Opt-in and fail-closed

No `ARTIFACTS.json` → no check (same as `NUMBERS.json`). A malformed schema, a missing declared artifact, or a missing ledger is a failure. Undeclared numeric leaves are not scanned (schema fields only, PLAN-dtv9.md).

## Gate

`evolve.can_release` / `write_released` / `verify_release` run the check after step 2. After a build, the room logs each failing field. A failed check sets exit 1.

## Fixtures

`tests/fixtures/artifacts/`: invented solar v1 (zero cost, no bind), solar v2 (unsourced parameter; transfer from another device type), plus cloud cost, lab protocol, sensor calibration, and a 0.355 ratio == 35.5 % clean case. Each dirty folder has `expect.json` naming the field and a reason substring. Extra negative tests cover a claim-text device-type override, a near-miss scope name, five unrelated verified binds, and five forged `verified` rows. The same author wrote the checker and the seeded faults, so 100% caught is coverage of those classes, not a real-world catch rate. Unseen schemas written by a non-builder are still outstanding.
