"""b5 (design2 §2, §1e + review A2/A4): optional local compactor + deterministic restore guard.

Default OFF (`compact: false`). When on, a member's turn is queued for a summary by the local `compactor_model`
right after it is written. Summaries live ONLY in this object's memory and, once frozen, inside the frozen chunk
bytes (prefix.FrozenStore); the transcript, `.md` log and `entry["text"]` are never edited.

A2 (freeze once in final form): `take()` is called by FrozenStore.freeze for each entry being frozen. Under one
lock it marks the entry frozen and returns its accepted summary (or None -> full text). A summary that finishes
after that is discarded, so frozen bytes never change.

No swaps (§2, A4): the job takes the machine-wide Ollama turn with wait_s=0 (busy -> skip, no retry), and INSIDE
that lock checks `/api/ps`: it runs only when the compactor model is already the (only) seated model. Nothing
loaded, any other model loaded (gemma, another qwen) or an unreadable `/api/ps` -> skip. The call then uses
`exclusive=False`, so sharedlib does not take a second lock nor call free_memory (which would unload others).
Limitation: a compact that has STARTED holds the turn lock until it ends (<= `timeout`); a member's local turn
queued behind it waits that long (decisions D-b5-4).

Restore guard (deterministic): split the original into sentences; a sentence is protected when it carries a cite,
number, [unverified]/[hypothesis] tag or negation. A protected sentence whose cite/number/tag token is missing from
the summary is appended verbatim (original order, once). If the summary has fewer negations than the original, every
negation sentence not already present verbatim is appended too (best effort: a rephrased flip such as "does not
pass" -> "passes" with the negation count kept equal is NOT caught; see the test). After restore, a result
>= 90% of the original length (Python chars) is rejected -> full text.
"""
from __future__ import annotations

import hashlib
import queue
import re
import threading
import time
from typing import Callable

from .evidence import _CITE_RE, _CLAIM_NUM_RE

MIN_CHARS = 1500          # shorter turns are not worth a local call
MAX_RATIO = 0.9
TIMEOUT_S = 180
NUM_PREDICT = 1200
IDLE_S = 5.0              # background worker exits after this long with an empty queue
MARK = "[compacted by the local model; cited/numeric/negated sentences kept verbatim]\n"

_SENT_RE = re.compile(r"(?<=[.!?])[ \t]+|\n+")
_NUM_RE = re.compile(r"(?<![\w.])\d+(?:[.,]\d+)*%?(?![\w])")
_TAG_RE = re.compile(r"\[(?:unverified|hypothesis)\]", re.I)
_NEG_RE = re.compile(r"\b(?:not|no|never|none|cannot|without|neither|nor)\b|n't\b", re.I)
_THINK_RE = re.compile(r"(?is)<think>.*?</think>")

PROMPT = ("Summarize this debate turn in at most a third of its length. Keep every file:line cite, every number, "
          "every [unverified]/[hypothesis] tag and every negation exactly. No preamble.\n\n")


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_RE.split(text) if s and s.strip()]


def _tokens(s: str) -> set[str]:
    toks = {m.group(0).strip() for m in _CITE_RE.finditer(s)} | {m.group(0) for m in _CLAIM_NUM_RE.finditer(s)}
    toks |= {m.group(0) for m in _NUM_RE.finditer(s)}
    toks |= {m.group(0).lower() for m in _TAG_RE.finditer(s)}
    return {t for t in toks if t}


def _has(summary: str, tok: str) -> bool:
    """Token present as a whole token (12 does not match inside 120 or 1.2)."""
    return re.search(r"(?<![\w.])" + re.escape(tok) + r"(?![\w]|\.\d)", summary, re.I) is not None


def restore(original: str, summary: str) -> str | None:
    """Deterministic guard. -> summary with dropped protected sentences appended, or None (use full text)."""
    summary = _THINK_RE.sub("", summary or "").strip()
    if not summary:
        return None
    sents = sentences(original)
    neg_drop = len(_NEG_RE.findall(summary)) < len(_NEG_RE.findall(original))
    add: list[str] = []
    for s in sents:
        if s in summary or s in add:
            continue
        if any(not _has(summary, t) for t in _tokens(s)) or (neg_drop and _NEG_RE.search(s)):
            add.append(s)
    out = summary + ("\n" + "\n".join(add) if add else "")
    if any(not _has(out, t) for t in _tokens(original)):
        return None                                   # defensive: guard could not keep a token
    if len(out) >= MAX_RATIO * len(original):
        return None
    return out


