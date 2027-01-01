"""S1 Reasoning generators (kind `exact`): logic grid, register-machine trace, constrained counting, constrained
shortest path. Gold answers come from exact search in this file. `level` is the difficulty knob (1 easy .. 4 hard),
set on the dev seeds so that single opus scores 0.3-0.7, then frozen (design v2 G6)."""
from __future__ import annotations

import heapq
import itertools
from pathlib import Path

from common import ANSWER_NOTE, NAMES, rng, write_item

ATTRS = {
    "drink": ["kelp tea", "ashwater", "plum brine", "mossmilk", "sunwine", "cinder ale"],
    "beast": ["glimmerfox", "stonehare", "reedowl", "mirewolf", "dustcat", "shellbat"],
    "craft": ["weaver", "tinker", "glassmith", "rootdigger", "lampkeeper", "scribe"],
    "hall": ["amber", "cobalt", "jade", "rust", "ivory", "slate"],
}


# ----------------------------------------------------------------------------- logic grid
def _filter(cands, anames, clue):
    return [c for c in cands if clue({a: c[i] for i, a in enumerate(anames)})]


def gen_grid(seed: int, level: int):
    r = rng("grid", seed)
    n, k = {1: (4, 3), 2: (4, 4), 3: (5, 3), 4: (5, 3)}[level]
    anames = r.sample(list(ATTRS), k)
    vals = {a: r.sample(ATTRS[a], n) for a in anames}
    truth = {a: tuple(r.sample(range(n), n)) for a in anames}
    houses = [f"house {i + 1}" for i in range(n)]

    def pos(sol, a, v):
        return sol[a].index(v)

    def make_clue():
        kinds = {1: ["same", "at", "not", "left"], 2: ["same", "not", "left", "next", "at", "notat"],
                 3: ["same", "not", "left", "next", "at", "notat"],
                 4: ["same", "not", "left", "next", "notat"]}[level]       # level 4: no direct "X is in house n"
        t = r.choice(kinds)
        a1, a2 = r.sample(anames, 2)
        v1, v2 = r.randrange(n), r.randrange(n)
        p1, p2 = truth[a1].index(v1), truth[a2].index(v2)
        if t == "same":
            v2 = truth[a2][p1]
            return (f"The {vals[a1][v1]} {a1} and the {vals[a2][v2]} {a2} are in the same house.",
                    lambda s, a1=a1, a2=a2, v1=v1, v2=v2: pos(s, a1, v1) == pos(s, a2, v2))
        if t == "not":
            if p1 == p2:
                return None
            return (f"The {vals[a1][v1]} {a1} is not in the house of the {vals[a2][v2]} {a2}.",
                    lambda s, a1=a1, a2=a2, v1=v1, v2=v2: pos(s, a1, v1) != pos(s, a2, v2))
        if t == "left":
            if not p1 < p2:
                return None
            return (f"The {vals[a1][v1]} {a1} is somewhere left of (lower number than) the {vals[a2][v2]} {a2}.",
                    lambda s, a1=a1, a2=a2, v1=v1, v2=v2: pos(s, a1, v1) < pos(s, a2, v2))
        if t == "next":
            if abs(p1 - p2) != 1:
                return None
            return (f"The {vals[a1][v1]} {a1} is directly next to the {vals[a2][v2]} {a2}.",
                    lambda s, a1=a1, a2=a2, v1=v1, v2=v2: abs(pos(s, a1, v1) - pos(s, a2, v2)) == 1)
        if t == "at":
            return (f"The {vals[a1][v1]} {a1} is in {houses[p1]}.",
                    lambda s, a1=a1, v1=v1, p1=p1: pos(s, a1, v1) == p1)
        q = r.choice([i for i in range(n) if i != p1])
        return (f"The {vals[a1][v1]} {a1} is not in {houses[q]}.",
                lambda s, a1=a1, v1=v1, q=q: pos(s, a1, v1) != q)

    perms = list(itertools.permutations(range(n)))
    allc = list(itertools.product(perms, repeat=k))
    clues, cands = [], allc
    while len(cands) > 1:                          # each clue narrows the candidate set (exact, no search blow-up)
        c = make_clue()
        if c is None:
            continue
        nxt = _filter(cands, anames, c[1])
        if len(nxt) < len(cands):                  # only clues that add information
            clues.append(c)
            cands = nxt
    if level <= 2:                                 # drop redundant clues (no spare hints); cheap only for n = 4
        i = 0
        while i < len(clues):
            trial = clues[:i] + clues[i + 1:]
            left = allc
            for _, f in trial:
                left = _filter(left, anames, f)
            if len(left) == 1:
                clues = trial
            else:
                i += 1
    asks: list = []
    while len(asks) < 3:
        a = r.choice(anames)
        h = r.randrange(n)
        key = f"{a}_of_house_{h + 1}"
        if key not in dict(asks):
            asks.append((key, vals[a][truth[a][h]]))
    text = (f"{n} houses stand in a row, numbered 1 to {n} from left to right. In each house lives exactly one "
            f"person, and each house has exactly one value of each attribute below (no value repeats).\n\n"
            + "\n".join(f"- {a}: {', '.join(sorted(vals[a]))}" for a in anames)
            + "\n\nClues:\n" + "\n".join(f"{i + 1}. {t}" for i, (t, _) in enumerate(clues)))
    keys = ", ".join(k for k, _ in asks)
    brief = (f"Read puzzle.md. It has exactly one solution. Give the value for each of these keys: {keys}. "
             f"answer.json maps each key to the value name exactly as written in the puzzle. {ANSWER_NOTE}")
    return {"files": {"puzzle.md": text}, "gold": dict(asks), "brief": brief, "title": "Logic grid"}


