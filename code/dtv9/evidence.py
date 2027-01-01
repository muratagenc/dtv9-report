"""Evidence discipline & pre-consensus fact-checking (v4 improvement #4).

Why: in real runs (e.g. job_seeker_v2's "lost Chicago offer" and mismatched log counts), members stated
unverified numbers or file claims as facts. Now:
  * Every prompt carries a clear Evidence Rule requiring `file:line` or exact command/output proof (or an
    explicit `[hypothesis]` / `[unverified]` label) for every number, count, or file claim.
  * `audit_evidence(text)` deterministically flags numeric/factual claim lines that lack any citation or
    uncertainty tag, giving an objective groundedness ratio tracked in `quality.py`.
  * `--fact-check` (or `/factcheck`) runs a dedicated read-only check before consensus so key and uncited
    claims are verified against real files/commands before the leader locks the plan.
"""
from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field

EVIDENCE_RULE = (
    "Evidence rule (v4): every number, count, timing, or claim about what a file/log/command says MUST cite "
    "either `path/file:line` or the exact command/output that proves it. If you did not verify a claim yourself, "
    "explicitly label it `[unverified]` or `[hypothesis]` — never state unverified numbers as fact."
)

_FENCE_RE = re.compile(r"(?ms)^```[^\n]*\n.*?^```[ \t]*$")
# Concrete numeric/count/metric claim or explicit file/code assertion
_CLAIM_NUM_RE = re.compile(
    r"(?:\b\d+(?:\.\d+)?\s*(?:%|x\b|×|(?:percent|ms|s|sec|secs|seconds|min|mins|minutes|h|hr|hrs|hours|days|"
    r"kb|mb|gb|tb|bytes|lines|files|tests|failures|errors|turns|jobs|applications|offers|interviews|rows|"
    r"commits|accounts|rounds|items|entries|records|cases|problems|solutions|subsets|functions|classes|"
    r"modules|endpoints|requests|cores|threads|workers|retries|steps|tokens|chars|bugs|issues|warnings|"
    r"checks|matches|hits|misses|models|agents|members)\b)|\$\d+(?:,\d{3})*(?:\.\d+)?|\b(?:zero|none|all \d+)\s+"
    r"(?:failures|errors|tests|interviews|offers|files|bugs|issues|warnings)\b)", re.I)
# Recognized proof/citation markers on the same line (or explicit uncertainty tag)
_CITE_RE = re.compile(
    r"(?:"
    r"[\w./-]+\.(?:py|md|json|sh|txt|yml|yaml|toml|js|ts|rs|go|c|h|html|css|log|csv):\d+(?:-\d+)?"  # file:line
    r"|\bline\s+\d+\b"
    r"|:\d+(?:-\d+)?\b"                                                                           # :123 shorthand
    r"|`[^`\n]*(?:[/._:()$=\s-]|L\d+)[^`\n]*`"                                                    # backticked cmd/path/symbol (not bare numbers)
    r"|https?://\S+"                                                                               # URL
    r"|\[(?:unverified|hypothesis|speculation|estimate|not checked|guessed)\]"                     # explicit label
    r"|\b(?:hypothesis|speculation|unverified|not checked|estimated?|approx(?:imately)?|roughly)\b"
    r")", re.I)

_FC_VERIFIED = re.compile(r"(?im)^[ \t>*_`-]*VERIFIED\s*:\s*(.+?)\s*$")
_FC_REFUTED = re.compile(r"(?im)^[ \t>*_`-]*REFUTED\s*:\s*(.+?)\s*$")
_FC_UNCHECKED = re.compile(r"(?im)^[ \t>*_`-]*UNCHECKED\s*:\s*(.+?)\s*$")


@dataclass
class EvidenceReport:
    total_claims: int = 0
    cited_claims: int = 0
    uncited_claims: list[str] = field(default_factory=list)
    grounded_ratio: float = 1.0

    def to_dict(self) -> dict:
        return dataclasses.asdict(self)


def _strip_fences(text: str) -> str:
    return _FENCE_RE.sub("", text or "")


def audit_evidence(text: str, *, max_uncited: int = 10) -> EvidenceReport:
    """Scan a member reply (outside fenced code blocks) for numeric/metric claims lacking citation or label."""
    body = _strip_fences(text)
    total = cited = 0
    uncited: list[str] = []
    for raw in body.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", "|---", "---")):
            continue
        if not _CLAIM_NUM_RE.search(line):
            continue
        total += 1
        if _CITE_RE.search(line):
            cited += 1
        elif len(uncited) < max_uncited:
            uncited.append(line[:180])
    ratio = round(cited / total, 3) if total else 1.0
    return EvidenceReport(total_claims=total, cited_claims=cited, uncited_claims=uncited, grounded_ratio=ratio)


