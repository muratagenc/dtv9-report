"""b3 (design2 §1d + review A1/A2/A8): the stable prompt prefix and the frozen transcript chunks.

Prompt order (A1, binding):  shared prefix -> frozen turns -> identity/roster -> findings slot -> unfrozen tail
-> checkpoints/git/turn focus. Everything before the identity block is byte-identical for every member and every
turn of a session (until a new frozen chunk is appended), so a provider prompt cache can reuse it.

Frozen-once (A2): when round k starts, the contiguous transcript prefix holding rounds <= k-2 is rendered ONCE in
its final form (b5: an entry's accepted local summary if one is ready at that moment, else full text) and written to
`sessions/<stamp>.frozen/chunk-NNNN.txt` with O_EXCL (never overwritten). The sidecar keeps a manifest
(upto index, bytes, sha256). Resume reads the bytes back from disk and checks the hash; a missing or changed chunk
is an error, never silently re-rendered.

Growth (decision D-b3-3): a member whose budget cannot hold every chunk sees an EPOCH: the newest chunks that fit
in `frozen_share` of its budget, where the start only jumps forward (to half the cap) when the cap is exceeded.
That costs one cache miss per epoch and never rewrites a frozen byte. Pinned entries of chunks outside the epoch
go back into the unfrozen tail so the brief is not lost.
"""
from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from . import render

HEAD = "=== DEBATE: EARLIER ROUNDS (frozen; never edited) ===\n"


class FrozenError(RuntimeError):
    """A frozen chunk on disk is missing or differs from its manifest hash (resume refuses)."""


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def chunk_text(entries: list[dict], take=None) -> tuple[str, int]:
    """-> (chunk text, number of entries in their compacted form). `take(entry)` (b5) returns the summary text
    that becomes the entry's frozen form, or None for full text; it is asked exactly once per entry."""
    from .compact import render_compacted
    out, n = [], 0
    for e in entries:
        s = take(e) if take else None
        if s:
            from .lang import D8Text                      # b3: a D8 frozen form is complete (mark included)
            e, n = ({**e, "text": str(s)} if isinstance(s, D8Text) else render_compacted(e, s)), n + 1
        out.append(render.block(e) + "\n")
    return "".join(out), n


def freeze_upto(tr: list[dict], start: int, round_no: int) -> int:
    """New end of the frozen transcript prefix when round `round_no` starts: every entry before the first one that
    belongs to round >= round_no - 1 (the previous round stays unfrozen, A2). Never moves backwards."""
    cut = round_no - 1
    i = start
    while i < len(tr):
        r = tr[i].get("round")
        if not isinstance(r, int) or r >= cut:
            break
        i += 1
    return i


def _write_once(path: Path, data: bytes) -> None:
    """tmp + fsync + link (fails if the target exists): a frozen chunk is written exactly once, whole."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    try:
        os.link(tmp, path)
    except FileExistsError:
        old = path.read_bytes()
        if old != data:   # a crash after the write but before the sidecar: adopt it only if identical
            raise FrozenError(f"frozen chunk {path} already exists with different bytes; refusing to rewrite it")
    finally:
        tmp.unlink(missing_ok=True)


class FrozenStore:
    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.chunks: list[str] = []         # texts, in order
        self.manifest: list[dict] = []      # {"file", "upto", "bytes", "sha256"}
        self.base = 0                       # chunk files numbered before a /clear (G-b3-7): never reused

    def _disk_max(self) -> int:
        nums = [int(m.group(1)) for p in (self.dir.glob("chunk-*.txt") if self.dir.is_dir() else [])
                if (m := re.fullmatch(r"chunk-(\d+)\.txt", p.name))]
        return max(nums, default=0)

    def reset(self) -> None:
        """/clear (Grok G-b3-7): forget the frozen head; new chunks continue numbering after every file on disk,
        so no frozen byte is ever rewritten and resume still reads the files the manifest lists."""
        self.chunks, self.manifest = [], []
        self.base = self._disk_max()

    @property
    def upto(self) -> int:
        return self.manifest[-1]["upto"] if self.manifest else 0

    def freeze(self, tr: list[dict], round_no: int, take=None) -> bool:
        end = freeze_upto(tr, self.upto, round_no)
        if end <= self.upto:
            return False
        text, compacted = chunk_text(tr[self.upto:end], take)
        data = text.encode("utf-8")
        name = f"chunk-{self.base + len(self.manifest) + 1:04d}.txt"
        _write_once(self.dir / name, data)
        self.chunks.append(text)
        self.manifest.append({"file": name, "upto": end, "bytes": len(data), "sha256": sha(data),
                              "compacted": compacted})
        return True

    def load(self, manifest: list | None) -> None:
        """Resume: read every chunk from disk, check length and hash. Never regenerates."""
        self.chunks, self.manifest = [], []
        for m in manifest or []:
            if not isinstance(m, dict) or not {"file", "upto", "bytes", "sha256"} <= set(m):
                raise FrozenError(f"bad frozen-chunk manifest entry: {m!r}")
            p = self.dir / Path(str(m["file"])).name
            try:
                data = p.read_bytes()
            except OSError as e:
                raise FrozenError(f"frozen chunk {p} is missing ({e}); refusing to regenerate it") from None
            if len(data) != int(m["bytes"]) or sha(data) != m["sha256"]:
                raise FrozenError(f"frozen chunk {p} does not match its saved hash (truncated or edited); "
                                  "refusing to regenerate it")
            self.chunks.append(data.decode("utf-8"))
            self.manifest.append(dict(m))
        if self.manifest:                   # continue after the last listed chunk (a session cleared before save)
            last = re.fullmatch(r"chunk-(\d+)\.txt", Path(str(self.manifest[-1]["file"])).name)
            self.base = (int(last.group(1)) if last else len(self.manifest)) - len(self.manifest)
        else:
            self.base = self._disk_max() if manifest is not None and not manifest else 0

    def epoch_start(self, cap: int) -> int:
        """First chunk index this budget shows. Deterministic from chunk sizes + cap; only jumps forward."""
        s, total = 0, 0
        for j, c in enumerate(self.chunks):
            total += len(c)
            if total > cap:
                while s <= j and total > cap // 2:
                    total -= len(self.chunks[s])
                    s += 1
        return s

    def head(self, cap: int) -> tuple[str, int]:
        """(frozen text shown, transcript index where the shown frozen part starts)."""
        if not self.chunks:
            return "", 0
        s = self.epoch_start(cap)
        if s >= len(self.chunks):
            return "", self.upto
        start_idx = self.manifest[s - 1]["upto"] if s else 0
        return HEAD + "".join(self.chunks[s:]), start_idx
