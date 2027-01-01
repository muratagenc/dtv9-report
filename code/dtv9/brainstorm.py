"""Brainstorm mode, deterministic core (backlog 7, draft: debate/brainstorm-design-draft.md).

Everything here is plain code (no model calls): parse member turns into an idea ledger, merge duplicates, rank by
other members' scores, render the pinned block. Generic: no member or vendor names.

Line forms (tolerant of bullets, numbering and **bold**; one item per line). Ids may be written #i3, i3, #3 or 3;
separators may be an em/en dash, "--", " - " or ": ".
    IDEA: <title> — <text>                    new idea
    IDEA from #i3+#i7: <title> — <text>       idea that extends / combines others
    SAME: #i4 = #i9                           duplicate mark (a proposal, see below)
    SCORE #i3: 4 3 5 — <reason>               one score per criterion, 1-5
    TOP: #i3, #i7, #i12                       the member's top picks
A line that starts like one of these but does not parse is counted in `malformed` (and per member in
`malformed_by`), never guessed.

Boss-trio round 2026-12-29 (debate/trio-brainstorm-20261229/synthesis.md), applied here:
- hard cap on ideas (`max_ideas`); ideas over it are rejected and counted;
- SAME merges only when marked by a member who authored neither idea, or by two different members; anything else
  stays a proposal (`pending_same()`); scores and votes from members who become co-authors no longer count;
- the pinned block never drops ideas: texts are shortened, then only id + title are shown;
- two-step converge: `shortlist()` by TOP votes, then scores; adaptive rater floor for small rooms;
- every turn is kept (`turns`), so `replay()` rebuilds the same ledger on resume.
"""
from __future__ import annotations

import copy
import dataclasses
import re
import statistics

_PREFIX = r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?(?:\*\*)?"
_ID = r"#?i?\d+"
_SEP = r"(?:—|–|--| - |:\s)"
_IDEA = re.compile(_PREFIX + r"IDEA(?:\s+from\s+(?P<parents>" + _ID + r"(?:\s*[+,&]\s*" + _ID + r")*))?\s*:?(?:\*\*)?"
                   r"\s*:?\s*(?P<title>[^—–\n:]+?)\s*" + _SEP + r"\s*(?P<text>.+?)\s*$", re.I)
_SAME = re.compile(_PREFIX + r"SAME\s*:?(?:\*\*)?\s*(?P<a>" + _ID + r")\s*=\s*(?P<b>" + _ID + r")\s*$", re.I)
_SCORE = re.compile(_PREFIX + r"SCORE\s+(?P<id>" + _ID + r")\s*:?(?:\*\*)?\s*(?P<nums>[1-5](?:[\s,/]+[1-5])*)\s*"
                    r"(?:" + _SEP + r"\s*(?P<reason>.*?))?\s*$", re.I)
_TOP = re.compile(_PREFIX + r"TOP\s*:?(?:\*\*)?\s*(?P<ids>" + _ID + r"(?:\s*,\s*" + _ID + r")*)\s*$", re.I)


def _ids(s: str) -> list[str]:
    """'#i3, i7, 12' -> ['#i3', '#i7', '#i12']"""
    return [f"#i{n}" for n in re.findall(r"#?i?(\d+)", s or "")]
_STARTS = re.compile(_PREFIX + r"(IDEA|SAME|SCORE|TOP)\b", re.I)


@dataclasses.dataclass
class Idea:
    id: str
    title: str
    text: str
    author: str
    round: int
    parents: tuple[str, ...] = ()
    same_as: str | None = None                      # merged into this id
    authors: tuple[str, ...] = ()                   # union after duplicate merge
    scores: dict = dataclasses.field(default_factory=dict)       # rater -> [criterion values]
    reasons: dict = dataclasses.field(default_factory=dict)      # rater -> reason
    top_voters: list = dataclasses.field(default_factory=list)   # members who put it in their TOP (no authors)
    merged_by: list = dataclasses.field(default_factory=list)    # members whose SAME marks merged ideas into it

    @property
    def top_votes(self) -> int:
        return len(self.top_voters)