def audit_transcript(entries: list[dict], agents: dict) -> dict[str, EvidenceReport]:
    """Aggregate evidence audits per member across all non-human debate messages in `entries`."""
    by_member: dict[str, list[str]] = {}
    for e in entries:
        sp = e.get("speaker")
        if e.get("human") or e.get("kind") != "msg" or sp not in agents:
            continue
        by_member.setdefault(sp, []).append(e.get("text") or "")
    return {m: audit_evidence("\n".join(texts)) for m, texts in by_member.items()}


def pick_fact_checker(room, *, exclude: set[str] | None = None) -> str | None:
    """Pick the best available non-leader member for pre-consensus fact-checking.
    Prefers members whose role mentions FACT/CHECKER (e.g. haiku), then CLI members, then others."""
    ex = set(exclude or ())
    lead = room.leader()
    if lead:
        ex.add(lead)
    pool = [n for n in room.active() if n not in ex and not room.agents[n].get("background")]
    if not pool:
        return None

    def rank(name: str) -> tuple[int, int]:
        a = room.agents[name]
        role = (a.get("role") or "").upper()
        is_checker = 0 if ("FACT" in role or "CHECKER" in role or "NUMBER" in role) else 1
        is_cli = 0 if a.get("type") == "cli" else 1
        return (is_checker, is_cli)

    return min(pool, key=rank)


def summarize_uncited(audits: dict[str, EvidenceReport], *, limit: int = 12) -> str:
    lines = []
    for member, rep in sorted(audits.items()):
        for claim in rep.uncited_claims:
            lines.append(f"- [{member}] {claim}")
            if len(lines) >= limit:
                return "\n".join(lines)
    return "\n".join(lines)


def parse_factcheck(text: str | None) -> dict:
    """Parse structured VERIFIED / REFUTED / UNCHECKED lines from a fact-check reply (ignoring fenced blocks)."""
    body = _strip_fences(text or "")
    verified = _FC_VERIFIED.findall(body)
    refuted = _FC_REFUTED.findall(body)
    unchecked = _FC_UNCHECKED.findall(body)
    return {
        "verified": verified,
        "refuted": refuted,
        "unchecked": unchecked,
        "verified_count": len(verified),
        "refuted_count": len(refuted),
        "unchecked_count": len(unchecked),
    }


def extract_member_verdicts(fc: dict, members: list[str]) -> dict[str, dict[str, int]]:
    """Attribute VERIFIED/REFUTED lines mentioning `[member]`, `@member`, or leading `member:` back to that member."""
    scores: dict[str, dict[str, int]] = {}
    known = set(members)
    tag_re = re.compile(r"\[([\w-]+)\]|@([\w-]+)\b|^([\w-]+)\s*:")
    for kind, key in (("verified", "verified"), ("refuted", "refuted")):
        for line in fc.get(kind) or []:
            matched = {g for tup in tag_re.findall(line) for g in tup if g and g in known}
            for m in matched:
                d = scores.setdefault(m, {"verified": 0, "refuted": 0})
                d[key] += 1
    return scores


def format_factcheck_summary(fc: dict | None) -> str:
    """Summarize pre-consensus fact-check findings so consensus never builds on refuted claims."""
    if not fc:
        return ""
    refuted = fc.get("refuted") or []
    unchecked = fc.get("unchecked") or []
    verified = fc.get("verified") or []
    if not (refuted or unchecked or verified):
        return ""
    lines = [f"Fact-checker [{fc.get('checker', '?')}]: {len(verified)} verified, "
             f"{len(refuted)} refuted, {len(unchecked)} unchecked."]
    if refuted:
        lines.append("REFUTED claims (DO NOT include these in the plan):")
        lines.extend(f"  - {item}" for item in refuted[:8])
    if unchecked:
        lines.append("UNCHECKED claims (treat as unverified or verify before acting):")
        lines.extend(f"  - {item}" for item in unchecked[:6])
    return "\n".join(lines)


# ---------------------------------------------------------------- b4: pinned findings block
FINDINGS_HEAD = "=== FINDINGS (fact-check; OPEN and DISPUTED are NOT settled) ==="
FINDING_STATUSES = ("OPEN", "DISPUTED", "VERIFIED", "REFUTED")
_UNSETTLED = ("OPEN", "DISPUTED")
_RESOLVED = ("VERIFIED", "REFUTED")         # set only when the cite resolved mechanically
_FILE_LINE = re.compile(r"[\w./-]+\.[A-Za-z0-9]{1,8}:\d+(?:-\d+)?")
_LEAD_TAG = re.compile(r"^\s*\[([\w-]+)\]")
_TRAIL_PAREN = re.compile(r"\s*\([^()]*\)\s*$")


def clean_claim(text: str, limit: int = 300) -> str:
    """Model text -> one safe line: no newlines, no `===` header lookalikes, at most `limit` chars."""
    s = " ".join(str(text or "").split())
    s = re.sub(r"={2,}", "=", s)
    return s if len(s) <= limit else s[:limit - 1] + "…"


