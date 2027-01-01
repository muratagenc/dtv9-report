"""Calling one member: CLI programs (claude, agy, codex), API members (sharedlib.aiapi), local Ollama
(sharedlib.ollama), claude_cli voices. Plus readiness checks, account grouping and the coordinated limit wait.

Fixes over v1 (decisions.md D2-04/D2-05):
  * shared-library imports were unguarded (v1 api_route/_voices/_post/run_ollama) and ran every round via
    active(): a missing sharedlib crashed /doctor and the start-up list. Now: "not installed" = not ready.
  * Ollama readiness uses sharedlib.ollama.ready (v1 BOARD backlog #1).
  * LimitGate: members on one account that hit a limit together wait ONCE (one warning, one sleep), and the
    room can ask "is anyone waiting out a limit?" to pause the independent-round clock.

v3 fixes (decisions.md D3-06..D3-08):
  * CLI members not run through claude_cli are started with proc.run_group: on timeout / Ctrl-C the whole process
    group is killed (v2 runner.py:209 left grandchildren running).
  * PRIVATE_TOOLS is resolved when first used, not at import time (v2 :28 read HOME before tests could patch it).
  * claude_cli voices: every call into claude_cli.voices is guarded (v2 :96-107 was not; a broken voices state
    file crashed the readiness check), and VoiceOut becomes a limit-style error so the account is paused.
  * builtin TimeoutError is caught next to subprocess.TimeoutExpired (defensive; claude_cli documents
    TimeoutExpired, claude_cli/__init__.py:562).
"""
from __future__ import annotations

import contextvars
import importlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Callable

from .limits import check_reply
from .proc import run_group
from .ui import warn
from .workspace import READ_TOOLS, WRITE_TOOLS, Workspace, child_env

PRIVATE_TOOLS_DIR = "~/.local/share/debating"     # v1's private node/npm: read-only on PATH (never written)


def private_tools() -> Path:
    return Path(PRIVATE_TOOLS_DIR).expanduser()
ACCOUNT_OF_CMD = {"claude": "claude", "codex": "chatgpt", "agy": "google", "gemini": "google", "grok": "grok"}
THINK_RE = re.compile(r"<think>.*?</think>", re.S)


def optional(module: str):
    """Import a shared library module, or None when it isn't installed (or is broken)."""
    try:
        return importlib.import_module(module)
    except Exception:  # noqa: BLE001
        return None


def tool_env(allow=()) -> dict:
    env = child_env(allow)
    pt = private_tools()
    extra = [str(pt / "npm" / "bin"), str(pt / "node" / "bin")]
    env["PATH"] = os.pathsep.join([d for d in extra if Path(d).is_dir()] + [env.get("PATH", "")])
    return env


def api_route(a: dict) -> dict | None:
    """First route whose key is set (sharedlib.aiapi.pick_route). None when no key OR no sharedlib."""
    aiapi = optional("sharedlib.aiapi")
    if aiapi is None:
        return None
    routes = a.get("routes") or [{k: a[k] for k in ("base_url", "model", "api_key_env") if k in a}]
    try:
        r = aiapi.pick_route(routes, "debating")
    except Exception:  # noqa: BLE001
        return None
    return {**a, **r} if r else None


# b0.1: per-call timeout override (the live probe of a paused account must not hang for the 30-40 min default)
call_timeout: contextvars.ContextVar = contextvars.ContextVar("dtv9_call_timeout", default=None)
# b0.1: set by the probe only: {"max_out": N}. API/local calls get an output cap and no tools; CLI calls get no
# "auto-denied" retry (a probe is one cheap call, never two).
call_probe: contextvars.ContextVar = contextvars.ContextVar("dtv9_call_probe", default=None)