@dataclasses.dataclass
class Ledger:
    ideas: dict = dataclasses.field(default_factory=dict)        # id -> Idea (insertion order = id order)
    malformed: int = 0
    self_scores_ignored: int = 0
    max_ideas: int | None = None                                 # hard cap on ideas (None = no cap)
    criteria: int | None = None                                  # exact numbers per SCORE line (None = any)
    rejected_over_cap: int = 0
    over_quota: int = 0                                          # ideas past a member's per-turn quota
    wrong_score_count: int = 0
    malformed_by: dict = dataclasses.field(default_factory=dict)     # member -> malformed lines
    same_marks: dict = dataclasses.field(default_factory=dict)       # (low, high) -> [members]
    turns: list = dataclasses.field(default_factory=list)            # [author, round, text, max_new] as ingested
    last_parsed: int = 0                                             # valid lines in the last add_turn

    def next_id(self) -> str:
        return f"#i{len(self.ideas) + 1}"

    def canonical(self, iid: str) -> str:
        seen = set()
        while iid in self.ideas and self.ideas[iid].same_as and iid not in seen:
            seen.add(iid)
            iid = self.ideas[iid].same_as
        return iid

    # -- parsing -----------------------------------------------------------------------------------------------
    def add_turn(self, author: str, round_no: int, text: str, *, max_new: int | None = None) -> list[str]:
        """Parse one member turn; returns the ids of new ideas. Scores on one's own ideas are ignored."""
        self.turns.append([author, round_no, text or "", max_new])
        new: list[str] = []
        bad0 = self.malformed
        starts = 0
        for line in (text or "").splitlines():
            if not _STARTS.match(line):
                continue
            starts += 1
            m = _IDEA.match(line)
            if m:
                if max_new is not None and len(new) >= max_new:
                    self.over_quota += 1
                    continue
                if self.max_ideas is not None and len(self.ideas) >= self.max_ideas:
                    self.rejected_over_cap += 1
                    continue
                parents = tuple(p for p in _ids(m.group("parents")) if p in self.ideas)
                iid = self.next_id()
                self.ideas[iid] = Idea(iid, _clean(m.group("title")), _clean(m.group("text")), author, round_no,
                                       parents, authors=(author,))
                new.append(iid)
                continue
            m = _SAME.match(line)
            if m:
                self.mark_same(_ids(m.group("a"))[0], _ids(m.group("b"))[0], by=author)
                continue
            m = _SCORE.match(line)
            sid = _ids(m.group("id"))[0] if m else None
            if m and sid in self.ideas:
                iid = self.canonical(sid)
                nums = [int(x) for x in re.findall(r"[1-5]", m.group("nums"))]
                if self.criteria is not None and len(nums) != self.criteria:
                    self.wrong_score_count += 1
                    self._bad(author)
                    continue
                if author in self.ideas[iid].authors:
                    self.self_scores_ignored += 1
                    continue
                self.ideas[iid].scores[author] = nums
                if m.group("reason"):
                    self.ideas[iid].reasons[author] = _clean(m.group("reason"))
                continue
            m = _TOP.match(line)
            if m:
                for iid in dict.fromkeys(self.canonical(i) for i in _ids(m.group("ids"))):
                    it = self.ideas.get(iid)
                    if it and author not in it.authors and author not in it.top_voters:
                        it.top_voters.append(author)
                continue
            self._bad(author)
        self.last_parsed = starts - (self.malformed - bad0)
        return new

    def _bad(self, author: str | None) -> None:
        self.malformed += 1
        if author is not None:
            self.malformed_by[author] = self.malformed_by.get(author, 0) + 1

    def mark_same(self, a: str, b: str, by: str | None = None) -> bool:
        """Mark a and b as duplicates; returns True when they were merged.

        by=None merges at once (code-level use). A member's mark merges only if the member authored neither idea,
        or once two different members have marked the same pair; otherwise it stays a proposal (pending_same())."""
        if a not in self.ideas or b not in self.ideas:
            self._bad(by)
            return False
        a, b = self.canonical(a), self.canonical(b)
        if a == b:
            return False
        keep, gone = sorted((a, b), key=lambda i: int(i[2:]))
        if by is not None:
            marks = self.same_marks.setdefault((keep, gone), [])
            if by not in marks:
                marks.append(by)
            neutral = by not in self.ideas[keep].authors and by not in self.ideas[gone].authors
            if not neutral and len(marks) < 2:
                return False
        k, g = self.ideas[keep], self.ideas[gone]
        g.same_as = keep
        k.authors = tuple(dict.fromkeys(k.authors + g.authors))
        k.parents = tuple(dict.fromkeys(k.parents + g.parents))
        k.merged_by = list(dict.fromkeys(k.merged_by + self.same_marks.get((keep, gone), [])))
        for r, v in g.scores.items():
            k.scores.setdefault(r, v)
        k.reasons = {**g.reasons, **k.reasons}
        k.top_voters = list(dict.fromkeys(k.top_voters + g.top_voters))
        for r in [r for r in k.scores if r in k.authors]:        # new co-authors may not rate or vote for it
            del k.scores[r]
            k.reasons.pop(r, None)
            self.self_scores_ignored += 1
        k.top_voters = [v for v in k.top_voters if v not in k.authors]
        return True

    def pending_same(self) -> list[dict]:
        """SAME marks that did not merge (for the result JSON)."""
        out = []
        for (a, b), marks in self.same_marks.items():
            if self.canonical(a) != self.canonical(b):
                out.append({"ids": [a, b], "marked_by": list(marks)})
        return out

    @classmethod
    def replay(cls, turns: list, **kw) -> "Ledger":
        """Rebuild a ledger from stored turns (resume): same input -> same ids, merges and scores."""
        L = cls(**kw)
        for author, round_no, text, max_new in turns:
            L.add_turn(author, round_no, text, max_new=max_new)
        return L

    def snapshot(self) -> dict:
        """Comparable state (resume check): ideas plus counters, without the raw turns."""
        return {"ideas": {i: dataclasses.asdict(it) for i, it in self.ideas.items()},
                "malformed": self.malformed, "malformed_by": dict(self.malformed_by),
                "self_scores_ignored": self.self_scores_ignored, "rejected_over_cap": self.rejected_over_cap,
                "same_marks": {f"{a}={b}": m for (a, b), m in self.same_marks.items()}}

    def live(self) -> list[str]:
        return [i for i, it in self.ideas.items() if not it.same_as]

    def shortlist(self, n: int = 12) -> list[str]:
        """Two-step converge: the live ideas with the most TOP votes (ties at the cutoff kept); all if <= n."""
        ids = self.live()
        if len(ids) <= n:
            return ids
        order = sorted(ids, key=lambda i: (-self.ideas[i].top_votes, int(i[2:])))
        cut = self.ideas[order[n - 1]].top_votes
        return [i for i in order if order.index(i) < n or self.ideas[i].top_votes == cut]

    # -- ranking -----------------------------------------------------------------------------------------------
    def ranked(self, min_raters: int = 2, members: int | None = None) -> tuple[list[dict], list[dict]]:
        """(ranked, not_enough_ratings). Score = mean over raters of each rater's mean criterion value.

        With `members` (room size) the floor adapts: an idea needs max(1, min(min_raters, members - authors))
        raters, so a small room can still rank an idea several members came up with."""
        rows, thin = [], []
        for iid, it in self.ideas.items():
            if it.same_as:
                continue
            need = min_raters if members is None else max(1, min(min_raters, members - len(it.authors)))
            per_rater = [statistics.mean(v) for v in it.scores.values() if v]
            row = {"id": iid, "title": it.title, "text": it.text, "authors": list(it.authors),
                   "parents": list(it.parents), "raters": len(per_rater), "top_votes": it.top_votes,
                   "score": round(statistics.mean(per_rater), 3) if per_rater else None}
            (rows if per_rater and len(per_rater) >= need else thin).append(row)
        rows.sort(key=lambda r: (-r["score"], -r["top_votes"], int(r["id"][2:])))
        for n, r in enumerate(rows, 1):
            r["rank"] = n
        return rows, thin

    # -- prompt block ------------------------------------------------------------------------------------------
    def block(self, max_bytes: int = 4000, text_chars: int = 280) -> str:
        """Every live idea is always shown (round-1 ideas must stay visible for voting). Over max_bytes the texts
        are dropped (id + title only), then titles are shortened; nothing is evicted."""
        if not self.ideas:
            return ""
        head = "=== IDEAS (brainstorm ledger; ids are stable, duplicates merged into the lower id) ==="

        def render(text_len: int | None, title_len: int) -> str:
            lines = [head]
            for iid in self.live():
                it = self.ideas[iid]
                par = f" (from {'+'.join(it.parents)})" if it.parents else ""
                title = _cut(it.title, title_len)
                body = f" — {_cut(it.text, text_len)}" if text_len else ""
                lines.append(f"{iid}{par} {title}{body} [by {', '.join(it.authors)}]")
            return "\n".join(lines)

        out = render(text_chars, 200)
        if len(out.encode()) > max_bytes:
            out = render(None, 200) + "\n(texts hidden to fit; ids and titles of all ideas shown)"
        for title_len in (80, 50, 30):
            if len(out.encode()) <= max_bytes:
                break
            out = render(None, title_len) + "\n(texts hidden to fit; ids and titles of all ideas shown)"
        return out