def _key(entry: dict) -> str:
    """Identity of one transcript entry (speaker + round + kind + text); survives resume (no object ids)."""
    raw = "\x1f".join(str(entry.get(k)) for k in ("speaker", "round", "kind")) + "\x1f" + (entry.get("text") or "")
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


class Compactor:
    def __init__(self, cfg: dict, *, ollama=None, record: Callable[..., None] | None = None,
                 background: bool = True):
        self.model = str(cfg.get("compactor_model") or "").strip()
        self.enabled = bool(cfg.get("compact")) and bool(self.model)
        self.min_chars = int(cfg.get("compact_min_chars", MIN_CHARS))
        self._ol = ollama
        self._record = record
        self._lock = threading.Lock()
        self._done: dict[str, str] = {}       # key -> accepted summary
        self._frozen: set[str] = set()
        self._q: queue.Queue = queue.Queue()
        self._background = background
        self.idle_s = IDLE_S
        self._worker: threading.Thread | None = None
        self._wlock = threading.Lock()        # guards worker start/exit so no job is orphaned in the idle window
        self.skips: list[str] = []            # reasons, newest last (tests / doctor)

    # -- queue -------------------------------------------------------------------------------------------------
    def submit(self, entry: dict) -> bool:
        if not self.enabled or entry.get("kind") != "msg" or len(entry.get("text") or "") < self.min_chars:
            return False
        with self._wlock:
            self._q.put((_key(entry), entry["text"], entry.get("speaker", "?"), entry.get("round")))
            if self._background and self._worker is None:
                self._worker = threading.Thread(target=self._loop, name="dtv9-compact", daemon=True)
                self._worker.start()
        return True

    def _loop(self) -> None:
        while True:
            try:
                job = self._q.get(timeout=self.idle_s)
            except queue.Empty:
                with self._wlock:
                    if self._q.empty():
                        self._worker = None
                        return
                continue
            self._run(*job)

    def pump(self) -> int:
        """Run every queued job now (tests / foreground)."""
        n = 0
        while True:
            try:
                job = self._q.get_nowait()
            except queue.Empty:
                return n
            self._run(*job)
            n += 1

    # -- one job -----------------------------------------------------------------------------------------------
    def _skip(self, reason: str, rnd) -> None:
        self.skips.append(reason)
        if self._record:
            try:
                self._record(kind="skip", reason=reason, round_no=rnd)
            except Exception:
                pass

    def _run(self, key: str, text: str, speaker: str, rnd) -> None:
        with self._lock:
            if key in self._frozen or key in self._done:
                return
        try:
            ol = self._ol
            if ol is None:
                from sharedlib import ollama as ol      # imported only when compaction is on and a job runs
            t0 = time.time()
            with ol.turn(wait_s=0):
                seated = ol.loaded()
                if not seated:
                    return self._skip("compact: no model seated (or /api/ps unreadable); not loading one", rnd)
                if not all(ol.same(m, self.model) for m in seated):
                    return self._skip(f"compact: other model seated ({', '.join(seated)[:80]}); no swap", rnd)
                with self._lock:
                    if key in self._frozen:
                        return
                msg = ol.chat_message(self.model, [{"role": "user", "content": PROMPT + text}],
                                      think=False, exclusive=False, timeout=TIMEOUT_S, keep_alive="30m",
                                      options={"temperature": 0.2, "num_predict": NUM_PREDICT})
            raw = msg.get("content") if isinstance(msg, dict) else None
            out = restore(text, raw if isinstance(raw, str) else "")
            if self._record:
                try:
                    self._record(kind="call", prompt_bytes=len((PROMPT + text).encode()),
                                 output_bytes=len((raw or "").encode("utf-8", "replace")), ok=out is not None,
                                 round_no=rnd, secs=time.time() - t0)
                except Exception:
                    pass
            if out is None:
                return self._skip("compact: summary rejected by the restore guard / 90% rule", rnd)
            with self._lock:
                if key not in self._frozen:          # A2: a late summary never replaces frozen text
                    self._done[key] = out
        except Exception as e:                        # OllamaBusy, timeouts, bad replies: never reach the debate
            self._skip(f"compact: {type(e).__name__}: {str(e)[:120]}", rnd)

    # -- freeze hook (A2) --------------------------------------------------------------------------------------
    def take(self, entry: dict) -> str | None:
        """Called once per entry at freeze time: final form = accepted summary or None (full text)."""
        key = _key(entry)
        with self._lock:
            self._frozen.add(key)
            return self._done.get(key)


def render_compacted(entry: dict, summary: str) -> dict:
    return {**entry, "text": MARK + summary}