def finding_key(claim: str) -> str:
    """Dedupe key: the claim without its trailing (evidence) part, case/space-normalised."""
    return " ".join(_TRAIL_PAREN.sub("", claim).lower().split())


def update_findings(rows: list[dict], checks: list[tuple[str, str, str]], *, round_no: int,
                    members: list[str], checker: str) -> list[dict]:
    """checks = [(verdict, line, resolver_status[, reason])] from one fact-check. Returns NEW rows (input not mutated).
    Same key -> status updated in place, first raised_by/round kept. A resolved status (VERIFIED/REFUTED) is
    replaced only by another resolved one; a later OPEN/DISPUTED re-check just bumps checked_round.
    `round` is the round of the check that first recorded it (the raise round is not known mechanically)."""
    out = [dict(r) for r in rows]
    index = {r["key"]: i for i, r in enumerate(out)}
    seq = max((int(r.get("seq") or 0) for r in out), default=0)
    known = set(members)
    for chk in checks:
        line, st = chk[1], chk[2]
        reason = chk[3] if len(chk) > 3 else ""
        claim = clean_claim(line)
        key = finding_key(claim)
        if not key:
            continue
        status = {"verified": "VERIFIED", "refuted": "REFUTED", "disputed": "DISPUTED"}.get(st, "OPEN")
        m = _FILE_LINE.search(claim)
        cite = m.group(0) if m else ""
        if key in index:
            r = out[index[key]]
            if r.get("status") in _RESOLVED and status not in _RESOLVED:
                r["checked_round"] = round_no      # a weaker re-check never erases a mechanical result (Q3)
            else:
                r.update(status=status, claim=claim, cite=cite or r.get("cite", ""), checked_round=round_no,
                         reason=reason)
            continue
        tag = _LEAD_TAG.match(claim)
        seq += 1
        index[key] = len(out)
        out.append({"key": key, "claim": claim, "cite": cite, "status": status, "reason": reason,
                    "raised_by": tag.group(1) if tag and tag.group(1) in known else checker,
                    "round": round_no, "checked_round": round_no, "seq": seq})
    return out


def _finding_line(r: dict) -> str:
    why = f" | why: {clean_claim(r['reason'], 160)}" if r.get("reason") and r.get("status") in _UNSETTLED else ""
    return (f"- [{r['status']}] {r['claim']} | cite: {r.get('cite') or 'none'} | raised_by: {r.get('raised_by')}"
            f" | round {r.get('round')}{why}")


def render_findings(rows: list[dict], checked_round: int | None, *, max_entries: int = 20,
                    max_bytes: int = 4000, line=None) -> str:
    """The pinned block. '' when no fact-check ran (A3: never a vacuous 'no open findings').
    Order: OPEN/DISPUTED oldest first, then closed oldest first. Over the cap, closed rows go first (oldest
    first); unsettled rows are dropped only when they alone overflow (newest first), with a visible count."""
    if checked_round is None:
        return ""
    key = lambda r: (int(r.get("round") or 0), int(r.get("seq") or 0))     # noqa: E731
    unsettled = sorted((r for r in rows if r.get("status") in _UNSETTLED), key=key)
    closed = sorted((r for r in rows if r.get("status") not in _UNSETTLED), key=key)
    counts = {s: sum(1 for r in rows if r.get("status") == s) for s in FINDING_STATUSES}
    summary = (f"Last fact-check: round {checked_round}. " + ", ".join(f"{counts[s]} {s}" for s in FINDING_STATUSES)
               + ". Status comes from the mechanical cite resolver, not the checker's word.")
    max_entries = max(0, int(max_entries))
    keep_u = unsettled[:max_entries]
    keep_c = closed[len(closed) - max(0, max_entries - len(keep_u)):] if max_entries > len(keep_u) else []

    def build(u, cl):
        lines = [FINDINGS_HEAD, summary]
        if not rows:
            lines.append("No findings recorded by the last check.")
        fmt = line or _finding_line                          # line: dtv9.lang.finding_line when lang is on
        lines += [fmt(r) for r in u] + [fmt(r) for r in cl]
        if len(unsettled) > len(u):
            lines.append(f"+{len(unsettled) - len(u)} more OPEN/DISPUTED findings not shown (still unsettled).")
        if len(closed) > len(cl):
            lines.append(f"+{len(closed) - len(cl)} older closed findings not shown.")
        return "\n".join(lines)

    text = build(keep_u, keep_c)
    while len(text.encode("utf-8")) > max_bytes and (keep_u or keep_c):
        if keep_c:
            keep_c = keep_c[1:]
        else:
            keep_u = keep_u[:-1]
        text = build(keep_u, keep_c)
    return text
