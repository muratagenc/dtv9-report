"""Run a child program in its OWN process group, and kill the whole group on timeout or Ctrl-C.

v2 gap (decisions.md, "Timed-out processes can be left running"): v2 used subprocess.run(..., timeout=,
start_new_session=True). On timeout subprocess.run kills only the direct child, and because the child is in a
new session Ctrl-C never reaches its children either, so grandchildren (node helpers, test runners, `sleep`)
were orphaned. run_group() kills the whole group (SIGTERM, then SIGKILL after a grace period).

Scope: only processes dtv9 starts itself (CLI members other than claude-through-claude_cli, the test command,
API members' run_command, probes). claude_cli.run_command uses plain subprocess.run with no process group
(claude_cli/__init__.py:571) and can't be fixed from here: logged as a claude_cli backlog request.

Rule 2: generic, not tied to debating -> a sharedlib candidate (needs Lead's OK; sharedlib is outside this project).
"""
from __future__ import annotations

import os
import signal
import subprocess

GRACE = 2.0


def kill_group(p: subprocess.Popen, grace: float = GRACE) -> None:
    """SIGTERM the child's process group, wait `grace` seconds, then SIGKILL whatever is left."""
    try:
        pgid = os.getpgid(p.pid)
    except (ProcessLookupError, OSError):
        pgid = None
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            if pgid is not None:
                os.killpg(pgid, sig)
            else:
                p.send_signal(sig)
        except (ProcessLookupError, OSError):
            pass
        try:
            p.wait(timeout=grace)
            if sig == signal.SIGTERM and pgid is not None:
                try:                       # the leader is gone; make sure no group member survives SIGTERM
                    os.killpg(pgid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    pass
            return
        except subprocess.TimeoutExpired:
            continue


def run_group(cmd, *, input: str | None = None, cwd=None, env=None, timeout: float | None = None,
              shell: bool = False) -> subprocess.CompletedProcess:
    """Like subprocess.run(capture_output=True, text=True) but the child gets its own process group, and on
    timeout / Ctrl-C / any error the WHOLE group is killed. Raises subprocess.TimeoutExpired on timeout."""
    p = subprocess.Popen(cmd, stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, cwd=cwd, env=env,
                         shell=shell, start_new_session=True)
    try:
        out, err = p.communicate(input=input, timeout=timeout)
    except subprocess.TimeoutExpired:
        kill_group(p)
        try:
            p.communicate(timeout=GRACE)
        except (subprocess.TimeoutExpired, ValueError, OSError):
            pass
        raise subprocess.TimeoutExpired(cmd, timeout) from None
    except BaseException:                  # Ctrl-C or anything else: never leave the group running
        kill_group(p)
        raise
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)
