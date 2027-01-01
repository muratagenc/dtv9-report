"""Thin adapter to the d8lang library (roadmap b2, backlog item 4). Generic: no member or vendor names.

`lang` is OFF by default, and off means byte-identical prompts (nothing here is called). When on:
- the shared prefix carries the D8 codebook (d8lang.system_prompt), once, in the cacheable part;
- team memory and fact-check findings are written as D8 memory lines BY CODE (no model call, always valid D8);
  the English stays in the database / findings rows for search, checkers and the human;
- transcript entries that carry a checked "d8" text (b3) are shown in D8, all others in English.
If d8lang cannot be imported, lang stays off and the doctor says why.
"""
from __future__ import annotations

try:
    import d8lang
    from d8lang import codebook as _cb, memory as _mem
except ImportError:          # pragma: no cover - exercised by test_lang via monkeypatch
    d8lang = None
    _cb = _mem = None

MEMORY_ACTS = {"fact": "claim", "decision": "choose", "lesson": "note"}


def available() -> bool:
    return d8lang is not None


def enabled(cfg: dict) -> bool:
    return bool(cfg.get("lang")) and available()


def version(cfg: dict) -> str:
    return str(cfg.get("lang_version") or _cb.DEFAULT)


def prefix(cfg: dict) -> str:
    """The codebook block for the shared prefix ('' when lang is off)."""
    return _cb.system_prompt(version(cfg)) if enabled(cfg) else ""


def memory_line(row: tuple, cfg: dict) -> str:
    """One team-memory row (memory.MemoryStore.retrieve column order) as a D8 memory line."""
    rid, kind, text, status, cite, how, _path, _sha, session = row[:9]
    return _mem.format_item(_mem.Item(
        id=f"#m{rid}", act=MEMORY_ACTS.get(kind, "note"), body=text, st=status if status in _cb.STATUSES else None,
        cite=tuple(str(cite).split()) if cite else (), how=how or None, src=session or None), version(cfg))


def finding_line(r: dict, cfg: dict, n: int = 0) -> str:
    """One fact-check finding as a D8 memory line."""
    st = str(r.get("status") or "").lower()
    rnd = r.get("round")
    return _mem.format_item(_mem.Item(
        id=f"#f{r.get('seq') if r.get('seq') is not None else n}", act="claim", body=str(r.get("claim") or ""),
        st=st if st in _cb.STATUSES else None, by=(str(r["raised_by"]),) if r.get("raised_by") else (),
        cite=tuple(str(r["cite"]).split()) if r.get("cite") else (), src=f"round {rnd}" if rnd is not None else None),
        version(cfg))


# ---------------------------------------------------------------------------------------------------------------------
# b3 option A (boss trio 2026-12-28, debate/trio-b3-20261228.md): encode-at-freeze.
# Member turns are encoded to D8 in the background by ONE encoder member; when a round is frozen (rounds <= k-2), its
# frozen form is the checked D8 (English otherwise). The unfrozen tail, transcript, .md log and dashboard stay English;
# every encoding is logged next to its English in a sidecar (<session>.d8.jsonl). Same interface as compact.Compactor
# (submit / take / pump / enabled), and mutually exclusive with it.
import concurrent.futures as _cf
import hashlib as _hl
import json as _json
import queue as _queue
import statistics as _stats
import threading as _th
import time as _time

D8_MARK = "[D8]\n"
TERSE_MARK = "[terse]\n"

# Fixed generic fixtures for the encoder probe (no project data).
ENCODER_FIXTURES = (
    "I reviewed the retry logic. The backoff in client.py:140 doubles the wait but never caps it, so after 12 retries "
    "a call can wait over an hour. I do not think we should merge this as is. Recommend capping at 60 seconds and "
    "adding a test [needs-test].",
    "I agree with the plan in #c2 to move parsing into parser.py, but the benchmark is missing: we have no numbers for "
    "files over 10 MB. The old reader took 3.4 seconds on the 50 MB sample (bench.py:22). Before we choose, measure peak "
    "memory too. If memory stays under 512 MB, keep the streaming version; otherwise fall back to chunks of 4096 lines.",
    "Answer to the reviewer: yes, the flag is read once at startup (config.py:31-35), so changing it needs a restart. "
    "That is not a bug, it is documented. The real risk is that the dashboard may show the new value before the restart "
    "[unverified]. I propose a warning banner instead of hot reload; hot reload touched 7 modules and broke 2 tests.",
)