def _cut(s: str, n: int | None) -> str:
    return s if n is None or len(s) <= n else s[: max(1, n - 1)].rstrip() + "…"


def _clean(s: str) -> str:
    return " ".join((s or "").replace("**", "").split()).strip(" .")


# ====================================================================================================== room wiring
DEFAULT_CRITERIA = ("value", "feasibility", "novelty")

DIVERGE = """=== BRAINSTORM, ROUND 1 (diverge): YOUR TURN, {name} ===
Propose up to {n} distinct ideas for the brief above. One idea per line, exactly in this form:
IDEA: <short title> — <one sentence: what it is and why it helps>
Example line: IDEA: Append-only log — write each change to a log and compact it nightly, so a crash never loses data.
Rules: no criticism of anyone's ideas in this round. You answer independently: the other members are writing at the
same time and you will not see their ideas before you finish. Do not modify files or run commands."""

BUILD = """{ledger}

=== BRAINSTORM, ROUND {k} (build): YOUR TURN, {name} ===
Add up to {n} NEW ideas that extend or combine the ideas above (cite the ids you build on), one per line:
IDEA from #i3+#i7: <short title> — <one sentence>
A completely new idea is fine too: IDEA: <short title> — <one sentence>
If two listed ideas are really the same, add a line: SAME: #i4 = #i9
Rules: do not repeat listed ideas; no criticism yet. The other members write at the same time. Do not modify files or
run commands."""

