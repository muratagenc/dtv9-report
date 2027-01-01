"""Project files: listing, reading (with line ranges), searching, and the tool calls API members make.

Fixes over v1 (decisions.md D2-07):
  * read_file cut every file at 60,000 characters with no way to read the rest (v1 :667-668). Now: line ranges,
    a per-call character cap (also for one huge single line), and a marker saying how to continue.
  * new search_files tool (API members could not search at all).
  * the path jail is checked on the REAL path after opening (symlink swaps can't escape), and key files /
    key folders are refused even inside the project.
  * one command timeout everywhere (v1 said 5 min, used 900 s, reported 300 s: :637/:698/:702).

v3 fixes (decisions.md D3-09, D3-10):
  * WRITES are jailed like reads: v2 checked the path, then wrote BY NAME (v2 workspace.py:222-238), so a symlink
    swapped in between was written through. Now the file is opened with O_NOFOLLOW, the REAL path of the open fd
    is re-checked via /proc/self/fd, and only then truncated and written. A file created outside by a swapped
    parent folder is removed again.
  * run_command kills the whole process group on timeout (proc.run_group).
  * project_profile(): a one-line summary (languages, tests/, BOARD.md, .debating.md size, git) so members know
    what kind of project they are in (Python or not, with or without tests).
"""
from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from collections import Counter
from pathlib import Path
from typing import Callable

from .config import KEYS_FROM_FILE, SECRET_DIRS
from .proc import run_group

COMMAND_TIMEOUT = 900
IGNORE_DIRS = {".git", "node_modules", "venv", ".venv", "__pycache__", "dist", "build",
               ".next", ".cache", ".mypy_cache", ".pytest_cache", "target", ".idea", ".vscode"}
TEXT_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".json", ".md", ".txt", ".toml", ".yaml", ".yml",
            ".html", ".css", ".sh", ".go", ".rs", ".java", ".c", ".h", ".cpp", ".rb", ".php",
            ".sql", ".cfg", ".ini", ".kt", ".swift", ".vue", ".svelte"}
SECRET_NAMES = {"keys.env", "keys.txt", ".env", "id_rsa", "id_ed25519", "credentials.json"}


def child_env(allow=()) -> dict:
    """os.environ minus the secrets loaded from keys.env (a member may opt one back in with "pass_env")."""
    return {k: v for k, v in os.environ.items() if k not in KEYS_FROM_FILE or k in allow}


def is_venv(d: Path) -> bool:
    return d.name.startswith(".venv") or (d / "pyvenv.cfg").exists()


def project_tree(root: Path, limit: int = 300) -> list[Path]:
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS and not d.startswith(".")
                             and not is_venv(Path(dirpath, d)))
        for f in sorted(filenames):
            files.append(Path(dirpath, f).relative_to(root))
            if len(files) >= limit:
                return files
    return files


def is_backup(p: Path) -> bool:
    return ".bak" in p.name or p.name.endswith(("~", ".orig"))


def _safe_size(p: Path) -> int:
    try:
        return p.stat().st_size
    except OSError:
        return 10**12


LANG_OF = {".py": "Python", ".js": "JavaScript", ".ts": "TypeScript", ".tsx": "TypeScript", ".go": "Go",
           ".rs": "Rust", ".java": "Java", ".rb": "Ruby", ".php": "PHP", ".c": "C", ".cpp": "C++", ".sh": "shell",
           ".kt": "Kotlin", ".swift": "Swift", ".html": "HTML", ".vue": "Vue", ".svelte": "Svelte"}


def _profile_from_files(root: Path, files: list[Path]) -> dict:
    langs = Counter(LANG_OF[p.suffix.lower()] for p in files if p.suffix.lower() in LANG_OF)
    rules = root / ".debating.md"
    try:
        rules_chars = len(rules.read_text(errors="replace")) if rules.exists() else 0
    except OSError:
        rules_chars = -1
    tests = any(p.parts[0] in ("tests", "test") for p in files if len(p.parts) > 1) or any(
        p.name.startswith("test_") or p.name.endswith("_test.py") for p in files)
    return {"languages": [n for n, _ in langs.most_common(4)], "files": len(files), "has_tests": tests,
            "has_board": (root / "BOARD.md").exists(), "debating_md_chars": rules_chars,
            "git": (root / ".git").exists()}


