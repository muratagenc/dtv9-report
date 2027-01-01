"""The session log (<home>/sessions/YYYYMMDD-HHMMSS.md), in EXACTLY v1's format so the All Bots Control Center
(sharedlib/hub.py: newest file by reverse name sort, then the `[consensus]` section) and metrics keep working:

    ### <name> — <label> [<kind>] — <ISO time> (<secs>s)

Fix over v1 (kept from v2): the file is created exclusively; on a same-second clash we wait for the next second
(a `-2` suffix would sort BEFORE the older file in hub.py's reverse name sort).

v3 (decisions.md D3-11): every write is flushed AND fsynced (v2 session.py:45-47 only flushed), and the log knows
its size, so the resume sidecar can record exactly how much of the .md belongs to the last saved state.
open_existing() re-opens a log for --resume after truncating it back to that size.
"""
from __future__ import annotations

import datetime as dt
import os
import threading
import time
from pathlib import Path
from typing import Callable


def heading(who: str, kind: str, when: str, secs: float | None = None) -> str:
    took = f" ({secs:.1f}s)" if secs is not None else ""
    return f"### {who} [{kind}] — {when}{took}"



def _private(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass

class SessionLog:
    def __init__(self, sessions_dir: Path, clock: Callable[[], dt.datetime] = dt.datetime.now,
                 sleep: Callable[[float], None] = time.sleep, *, _existing: Path | None = None):
        self._lock = threading.Lock()
        self.bytes_written = 0
        if _existing is not None:
            self.path = Path(_existing)
            _private(self.path.parent, 0o700)     # b2 security: old 0644 files / 0755 dirs from before the fix
            _private(self.path, 0o600)
            return
        sessions_dir = Path(sessions_dir)
        sessions_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        _private(sessions_dir, 0o700)             # mode= is umask-masked and ignored for an existing dir
        for _ in range(10):
            now = clock()
            path = sessions_dir / f"{now:%Y%m%d-%H%M%S}.md"
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                os.close(fd)
                _private(path, 0o600)             # transcripts can hold pasted keys
                self.path = path
                return
            except FileExistsError:
                sleep(max(0.05, 1 - now.microsecond / 1e6))
        raise RuntimeError(f"could not create a new session file in {sessions_dir}")

    @classmethod
    def open_existing(cls, path: Path, truncate_to: int | None = None) -> "SessionLog":
        """Re-open a session log for --resume. Anything after `truncate_to` bytes (a turn that was being written
        when the run crashed) is cut off; the caller has already checked the file is not SHORTER than that."""
        path = Path(path)
        if truncate_to is not None:
            with open(path, "r+b") as f:
                f.truncate(truncate_to)
                f.flush()
                os.fsync(f.fileno())
        return cls(path.parent, _existing=path)

    @property
    def stamp(self) -> str:
        return self.path.stem

    def size(self) -> int:
        try:
            return self.path.stat().st_size
        except OSError:
            return 0

    def write(self, who: str, kind: str, text: str, secs: float | None = None, when: str | None = None) -> None:
        when = when or dt.datetime.now().isoformat(timespec="seconds")
        block = f"\n{heading(who, kind, when, secs)}\n\n{text}\n"
        with self._lock, self.path.open("a") as f:
            f.write(block)
            f.flush()
            os.fsync(f.fileno())
            self.bytes_written += len(block.encode("utf-8"))