# ----------------------------------------------------------------------------- register machine
def gen_trace(seed: int, level: int):
    """Structured programs (counted loops whose counter the body never touches) so every program halts; more loops
    and longer bodies with level. The final values come from running the program (_run)."""
    r = rng("trace", seed)
    regs = ["a", "b", "c", "d"][: 3 if level <= 2 else 4]
    ctr = regs[-1]
    work = regs[:-1]

    def op():
        x = r.choice(work)
        kind = r.choice(["add", "sub", "mul", "mod", "swap"] if level >= 2 else ["add", "sub", "mul"])
        if kind == "mod":
            return ("mod", x, str(r.randint(3, 11)))
        if kind == "swap" and len(work) > 1:
            return ("swap", x, r.choice([g for g in work if g != x]))
        if kind == "mul":
            return ("mul", x, str(r.randint(2, 3)))
        return (kind if kind != "swap" else "add", x, r.choice(work + [str(r.randint(1, 7))]))
    while True:
        prog = [(("set", g, r.randint(0, 6))) for g in work]
        for _ in range(1 if level <= 2 else 2):
            prog += [op() for _ in range(r.randint(0, 2))]
            body = [op() for _ in range(1 + level)]
            if level >= 2:                            # keep numbers readable
                body.append(("mod", r.choice(work), str(r.randint(50, 200))))
            prog.append(("set", ctr, r.randint(3, 3 + 2 * level)))
            prog += body
            prog.append(("sub", ctr, "1"))
            prog.append(("jnz", ctr, -(len(body) + 1)))
        init = {g: 0 for g in regs}
        res = _run(prog, init, cap=5000)
        if res is None:
            continue
        final, steps = res
        if all(abs(v) <= 10 ** 6 for v in final.values()):
            break

    def show(i):
        op, x, y = prog[i]
        return f"{i:>2}: {op} {x} {y}"
    text = ("A tiny machine has registers " + ", ".join(regs) + f". Start: {init}.\n"
            "Instructions (run from line 0; after a line, go to the next line unless it jumps):\n"
            "- set X n: X = n\n- add X Y / sub X Y / mul X Y: X = X (+ - *) Y, Y is a register or a number\n"
            "- mod X n: X = X mod n (Python %, result has the sign of n)\n- swap X Y: exchange X and Y\n"
            "- jnz X k: if X != 0, jump k lines (k < 0 = back); else go on\n"
            "The program stops when it moves past the last line.\n\n" + "\n".join(show(i) for i in range(len(prog))))
    brief = (f"Read machine.md and work out the final values of registers {', '.join(work)}. answer.json maps each "
             f"of these register names to its final integer value. {ANSWER_NOTE}")
    return {"files": {"machine.md": text}, "gold": {g: final[g] for g in work}, "brief": brief,
            "title": "Machine trace"}


def _run(prog, init, cap):
    regs = dict(init)
    pc, steps = 0, 0

    def val(y):
        return regs[y] if y in regs else int(y)
    while 0 <= pc < len(prog):
        steps += 1
        if steps > cap:
            return None
        op, x, y = prog[pc]
        if op == "set":
            regs[x] = int(y)
        elif op == "add":
            regs[x] += val(y)
        elif op == "sub":
            regs[x] -= val(y)
        elif op == "mul":
            regs[x] *= val(y)
        elif op == "mod":
            regs[x] %= int(y)
        elif op == "swap":
            regs[x], regs[y] = regs[y], regs[x]
        elif op == "jnz" and regs[x] != 0:
            pc += int(y)
            continue
        pc += 1
    return regs, steps