def account_of(name: str, a: dict) -> str:
    """Members that share a login or key share an account: one limit takes them all down together."""
    if a.get("account"):
        return a["account"]
    if a.get("type") == "cli":
        cmd = (a.get("debate_cmd") or a.get("build_cmd") or [name])[0]
        return ACCOUNT_OF_CMD.get(Path(cmd).name, name)
    if a.get("api") == "ollama":
        return "local"
    if a.get("type") == "voice":
        return "voice:" + a.get("voice", name)
    routes = a.get("routes") or [a]
    return routes[0].get("api_key_env") or name          # no sharedlib call here (it ran every round in v1)


def vendor_family(name: str, a: dict) -> str:
    """Company behind a member: the account, with every claude-* account folded into "claude"."""
    acc = account_of(name, a)
    return "claude" if acc == "claude" or acc.startswith("claude-") else acc


_AGY_STATE: dict = {}


def _agy_usage_ok() -> bool:
    try:
        r = run_group(["agy", "usage"], timeout=180, env=tool_env())
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0 and "Limit Remaining" in (r.stdout or "")


def _agy_relogin() -> None:
    """agy signs itself in when it starts (the owner 2026-12-26: "the team can do it too since agy automatically logs
    in"): one tiny print-mode turn lets it refresh/redo its sign-in before we give up on the agy members."""
    try:
        run_group(["agy", "-p", "Reply with OK.", "--print-timeout", "120s"], timeout=150, env=tool_env())
    except (OSError, subprocess.TimeoutExpired):
        pass


def agy_signed_in(relogin=None) -> tuple[bool, str]:
    """Checked once per run (all agy members share it). Not usable -> let agy sign itself in once, check again."""
    if "ok" not in _AGY_STATE:
        ok = _agy_usage_ok()
        if not ok:
            (relogin or _agy_relogin)()
            ok = _agy_usage_ok()
        _AGY_STATE["ok"] = (True, "ok") if ok else (
            False, "agy not usable after an automatic sign-in try (out of quota, or sign in by running `agy`)")
    return _AGY_STATE["ok"]


def agent_ready(name: str, a: dict) -> tuple[bool, str]:
    t = a.get("type")
    if t == "voice":
        return voice_ready(a)
    if t == "cli":
        exe = (a.get("debate_cmd") or ["?"])[0]
        if not shutil.which(exe, path=tool_env()["PATH"]):
            return False, f"`{exe}` not found. Install: {a.get('install', '?')}"
        if Path(exe).name == "agy":
            return agy_signed_in()
        return True, "ok"
    if t == "api" and a.get("api") == "ollama":
        ol = optional("sharedlib.ollama")
        if ol is None or not hasattr(ol, "ready"):
            return False, "sharedlib not installed (needed for local models)"
        try:
            return ol.ready(a["model"], base=a.get("base_url", "http://127.0.0.1:11434"))
        except Exception as e:  # noqa: BLE001
            return False, f"Ollama check failed: {e}"
    if t == "api":
        if optional("sharedlib.aiapi") is None:
            return False, "sharedlib not installed (needed for API members)"
        if not api_route(a):
            return False, f"no API key set. {a.get('install', '')}"
        return True, "ok"
    return False, f"unknown type {t}"


def voice_ready(a: dict) -> tuple[bool, str]:
    """A claude_cli voice member: installed, known, not marked out, its program present. Never raises."""
    cc = optional("claude_cli.voices")
    if cc is None:
        return False, "claude_cli not installed"
    try:
        voices = getattr(cc, "VOICES", {}) or {}
        if a.get("voice") not in voices:
            return False, f"unknown voice {a.get('voice')}"
        until, why = cc.out_until(a["voice"])
        if until:
            return False, why or "out for now"
        ok, how = cc.installed(voices[a["voice"]])
        return (True, "ok") if ok else (False, f"not ready: {how}")
    except Exception as e:  # noqa: BLE001  (broken voices state must not crash /doctor or the start-up list)
        return False, f"voice check failed: {type(e).__name__}: {str(e)[:120]}"


