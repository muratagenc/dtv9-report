# Numbers and evidence (dtv9 step 2: #i32 + #i6)

The code is the source of truth: `dtv9/numbers.py` (`UNITS`, `SCALES`, `EXEMPT`, `PLACEHOLDERS`) and
`dtv9/resolve.py`. This page is the prose copy. `tests/test_evidence_step2.py` checks that every exemption key
listed in the code also appears here.

## What `verified` means

A claim is `verified` only when code found **the claimed value** at its evidence atom:

| atom | checked by code | otherwise |
|---|---|---|
| `path:line[-line]` | file inside the project, lines exist, range <= 20 lines, value on those lines | OPEN with reason; value within +-3 lines -> OPEN "off-by-one?" hint |
| URL | page fetched **in this run** by `FetchStore` (time + sha256 stored), value AND the claim's date on the page | OPEN: not fetched / timeout / HTTP 401-403 (paywall) / JS-only / PDF / private host / no date |
| command | output stored by the runner (`room.test`, `room.pretest`) in this run; a backticked command name selects that command's output | OPEN: member-pasted output never counts |

- The value comes only from the claim text, with the `[member]` tag, cites and URLs removed: every quoted string
  (at least 4 characters, matched on token boundaries) and every number must be found. If there is none, the
  claim stays OPEN: "no checkable value".
- Negated claims ("is NOT 30") stay OPEN, because a containment check cannot prove a negation.
- `verified` = "the value is at the cite". It does **not** mean "the claim is true".
- REFUTED becomes `refuted` only if the claimed value is absent and the cited text holds a different value of the
  same kind. Otherwise it becomes `disputed`.

## Unit / rounding normalisation table

| rule | example | result |
|---|---|---|
| both sides state a unit of the same dimension -> compare in base units | `35.5 %` vs `0.355 ratio` | match |
| | `1.2 mV/K` vs `0.0012 V/K` | match |
| | `1000 ms` vs `1 s`; `2 GiB` vs `2048 MiB` | match |
| different dimensions never match | `1.2 mV/K` vs `1.2 V/K` (same dim, 1000x apart) | no match |
| | `120 MB` vs `120 ms` | no match |
| a bare number is never converted | bare `0.355` vs `35.5 %` | no match |
| scale words are numbers | `1e3` == `1000` == `1k` | match |
| decimals: one-way rounding, tolerance = half the claim's last written digit | claim `3.1` vs source `3.14159` | match |
| | claim `3.14159` vs source `3.1` | no match |
| integers are exact | claim `33` vs `33.1`; `12` vs `120`; `3` vs `13` | no match |
| `GB` (10^9) is not `GiB` (2^30) | `2 GB` vs `2 GiB` | no match |

Known limit: a unit written away from its number (`k = 1.2  # mV/K`) is not attached to it, so that side
counts as bare and is compared raw.

Units: `%` `percent` `ratio` `fraction` `pp`; `ns` `us` `ms` `s` `sec` `min` `h`; `B` `KB` `kB` `MB` `GB` `KiB` `MiB` `GiB`;
`mV` `V` `kV`; `uV/K` `mV/K` `V/K`; `mA` `A`; `mW` `W` `kW`; `mm` `cm` `m` `km`; `mg` `g` `kg`; `Hz` `kHz` `MHz` `GHz`;
`K`; `USD` `$` `cents`; `EUR` `€`; `count` `tests` `tokens`. A unit not in this list blocks a declared number.

## Declared numbers (release gate)

A target may declare its result and config numbers in `NUMBERS.json`, as a list of records:

```json
{"name": "acc", "value": 35.5, "unit": "%", "source": "bench.txt:1", "date": "2026-12-30",
 "conditions": {"device": "type-A", "temp": "25C"}, "derived_from": "other-name", "exempt": "count_zero",
 "transfer_ok": "why moving it across conditions is valid"}
```

`evolve.write_released` reads that file and `evolve.can_release(numbers=..., open_claims=...)` checks it.
Release is blocked on:
- a missing `source`, `date` or `unit`, or an unknown unit;
- a zero or default placeholder (`0`, `-1`, `999`, `9999`, `99999`, `1e9`, `12345`) without a valid exemption;
- a value moved between unlike conditions: `derived_from` a record whose `conditions` differ (keys and values
  are compared case-insensitively). Allowed only with a written `transfer_ok`;
- a unit mismatch: `derived_from` a record of another dimension, or the value disagrees after conversion;
- an OPEN or DISPUTED claim passed in `open_claims`.

## Zero / constant exemption table

An exemption counts only if its key is listed here AND the record's unit dimension is allowed for that key.

| key | allowed dimensions | example |
|---|---|---|
| `count_zero` | count | 0 failures, 0 skipped tests, 0 refuted claims |
| `free_tier_cost` | money_usd, money_eur | cost 0 USD on a free plan (put the plan in `conditions`) |
| `physical_constant` | voltage/temp, temperature_abs, length, mass, frequency, time, ratio | k/e = 0.08617 mV/K |
| `baseline_zero` | ratio, ratio_pp, time | a delta measured against itself, a defined origin |

Without an exemption, `0 USD` or `0 ms` blocks the release (an unexplained zero cost or time is the classic
placeholder). `count_zero` on a `W` record also blocks, because the exemption does not cover that unit.

## Not covered (stated, not hidden)

- Step 3 (#i44) binds **declared schema fields** of result/config JSON to verified ledger ids (`docs/ARTIFACTS.md`).
  It does not scan free-text prose. Step 2 checks fact-check lines and declared records.
- PDFs are never read (there is no standard-library extractor). They stay OPEN.
- Seeded faults were written alongside the matcher, so "100% caught" on them shows **coverage of the listed
  classes**, not a real-world catch rate (see the fixtures in `tests/fixtures/evidence/`).