# ----------------------------------------------------------------------------- counting
def gen_count(seed: int, level: int):
    r = rng("count", seed)
    hi = [300, 2000, 9000, 40000][level - 1]
    pool = [
        ("divisible by {k}", lambda k: (lambda x: x % k == 0), lambda: r.randint(3, 13)),
        ("not divisible by {k}", lambda k: (lambda x: x % k != 0), lambda: r.randint(2, 9)),
        ("has a digit sum that is a multiple of {k}", lambda k: (lambda x: sum(map(int, str(x))) % k == 0),
         lambda: r.randint(3, 7)),
        ("does not contain the digit {k}", lambda k: (lambda x: str(k) not in str(x)), lambda: r.randint(0, 9)),
        ("leaves remainder {k0} when divided by {k1}", None, None),
        ("has its first digit larger than its last digit", lambda _k: (lambda x: int(str(x)[0]) > int(str(x)[-1])),
         lambda: 0),
    ]
    n_rules = 2 if level <= 2 else 3
    rules, fns = [], []
    for spec in r.sample(pool, n_rules):
        text, mk, arg = spec
        if mk is None:
            k1 = r.randint(4, 11)
            k0 = r.randint(1, k1 - 1)
            rules.append(text.format(k0=k0, k1=k1))
            fns.append(lambda x, k0=k0, k1=k1: x % k1 == k0)
        else:
            k = arg()
            rules.append(text.format(k=k))
            fns.append(mk(k))
    lo = r.randint(1, hi // 10)
    count = sum(1 for x in range(lo, hi + 1) if all(f(x) for f in fns))
    text = (f"Count the whole numbers x with {lo} <= x <= {hi} such that x:\n"
            + "\n".join(f"- {t}" for t in rules) + "\n(all conditions at once)")
    brief = f"Read count.md. answer.json = {{\"count\": <integer>}}. {ANSWER_NOTE}"
    return {"files": {"count.md": text}, "gold": {"count": count}, "brief": brief, "title": "Constrained count"}


# ----------------------------------------------------------------------------- shortest path
def gen_path(seed: int, level: int):
    r = rng("path", seed)
    n = [7, 9, 11, 13][level - 1]
    nodes = NAMES[:n]
    while True:
        edges = {}
        for i in range(n):
            for j in range(i + 1, n):
                if r.random() < 0.35:
                    edges[(nodes[i], nodes[j])] = r.randint(1, 20)
        start, goal, must = r.sample(nodes, 3)
        banned_after = r.choice([e for e in edges]) if edges and level >= 3 else None
        cost = _best(nodes, edges, start, goal, must, banned_after)
        if cost is not None:
            direct = _best(nodes, edges, start, goal, None, None)
            if direct is not None and (level == 1 or direct < cost):   # the rule must matter from level 2 on
                break
    lines = [f"- {a} -- {b}: {w}" for (a, b), w in sorted(edges.items())]
    rule = f"The route must pass through {must} at some point."
    if banned_after:
        rule += (f" After the route has passed through {must}, the road {banned_after[0]} -- {banned_after[1]} is "
                 f"closed (either direction).")
    text = (f"Roads (two-way, with travel cost):\n" + "\n".join(lines)
            + f"\n\nFind the cheapest route from {start} to {goal}. {rule} Nodes and roads may be reused.")
    brief = f"Read roads.md. answer.json = {{\"min_cost\": <integer>}}. {ANSWER_NOTE}"
    return {"files": {"roads.md": text}, "gold": {"min_cost": cost}, "brief": brief, "title": "Constrained path"}


def _best(nodes, edges, start, goal, must, banned_after):  # Dijkstra on (node, passed-must)
    adj = {v: [] for v in nodes}
    for (a, b), w in edges.items():
        adj[a].append((b, w, (a, b)))
        adj[b].append((a, w, (a, b)))
    seen0 = start == must if must else True
    pq = [(0, start, seen0)]
    dist = {}
    while pq:
        d, v, seen = heapq.heappop(pq)
        if (v, seen) in dist:
            continue
        dist[(v, seen)] = d
        if v == goal and seen:
            return d
        for u, w, e in adj[v]:
            if seen and banned_after and e == banned_after:
                continue
            s2 = seen or (u == must)
            if (u, s2) not in dist:
                heapq.heappush(pq, (d + w, u, s2))
    return None


GENS = {"grid": gen_grid, "trace": gen_trace, "count": gen_count, "path": gen_path}
RELEASE_SPLIT = {"grid": 8, "trace": 8, "count": 7, "path": 7}      # 30, stratified (Gemini #7)


def build(out: Path, seeds_by_family: dict[str, list[int]], levels: dict[str, int], prefix: str) -> list[str]:
    ids = []
    for fam, seeds in seeds_by_family.items():
        for s in seeds:
            it = GENS[fam](s, levels[fam])
            iid = f"{prefix}-{fam}-{s:04d}"
            write_item(out, iid, title=it["title"], brief=it["brief"], kind="exact", files=it["files"],
                       gold=it["gold"], extra={"family": fam, "seed": s, "level": levels[fam]})
            ids.append(iid)
    return ids