def voice_can_build(a: dict) -> bool:
    cc = optional("claude_cli.voices")
    try:
        vo = (getattr(cc, "VOICES", {}) or {}).get(a.get("voice")) if cc else None
        return bool(vo and getattr(vo, "build", False))
    except Exception:  # noqa: BLE001
        return False


def run_voice(a: dict, system: str, prompt: str, can_write: bool, cwd: Path) -> str:
    """One answer from a claude_cli voice (seat debate-team). The voice gets the system text separately."""
    v = optional("claude_cli.voices")
    if v is None or a.get("voice") not in (getattr(v, "VOICES", {}) or {}):
        raise RuntimeError(f"voice {a.get('voice')} unavailable (claude_cli not installed?)")
    body = prompt[len(system):].lstrip() if prompt.startswith(system) else prompt
    build = can_write and voice_can_build(a)
    out_err = getattr(v, "VoiceOut", None)
    try:
        reply = v.ask(a["voice"], body, system=system, cwd=cwd, mode="build" if build else "read",
                      timeout=a.get("timeout"), seat="debate-team")
    except Exception as e:  # noqa: BLE001
        if out_err is not None and isinstance(e, out_err):
            raise RuntimeError(f"usage limit (claude_cli voice out): {e}") from None
        raise RuntimeError(f"voice {a.get('voice')} failed: {e}") from None
    return getattr(reply, "text", reply if isinstance(reply, str) else "")


class LimitGate:
    """One limit wait per account at a time. Callers on an account that is already waiting join that wait."""

    def __init__(self, sleep: Callable[[float], None] = time.sleep, now: Callable[[], float] = time.time,
                 notify: Callable[[str], None] = warn):
        self._lock = threading.Lock()
        self._waits: dict[str, threading.Event] = {}
        self.waiting = 0
        self.sleep, self.now, self.notify = sleep, now, notify

    def any_waiting(self) -> bool:
        return self.waiting > 0

    def wait(self, account: str, until: float, message: str) -> None:
        with self._lock:
            ev = self._waits.get(account)
            owner = ev is None or ev.is_set()
            if owner:
                ev = threading.Event()
                self._waits[account] = ev
            self.waiting += 1
        try:
            if owner:
                self.notify(message)
                try:
                    self.sleep(max(1.0, until - self.now()))
                finally:
                    ev.set()                    # joiners must never hang, even after Ctrl-C
            else:
                ev.wait()
        finally:
            with self._lock:
                self.waiting -= 1


# ----------------------------------------------------------------------------- the real calls

def _cap_utf8(text: str, max_bytes: int = 120_000) -> str:
    """Keep a CLI argument under Linux's 128 KiB per-argument limit (UTF-8 bytes, head and tail kept)."""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    sep = "\n\n[... middle of the debate omitted for length ...]\n\n"
    avail = max(1000, max_bytes - len(sep.encode("utf-8")))
    head_n = avail // 5
    return raw[:head_n].decode("utf-8", "ignore") + sep + raw[-(avail - head_n):].decode("utf-8", "ignore")


def build_command(a: dict, prompt: str, can_write: bool, cwd: Path, read_dirs=()) -> tuple[list[str], str | None]:
    probing = bool(call_probe.get())
    if probing and not can_write and not a.get("probe_cmd"):
        # b0.1 ruling 8, fail closed: never probe with the talk turn's tools (debate_cmd) when no tool-free cmd exists
        raise RuntimeError("probe refused: this member has no tool-free probe_cmd")
    cmd = list(a["build_cmd"] if can_write else (a["probe_cmd"] if probing else a["debate_cmd"]))
    proj = json.dumps(str(cwd))[1:-1]
    cmd = [x.replace("{project}", proj) for x in cmd]          # before {prompt}: the prompt text stays untouched
    if Path(cmd[0]).name == "claude" and not any(x == "--output-format" or x.startswith("--output-format=")
                                                 for x in cmd):
        cmd += ["--output-format", "json"]         # b2 §1a: per-call usage; live configs lack it (config.py:364)
    if Path(cmd[0]).name == "claude" and not can_write and not probing:
        for d in read_dirs:     # a probe never gets extra directories
            p = Path(d).expanduser()
            if p.is_dir() and ".config" not in p.parts:
                cmd += ["--add-dir", str(p)]
    stdin: str | None = prompt
    if any("{prompt}" in x for x in cmd):
        capped = _cap_utf8(prompt)
        cmd, stdin = [x.replace("{prompt}", capped) for x in cmd], None
    return cmd, stdin