def project_profile(root: Path) -> dict:
    """What kind of project is this? Read-only, cheap (uses the same 5000-file walk limit as file_state)."""
    return _profile_from_files(root, project_tree(root, limit=5000))


def _format_profile_line(pr: dict) -> str:
    langs = ", ".join(pr["languages"]) or "no source code detected"
    bits = [f"languages: {langs}", "tests folder/files: " + ("yes" if pr["has_tests"] else "none found"),
            "BOARD.md: " + ("yes (read it for the task board)" if pr["has_board"] else "no"),
            "git: " + ("yes" if pr["git"] else "no")]
    return "Project profile: " + "; ".join(bits)


def profile_line(root: Path) -> str:
    return _format_profile_line(project_profile(root))


_FOCUS_TOK_RE = re.compile(r"[\w./-]+\.[A-Za-z0-9]{1,8}\b|\b[A-Za-z_][A-Za-z0-9_]{2,40}\b")


def _focus_tokens(query: str) -> set[str]:
    """Extract lowercase filenames, paths, and identifier stems from a brief/error output."""
    if not query:
        return set()
    toks: set[str] = set()
    for m in _FOCUS_TOK_RE.findall(query):
        low = m.lower().lstrip("./")
        toks.add(low)
        if "/" in low:
            toks.add(low.rsplit("/", 1)[-1])
        if "." in low:
            toks.add(low.rsplit(".", 1)[0])
    return toks


def _relevance_rank(p: Path, focus: set[str]) -> int:
    if p.name.lower().startswith("readme"):
        return 0
    if not focus:
        return 2
    rel = str(p).lower()
    name = p.name.lower()
    stem = p.stem.lower()
    if rel in focus or name in focus or (len(stem) >= 3 and stem in focus):
        return 1
    return 2


def project_listing(root: Path) -> str:
    """b3/A8: root + profile + file NAMES only (no contents). Frozen once per session into the shared prefix."""
    files_all = project_tree(root, limit=5000)
    files = files_all[:300]
    prof = _format_profile_line(_profile_from_files(root, files_all))
    out = [f"Project root: {root}", prof, "Files:"] + [f"  {p}" for p in files]
    if len(files_all) > 300 or len(files) >= 300:
        out.append("  ... (truncated)")
    return "\n".join(out)


def project_contents(root: Path, budget: int, query: str = "") -> str:
    """b3: the query-ranked file CONTENTS for api/voice members (changes per turn: unfrozen tail, never prefix)."""
    return "\n".join(_contents_lines(root, project_tree(root, limit=5000)[:300], budget, query))


def project_context(root: Path, with_contents: bool, budget: int, query: str = "") -> str:
    out = [project_listing(root)]
    if with_contents:
        out += _contents_lines(root, project_tree(root, limit=5000)[:300], budget, query)
    return "\n".join(out)


def _contents_lines(root: Path, files: list, budget: int, query: str) -> list[str]:
    out = ["\nFile contents (may be truncated; use read_file with start_line/end_line for the rest):"]
    used = 0
    focus = _focus_tokens(query)
    ordered = sorted(files, key=lambda p: (_relevance_rank(p, focus), _safe_size(root / p)))
    for p in ordered:
        if p.suffix.lower() not in TEXT_EXT and not p.name.lower().startswith("readme"):
            continue
        if is_backup(p) or p.name in SECRET_NAMES:
            continue
        try:
            txt = (root / p).read_text(errors="replace")
        except OSError:
            continue
        chunk = f"\n----- {p} -----\n{txt}"
        if used + len(chunk) > budget:
            out.append(f"\n----- {p} ----- (omitted, context budget reached)")
            continue
        out.append(chunk)
        used += len(chunk)
    return out