READBACK_ITEMS = ("#f1 claim retry has no cap | st open | by m1 | cite client.py:140 | src round 2\n"
                  "#f2 claim config read once | st verified | by m2 | cite config.py:31-35 | src round 2\n"
                  "#m9 choose cap the backoff at 60 seconds | st disputed | src s1")
READBACK_Q = ("Read these D8 memory items and reply with ONE line of JSON only, no code fence: "
              '{"unsettled": [ids of items whose status is not settled], "verified_cite": "the cite of the verified '
              'item", "retry_raised_by": "who raised the retry claim", "cap_seconds": number}\n\n')
READBACK_EXPECT = {"unsettled": {"#f1", "#m9"}, "verified_cite": "config.py:31-35", "retry_raised_by": "m1",
                   "cap_seconds": 60}


class D8Text(str):
    """A frozen form that is already complete (mark included): prefix.chunk_text uses it as the entry text as is."""


def frozen_form(cfg: dict) -> str:
    """'d8' (the language; needs lang on) or 'terse' (the terse-English control arm; lang may be off)."""
    return "terse" if str(cfg.get("lang_frozen_form") or "d8").lower() == "terse" else "d8"


def frozen_requested(cfg: dict) -> bool:
    if not (cfg.get("lang_frozen") and available()):
        return False
    return frozen_form(cfg) == "terse" or enabled(cfg)


def readback_ok(reply: str) -> bool:
    """Grade the 4-question read-back probe exactly (the frozen head is identical for every member)."""
    import re as _re
    for cand in [reply.strip(), *_re.findall(r"\{.*\}", reply or "", _re.S)]:
        try:
            d = _json.loads(cand)
        except ValueError:
            continue
        if not isinstance(d, dict):
            continue
        try:
            ids = {"#" + str(x).strip().lstrip("#").lower() for x in d.get("unsettled") or []}   # "#f1" or "f1"
            return (ids == READBACK_EXPECT["unsettled"]
                    and str(d.get("verified_cite")).strip() == READBACK_EXPECT["verified_cite"]
                    and str(d.get("retry_raised_by")).strip() == READBACK_EXPECT["retry_raised_by"]
                    and float(d.get("cap_seconds")) == READBACK_EXPECT["cap_seconds"])
        except (TypeError, ValueError):
            return False
    return False


def _key(entry: dict) -> str:
    raw = "\x1f".join(str(entry.get(k)) for k in ("speaker", "round", "kind")) + "\x1f" + (entry.get("text") or "")
    return _hl.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