USAGE_FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
_usage_tls = threading.local()   # per-thread: parallel members share one Runner (room.py MemberCall threads)


def peel_cli_json(stdout: str) -> tuple[str, dict | None, bool]:
    """b2 §1a: peel a `claude -p --output-format json` envelope -> (text, usage|None, is_error).
    Not JSON / truncated -> (stdout unchanged, None, False): treated as today, usage missing.
    `result` missing or not a string -> RuntimeError (a failure, NOT an empty reply).
    usage = the four token fields (ints, separate) + num_turns when present; None if the envelope has none."""
    try:
        env = json.loads(stdout)
    except ValueError:
        return stdout, None, False
    if not isinstance(env, dict):
        return stdout, None, False
    res = env.get("result")
    if not isinstance(res, str):
        raise RuntimeError("Claude JSON reply has no text `result` (got "
                           f"{type(res).__name__}; subtype {str(env.get('subtype'))[:40]})")
    u = env.get("usage") if isinstance(env.get("usage"), dict) else None
    usage = None
    if u is not None:
        usage = {k: int(u[k]) for k in USAGE_FIELDS if isinstance(u.get(k), (int, float))}
        if isinstance(env.get("num_turns"), int):
            usage["num_turns"] = env["num_turns"]
        usage = usage or None
    cost = env.get("total_cost_usd")               # D-5-4: the CLI's own (API-equivalent) cost for this call
    if isinstance(cost, (int, float)) and not isinstance(cost, bool) and cost >= 0:
        usage = dict(usage or {})
        usage["cost_usd"] = float(cost)
    return res, usage, bool(env.get("is_error"))


def _json_output(cmd: list[str]) -> bool:
    """True when the cmd asks for `--output-format json`, split (`--output-format json`) or `=json` form."""
    for i, x in enumerate(cmd):
        if x == "--output-format":
            return cmd[i + 1:i + 2] == ["json"]
        if x.startswith("--output-format="):
            return x.split("=", 1)[1] == "json"
    return False


def take_usage() -> dict | None:
    """The usage info of the last CLI call made on THIS thread (then cleared). None if no call recorded one."""
    info = getattr(_usage_tls, "info", None)
    _usage_tls.info = None
    return info


_isolation_warned = False
_bwrap_works: dict[str, bool] = {}


def _bwrap_starts(bw: str) -> bool:
    """One real start per process (release review 2026-12-29: no fallback when bwrap is present but cannot start,
    e.g. user namespaces disabled). Cached."""
    if bw not in _bwrap_works:
        try:
            r = subprocess.run([bw, "--dev-bind", "/", "/", "--die-with-parent", "--", "true"],
                               capture_output=True, timeout=20)
            _bwrap_works[bw] = r.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            _bwrap_works[bw] = False
    return _bwrap_works[bw]