def _fn(name: str, desc: str, props: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": props, "required": required}}}


READ_TOOLS = [
    _fn("list_files", "List files in the project (or a subfolder).",
        {"path": {"type": "string", "description": "folder relative to project root; default ."}}, []),
    _fn("read_file", "Read a text file from the project. Long files come in parts: pass start_line/end_line "
        "(1-based, inclusive) to read a range; the reply says how to continue.",
        {"path": {"type": "string"}, "start_line": {"type": "integer"}, "end_line": {"type": "integer"}}, ["path"]),
    _fn("search_files", "Search project text files for a regular expression. Returns path:line: text.",
        {"pattern": {"type": "string"}, "path": {"type": "string", "description": "folder; default ."},
         "glob": {"type": "string", "description": "file name filter, e.g. *.py"}}, ["pattern"]),
]
WRITE_TOOLS = [
    _fn("write_file", "Create or overwrite a file in the project with the COMPLETE new contents.",
        {"path": {"type": "string"}, "content": {"type": "string"}}, ["path", "content"]),
    _fn("replace_in_file", "Replace one exact occurrence of old_text with new_text in a project file.",
        {"path": {"type": "string"}, "old_text": {"type": "string"}, "new_text": {"type": "string"}},
        ["path", "old_text", "new_text"]),
    _fn("run_command", "Run a shell command in the project folder (build, run, test, install...). "
        f"Returns exit code and output. Times out after {COMMAND_TIMEOUT // 60} minutes.",
        {"command": {"type": "string"}}, ["command"]),
]


class Workspace:
    """Executes tool calls for API members, confined to the project folder."""

    def __init__(self, root: Path, agent: str, cfg: dict, *, confirm: Callable[[str], str] | None = None,
                 log: Callable[[str], None] | None = None, extra_denied: tuple[Path, ...] = ()):
        self.root = Path(root).resolve()
        self.agent, self.cfg = agent, cfg
        self.can_write = False
        self.confirm = confirm or (lambda q: "")
        self.log = log or (lambda m: None)
        self.denied = [Path(d).expanduser().resolve() for d in SECRET_DIRS] + [Path(d).resolve() for d in extra_denied]
        self.cap = int(cfg.get("read_cap_chars", 30000))

    # -- the jail
    def _inside(self, p: Path) -> bool:
        if p != self.root and self.root not in p.parents:
            return False
        if p.name in SECRET_NAMES:
            return False
        return not any(p == d or d in p.parents for d in self.denied)

    def _path(self, rel: str) -> Path:
        p = (self.root / (rel or ".")).resolve()
        if not self._inside(p):
            raise ValueError(f"path is outside the project or not allowed: {rel}")
        return p

    def _real_fd_path(self, fd: int, p: Path) -> Path:
        return Path(os.path.realpath(f"/proc/self/fd/{fd}")) if Path("/proc/self/fd").is_dir() else p.resolve()

    def _write(self, p: Path, text: str) -> None:
        """Open WITHOUT following a final symlink, re-check the real path of the opened fd, then write through
        the fd. Nothing outside the jail is ever truncated or written; a file this call created outside the jail
        (parent folder swapped for a symlink) is removed again."""
        flags = os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
        created = False
        try:
            fd = os.open(p, flags | os.O_CREAT | os.O_EXCL, 0o644)
            created = True
        except FileExistsError:
            fd = os.open(p, flags)
        try:
            real = self._real_fd_path(fd, p)
            if not self._inside(real):
                if created:
                    try:
                        os.unlink(real)
                    except OSError:
                        pass
                raise ValueError("path is outside the project or not allowed")
            os.ftruncate(fd, 0)
            data = text.encode("utf-8")
            view = memoryview(data)
            while view:
                n = os.write(fd, view)
                view = view[n:]
        finally:
            os.close(fd)

    def _read(self, p: Path) -> str:
        """Open, then re-check the REAL path of what was opened (closes the check-then-open gap)."""
        fd = os.open(p, os.O_RDONLY)
        try:
            real = Path(os.path.realpath(f"/proc/self/fd/{fd}")) if Path("/proc/self/fd").is_dir() else p
            if not self._inside(real):
                raise ValueError("path is outside the project or not allowed")
            with os.fdopen(os.dup(fd), "r", errors="replace") as f:
                return f.read()
        finally:
            os.close(fd)

    # -- tools
    def read_file(self, path: str, start_line: int | None = None, end_line: int | None = None) -> str:
        txt = self._read(self._path(path))
        lines = txt.splitlines(keepends=True)
        total = len(lines)
        if start_line is None and end_line is None and len(txt) <= self.cap:
            return txt
        a = max(1, int(start_line or 1))
        b = min(total, int(end_line or total))
        if a > max(total, 1):
            return f"error: {path} has only {total} lines"
        out, used, last = [], 0, a - 1
        for i in range(a - 1, b):
            line = lines[i]
            if used + len(line) > self.cap:
                if not out:                      # one line bigger than the cap: give its start
                    out.append(line[: self.cap])
                    used = self.cap
                    return (f"[{path}: line {i + 1} alone is {len(line)} characters; showing the first {self.cap}]\n"
                            + "".join(out) + f"\n...(cut at {self.cap} characters)")
                break
            out.append(line)
            used += len(line)
            last = i + 1
        head = f"[{path}: lines {a}-{last} of {total}]\n"
        tail = (f"\n...(stopped at the {self.cap}-character limit; continue with start_line={last + 1})"
                if last < b else "")
        return head + "".join(out) + tail

    def search_files(self, pattern: str, path: str = ".", glob: str | None = None, max_results: int = 100) -> str:
        try:
            rx = re.compile(pattern)
        except re.error as e:
            return f"error: bad regular expression: {e}"
        base = self._path(path)
        hits = []
        for rel in project_tree(base, limit=5000):
            p = base / rel
            if glob and not fnmatch.fnmatch(p.name, glob):
                continue
            if not self._inside(p.resolve()) or _safe_size(p) > 5_000_000:
                continue
            try:
                txt = self._read(p.resolve())
            except (OSError, ValueError, UnicodeDecodeError):
                continue
            for no, line in enumerate(txt.splitlines(), 1):
                if rx.search(line):
                    hits.append(f"{p.relative_to(self.root)}:{no}: {line.strip()[:300]}")
                    if len(hits) >= max_results:
                        return "\n".join(hits) + f"\n...(first {max_results} matches only)"
        return "\n".join(hits) or "(no matches)"

    def run(self, name: str, args: dict) -> str:
        try:
            if name in ("write_file", "replace_in_file", "run_command") and not self.can_write:
                return "error: this is a discussion-only turn; you may not modify files or run commands"
            if name == "list_files":
                base = self._path(args.get("path") or ".")
                return "\n".join(str(p) for p in project_tree(base, limit=500)) or "(empty)"
            if name == "read_file":
                self.log(f"read {args['path']}")
                return self.read_file(args["path"], args.get("start_line"), args.get("end_line"))
            if name == "search_files":
                self.log(f"search {args.get('pattern')!r}")
                return self.search_files(args["pattern"], args.get("path") or ".", args.get("glob"))
            if name == "write_file":
                p = self._path(args["path"])
                p.parent.mkdir(parents=True, exist_ok=True)
                if not self._inside(p.parent.resolve() / p.name):
                    raise ValueError("path is outside the project")
                self._write(p, args["content"])
                self.log(f"wrote {args['path']} ({len(args['content'].splitlines())} lines)")
                return "ok"
            if name == "replace_in_file":
                if not args.get("old_text"):
                    return "error: old_text must not be empty"
                p = self._path(args["path"])
                txt = self._read(p)
                n = txt.count(args["old_text"])
                if n != 1:
                    return f"error: old_text found {n} times; it must match exactly once"
                self._write(p, txt.replace(args["old_text"], args["new_text"], 1))
                self.log(f"edited {args['path']}")
                return "ok"
            if name == "run_command":
                cmd = args["command"]
                if self.cfg.get("confirm_commands"):
                    ans = self.confirm(f"  {self.agent} wants to run: {cmd}  [y/N/a=always] ").strip().lower()
                    if ans == "a":
                        self.cfg["confirm_commands"] = False
                    elif ans != "y":
                        return "error: the human declined to run this command"
                self.log(f"$ {cmd}")
                try:
                    r = run_group(cmd, shell=True, cwd=self.root, timeout=COMMAND_TIMEOUT, env=child_env())
                    return f"exit code {r.returncode}\n{(r.stdout + r.stderr)[-12000:]}"
                except subprocess.TimeoutExpired:
                    return f"error: command timed out after {COMMAND_TIMEOUT}s"
            return f"error: unknown tool {name}"
        except Exception as e:  # noqa: BLE001
            return f"error: {e}"
