"""Durable session state for --resume: `sessions/<stamp>.state.json` next to `<stamp>.md` (never a .md file, so
hub.py's `*.md` glob and every metrics parser are untouched).

Schema 1 (decisions.md D3-12):
  identity   schema, dtv9_version, stamp, project_realpath, argv_digest, config_digest
             (digests only: never the prompt text, never keys)
  position   phase (round|consensus|build|verify|test|fix|done), round_no, fix_loop_no, steps_done
  room       leader, paused, benched, last_plan (consensus TEXT), last_builder, transcript [{speaker, kind, text, human, blind,
             pin, round, time}]
  b1 (optional keys, still schema 1; old sidecars without them resume as None):
             last_reviewer, last_factcheck {verified, refuted, unchecked, *_count, checker, member_verdicts},
             findings {checked_round, rows[{key, claim, cite, status, raised_by, round, checked_round, seq}]} (b4),
             last_test_output (last 6000 chars), plan (dtv9.plan.Plan.to_dict(); null until b7/b8 fill it)
  options    the one-shot behaviour flags (rounds, consensus, build, verify, verify_strict, max_fix_loops,
             allow_test_edits, test, as_name) - again no prompt text
  guards     md_size, md_head_sha256 (first 4 KB), build_cp (the id checkpoint() really returned),
             file_state_digest (+ file_state_phase_digest at the last phase boundary)
  timing     budget_remaining_s: null (dtv9 has no whole-session time budget; reserved, kept for the schema)
  stats      prompt_bytes / output_bytes per member (Starlink cap accounting)
  result     exit_code, built, tests_ok, verdict, fix_loops_used (set when phase == done)
  updated    ISO time

Write order after every logged entry: the .md is appended + fsynced FIRST (session.py), then this file is saved:
  temp file (0600) + fsync  ->  os.link(current, prev.tmp) + os.replace(prev.tmp, .prev)  ->  os.replace(temp,
  current)  ->  fsync the folder.
A current file exists at EVERY moment (hard-link rotation, claude-code-1's design); load() falls back to .prev
only if current is missing or unreadable.

Rule 2: atomic JSON with a previous generation is generic -> sharedlib candidate (needs Lead's OK).
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
from pathlib import Path

from . import __version__

SCHEMA = 1
PHASES = ("round", "consensus", "build", "verify", "test", "fix", "done")
HEAD_BYTES = 4096


class StateError(RuntimeError):
    """Resume refused (unknown schema, transcript changed by hand, digests differ...)."""


def digest(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def config_digest(cfg: dict) -> str:
    """Digest of the effective normalised config (runtime keys skipped). Keys never live in config, and only a
    hash is stored."""
    # probe_interval / probe_cap are per-run overrides (--probe-*): they must not block --resume
    return digest({k: v for k, v in cfg.items()
                   if not str(k).startswith("_runtime") and k not in ("probe_interval", "probe_cap")})


def file_state_digest(state: dict) -> str:
    return digest(sorted((k, list(v)) for k, v in state.items()))


def md_head_sha(path: Path, size: int | None = None) -> str:
    n = HEAD_BYTES if size is None else min(HEAD_BYTES, size)
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read(n)).hexdigest()
    except OSError:
        return ""


def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class StateStore:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.prev = self.path.with_name(self.path.name + ".prev")

    @classmethod
    def for_log(cls, md_path: Path) -> "StateStore":
        md_path = Path(md_path)
        return cls(md_path.with_name(md_path.stem + ".state.json"))

    def save(self, data: dict) -> None:
        data = {**data, "schema": SCHEMA, "dtv9_version": __version__,
                "updated": dt.datetime.now().isoformat(timespec="seconds")}
        text = json.dumps(data, indent=1, default=str)
        tmp = self.path.with_name(f"{self.path.name}.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(fd, text.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
        if self.path.exists():
            ptmp = self.prev.with_name(self.prev.name + ".tmp")
            try:
                if ptmp.exists():
                    ptmp.unlink()
                os.link(self.path, ptmp)
                os.replace(ptmp, self.prev)
            except OSError:
                pass                                    # no .prev this time; the current file is still intact
        os.replace(tmp, self.path)
        _fsync_dir(self.path.parent)

    def load(self) -> tuple[dict, str]:
        """(state, which) where which is 'current' or 'prev'. Raises StateError if neither is usable."""
        errors = []
        for which, p in (("current", self.path), ("prev", self.prev)):
            try:
                data = json.loads(p.read_text())
            except (OSError, ValueError) as e:
                errors.append(f"{p.name}: {e}")
                continue
            if not isinstance(data, dict):
                errors.append(f"{p.name}: not a JSON object")
                continue
            if data.get("schema") != SCHEMA:
                raise StateError(f"{p.name} has schema {data.get('schema')!r}; this dtv9 understands {SCHEMA} only")
            return data, which
        raise StateError("no usable state file: " + "; ".join(errors))


def find_session(sessions_dir: Path, spec: str) -> Path:
    """`latest`, a stamp YYYYMMDD-HHMMSS, or a path to the .md / .state.json -> the .md path of that session."""
    sessions_dir = Path(sessions_dir)
    if spec == "latest":
        states = sorted(sessions_dir.glob("*.state.json"), reverse=True)
        if not states:
            raise StateError(f"no resumable session in {sessions_dir}")
        return sessions_dir / (states[0].name[: -len(".state.json")] + ".md")
    p = Path(spec).expanduser()
    if p.name.endswith(".state.json"):
        return p.with_name(p.name[: -len(".state.json")] + ".md")
    if p.suffix == ".md":
        return p
    return sessions_dir / f"{spec}.md"


def check_log(state: dict, md_path: Path) -> None:
    """The .md must still be the log this state describes: not shorter, same first bytes."""
    size = int(state.get("md_size") or 0)
    try:
        actual = md_path.stat().st_size
    except OSError as e:
        raise StateError(f"transcript {md_path} is missing: {e}") from None
    if actual < size:
        raise StateError(f"transcript {md_path.name} is SHORTER ({actual} bytes) than the saved state "
                         f"({size}); it was edited by hand. Not resuming (nothing was changed).")
    if md_head_sha(md_path, size) != state.get("md_head_sha256"):
        raise StateError(f"the start of {md_path.name} differs from the saved state; it was edited by hand. "
                         "Not resuming (nothing was changed).")