def build_hidden_dirs(cmd: list[str], a: dict | None = None) -> list[Path]:
    """Folders a build turn must not see: SECRET_DIRS, the member's/config's "build_hide_dirs", and the claude_cli
    account folders (logins) when claude_cli is installed and the builder is not the claude program itself (release
    review 2026-12-29: Claude logins were readable from grok/agy build shells). Symlinks are resolved."""
    from .config import SECRET_DIRS
    want = [Path(d).expanduser() for d in SECRET_DIRS]
    want += [Path(d).expanduser() for d in ((a or {}).get("build_hide_dirs") or ())]
    want += [Path(d).expanduser() for d in os.environ.get("DTV9_BUILD_HIDE_DIRS", "").split(os.pathsep) if d]  # 1d
    cc = optional("claude_cli")
    acc = getattr(cc, "ACCOUNTS", None) if cc else None
    if acc and Path(cmd[0]).name != "claude":
        want.append(Path(acc))
    out: list[Path] = []
    for p in want:
        try:
            r = p.resolve()
        except OSError:
            continue
        if r.is_dir() and r not in out:
            out.append(r)
    return out


def isolate_build(cmd: list[str], cwd: Path, a: dict | None = None, only_env: bool = False) -> list[str]:
    """Run a WRITING (build) call with the secret/key folders hidden at the OS level (bubblewrap: an empty tmpfs over
    each one). A CLI's own permission rules only cover its file tools; a shell command can still read any file
    (agy canary 2026-12-28: deny rules + --sandbox, `cat` still leaked). Generic: every builder, any vendor.
    Off with the member key "isolate_builds": false or DTV9_NO_ISOLATION=1. No bwrap, or a bwrap that cannot start:
    a warning, run as before."""
    global _isolation_warned
    if (a or {}).get("isolate_builds", True) is False or os.environ.get("DTV9_NO_ISOLATION") == "1":
        return cmd
    bw = shutil.which("bwrap")
    if not bw or not _bwrap_starts(bw):
        if not _isolation_warned:
            warn(("bubblewrap (bwrap) not found" if not bw else "bubblewrap (bwrap) cannot start here")
                 + ": build turns can read your key folders through shell commands. "
                 "Install/enable it (apt install bubblewrap) to hide them.")
            _isolation_warned = True
        return cmd
    proj = Path(cwd).resolve()
    hide = []
    dirs = build_hidden_dirs(cmd, a)
    if only_env:                                                # read-only turn during a benchmark: gold only
        env = {Path(d).expanduser().resolve() for d in os.environ.get("DTV9_BUILD_HIDE_DIRS", "").split(os.pathsep) if d}
        dirs = [p for p in dirs if p in env]
    for p in dirs:
        if not (proj == p or p in proj.parents):                # never hide the project
            hide += ["--tmpfs", str(p)]
    return [bw, "--dev-bind", "/", "/", *hide, "--die-with-parent", "--", *cmd]