BUILD_FULL = """{ledger}

=== BRAINSTORM, ROUND {k} (build): YOUR TURN, {name} ===
The idea list is full: do NOT add new ideas. If two listed ideas are really the same, add a line: SAME: #i4 = #i9
Otherwise answer with one line: NONE. The other members write at the same time. Do not modify files or run commands."""

TOP = """{ledger}

=== BRAINSTORM, ROUND {k} (vote): YOUR TURN, {name} ===
Pick the {n} best ideas above that you did NOT author{own}. Write exactly one line:
TOP: #i3, #i7, #i12
Do not modify files or run commands."""

SCORE = """{ledger}

=== BRAINSTORM, ROUND {k} (score): YOUR TURN, {name} ===
Criteria: {criteria} (1 = poor, 5 = excellent).
For EACH idea in the list above that you did NOT author{own}, write one line with {nc} numbers in that order and a
short reason for and against:
SCORE #i3: 4 3 5 — <reason for; reason against>
{top}Do not modify files or run commands."""

RETRY = ("\n\nYour last answer had no line in the required form. Answer again using ONLY the line forms shown above, "
         "one item per line.")

SYNTH = """=== BRAINSTORM RESULT (ranked by code from the members' scores; do not reorder) ===
{rows}

=== TASK ===
Write the team's brainstorm synthesis. Go through the top {n} ideas IN THIS ORDER, keeping each id (e.g. #i3) in its
heading. For each: what it is, the strongest reason for and the strongest reason against (from the members' SCORE
reasons), and the main dissent. If you think the ranking is wrong, add one short note at the end, marked
"Moderator note:"; do not change the order. Do not modify files."""


