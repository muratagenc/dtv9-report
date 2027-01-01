"""dtv9 bench step 1d: a public hard tier built from LiveCodeBench (stdin/stdout problems only).

Three parts, all stdlib:
  * safe decoding of LCB `private_test_cases` (base64 -> zlib -> pickle of a JSON string): an opcode allowlist
    checked with pickletools BEFORE anything is unpickled, a restricted Unpickler whose find_class always raises,
    a zlib output cap, and a str-only result;
  * deterministic, Python-version-independent selection (filter -> order by sha256(f"{seed}:{question_id}"));
  * a verifier that runs the engine's `solution.py` against every gold test in a sandbox that FAILS CLOSED:
    bubblewrap with no network, a read-only system, an empty tmpfs over /home, /root, /tmp and /run, only a temp dir
    holding solution.py writable, a minimal environment, rlimits (CPU, address space, file size) and a wall-clock
    kill. No bwrap (or a bwrap that cannot start) -> the run is refused unless DTV9_LCB_ALLOW_NO_SANDBOX=1 (then the
    result says "network NOT isolated"). Details report only the failing test's index and kind, never its content.

License note: LCB problem text and tests are third-party data for private evaluation only; this module never writes
them into the repository (tools/lcb_tier.py refuses an output folder inside the repo).
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import pickle
import pickletools
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import zlib
from decimal import Decimal, InvalidOperation
from pathlib import Path

MAX_DECODED_BYTES = 256 * 1024 * 1024     # zlib output cap per row (decompression bomb guard)
TEST_TIMEOUT_S = 6.0                      # per test; LCB's own default per [grok-4.6]'s reading [unverified by opus]
MEM_LIMIT_BYTES = 1024 * 1024 * 1024      # RLIMIT_AS for the solution
FSIZE_LIMIT_BYTES = 64 * 1024 * 1024      # RLIMIT_FSIZE (output files)
MAX_OUTPUT_BYTES = 64 * 1024 * 1024       # captured stdout cap
DEFAULT_LCB_DIR = Path.home() / "swhouse" / "data" / "dtv9-bench" / "tasks-lcb-hard"
KIND = "lcb_stdio"

# Opcodes a pickled str (any protocol) can need. Everything else - GLOBAL, STACK_GLOBAL, REDUCE, BUILD, INST, OBJ,
# NEWOBJ, EXT*, PERSID, containers - is rejected before the pickle VM runs.
SAFE_OPCODES = frozenset({"PROTO", "FRAME", "STOP", "MEMOIZE", "PUT", "BINPUT", "LONG_BINPUT",
                          "UNICODE", "SHORT_BINUNICODE", "BINUNICODE", "BINUNICODE8",
                          "STRING", "BINSTRING", "SHORT_BINSTRING"})


class UnsafePickle(ValueError):
    """The payload is not a plain pickled string."""


class _NoClassUnpickler(pickle.Unpickler):
    def find_class(self, module, name):       # noqa: D401 - every class reference is refused
        raise UnsafePickle(f"pickle references a class ({module}.{name}); refused")

    def persistent_load(self, pid):
        raise UnsafePickle("pickle uses persistent ids; refused")


def safe_unpickle_str(data: bytes) -> str:
    """Unpickle `data` only if it is a plain str: opcode allowlist first, then a class-refusing Unpickler."""
    try:
        for op, _arg, _pos in pickletools.genops(data):
            if op.name not in SAFE_OPCODES:
                raise UnsafePickle(f"pickle opcode {op.name} not allowed")
    except UnsafePickle:
        raise
    except Exception as e:  # noqa: BLE001 - malformed stream
        raise UnsafePickle(f"malformed pickle ({type(e).__name__})") from None
    obj = _NoClassUnpickler(io.BytesIO(data)).load()
    if not isinstance(obj, str):
        raise UnsafePickle(f"pickle holds {type(obj).__name__}, not str")
    return obj


def capped_decompress(data: bytes, cap: int = MAX_DECODED_BYTES) -> bytes:
    d = zlib.decompressobj()
    out = d.decompress(data, cap)
    if d.unconsumed_tail or not d.eof:
        raise ValueError(f"zlib stream larger than {cap} bytes or truncated; refused")
    return out


def decode_private_tests(field: str, cap: int = MAX_DECODED_BYTES) -> list:
    """LCB private_test_cases -> list of {"input", "output", ...}. Plain JSON is accepted as is; otherwise
    base64 -> capped zlib -> safe pickle (str) -> json. Never calls pickle.loads."""
    s = (field or "").strip()
    if s.startswith("["):
        tests = json.loads(s)
    else:
        raw = capped_decompress(base64.b64decode(s, validate=False), cap)
        tests = json.loads(safe_unpickle_str(raw))
    if not isinstance(tests, list):
        raise ValueError("private tests are not a list")
    return tests


# ----------------------------------------------------------------------------- selection

MULTI_ANSWER = re.compile(r"any (of them|such|valid|one of|correct)|print any|multiple (solutions|answers)|"
                          r"absolute or relative error|relative or absolute error|if there are multiple|"
                          # 2026-12-30 manual pool check: a case-insensitive judge (arc192_b) and a construction
                          # answer "print such a placement" (arc195_c) also accept outputs the exact checker rejects
                          r"case[- ]insensitive|print such an? ",
                          re.I)


def is_functional(row: dict) -> bool:
    """LeetCode-style problems (a starter function or a func_name), not stdin/stdout."""
    if (row.get("starter_code") or "").strip():
        return True
    md = row.get("metadata")
    if isinstance(md, str):
        try:
            md = json.loads(md) if md.strip() else {}
        except ValueError:
            md = {}
    if isinstance(md, dict) and md.get("func_name"):
        return True
    pub = row.get("public_test_cases")
    try:
        cases = json.loads(pub) if isinstance(pub, str) else (pub or [])
    except ValueError:
        cases = []
    return any(isinstance(c, dict) and c.get("testtype") == "functional" for c in cases)


def selection_key(seed: int, qid: str) -> str:
    return hashlib.sha256(f"{seed}:{qid}".encode()).hexdigest()


def select_rows(rows: list[dict], *, difficulty: str, n: int, seed: int, after: str = "",
                allow_multi: bool = False) -> tuple[list[dict], dict]:
    """Filter -> sort by question_id -> order by sha256(seed:qid) -> first n. Returns (chosen, counts)."""
    counts = {"rows": len(rows), "difficulty_match": 0, "skipped_functional": 0, "skipped_multi_answer": 0,
              "skipped_before_date": 0, "pool": 0}
    pool = []
    for r in sorted(rows, key=lambda r: str(r.get("question_id"))):
        if str(r.get("difficulty", "")).lower() != difficulty.lower():
            continue
        counts["difficulty_match"] += 1
        if after and str(r.get("contest_date", ""))[:10] < after:
            counts["skipped_before_date"] += 1
            continue
        if is_functional(r):
            counts["skipped_functional"] += 1
            continue
        if not allow_multi and MULTI_ANSWER.search(r.get("question_content") or ""):
            counts["skipped_multi_answer"] += 1
            continue
        pool.append(r)
    counts["pool"] = len(pool)
    chosen = sorted(pool, key=lambda r: selection_key(seed, str(r["question_id"])))[:n]
    return chosen, counts


# ----------------------------------------------------------------------------- output comparison

def _lines(s: str) -> list[str]:
    out = [ln.rstrip() for ln in (s or "").strip().splitlines()]
    return out


def _num(tok: str):
    try:
        return Decimal(tok)
    except (InvalidOperation, ValueError):
        return None


def outputs_match(got: str, want: str) -> bool:
    """Strip surrounding whitespace and trailing spaces per line; lines equal, or every whitespace-separated token
    equal, where numeric tokens compare as Decimal values (so 1.50 == 1.5, but no float tolerance)."""
    g, w = _lines(got), _lines(want)
    if g == w:
        return True
    if len(g) != len(w):
        return False
    for gl, wl in zip(g, w):
        if gl == wl:
            continue
        gt, wt = gl.split(), wl.split()
        if len(gt) != len(wt):
            return False
        for a, b in zip(gt, wt):
            if a == b:
                continue
            na, nb = _num(a), _num(b)
            if na is None or nb is None or na != nb:
                return False
    return True


# ----------------------------------------------------------------------------- sandbox

_bwrap_ok: dict[str, bool] = {}
PRELUDE = "import sys\nsys.setrecursionlimit(50000)\n"
# boss trio 12-30 (Grok): never paste code IN FRONT of the solution (`from __future__` must come first -> SyntaxError);
# a separate launcher sets the limit, then runs solution.py as __main__
LAUNCHER = PRELUDE + "import runpy\nrunpy.run_path(sys.argv[1], run_name='__main__')\n"
SANDBOX_HIDDEN = ("/home", "/root", "/tmp", "/run", "/mnt", "/media", "/srv", "/var/tmp")


def _python() -> str:
    for p in ("/usr/bin/python3", sys.executable):
        if p and Path(p).is_file() and not str(Path(p).resolve()).startswith(str(Path.home())):
            return p
    return sys.executable


def _bwrap_args(bw: str, td: Path) -> list[str]:
    hide = []
    for d in SANDBOX_HIDDEN:
        if Path(d).is_dir():
            hide += ["--tmpfs", d]
    return [bw, "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", *hide,
            "--bind", str(td), str(td), "--chdir", str(td),
            "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
            "--setenv", "PATH", "/usr/bin:/bin", "--setenv", "HOME", str(td), "--setenv", "LANG", "C.UTF-8",
            "--setenv", "PYTHONDONTWRITEBYTECODE", "1", "--"]


def sandbox_status() -> str:
    """'bwrap' (network/fs isolated), 'unsafe' (fallback allowed by env), or 'none' (refuse)."""
    bw = shutil.which("bwrap")
    if bw:
        if bw not in _bwrap_ok:
            with tempfile.TemporaryDirectory(prefix="dtv9-lcb-probe-") as td:
                try:
                    r = subprocess.run([*_bwrap_args(bw, Path(td)), "/bin/true"], capture_output=True, timeout=20)
                    _bwrap_ok[bw] = r.returncode == 0
                except (OSError, subprocess.TimeoutExpired):
                    _bwrap_ok[bw] = False
        if _bwrap_ok[bw]:
            return "bwrap"
    return "unsafe" if os.environ.get("DTV9_LCB_ALLOW_NO_SANDBOX") == "1" else "none"


def _limits(cpu_s: int, mem: int, fsize: int):
    def apply():
        import resource
        resource.setrlimit(resource.RLIMIT_CPU, (cpu_s, cpu_s + 1))
        resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
        if mem:
            resource.setrlimit(resource.RLIMIT_AS, (mem, mem))
    return apply


def run_one(solution: Path, stdin: str, *, timeout: float = TEST_TIMEOUT_S, mode: str | None = None,
            mem: int = MEM_LIMIT_BYTES) -> tuple[str, str]:
    """Run solution.py on `stdin` in the sandbox. Returns (status, stdout); status in ok | timeout | runtime_error |
    no_sandbox. The solution sees only a temp dir holding a copy of itself."""
    mode = mode or sandbox_status()
    if mode == "none":
        return "no_sandbox", ""
    with tempfile.TemporaryDirectory(prefix="dtv9-lcb-run-") as td:
        tdp = Path(td)
        (tdp / "solution.py").write_text(Path(solution).read_text(errors="replace"))
        (tdp / "_launch.py").write_text(LAUNCHER)
        py = _python()
        argv = [py, "-I", "-S", str(tdp / "_launch.py"), str(tdp / "solution.py")]
        env = None
        if mode == "bwrap":
            argv = [*_bwrap_args(shutil.which("bwrap"), tdp), *argv]
        else:                                              # unsafe fallback: env scrubbed, network NOT isolated
            env = {"PATH": "/usr/bin:/bin", "HOME": str(tdp), "LANG": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1"}
        cpu = max(1, int(timeout + 0.999))
        try:
            p = subprocess.Popen(argv, cwd=tdp, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, env=env, start_new_session=True,
                                 preexec_fn=_limits(cpu, mem, FSIZE_LIMIT_BYTES))
        except OSError:
            return "runtime_error", ""
        t0 = time.monotonic()
        try:
            out, _ = p.communicate(stdin.encode(), timeout=timeout + 1.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            p.communicate()
            return "timeout", ""
        cpu_killed = p.returncode in (-signal.SIGXCPU, -signal.SIGKILL, 128 + signal.SIGXCPU, 128 + signal.SIGKILL)
        if p.returncode != 0 and (cpu_killed or time.monotonic() - t0 >= timeout * 0.9):   # bwrap: 128+sig
            return "timeout", ""
        if p.returncode != 0:
            return "runtime_error", ""
        return "ok", out[:MAX_OUTPUT_BYTES].decode(errors="replace")


_PY_BLOCK = re.compile(r"```(?:python|py|python3)\s*\n(.*?)```", re.S)


def find_solution(workdir: Path, transcript: str) -> tuple[Path | None, str]:
    p = Path(workdir) / "solution.py"
    if p.is_file():
        return p, "solution.py"
    blocks = _PY_BLOCK.findall(transcript or "")
    if blocks:
        p.write_text(blocks[-1])
        return p, "last python block of the reply"
    return None, "no solution.py and no python block in the reply"


def verify_lcb(task_dir: Path, workdir: Path, transcript: str, *, timeout: float = TEST_TIMEOUT_S,
               mode: str | None = None) -> tuple[bool, str]:
    """All public+private tests, stop at the first failure. Detail never includes test data."""
    sol, where = find_solution(workdir, transcript)
    if sol is None:
        return False, where
    mode = mode or sandbox_status()
    if mode == "none":
        return False, "REFUSED: no working bwrap sandbox (set DTV9_LCB_ALLOW_NO_SANDBOX=1 to run unisolated)"
    tests = json.loads((Path(task_dir) / "gold" / "tests.json").read_text())
    note = "" if mode == "bwrap" else " [network NOT isolated]"
    for i, t in enumerate(tests):
        status, out = run_one(sol, t.get("input", ""), timeout=timeout, mode=mode)
        if status == "timeout":
            return False, f"{where}: test {i} time limit ({timeout:g}s) [TLE]{note}"
        if status != "ok":
            return False, f"{where}: test {i} {status}{note}"
        if not outputs_match(out, t.get("output", "")):
            return False, f"{where}: test {i} wrong answer [WA]{note}"
    return True, f"{where}: all {len(tests)} tests pass{note}"


def lcb_dir(config: Path | None = None) -> Path:
    """Folder of the lcb tier: config key `bench_lcb_dir` (the --config file), env DTV9_BENCH_LCB_DIR, default."""
    if config:
        try:
            v = json.loads(Path(config).read_text()).get("bench_lcb_dir")
            if v:
                return Path(v).expanduser()
        except (OSError, ValueError, AttributeError):
            pass
    env = os.environ.get("DTV9_BENCH_LCB_DIR")
    return Path(env).expanduser() if env else DEFAULT_LCB_DIR