def _run_cli_once(a: dict, prompt: str, can_write: bool, cwd: Path, read_dirs=()) -> str | None:
    _usage_tls.info = None                      # never report a previous call's usage for this one
    cmd, stdin = build_command(a, prompt, can_write, cwd, read_dirs)
    timeout = a.get("timeout", 1800)
    prompt_file = None
    if Path(cmd[0]).name == "grok" and "--prompt-file" not in cmd:
        fd, prompt_file = tempfile.mkstemp(prefix="dtv9-grok-", suffix=".txt")
        with os.fdopen(fd, "w") as fh:
            fh.write(prompt)
        cmd = [*cmd, "--prompt-file", prompt_file]
        stdin = None
    cc = optional("claude_cli") if Path(cmd[0]).name == "claude" else None   # only Claude goes through claude_cli
    if Path(cmd[0]).name == "claude":
        _usage_tls.info = {"claude": True, "usage": None}   # a failed / timed-out call is still a Claude call
    # boss trio 12-30 (Grok): read-only turns have Read/Grep/Glob too, so while a benchmark hides folders (gold tests,
    # DTV9_BUILD_HIDE_DIRS) they run isolated as well, with ONLY those folders hidden (their logins stay visible)
    if can_write:
        run_cmd = isolate_build(cmd, cwd, a)
    elif os.environ.get("DTV9_BUILD_HIDE_DIRS"):
        run_cmd = isolate_build(cmd, cwd, a, only_env=True)
    else:
        run_cmd = cmd
    try:
        if Path(cmd[0]).name == "claude" and cc is not None and hasattr(cc, "run_command"):
            try:
                r = cc.run_command(run_cmd, input=stdin, cwd=cwd, timeout=timeout,
                                   env=tool_env(a.get("pass_env", ())), seat="debate-team")
            except cc.ClaudeLimitError as e:
                raise RuntimeError(f"exit 1: {e}") from None
        else:
            r = run_group(run_cmd, input=stdin, cwd=cwd, timeout=timeout, env=tool_env(a.get("pass_env", ())))
    except (subprocess.TimeoutExpired, TimeoutError):
        raise RuntimeError(f"timed out after {timeout}s") from None
    except OSError as e:
        raise RuntimeError(f"could not run {cmd[0]}: {e}") from None
    finally:
        if prompt_file:
            try:
                os.unlink(prompt_file)
            except OSError:
                pass
    out = (r.stdout or "").strip()
    if Path(cmd[0]).name == "claude" and _json_output(cmd) and out:
        out, usage, is_err = peel_cli_json(out)          # before the empty / exit / limit checks (§1a)
        out = out.strip()
        _usage_tls.info = {"claude": True, "usage": usage}
        if is_err:                                         # same wording as the limit path above: is_limit_error
            err = RuntimeError(f"exit {r.returncode or 1}: {out[:300]}")
            err.output, err.stderr_tail = out, "\n".join((r.stderr or "").strip().splitlines()[-8:])
            raise err
    elif Path(cmd[0]).name == "claude":
        _usage_tls.info = {"claude": True, "usage": None}
    if not out and "auto-denied" in (r.stderr or ""):
        return None
    if not out and r.returncode == 0:
        raise RuntimeError("returned an empty reply: " + "\n".join((r.stderr or "").strip().splitlines()[-3:])[:300])
    if r.returncode != 0:
        tail = "\n".join((r.stderr or "").strip().splitlines()[-8:])
        err = RuntimeError(f"exit {r.returncode}: " + (out[:300] if out else tail))
        err.output, err.stderr_tail = out, tail
        raise err
    return out


def run_cli(a: dict, prompt: str, can_write: bool, cwd: Path, read_dirs=()) -> str:
    out = _run_cli_once(a, prompt, can_write, cwd, read_dirs)
    if out is None and call_probe.get():
        raise RuntimeError("its reply was blocked (it tried a tool not allowed in this turn)")
    if out is None:   # agy drops the reply when a tool was auto-denied: ask again, text only
        out = _run_cli_once(a, prompt + "\n\nIMPORTANT: your previous attempt was discarded because you tried a tool "
                            "that is not allowed in this turn (only reading files is). Reply in text only.",
                            can_write, cwd, read_dirs)
        if out is None:
            raise RuntimeError("its reply was blocked twice (it kept trying a tool not allowed in this turn)")
    return out


_KEY_ERR = re.compile(r"HTTP (402|429)|insufficient.balance|quota", re.I)


def _post(a: dict, body: dict) -> dict:
    aiapi = optional("sharedlib.aiapi")
    if aiapi is None:
        raise RuntimeError("sharedlib not installed (needed for API members)")
    key = a.get("_key") or os.environ.get(a.get("api_key_env", ""), "")
    try:
        return aiapi.post({**a, "_key": key}, body, timeout=a.get("timeout", 600), ua="dtv9/4.0")
    except RuntimeError as e:
        if not _KEY_ERR.search(str(e)):
            raise
        for r in a.get("routes") or []:                  # out of credit on this key: the member's next route
            k2 = aiapi.route_key(r, "debating")
            if k2 and k2 != key:
                try:
                    return aiapi.post({**a, **r, "_key": k2}, {**body, "model": r.get("model", body.get("model"))},
                                      timeout=a.get("timeout", 600), ua="dtv9/4.0")
                except RuntimeError as e2:  # noqa: PERF203
                    if not _KEY_ERR.search(str(e2)):
                        raise
        raise


