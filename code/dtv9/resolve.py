"""dtv9 step 2 (#i32): a claim becomes `verified` only after CODE checks its evidence atom against the claimed value.

A member (or the fact-checker) saying "VERIFIED" is a request, not a result. `resolve()` returns
{status, resolved, reason, how, path, sha, url} where status is one of open / verified / refuted / disputed:

- the claimed value comes ONLY from the claim text (cites, URLs and the leading [member] tag removed): every
  quoted string (>= 4 chars, matched on token boundaries) and every number (numbers.py rules) must be found.
  No value -> OPEN "no checkable value" (so "foo.py:12 exists" is never evidence). Negated claims ("is NOT 30")
  -> OPEN: a containment check cannot prove a negation. `verified` means "the value was found at the cite",
  not "the claim is true".
- file:line[-line]: the file lies inside the project, the lines exist, the range is <= MAX_RANGE lines, and the
  value is on those lines. Found within +-NEAR lines only -> OPEN with a hint (never auto-verified).
- URL: only a page fetched IN THIS RUN by `FetchStore.fetch` (stored with time + sha256) counts; the page must
  contain the value AND the claim's date. Unfetchable / paywalled / JS-only / PDF / timeout -> OPEN with the reason.
- command: only output stored by the runner (`CommandStore.record`, called by room.test / room.pretest) counts;
  a member pasting "output" into chat never does. A claim naming a stored command (in backticks) is checked
  against that command's output; otherwise against the latest stored output.
- REFUTED is `refuted` only when the cite resolves, the claimed value is absent there, and the cited text holds a
  different value of the same kind; otherwise `disputed`.
Standard library only. Network only through FetchStore (an injectable opener; tests never touch the network).
"""
from __future__ import annotations

import hashlib
import html
import ipaddress
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import numbers
from .memory import _PATH_LINE, _URL, file_sha, resolve_path_line

MAX_RANGE = 20          # a cite range wider than this is not evidence (a.py:1-2000 contains almost anything)
NEAR = 3                # value found within +-NEAR lines of the cite: hint only, stays OPEN
MIN_SNIPPET = 4
FETCH_TIMEOUT = 10.0    # total deadline per URL (not per socket op)
FETCH_MAX_BYTES = 2_000_000

_TAG = re.compile(r"^\s*(?:(?:VERIFIED|REFUTED|UNCHECKED)\s*:\s*)?(?:\[[\w-]+\]\s*)?")
_QUOTED = re.compile(r"`([^`\n]+)`|\"([^\"\n]+)\"")
_NEGATION = re.compile(r"\b(?:not|isn't|aren't|doesn't|don't|never|no longer|cannot|can't|won't|without)\b",
                       re.IGNORECASE)
_DATE = re.compile(r"\b((?:19|20)\d\d-\d\d-\d\d|(?:19|20)\d\d)\b")
_STATUS_WORDS = re.compile(r"\[(?:unverified|hypothesis|verified|open)\]", re.IGNORECASE)


def _strip(line: str) -> str:
    s = _TAG.sub("", line or "", count=1)
    s = _URL.sub(" ", s)
    s = _PATH_LINE.sub(" ", s)
    return _STATUS_WORDS.sub(" ", s)


def extract_value(line: str, commands: "CommandStore | None" = None) -> dict:
    """{'quotes': [...], 'numbers': [quantity dicts], 'dates': [...], 'command': str|None, 'negated': bool}."""
    body = _strip(line)
    quotes, cmd = [], None
    known = set(commands.names()) if commands else set()
    for m in _QUOTED.finditer(body):
        q = (m.group(1) or m.group(2) or "").strip()
        if q.startswith("$ "):
            q = q[2:].strip()
        if q in known and cmd is None:
            cmd = q
            continue
        if len(q) >= MIN_SNIPPET:
            quotes.append(q)
    rest = _QUOTED.sub(" ", body)
    dates = _DATE.findall(rest)
    nums = numbers.parse_quantities(_DATE.sub(" ", rest))
    return {"quotes": quotes, "numbers": nums, "dates": dates, "command": cmd,
            "negated": bool(_NEGATION.search(rest))}


def _has_value(v: dict) -> bool:
    return bool(v["quotes"] or v["numbers"])


def _quote_in(q: str, text: str) -> bool:
    """Token-boundary containment: `OK` never matches inside `BROKEN`; `Ran 2 tests` not inside `Ran 22 tests`."""
    pat = (r"(?<![\w])" if q[:1].isalnum() or q[:1] == "_" else "") + re.escape(q) + \
          (r"(?![\w])" if q[-1:].isalnum() or q[-1:] == "_" else "")
    return re.search(pat, text) is not None


