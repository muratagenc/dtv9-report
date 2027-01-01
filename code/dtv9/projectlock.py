"""One dtv2 run per project at a time (two runs editing one folder corrupt each other's work and undo history).

Uses sharedlib.locks.RunLock (kernel flock: released even after kill -9) when installed, else the same flock here.
The holder's details go in a separate .holder file, because RunLock opens the lock file with "w" (emptying it).
LIMITATION: v1 takes no lock at all, so this cannot stop v1 and dtv2 editing the same project at once.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
from pathlib import Path


class _FlockLock:
    def __init__(self, path: Path):
        self.path, self.f = Path(path), None

    def acquire(self, wait_s: float = 0, every: float = 2) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(self.path, "w")
        end = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                if time.monotonic() >= end:
                    self.f.close()
                    self.f = None
                    return False
                time.sleep(every)

    def release(self) -> None:
        if self.f:
            fcntl.flock(self.f, fcntl.LOCK_UN)
            self.f.close()
            self.f = None


def _make_lock(path: Path):
    try:
        from sharedlib.locks import RunLock
        return RunLock(path)
    except Exception:  # noqa: BLE001
        return _FlockLock(path)


class ProjectLock:
    def __init__(self, home: Path, project: Path):
        key = hashlib.sha1(str(Path(project).resolve()).encode()).hexdigest()[:16]
        self.path = Path(home) / "locks" / f"{key}.lock"
        self.holder_path = self.path.with_suffix(".holder")
        self.project = Path(project).resolve()
        self._lock = _make_lock(self.path)
        self.held = False

    def holder(self) -> dict:
        try:
            return json.loads(self.holder_path.read_text())
        except (OSError, ValueError):
            return {}

    def try_acquire(self) -> bool:
        ok = self._lock.acquire(wait_s=0)
        if not ok and getattr(self._lock, "f", None):      # RunLock leaves its file open on failure
            try:
                self._lock.f.close()
            except OSError:
                pass
            self._lock.f = None
        if ok:
            self.held = True
            self.holder_path.write_text(json.dumps({"pid": os.getpid(), "project": str(self.project),
                                                    "since": time.strftime("%Y-%m-%d %H:%M:%S")}))
        return ok

    def acquire(self, wait_s: float | None, on_wait=None, every: float = 5) -> bool:
        """wait_s None = wait as long as needed (queue runners just line up instead of failing)."""
        if self.try_acquire():
            return True
        if on_wait:
            on_wait(self.holder())
        end = None if wait_s is None else time.monotonic() + wait_s
        while end is None or time.monotonic() < end:
            time.sleep(every if end is None else min(every, max(0.0, end - time.monotonic())))
            if self.try_acquire():
                return True
        return False

    def release(self) -> None:
        if self.held:
            try:
                self.holder_path.unlink()
            except OSError:
                pass
            self._lock.release()
            self.held = False
