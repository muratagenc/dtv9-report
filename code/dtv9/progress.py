"""Live progress reporting for long debates + phone/desktop alerts (v4 improvement #7).

Why: a 1-hour debate showed nothing in the All Bots console until it finished.
Now every run writes `<DTV9_HOME>/progress.json` (and `<DTV9_HOME>/runs/<stamp>.progress.json`) using the
same JSON shape as `sharedlib.progress.Progress` PLUS debate-specific fields (`round`, `total_rounds`,
`speaker`, `phase`, `elapsed_s`, `status_line`), e.g.:
    "tradebot4: round 2 of 2, gemini speaking, 23 min"

`dtv9 status [--home DIR] [--json]` prints the current live status line cleanly.
Optional phone alerts (`--notify` / `notify_on_done`) use `sharedlib.notify.Notifier` on completion and
`sharedlib.alert.needed` when human input is urgently needed (both guarded and injectable for tests).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import threading
import time
from pathlib import Path
from typing import Callable

from .config import atomic_write
from .runner import optional


def _now_iso(ts: float | None = None) -> str:
    return dt.datetime.fromtimestamp(ts if ts is not None else time.time()).isoformat(timespec="seconds")


def _fmt_elapsed(secs: float) -> str:
    secs = max(0.0, float(secs))
    if secs < 60:
        return f"{int(round(secs))}s"
    mins = int(round(secs / 60))
    if mins < 60:
        return f"{mins} min"
    hrs, rem = divmod(mins, 60)
    return f"{hrs}h {rem}m" if rem else f"{hrs}h"


def pid_alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def format_live_line(d: dict) -> str:
    """Format a compact one-line progress summary for the All Bots console or `dtv9 status`."""
    if not d:
        return "No dtv9 run recorded yet."
    proj = d.get("project") or d.get("title") or "dtv9"
    elapsed = _fmt_elapsed(float(d.get("elapsed_s") or 0))
    if d.get("finished"):
        note = d.get("stage") or "finished"
        return f"{proj}: {note}, {elapsed}"
    running = pid_alive(d.get("pid"))
    prefix = "" if running else "[stopped] "
    phase = d.get("phase") or d.get("stage") or "running"
    speaker = d.get("speaker") or d.get("current") or ""
    rd, tot = int(d.get("round") or 0), int(d.get("total_rounds") or 0)
    if phase == "round" and rd and tot:
        step = f"round {rd} of {tot}"
    elif phase == "round" and rd:
        step = f"round {rd}"
    else:
        step = phase
    who = f", {speaker}" if speaker else ""
    return f"{prefix}{proj}: {step}{who}, {elapsed}"


class DebateProgress:
    """Thread-safe live progress writer compatible with `sharedlib.progress.read/render`."""

    def __init__(self, home: Path, *, session: str, project: str = "", total_rounds: int = 1,
                 now: Callable[[], float] = time.time):
        self.home = Path(home)
        self.path = self.home / "progress.json"
        self.run_path = self.home / "runs" / f"{session}.progress.json"
        self.now = now
        self._t0 = now()
        self._lock = threading.Lock()
        self.data: dict = {
            "title": f"dtv9: {project}" if project else "dtv9",
            "project": project or "debate",
            "session": session,
            "pid": os.getpid(),
            "started": _now_iso(self._t0),
            "updated": _now_iso(self._t0),
            "phase": "starting",
            "stage": "starting",
            "round": 0,
            "total_rounds": max(1, int(total_rounds)),
            "speaker": "",
            "done": 0,
            "total": 0,
            "current": "",
            "elapsed_s": 0.0,
            "finished": False,
            "stages": [],
            "status_line": "",
        }
        self._flush()

    def _flush(self) -> None:
        cur = self.now()
        self.data["updated"] = _now_iso(cur)
        self.data["elapsed_s"] = round(max(0.0, cur - self._t0), 1)
        self.data["status_line"] = format_live_line(self.data)
        payload = json.dumps(self.data, indent=1)
        for p in (self.path, self.run_path):
            try:
                atomic_write(p, payload)
            except OSError:
                pass

    def update(self, *, phase: str | None = None, stage: str | None = None, round_no: int | None = None,
               total_rounds: int | None = None, speaker: str | None = None, done: int | None = None,
               total: int | None = None, current: str | None = None) -> None:
        with self._lock:
            prev_stage = self.data.get("stage")
            if stage is not None and stage != prev_stage and prev_stage and prev_stage != "starting":
                self.data["stages"].append(f"{prev_stage}: {self.data['done']}/{self.data['total'] or '-'}")
            if phase is not None:
                self.data["phase"] = phase
            if stage is not None:
                self.data["stage"] = stage
            if round_no is not None:
                self.data["round"] = int(round_no)
            if total_rounds is not None:
                self.data["total_rounds"] = max(1, int(total_rounds))
            if speaker is not None:
                self.data["speaker"] = speaker
            if done is not None:
                self.data["done"] = int(done)
            if total is not None:
                self.data["total"] = int(total)
            if current is not None:
                self.data["current"] = current[:160]
            self._flush()

    def add_call(self, *, prompt_bytes: int, output_bytes: int, usage: dict | None = None,
                 est_tokens: int | None = None) -> None:
        """b2 §1a: running token totals for this run (extra keys; status_line unchanged)."""
        with self._lock:
            t = self.data.setdefault("tokens", {"calls": 0, "prompt_bytes": 0, "output_bytes": 0,
                                                 "input_tokens": 0, "cache_creation_input_tokens": 0,
                                                 "cache_read_input_tokens": 0, "output_tokens": 0,
                                                 "est_tokens": 0, "usage_missing": 0})
            t["calls"] += 1
            t["prompt_bytes"] += int(prompt_bytes)
            t["output_bytes"] += int(output_bytes)
            if usage:
                for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens"):
                    t[k] += int(usage.get(k, 0))
            elif est_tokens is None:
                t["usage_missing"] += 1
            if est_tokens is not None:
                t["est_tokens"] += int(est_tokens)
            self._flush()

    def finish(self, *, exit_code: int, verdict: str | None = None, error: str | None = None) -> None:
        with self._lock:
            bits = [f"finished (exit {exit_code})"]
            if verdict:
                bits.append(f"verdict {verdict}")
            if error:
                bits.append(error[:80])
            note = ", ".join(bits)
            prev = self.data.get("stage")
            if prev and prev != "starting":
                self.data["stages"].append(f"{prev}: {self.data['done']}/{self.data['total'] or '-'}")
            self.data.update(phase="done", stage=note, finished=True, speaker="", current="")
            self._flush()


def read_progress(home: Path) -> dict:
    p = Path(home) / "progress.json"
    try:
        d = json.loads(p.read_text())
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def notify_done(home: Path, project: str, res, elapsed_s: float, *, sender=None) -> bool:
    """Send a phone alert when a debate finishes (via sharedlib.notify.Notifier if installed). Never raises."""
    title = f"dtv9 {'OK' if res.ok else 'FAILED'}: {project or 'debate'}"
    bits = [f"exit {res.exit_code}", _fmt_elapsed(elapsed_s)]
    if getattr(res, "verdict", None):
        bits.append(f"verdict {res.verdict}")
    if getattr(res, "fix_loops_used", 0):
        bits.append(f"fix loops {res.fix_loops_used}")
    if getattr(res, "error", None):
        bits.append(str(res.error)[:120])
    body = " · ".join(bits)
    if sender is not None:
        return bool(sender(title, body))
    mod = optional("sharedlib.notify")
    if mod is None or not hasattr(mod, "Notifier"):
        return False
    try:
        n = mod.Notifier.for_project("dtv9", Path(home) / "logs")
        prio = n.NORMAL if res.ok else n.HIGH
        return bool(n.send(title, body, priority=prio, once_a_day=False))
    except Exception:  # noqa: BLE001
        return False


def notify_needed(project: str, title: str, message: str, *, alert_fn=None) -> bool:
    """Urgent human-needed alert (phone + flashing window via sharedlib.alert.needed). Never raises."""
    if alert_fn is not None:
        return bool(alert_fn(title, message, project or "dtv9"))
    mod = optional("sharedlib.alert")
    if mod is None or not hasattr(mod, "needed"):
        return False
    try:
        return bool(mod.needed(title, message, project=project or "dtv9"))
    except Exception:  # noqa: BLE001
        return False


def status_main(argv: list[str]) -> int:
    """`dtv9 status [--home DIR] [--json]`: print the live progress line for the latest/running debate."""
    import argparse
    from .config import home_dir

    ap = argparse.ArgumentParser(prog="dtv9 status", description="show live progress of the running or latest dtv9 debate")
    ap.add_argument("--home", metavar="DIR")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    d = read_progress(home_dir(args.home))
    if d and not d.get("finished"):
        d = {**d, "alive": pid_alive(d.get("pid")), "status_line": format_live_line(d)}
    if args.json:
        print(json.dumps(d or {"status_line": "No dtv9 run recorded yet."}, indent=1))
        return 0
    print(format_live_line(d))
    return 0