def value_found(v: dict, text: str) -> tuple[bool, list[str]]:
    """All quoted strings and all numbers of the claim are in `text`. Returns (ok, missing)."""
    missing = [f"`{q}`" for q in v["quotes"] if not _quote_in(q, text)]
    missing += [n["written"] + (f" {n['unit']}" if n["unit"] else "") for n in v["numbers"]
                if not numbers.value_in_text(n, text)]
    return not missing, missing


def _counter_value(v: dict, text: str) -> bool:
    """The cited text holds a different value of the same kind (REFUTED needs this to be `refuted`)."""
    if v["quotes"]:
        return all(not _quote_in(q, text) for q in v["quotes"]) and bool(text.strip())
    return any(numbers.same_unit_kind_different_value(n, text) for n in v["numbers"])


def _result(status: str, reason: str, **kw) -> dict:
    out = {"status": status, "resolved": status in ("verified", "refuted"), "reason": reason, "how": reason,
           "path": None, "sha": None, "url": False}
    out.update(kw)
    return out


# ------------------------------------------------------------------ command evidence (runner-written only)
UNATTRIBUTED = "(unattributed pinned test output)"


class CommandStore:
    """Outputs of commands the leader's runner executed in THIS run. Members cannot write here."""

    def __init__(self):
        self.runs: list[dict] = []

    def record(self, command: str, exit_code: int, output: str, *, when: float | None = None) -> dict:
        r = {"command": command.strip(), "exit": exit_code, "time": when if when is not None else time.time(),
             "sha": hashlib.sha256(output.encode("utf-8", "replace")).hexdigest(), "output": output}
        self.runs.append(r)
        return r

    def names(self) -> list[str]:
        return [r["command"] for r in self.runs]

    def output_for(self, command: str | None) -> dict | None:
        for r in reversed(self.runs):
            if command is None or r["command"] == command:
                return r
        return None


# ------------------------------------------------------------------ URL evidence (fetched in this run)
class FetchError(Exception):
    pass


def _host_is_public(host: str) -> bool:
    try:
        infos = socket.getaddrinfo(host, None)
    except (socket.gaierror, UnicodeError, OSError):
        raise FetchError(f"cannot resolve host {host!r}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast \
                or ip.is_unspecified:
            return False
    return True


def check_url_allowed(url: str, host_ok=_host_is_public) -> None:
    p = urllib.parse.urlsplit(url)
    if p.scheme not in ("http", "https"):
        raise FetchError(f"scheme {p.scheme!r} not allowed (http/https only)")
    if not p.hostname:
        raise FetchError("no host")
    if not host_ok(p.hostname):
        raise FetchError(f"host {p.hostname!r} is loopback/private/link-local (blocked)")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, host_ok):
        self.host_ok = host_ok

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_url_allowed(newurl, self.host_ok)      # re-check every hop (no redirect into localhost)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def default_opener(url: str, timeout: float, host_ok=_host_is_public):
    op = urllib.request.build_opener(_SafeRedirect(host_ok))
    req = urllib.request.Request(url, headers={"User-Agent": "dtv9-evidence/1 (+stdlib urllib)"})
    return op.open(req, timeout=timeout)


_PAYWALL = re.compile(r"subscribe to (?:continue|read)|subscribers only|paywall|sign in to (?:continue|read)",
                      re.IGNORECASE)
_JS_ONLY = re.compile(r"enable javascript|javascript is (?:required|disabled)|requires javascript", re.IGNORECASE)


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript)\b.*?</\1>", " ", raw)
    raw = re.sub(r"(?s)<[^>]+>", " ", raw)
    return " ".join(html.unescape(raw).split())