def _reply_entry(room, name: str, round_no: int) -> dict | None:
    for e in reversed(room.transcript):
        if (e.get("speaker") == name and e.get("round") == round_no and e.get("kind") == "msg" and not e.get("human")
                and not e.get("late")):                 # a late debate review is not this phase's answer
            return e
    return None


def _reply(room, name: str, round_no: int) -> str | None:
    e = _reply_entry(room, name, round_no)
    return None if e is None else (e.get("text") or "")


def _phase(room, L: Ledger, names: list[str], round_no: int, prompt_for, label: str, *, max_new: int | None = None,
           stats: dict) -> None:
    """All members answer at the same time (blind within the round); each reply is parsed into the ledger. A reply
    with no valid line fails validation (require=), so Room.call re-asks it within the one reply_retries budget."""
    room.round_no = round_no
    names = [n for n in names if n not in room.dropped]
    prompts = {n: room.assemble(n, prompt_for(n)) for n in names}
    require = ()
    if max_new != 0:                                    # a full-list round needs no line
        seen = copy.deepcopy(L)                         # members parse against the ledger as they were shown it

        def require(name: str) -> tuple:
            # boss trio 2026-12-30: probe exactly like the real ingest (member's own name, tidied text), so author
            # rules (no self-score, quotas) cannot pass the check and then parse 0 lines
            def has_line(text: str) -> bool:
                probe = copy.deepcopy(seen)
                probe.add_turn(name, round_no, room.tidy(text), max_new=max_new)
                return probe.last_parsed > 0
            return (has_line,)
    before = room.reask_counts.get("structure", 0)
    late, _, _ = room._run_concurrent(names, prompts, room.cfg.get("blind_deadline", 1800), label,
                                      require=require, retry_note=RETRY)
    room._wait_late(late)
    for n in names:
        text = _reply(room, n, round_no)
        if text is not None:
            L.add_turn(n, round_no, text, max_new=max_new)
    reasked = room.reask_counts.get("structure", 0) - before
    if reasked:
        stats["retries"] = stats.get("retries", 0) + reasked


def _subset_block(L: Ledger, ids: list[str], max_bytes: int) -> str:
    sub = Ledger()
    sub.ideas = {i: L.ideas[i] for i in ids}
    return sub.block(max_bytes=max_bytes)


def order_ok(text: str, ids: list[str]) -> bool:
    """True when the synthesis mentions the ranked ids in the code's order (first mention of each)."""
    pos = []
    for i in ids:
        m = re.search(re.escape(i) + r"(?!\d)", text or "")
        if not m:
            return False
        pos.append(m.start())
    return pos == sorted(pos)