def _tool_args(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        v = json.loads(raw or "{}")
        return v if isinstance(v, dict) else {}
    except (TypeError, json.JSONDecodeError):
        return {}


def run_api(a: dict, system: str, prompt: str, ws: Workspace | None, can_write: bool, max_steps: int,
            max_out: int | None = None) -> str:
    ollama = a.get("api") == "ollama"
    if ollama:
        ol = optional("sharedlib.ollama")
        if ol is None:
            raise RuntimeError("sharedlib not installed (needed for local models)")
    else:
        a = api_route(a) or a
    messages = [{"role": "system", "content": system}, {"role": "user", "content": prompt}]
    use_tools = ws is not None and (not ollama or bool(a.get("tools")))
    if ws:
        ws.can_write = can_write
    tools = (READ_TOOLS + WRITE_TOOLS) if can_write else READ_TOOLS
    for step in range(max_steps + 1):
        offer = tools if (use_tools and step < max_steps) else None
        if ollama:
            try:
                msg = ol.chat_message(a["model"], messages, tools=offer, think=a.get("think", False),
                                      keep_alive="30m", options={"num_ctx": a.get("num_ctx", 16384),
                                               **({"num_predict": max_out} if max_out else {})},
                                      timeout=a.get("timeout", 2400), base=a["base_url"])
            except ol.OllamaError as e:
                raise RuntimeError(str(e)) from None
        else:
            body = {"model": a["model"], "messages": messages}
            if "temperature" in a:
                body["temperature"] = a["temperature"]
            if max_out:
                body["max_tokens"] = max_out
            if offer:
                body["tools"] = offer
            msg = _post(a, body)["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        if not calls or not ws:
            return THINK_RE.sub("", msg.get("content") or "").strip()
        messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
        for call in calls:
            fn = call.get("function", {})
            result = ws.run(fn.get("name", ""), _tool_args(fn.get("arguments")))
            if ollama:
                messages.append({"role": "tool", "tool_name": fn.get("name", ""), "content": result})
            else:
                messages.append({"role": "tool", "tool_call_id": call.get("id", ""), "content": result})
    raise RuntimeError("stopped: reached the tool-step limit without a final answer")


class Runner:
    """The real member caller. The Room only sees `call(name, prompt, system=, can_write=, cwd=)`;
    tests pass a fake with the same signature instead (no AI or network calls in tests)."""

    def __init__(self, cfg: dict, confirm: Callable[[str], str] | None = None,
                 log: Callable[[str, str], None] | None = None):
        self.cfg, self.confirm, self.log = cfg, confirm, log or (lambda n, m: None)

    take_usage = staticmethod(take_usage)   # Room reads it right after the call, on the same thread

    def __call__(self, name: str, prompt: str, *, system: str, can_write: bool, cwd: Path) -> str:
        a = self.cfg["agents"][name]
        if call_timeout.get():
            a = {**a, "timeout": call_timeout.get()}
        _usage_tls.info = None
        if a["type"] == "cli":
            text = run_cli(a, prompt, can_write, cwd, self.cfg.get("read_dirs") or ())
        elif a["type"] == "voice":
            text = run_voice(a, system, prompt, can_write, cwd)
        else:
            body = prompt[len(system):].lstrip() if prompt.startswith(system) else prompt
            pr = call_probe.get()
            ws = None if pr else Workspace(cwd, name, self.cfg, confirm=self.confirm, log=lambda m: self.log(name, m))
            text = run_api(a, system, body, ws, can_write, self.cfg.get("max_tool_steps", 30),
                           max_out=(pr or {}).get("max_out"))
        return check_reply(text)