class FetchStore:
    """url -> {url, fetched_at, sha256, ok, text, reason}. Only entries made by fetch() in this run count."""

    def __init__(self, opener=None, *, timeout: float = FETCH_TIMEOUT, max_bytes: int = FETCH_MAX_BYTES,
                 host_ok=_host_is_public, clock=time.monotonic):
        self.opener = opener or (lambda u, t: default_opener(u, t, host_ok))
        self.timeout, self.max_bytes, self.host_ok, self.clock = timeout, max_bytes, host_ok, clock
        self.pages: dict[str, dict] = {}

    def get(self, url: str) -> dict | None:
        return self.pages.get(url)

    def fetch(self, url: str) -> dict:
        if url in self.pages:
            return self.pages[url]
        entry = {"url": url, "fetched_at": time.time(), "sha256": None, "ok": False, "text": "", "reason": ""}
        try:
            entry.update(self._fetch(url))
        except FetchError as e:
            entry["reason"] = str(e)
        except (socket.timeout, TimeoutError):
            entry["reason"] = f"timeout after {self.timeout:g}s"
        except urllib.error.HTTPError as e:
            entry["reason"] = (f"HTTP {e.code} (paywalled or login required)" if e.code in (401, 402, 403)
                               else f"HTTP {e.code}")
        except (urllib.error.URLError, OSError, ValueError) as e:
            why = getattr(e, "reason", e)
            entry["reason"] = (f"timeout after {self.timeout:g}s" if isinstance(why, (socket.timeout, TimeoutError))
                               or "timed out" in str(why) else f"unfetchable: {str(why)[:120]}")
        self.pages[url] = entry
        return entry

    def _fetch(self, url: str) -> dict:
        check_url_allowed(url, self.host_ok)
        start = self.clock()
        deadline = start + self.timeout
        resp = self.opener(url, self.timeout)
        try:
            ctype = (resp.headers.get("Content-Type") or "").lower() if getattr(resp, "headers", None) else ""
            chunks, size = [], 0
            while True:
                if self.clock() > deadline:                    # total deadline: a slow-drip server can't stall us
                    raise FetchError(f"timeout after {self.timeout:g}s (total deadline)")
                b = resp.read(65536)
                if not b:
                    break
                size += len(b)
                if size > self.max_bytes:
                    raise FetchError(f"page larger than {self.max_bytes} bytes")
                chunks.append(b)
        finally:
            close = getattr(resp, "close", None)
            if close:
                close()
        body = b"".join(chunks)
        sha = hashlib.sha256(body).hexdigest()
        if "pdf" in ctype or body[:5] == b"%PDF-":
            return {"sha256": sha, "reason": "PDF (no text extraction in the standard library; stays open)"}
        raw = body.decode("utf-8", "replace")
        text = html_to_text(raw) if ("html" in ctype or "<html" in raw[:2000].lower()) else raw
        if _PAYWALL.search(text) and len(text) < 3000:
            return {"sha256": sha, "reason": "paywalled page"}
        if len(text) < 200 and (_JS_ONLY.search(raw) or raw.lower().count("<script") >= 1):
            return {"sha256": sha, "reason": "JS-only page (no readable text without a browser)"}
        if not text.strip():
            return {"sha256": sha, "reason": "empty or unreadable page"}
        return {"sha256": sha, "ok": True, "text": text, "reason": "fetched"}


# ------------------------------------------------------------------ the resolver
def _status_from(verdict: str, found: bool, counter: bool) -> str:
    v = (verdict or "").upper()
    if v == "VERIFIED":
        return "verified" if found else "open"
    if v == "REFUTED":
        return "refuted" if (not found and counter) else "disputed"
    return "open"


def _resolve_file(verdict: str, line: str, project: Path, v: dict) -> dict | None:
    m = _PATH_LINE.search(line or "")
    if not m:
        return None
    ok, how, p = resolve_path_line(project, line)
    if not ok or p is None:
        return _result("disputed" if (verdict or "").upper() == "REFUTED" else "open", how)
    a, b = int(m.group(2)), int(m.group(3) or m.group(2))
    rel = str(p.relative_to(Path(project).resolve()))
    kw = {"path": rel, "sha": file_sha(p)}
    if b - a + 1 > MAX_RANGE:
        return _result("open", f"cite range {a}-{b} is wider than {MAX_RANGE} lines", **kw)
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    text = "\n".join(lines[a - 1:b])
    found, missing = value_found(v, text)
    if (verdict or "").upper() == "VERIFIED" and not found:
        near = "\n".join(lines[max(0, a - 1 - NEAR):b + NEAR])
        if value_found(v, near)[0]:
            return _result("open", f"value not on {rel}:{a}" + (f"-{b}" if b != a else "")
                           + f" but within +-{NEAR} lines (off-by-one cite? not auto-verified)", **kw)
        return _result("open", f"{', '.join(missing)} not found at {rel}:{a}" + (f"-{b}" if b != a else ""), **kw)
    st = _status_from(verdict, found, _counter_value(v, text))
    if st == "verified":
        return _result(st, f"value found at {rel}:{a}" + (f"-{b}" if b != a else ""), **kw)
    if st == "refuted":
        return _result(st, f"claimed {', '.join(missing)} absent at {rel}:{a}; the line holds a different value", **kw)
    if st == "disputed":
        return _result(st, "REFUTED but the cited line holds the claimed value" if found
                       else "REFUTED without a same-kind counter-value at the cite", **kw)
    return _result("open", "not checked (UNCHECKED)", **kw)


