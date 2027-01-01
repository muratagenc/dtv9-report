"""Undo history for a project folder: a private git history stored OUTSIDE the project
(<DTV9_HOME>/checkpoints/<name>-<hash>). It never touches the project's own .git (invariant 1).

Fix over v1: virtualenv folders (.venv312/, or any folder with pyvenv.cfg) were skipped by the size scan but never
excluded, so `git add -A` committed them (v1 :823 vs :850-851).
"""
from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

from .workspace import IGNORE_DIRS, child_env


class Checkpoints:
    EXCLUDES = sorted(IGNORE_DIRS - {".git"}) + [".venv*/", "*.pyc", ".DS_Store"]

    def __init__(self, root: Path, ckpt_root: Path, max_mb: int = 50):
        self.root, self.max_bytes = Path(root), max_mb * 1024 * 1024
        key = hashlib.sha1(str(self.root).encode()).hexdigest()[:10]
        self.dir = Path(ckpt_root) / f"{self.root.name}-{key}"
        self.ok = shutil.which("git") is not None
        self.skipped_big: list[str] = []
        if not self.ok:
            return
        if not (self.dir / "HEAD").exists():
            self.dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "init", "-q", "--bare", str(self.dir)], check=True, env=child_env(),
                           capture_output=True)
            for k, v in (("core.bare", "false"), ("user.name", "dtv9"), ("user.email", "dtv9@localhost"),
                         ("core.autocrlf", "false"), ("gc.auto", "0")):
                self.g("config", k, v)

    def g(self, *args: str, check: bool = True) -> str:
        env = {**child_env(), "GIT_DIR": str(self.dir), "GIT_WORK_TREE": str(self.root)}
        r = subprocess.run(["git", *args], cwd=self.root, env=env, capture_output=True, text=True, timeout=600)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {args[0]}: {(r.stderr or r.stdout).strip()[-300:]}")
        return r.stdout

    def _write_excludes(self) -> None:
        big, venvs = [], []
        for dirpath, dirnames, filenames in os.walk(self.root):
            keep = []
            for d in dirnames:
                full = Path(dirpath, d)
                if d in IGNORE_DIRS:
                    continue
                if d.startswith(".venv") or (full / "pyvenv.cfg").exists():
                    venvs.append("/" + str(full.relative_to(self.root)) + "/")
                    continue
                keep.append(d)
            dirnames[:] = keep
            for f in filenames:
                fp = Path(dirpath, f)
                try:
                    if fp.stat().st_size > self.max_bytes:
                        big.append("/" + str(fp.relative_to(self.root)))
                except OSError:
                    pass
        self.skipped_big = big
        own = self.root / ".debatingignore"
        extra = [ln.strip() for ln in own.read_text().splitlines()
                 if ln.strip() and not ln.startswith("#")] if own.exists() else []
        (self.dir / "info").mkdir(exist_ok=True)
        (self.dir / "info" / "exclude").write_text("\n".join(self.EXCLUDES + venvs + extra + big) + "\n")

    def save(self, label: str) -> int | None:
        if not self.ok:
            return None
        self._write_excludes()
        self.g("add", "-A")
        self.g("commit", "-q", "--allow-empty", "--no-verify", "-m", label)
        return self.count()

    def count(self) -> int:
        out = self.g("rev-list", "--count", "HEAD", check=False).strip()
        return int(out) if out.isdigit() else 0

    def resolve(self, n: int) -> str:
        hashes = self.g("rev-list", "--reverse", "HEAD").split()
        if not 1 <= n <= len(hashes):
            raise ValueError(f"no checkpoint #{n} (there are {len(hashes)})")
        return hashes[n - 1]

    def label(self, n: int) -> str:
        return self.g("log", "-1", "--format=%s", self.resolve(n)).strip()

    def files(self, n: int) -> list[str]:
        return self.g("ls-tree", "-r", "--name-only", self.resolve(n)).split("\n")[:-1]

    def list(self, last: int = 15) -> list[tuple[int, str, str]]:
        rows = self.g("log", "--reverse", "--format=%ad|%s", "--date=format:%H:%M:%S", check=False).splitlines()
        out = [(i, *r.split("|", 1)) for i, r in enumerate(rows, 1)]
        return out[-last:]

    def diffstat(self, n: int) -> str:
        self._write_excludes()
        self.g("add", "-A")
        return self.g("diff", "--cached", "--stat", self.resolve(n), check=False).strip()

    def restore(self, n: int) -> int:
        """Make the folder match checkpoint #n. The current state is saved first, so nothing is lost."""
        target = self.resolve(n)
        here = self.save(f"state before restoring #{n}")
        self.g("read-tree", "-u", "--reset", target)
        return here or 0
