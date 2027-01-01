"""b3 (design 1 §2): team memory = own SQLite FTS5 store + a MECHANICAL citation resolver.

- One `claims` table; status in {open, verified, refuted, disputed}. Kinds `decision` and `lesson` are never
  `verified` (a request to store them as verified is downgraded to `open`).
- Step 2 (#i32): status comes from dtv9.resolve, which checks the claimed VALUE at the cite (see resolve.py);
  the rules below are the b3 existence checks it builds on.
- A cite is promoted only when it resolves mechanically (design 1 §2, rules 1-2):
    1. `path:line[-line]` -> the file exists INSIDE the project (resolved path, symlinks followed, no `..` escape),
       line >= 1 and <= the file's line count;
    2. a backticked/quoted snippet appears in a command output the runner stored in THIS run (resolve.CommandStore);
       the legacy pinned test tail (`test_output`) is "unattributed" and can no longer settle a claim (step 2).
  URLs stay `open` (no network here; saved-body checks are a later step). FTS similarity NEVER resolves anything.
- VERIFIED + resolved -> verified. REFUTED + resolved -> refuted and earlier rows with the same text are masked.
  REFUTED unresolved -> disputed. Anything else -> open.
- Expiry: a file:line row stores the sha256 of the cited file; it is omitted from retrieval once the file's
  CONTENTS change (not mtime: `file_state_digest` would expire everything on a touch). Lessons 30 days,
  URL facts 90 days, decisions until superseded.
- Retrieval: FTS5 bm25 top-k (k <= 8), block <= 2000 chars, each line carries status / cite / session.
  Without FTS5 (some sqlite builds) it falls back to LIKE on the query words.
Storage: <home>/memory/<project-hash>.sqlite (WAL, busy timeout) + append-only <home>/memory/memory.jsonl.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from pathlib import Path

STATUSES = ("open", "verified", "refuted", "disputed")
KINDS = ("fact", "decision", "lesson")
MAX_K = 8
MAX_CHARS = 2000
TTL_DAYS = {"lesson": 30, "url": 90}

_PATH_LINE = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]{1,8}):(\d+)(?:-(\d+))?\b")
_URL = re.compile(r"https?://[^\s)>\]]+")
_SNIPPET = re.compile(r"`([^`\n]{4,200})`|\"([^\"\n]{4,200})\"")
_WORD = re.compile(r"[A-Za-z0-9_]{3,}")


def fts5_available(conn: sqlite3.Connection | None = None) -> bool:
    c = conn or sqlite3.connect(":memory:")
    try:
        c.execute("CREATE VIRTUAL TABLE temp.__probe USING fts5(x)")
        c.execute("DROP TABLE temp.__probe")
        return True
    except sqlite3.OperationalError:
        return False
    finally:
        if conn is None:
            c.close()


def fts_query(text: str, max_terms: int = 24) -> str:
    """Model/user text -> a safe FTS5 MATCH string: bare words only, each double-quoted, OR-joined.
    Operators (NEAR, AND, -, *, :, ^, quotes) can never reach the parser."""
    seen: list[str] = []
    for w in _WORD.findall(text or ""):
        w = w.lower()
        if w not in seen:
            seen.append(w)
        if len(seen) >= max_terms:
            break
    return " OR ".join(f'"{w}"' for w in seen)


def file_sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _jail(project: Path, rel: str) -> Path | None:
    """The cited file, only if it really lies inside the project (after resolving .. and symlinks)."""
    try:
        root = Path(project).resolve()
        p = (root / rel).resolve()
    except (OSError, RuntimeError):
        return None
    if not p.is_relative_to(root) or not p.is_file():
        return None
    return p


def resolve_path_line(project: Path | None, cite: str) -> tuple[bool, str, Path | None]:
    m = _PATH_LINE.search(cite or "")
    if not m or project is None:
        return False, "no path:line", None
    p = _jail(project, m.group(1))
    if p is None:
        return False, f"{m.group(1)} is not a file inside the project", None
    a = int(m.group(2))
    b = int(m.group(3) or a)
    if a < 1 or b < a:
        return False, f"bad line range {a}-{b}", None
    try:
        with open(p, "rb") as f:
            n = sum(1 for _ in f)
    except OSError as e:
        return False, f"unreadable ({e})", None
    if b > n:
        return False, f"{m.group(1)} has {n} lines, cite says {b}", None
    return True, f"{m.group(1)}:{a}" + (f"-{b}" if b != a else "") + " exists", p


def resolve_cite(text: str, project: Path | None, test_output: str | None = None, *, verdict: str = "VERIFIED",
                 commands=None, fetches=None) -> dict:
    """{'resolved', 'status', 'reason', 'how', 'path', 'sha', 'url'}. Step 2: delegates to dtv9.resolve, which
    checks the claimed VALUE at the cite (existence alone no longer resolves anything)."""
    from . import resolve as _resolve
    return _resolve.resolve(verdict, text, project, commands=commands, fetches=fetches, test_output=test_output)


def check_status(verdict: str, resolved: bool) -> str:
    """b3 resolver rule: a checker verdict counts only if its cite resolves mechanically (b4 reuses it)."""
    v = (verdict or "").upper()
    if v == "VERIFIED" and resolved:
        return "verified"
    if v == "REFUTED":
        return "refuted" if resolved else "disputed"
    return "open"


def project_key(project: Path | None) -> str:
    return hashlib.sha256(str(Path(project).resolve() if project else "-").encode()).hexdigest()[:16]


class MemoryStore:
    def __init__(self, home: Path, project: Path | None, *, now=time.time):
        self.home, self.project, self.now = Path(home), (Path(project) if project else None), now
        self._lock = threading.Lock()
        d = self.home / "memory"
        d.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = d / f"{project_key(project)}.sqlite"
        self.audit = d / "memory.jsonl"
        self.conn = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        os.chmod(self.path, 0o600)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=10000")
        self.fts = fts5_available(self.conn)
        with self.conn:
            self.conn.execute("""CREATE TABLE IF NOT EXISTS claims(
                id INTEGER PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL, status TEXT NOT NULL,
                cite TEXT, how TEXT, path TEXT, file_sha TEXT, session TEXT, created REAL NOT NULL,
                masked INTEGER NOT NULL DEFAULT 0, is_url INTEGER NOT NULL DEFAULT 0)""")
            if self.fts:
                self.conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS claims_fts USING fts5(text, content='claims', "
                                  "content_rowid='id')")

    def close(self) -> None:
        self.conn.close()

    def _audit(self, row: dict) -> None:
        fd = os.open(self.audit, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, (json.dumps(row, ensure_ascii=False) + "\n").encode("utf-8"))
        finally:
            os.close(fd)

    def add(self, kind: str, text: str, status: str = "open", *, cite: str = "", how: str = "",
            path: str | None = None, sha: str | None = None, session: str = "", is_url: bool = False) -> int:
        if kind not in KINDS:
            raise ValueError(f"unknown memory kind {kind!r}")
        if status not in STATUSES:
            raise ValueError(f"unknown memory status {status!r}")
        if kind in ("decision", "lesson") and status == "verified":
            status = "open"                      # design 1: decisions/lessons are never `verified`
        text = (text or "").strip()[:1000]
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO claims(kind,text,status,cite,how,path,file_sha,session,created,is_url) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                (kind, text, status, cite[:300], how[:200], path, sha, session, self.now(), int(is_url)))
            rid = cur.lastrowid
            if self.fts:
                self.conn.execute("INSERT INTO claims_fts(rowid, text) VALUES(?, ?)", (rid, text))
        self._audit({"id": rid, "kind": kind, "status": status, "text": text, "cite": cite[:300], "how": how,
                     "session": session, "time": dt.datetime.now().isoformat(timespec="seconds")})
        return rid

    def record_check(self, verdict: str, line: str, *, test_output: str | None = None, session: str = "",
                     commands=None, fetches=None) -> dict:
        """One fact-checker line (VERIFIED / REFUTED / UNCHECKED) -> a row; status from dtv9.resolve (step 2)."""
        r = resolve_cite(line, self.project, test_output, verdict=verdict, commands=commands, fetches=fetches)
        status = r["status"]
        rid = self.add("fact", line, status, cite=line, how=r["how"], path=r["path"], sha=r["sha"],
                       session=session, is_url=r["url"])
        if status == "refuted":
            with self.conn:
                self.conn.execute("UPDATE claims SET masked=1 WHERE text=? AND id<>?", (line.strip()[:1000], rid))
        return {"id": rid, **r}

    def ingest_factcheck(self, fc: dict | None, *, test_output: str | None = None, session: str = "",
                         commands=None, fetches=None) -> list[dict]:
        out = []
        for key, verdict in (("verified", "VERIFIED"), ("refuted", "REFUTED"), ("unchecked", "UNCHECKED")):
            for line in (fc or {}).get(key) or []:
                out.append(self.record_check(verdict, line, test_output=test_output, session=session,
                                             commands=commands, fetches=fetches))
        return out

    def _live(self, row: sqlite3.Row | tuple) -> bool:
        kind, path, sha, created, is_url = row[1], row[6], row[7], row[9], row[11]
        age_days = (self.now() - created) / 86400
        if kind == "lesson" and age_days > TTL_DAYS["lesson"]:
            return False
        if is_url and age_days > TTL_DAYS["url"]:
            return False
        if path and self.project:
            p = _jail(self.project, path)
            if p is None or file_sha(p) != sha:
                return False                     # the cited file changed or vanished: the fact expired
        return True

    def retrieve(self, query: str, k: int = MAX_K) -> list[tuple]:
        k = max(0, min(int(k), MAX_K))
        cols = "c.id,c.kind,c.text,c.status,c.cite,c.how,c.path,c.file_sha,c.session,c.created,c.masked,c.is_url"
        q = fts_query(query)
        if not q or k == 0:
            return []
        if self.fts:
            rows = self.conn.execute(
                f"SELECT {cols} FROM claims_fts f JOIN claims c ON c.id=f.rowid WHERE claims_fts MATCH ? "
                "AND c.masked=0 ORDER BY bm25(claims_fts) LIMIT ?", (q, k * 4)).fetchall()
        else:
            words = [w.strip('"') for w in q.split(" OR ")][:8]
            where = " OR ".join("lower(c.text) LIKE ?" for _ in words)
            rows = self.conn.execute(f"SELECT {cols} FROM claims c WHERE c.masked=0 AND ({where}) "
                                     "ORDER BY c.id DESC LIMIT ?", [f"%{w}%" for w in words] + [k * 4]).fetchall()
        return [r for r in rows if self._live(r)][:k]

    def lookup(self, rid: int) -> dict | None:
        """One claim by SQLite id, or None. `live` is False when the cited file changed or a TTL expired.
        Step 3 binds artifact fields to this row; retrieve() is FTS and is not a lookup."""
        cols = "id,kind,text,status,cite,how,path,file_sha,session,created,masked,is_url"
        try:
            n = int(rid)
        except (TypeError, ValueError):
            return None
        row = self.conn.execute(f"SELECT {cols} FROM claims WHERE id=?", (n,)).fetchone()
        if row is None:
            return None
        keys = cols.split(",")
        out = dict(zip(keys, row))
        out["live"] = self._live(row)
        return out

    def block(self, query: str, k: int = MAX_K, max_chars: int = MAX_CHARS, line=None) -> str:
        """`line(row)` renders one row (dtv9.lang.memory_line when lang is on); default: the English line."""
        head = ("Team memory from earlier sessions (status is mechanical: `verified` = the cite was checked "
                "against the files; `open` = nobody could check it):")
        lines, used = [], len(head) + 1
        with self._lock:
            rows = self.retrieve(query, k)
        for r in rows:
            ln = line(r) if line else f"- [{r[3]}] ({r[1]}; session {r[8] or '?'}; check: {r[5] or '-'}) {r[2]}"
            ln = ln[:400]
            if used + len(ln) + 1 > max_chars:
                break
            lines.append(ln)
            used += len(ln) + 1
        if not lines:
            return ""
        return head + "\n" + "\n".join(lines)