def _resolve_url(verdict: str, url: str, v: dict, fetches: "FetchStore | None") -> dict:
    page = fetches.get(url) if fetches else None
    if page is None:
        return _result("open", "URL not fetched in this run", url=True)
    if not page.get("ok"):
        return _result("open", f"URL {page.get('reason') or 'unfetchable'}", url=True)
    if not v["dates"]:
        return _result("open", "URL claim has no date to check against the page", url=True)
    found, missing = value_found(v, page["text"])
    missing += [d for d in v["dates"] if d not in page["text"]]
    found = found and not any(d not in page["text"] for d in v["dates"])
    st = _status_from(verdict, found, _counter_value(v, page["text"]))
    if st == "verified":
        return _result(st, f"value and date found in page fetched {time.strftime('%Y-%m-%d %H:%M', time.localtime(page['fetched_at']))} sha {page['sha256'][:12]}", url=True)
    if st == "open":
        return _result("open", (f"{', '.join(missing)} not in the fetched page" if missing else "not checked"),
                       url=True)
    return _result(st, "page lacks the claimed value" if st == "refuted" else "REFUTED not backed by the page",
                   url=True)


def _resolve_command(verdict: str, v: dict, commands: "CommandStore | None") -> dict | None:
    run = commands.output_for(v["command"]) if commands else None
    if run is None:
        return None
    found, missing = value_found(v, run["output"])
    st = _status_from(verdict, found, _counter_value(v, run["output"]))
    label = f"output of `{run['command'][:60]}` (exit {run['exit']}, sha {run['sha'][:12]})"
    if st == "verified":
        return _result(st, f"value found in {label}")
    if st == "open":
        return _result("open", f"{', '.join(missing)} not in {label}" if missing else "not checked")
    return _result(st, f"{label} holds a different value" if st == "refuted" else f"REFUTED not backed by {label}")


def resolve(verdict: str, line: str, project: Path | None, *, commands: CommandStore | None = None,
            fetches: FetchStore | None = None, test_output: str | None = None) -> dict:
    """Mechanical status of one fact-check line.
    `test_output` (legacy: the pinned test tail, e.g. restored from the sidecar on --resume) is NOT tied to a command
    run in this process, so it can never settle a claim: a match there stays OPEN ("unattributed output") and a
    REFUTED backed only by it is `disputed`. Only CommandStore runs (written by the runner in this run) settle."""
    unattributed = False
    if test_output and commands is None:
        commands = CommandStore()
        commands.record(UNATTRIBUTED, 0, test_output)
        unattributed = True
    v = extract_value(line, commands)
    if v["negated"]:
        return _result("open", "negated claim: a containment check cannot prove 'not' (stays open)")
    if not _has_value(v):
        return _result("open", "no checkable value in the claim (quote the string or state the number)")
    if project is not None and _PATH_LINE.search(line or ""):
        r = _resolve_file(verdict, line, project, v)
        if r is not None:
            return r
    um = _URL.search(line or "")
    if um:
        return _resolve_url(verdict, um.group(0).rstrip(".,;"), v, fetches)
    r = _resolve_command(verdict, v, commands)
    if r is not None:
        if unattributed and r["status"] in ("verified", "refuted"):
            seen = "found" if r["status"] == "verified" else "contradicted"
            return _result("open" if r["status"] == "verified" else "disputed",
                           f"value {seen} only in unattributed output (pinned test tail not run by this process's "
                           "runner, e.g. after --resume); not settled")
        return r
    if _PATH_LINE.search(line or ""):
        return _result("disputed" if (verdict or "").upper() == "REFUTED" else "open", "no project to check the cite")
    return _result("disputed" if (verdict or "").upper() == "REFUTED" else "open",
                   "no evidence atom (file:line, URL fetched this run, or runner command output)")


def urls_in(lines) -> list[str]:
    out = []
    for line in lines or []:
        for m in _URL.finditer(line or ""):
            u = m.group(0).rstrip(".,;")
            if u not in out:
                out.append(u)
    return out
