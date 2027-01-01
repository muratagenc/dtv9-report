"""Terminal output: colours, warnings, a spinner, and asking the human (all spinner-safe).

New in v3: a QUIET mode scoped per caller with a ContextVar (v2 printed straight to stdout and kept the spinner
in a class global, ui.py:31-60). SDK callers and `--json` run inside `quiet_scope()`: nothing is printed, no
spinner starts, and ask() answers "" (= no) because there is no human. Two SDK calls on different threads don't
affect each other; worker threads started by the room copy the caller's context (room.MemberCall).
"""
from __future__ import annotations

import contextlib
import contextvars
import os
import re
import shutil
import sys
import threading
import time

UI_LOCK = threading.Lock()
ANSI_RE = re.compile(r"\033\[[0-9;]*m")
_QUIET: contextvars.ContextVar[bool] = contextvars.ContextVar("dtv9_quiet", default=False)


def is_quiet() -> bool:
    return _QUIET.get()


@contextlib.contextmanager
def quiet_scope(on: bool = True):
    tok = _QUIET.set(bool(on) or _QUIET.get())
    try:
        yield
    finally:
        _QUIET.reset(tok)


def use_color() -> bool:
    return sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def c(text: str, color: int | None = None, bold: bool = False, dim: bool = False) -> str:
    if not use_color():
        return text
    codes = (["1"] if bold else []) + (["2"] if dim else []) + ([f"38;5;{color}"] if color is not None else [])
    return f"\033[{';'.join(codes)}m{text}\033[0m" if codes else text


def _clear_line() -> None:
    if Spinner.current and sys.stdout.isatty():
        sys.stdout.write("\r\033[K")


def _out(msg: str) -> None:
    if is_quiet():
        return
    with UI_LOCK:
        _clear_line()
        print(msg)
        sys.stdout.flush()


def info(msg: str) -> None:
    _out(c(msg, 245))


def warn(msg: str) -> None:
    _out(c(msg, 214))


def say(msg: str) -> None:
    _out(msg)


def fit_label(label: str) -> str:
    """Keep the spinner on ONE screen line (a wrapped spinner line scrolls forever)."""
    room = max(10, shutil.get_terminal_size((80, 24)).columns - 10)
    plain = ANSI_RE.sub("", label)
    return label if len(plain) <= room else plain[:room - 1] + "…"


class Spinner:
    current: "Spinner | None" = None

    def __init__(self, label: str):
        self.label, self._stop, self.paused = label, threading.Event(), threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)
        self.quiet = is_quiet()

    def _run(self) -> None:
        frames, start, i = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏", time.time(), 0
        while not self._stop.wait(0.12):
            if self.paused.is_set():
                continue
            with UI_LOCK:
                sys.stdout.write(f"\r\033[K{c(frames[i % len(frames)], 245)} {fit_label(self.label)} "
                                 f"{c(f'{time.time() - start:.0f}s', 240)} ")
                sys.stdout.flush()
            i += 1

    def __enter__(self) -> "Spinner":
        if self.quiet:                       # quiet callers never touch the shared spinner slot
            return self
        Spinner.current = self
        if sys.stdout.isatty():
            self._t.start()
        return self

    def __exit__(self, *_) -> None:
        if self.quiet:
            return
        if Spinner.current is self:
            Spinner.current = None
        self._stop.set()
        if self._t.is_alive():
            self._t.join()
            sys.stdout.write("\r\033[K")
            sys.stdout.flush()


def ask(question: str) -> str:
    """Ask the human something while a spinner may be running. EOF (no terminal) or quiet mode counts as 'no'."""
    if is_quiet():
        return ""
    sp = Spinner.current
    if sp:
        sp.paused.set()
    try:
        with UI_LOCK:
            sys.stdout.write("\r\033[K")
            try:
                return input(question)
            except EOFError:
                return ""
    finally:
        if sp:
            sp.paused.clear()