class FrozenEncoder:
    """state: 'pending' (start probes running; turns are queued), 'on', 'off' (reason in self.why)."""

    def __init__(self, cfg: dict, *, call, members, target_rounds: int | None, sidecar=None, note=None,
                 background: bool = True):
        self.cfg = cfg
        self.encoder = str(cfg.get("lang_encoder") or "")
        self.min_chars = int(cfg.get("lang_min_chars", 800))
        self.max_ratio = float(cfg.get("lang_max_ratio", 0.85))
        self._call = call                    # call(member, prompt) -> reply text (readonly)
        self._members = members              # () -> active member names
        self._target = target_rounds         # int, None, or a callable (read at decision time: one-shot sets it late)
        self.form = frozen_form(cfg)
        self._sidecar = sidecar              # Path or None
        self._note = note or (lambda msg: None)
        self._background = background
        self.enabled = frozen_requested(cfg)  # Room.add only submits while this is True
        self.state, self.why = ("pending", "") if self.enabled else ("off", "lang_frozen is off")
        self._decided = _th.Event()
        self._lock = _th.Lock()
        self._done: dict[str, str] = {}
        self._frozen: set[str] = set()
        self._q: _queue.Queue = _queue.Queue()
        self._worker: _th.Thread | None = None
        self.counts = {"encoded": 0, "failed": 0, "skipped_short": 0}
        if not self.enabled:
            self._decided.set()

    # -- session start decision (once; never toggled mid-session: prompt cache) ------------------------------------
    def start(self) -> None:
        if self.state != "pending" or getattr(self, "_started", False):
            return
        self._started = True
        if self._background:
            _th.Thread(target=self._decide, name="dtv9-d8-start", daemon=True).start()
        else:
            self._decide()

    def _off(self, why: str) -> None:
        self.state, self.why, self.enabled = "off", why, False
        self._note(f"lang_frozen off: {why}")

    def _decide(self) -> None:
        try:
            target = self._target() if callable(self._target) else self._target
            target = int(target) if target else None
            if target is not None and target < 3:
                return self._off(f"planned rounds {target} < 3: no round is ever frozen")
            members = list(self._members())
            if self.encoder not in members:
                return self._off(f"encoder {self.encoder or '(lang_encoder not set)'} is not an active member")
            ratios = []
            for text in ENCODER_FIXTURES:
                from d8lang import codec
                env = codec.finish(text, self._call(self.encoder, codec.encode_prompt(text, version(self.cfg), self.form)),
                                   version(self.cfg), form=self.form)
                if not env.ok:
                    return self._off(f"encoder {self.encoder} failed the probe: "
                                     f"{', '.join(p.kind for p in env.problems)}")
                ratios.append(len(env.d8.encode()) / len(text.encode()))
            med = _stats.median(ratios)
            if med > self.max_ratio:
                return self._off(f"encoder {self.encoder} median ratio {med:.2f} > {self.max_ratio}")
            if self.form == "terse":                 # terse English needs no read-back probe
                self.state, self.why = "on", f"terse encoder {self.encoder}, probe median ratio {med:.2f}"
                self._note(f"lang_frozen on: {self.why}")
                return
            q = _cb.system_prompt(version(self.cfg)) + "\n\n" + READBACK_Q + READBACK_ITEMS
            with _cf.ThreadPoolExecutor(max_workers=min(8, len(members))) as pool:
                futs = {m: pool.submit(self._call, m, q) for m in members}
                bad = []
                for m, f in futs.items():
                    try:
                        if not readback_ok(f.result()):
                            bad.append(m)
                    except Exception:  # noqa: BLE001
                        bad.append(m)
            if bad:
                return self._off(f"read-back probe failed for {', '.join(sorted(bad))} (the frozen text is shared)")
            self.state, self.why = "on", f"encoder {self.encoder}, probe median ratio {med:.2f}"
            self._note(f"lang_frozen on: {self.why}")
        except Exception as e:  # noqa: BLE001 - a probe problem means English, never a crash
            self._off(f"start probe error: {type(e).__name__}: {str(e)[:120]}")
        finally:
            self._decided.set()

    # -- queue (same interface as compact.Compactor) -------------------------------------------------------------
    def submit(self, entry: dict) -> bool:
        if not self.enabled or entry.get("kind") != "msg":
            return False
        if len(entry.get("text") or "") < self.min_chars:
            self.counts["skipped_short"] += 1
            return False
        self._q.put((_key(entry), entry["text"], entry.get("speaker", "?"), entry.get("round")))
        if self._background and self._worker is None:
            self._worker = _th.Thread(target=self._loop, name="dtv9-d8", daemon=True)
            self._worker.start()
        return True

    def _loop(self) -> None:
        while True:
            job = self._q.get()
            self._run(*job)

    def pump(self) -> int:
        n = 0
        while True:
            try:
                job = self._q.get_nowait()
            except _queue.Empty:
                return n
            self._run(*job)
            n += 1

    def _run(self, key: str, text: str, speaker: str, rnd) -> None:
        self._decided.wait()
        if self.state != "on":
            return
        with self._lock:
            if key in self._frozen or key in self._done:
                return
        from d8lang import codec
        t0 = _time.time()
        try:
            reply = self._call(self.encoder, codec.encode_prompt(text, version(self.cfg), self.form))
        except Exception as e:  # noqa: BLE001
            reply = ""
            self._note(f"d8 encode failed for {speaker} round {rnd}: {str(e)[:100]}")
        env = codec.finish(text, reply, version(self.cfg), form=self.form)
        self.counts["encoded" if env.ok else "failed"] += 1
        self._log({"key": key, "speaker": speaker, "round": rnd, "encoder": self.encoder, "form": self.form,
                   "secs": round(_time.time() - t0, 1), **env.to_dict()})
        if env.ok:
            with self._lock:
                if key not in self._frozen:            # a late encoding never replaces frozen text
                    self._done[key] = env.d8

    def _log(self, row: dict) -> None:
        if not self._sidecar:
            return
        try:
            with open(self._sidecar, "a", encoding="utf-8") as f:
                f.write(_json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # -- freeze hook ---------------------------------------------------------------------------------------------
    def take(self, entry: dict):
        key = _key(entry)
        with self._lock:
            self._frozen.add(key)
            d8 = self._done.get(key)
        return D8Text((TERSE_MARK if self.form == "terse" else D8_MARK) + d8) if d8 else None