def run(room, brief: str, *, rounds: int = 3, speaker: str = "user") -> dict:
    """One brainstorm session: diverge (round 1), build (rounds 2..R-1), converge (round R: scores, or TOP votes
    then scores on a shortlist when there are many ideas), ranking by code, synthesis by the moderator.
    Read-only throughout (every member call is a read-only call)."""
    from .ui import info, warn
    cfg = room.cfg
    crit = [str(x) for x in (cfg.get("brainstorm_criteria") or DEFAULT_CRITERIA)]
    n_ideas = int(cfg.get("brainstorm_ideas") or 5)
    n_more = int(cfg.get("brainstorm_more") or 3)
    n_top = int(cfg.get("brainstorm_top") or 5)
    short_n = int(cfg.get("brainstorm_shortlist") or 12)
    max_bytes = int(cfg.get("brainstorm_block_bytes") or 4000)
    stats: dict = {}
    names = room._seat_filter(room.active())
    # Live run 2026-12-29: a fixed cap of 30 with 9 members x 5 ideas let the first-parsed members fill the list and
    # dropped 42 ideas. The default cap now grows with the room, and each member's quota per round is shrunk so the
    # round fits the cap: nobody is starved because of answer order.
    cap = int(cfg.get("brainstorm_max_ideas") or max(30, len(names) * (n_ideas + n_more)))
    n_ideas = max(1, min(n_ideas, cap // max(1, len(names))))
    L = Ledger(max_ideas=cap, criteria=len(crit))
    room.brainstorm_ledger = L
    room.phase = "brainstorm"
    room.add(speaker, brief or "", human=True, round_no=1)

    def own(n: str) -> str:
        mine = [i for i in L.live() if n in L.ideas[i].authors]
        return f" (yours: {', '.join(mine)})" if mine else ""

    _phase(room, L, names, 1, lambda n: DIVERGE.format(name=n, n=n_ideas), "brainstorm round 1: diverge…",
           max_new=n_ideas, stats=stats)
    k = 1
    for k in range(2, max(3, rounds)):
        room_left = cap - len(L.ideas)
        if room_left < len(names):
            info(f"  brainstorm: the idea cap ({cap}) is nearly full; round {k} only marks duplicates")
        more = max(0, min(n_more, room_left // max(1, len(names))))
        _phase(room, L, names, k, lambda n, k=k, more=more: (BUILD if more else BUILD_FULL).format(
                   ledger=L.block(max_bytes), k=k, name=n, n=more),
               f"brainstorm round {k}: build…", max_new=more, stats=stats)
    k += 1
    shortlist = L.live()
    if len(shortlist) > short_n:
        _phase(room, L, names, k, lambda n: TOP.format(ledger=L.block(max_bytes), k=k, name=n, n=n_top, own=own(n)),
               f"brainstorm round {k}: vote…", stats=stats)
        shortlist = L.shortlist(short_n)
        k += 1
        top_line = ""
    else:
        top_line = f"Then one line naming your top {n_top} ideas that you did not author: TOP: #i3, #i7, #i12\n"
    _phase(room, L, names, k, lambda n: SCORE.format(ledger=_subset_block(L, shortlist, max_bytes), k=k, name=n,
                                                     criteria=", ".join(crit), nc=len(crit), own=own(n), top=top_line),
           f"brainstorm round {k}: score…", stats=stats)
    ranked, thin = L.ranked(min_raters=2, members=len(names))
    top_ids = [r["id"] for r in ranked[:n_top]]
    synthesis, ok = None, None
    if ranked:
        rows = []
        for r in ranked[:max(n_top, 10)]:
            it = L.ideas[r["id"]]
            why = "; ".join(f"{m}: {t}" for m, t in it.reasons.items())
            rows.append(f"{r['rank']}. {r['id']} {r['title']} — {r['text']} | score {r['score']} from {r['raters']} "
                        f"raters, {r['top_votes']} TOP votes | by {', '.join(r['authors'])}"
                        + (f" | reasons: {why}" if why else ""))
        mod = room.pick(cfg["moderator"])
        if mod:
            room.phase = "synthesis"
            synthesis = room.turn(mod, room.assemble(mod, SYNTH.format(rows="\n".join(rows), n=len(top_ids))),
                                  "readonly", "consensus", "is writing the brainstorm synthesis…", pin=True)
            ok = order_ok(synthesis or "", top_ids) if synthesis else None
            if ok is False:
                warn("The synthesis does not follow the ranked order; the ranked list in the result is the record.")
        room.last_plan = synthesis
    else:
        warn("No idea got enough ratings to be ranked.")
    room.phase = "done"
    info(f"  brainstorm: {len(L.live())} ideas, {len(ranked)} ranked, {L.malformed} malformed lines, "
         f"{L.rejected_over_cap} over the cap")
    return {"criteria": crit, "ideas": ranked, "not_enough_ratings": thin, "shortlist": shortlist,
            "synthesis": synthesis, "synthesis_order_ok": ok, "pending_same": L.pending_same(),
            "malformed_lines": L.malformed, "malformed_by": dict(L.malformed_by),
            "rejected_over_cap": L.rejected_over_cap, "over_quota": L.over_quota, "idea_cap": cap,
            "wrong_score_count": L.wrong_score_count,
            "self_scores_ignored": L.self_scores_ignored, "retries": stats.get("retries", 0),
            "rounds_completed": k}
