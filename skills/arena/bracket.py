#!/usr/bin/env python3
"""bracket.py: the tournament state machine behind /arena.

The whole arena lives in one JSON file (arena.json), so the orchestrator never
loses track of who is alive, who fought whom and what happens next, even if its
own context gets compacted halfway through a 100-agent run.

    python3 bracket.py plan --agents 100             # rounds, sub-agent calls and waves. Writes nothing.
    python3 bracket.py init --agents 100 --seed 7 --task-file task.md [--baseline-file old.md]
    python3 bracket.py init --full --task "..."      # 100 agents (default 16)
    python3 bracket.py next                          # what to do now, and the exact command for it
    python3 bracket.py prompts <phase>               # write the sub-agent briefs, list the jobs left, in waves
    python3 bracket.py check <phase>                 # which outputs are still missing
    python3 bracket.py fail <job_id>                 # stand-ins for a job that failed twice (never a judge)
    python3 bracket.py pairings                      # this round's matches, including the bye
    python3 bracket.py collect                       # read every judge verdict and record the winners
    python3 bracket.py record <match_id> <winner_id> [--reason "..."]
    python3 bracket.py advance                       # close the round, eliminate the losers, pair the survivors
    python3 bracket.py status                        # alive and eliminated, per round
    python3 bracket.py winner                        # the survivor, what it beat, the attacks it survived
    python3 bracket.py card <agent_id>               # one competitor's strategy card
    python3 bracket.py run [--parallel 10]           # run the whole arena outside the chat, with claude -p

Phases, in order: spawn, then per round attack, defend, judge; then final (only when
there is a rejected answer to beat). Every command takes --dir; without it, the run
named in .arena/LATEST is used.

Python 3.8+, standard library only.
"""
import argparse
import collections
import concurrent.futures
import json
import math
import os
import random
import re
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SELF = os.path.abspath(__file__)
STRATEGIES_PATH = os.path.join(HERE, "strategies.json")
TEMPLATES_DIR = os.path.join(HERE, "templates")
RUBRIC_PATH = os.path.join(HERE, "rubric.md")

QUICK_AGENTS = 16
FULL_AGENTS = 100
DEFAULT_AGENTS = QUICK_AGENTS
DEFAULT_WAVE = 10          # Claude Code runs at most 10 tool calls at once by default
ROOT = ".arena"
LATEST = "LATEST"
STATE_FILE = "arena.json"
PHASES = ("spawn", "shape", "screen", "attack", "defend", "judge", "synth", "synthjudge", "final")
TEMPLATES = ("competitor", "shape", "screen", "attacker", "defender", "judge", "synth", "synthjudge", "final")
JUDGES = ("shape", "screen", "judge", "synthjudge", "final")   # job kinds, and the phases that run them
CALLS_BEFORE_JUDGING = 4   # 2 attacks, 2 defenses per match
PANEL_ROUNDS = 2           # the last rounds, where one wrong verdict costs the most
PANEL_JUDGES = 3
SCREEN_GROUP = 10          # at most this many solutions per screening judge
SCREEN_KEEP = 2            # the best of each group that enter the bracket
SHAPE_SAMPLE = 10          # at most this many solutions for the shape judge
SHAPES = ("converged", "diverged", "varied")
RANKED_RUNNERS_UP = 3      # a champion the shape judge ranked first: the editor borrows from the next 3
PICK_AGENTS = 6            # --pick: no bracket, the shape judge's first pick is the champion
DEFAULT_PARALLEL = 10
DEFAULT_TIMEOUT = 1200     # seconds per sub-agent job in `run`
JUDGE_TRIES = 3
WORKER_TOOLS = "Read,Grep,Glob,Write,WebSearch"
NEEDED_FLAGS = ("--safe-mode", "--tools", "--allowedTools", "--permission-prompts", "--add-dir",
                "--no-session-persistence", "--output-format", "--append-system-prompt", "--model")
WORKER_AGENT = os.path.join(os.path.dirname(os.path.dirname(HERE)), "agents", "arena-worker.md")


class ArenaError(Exception):
    pass


# ---------------------------------------------------------------- the cards

def load_strategies(path=STRATEGIES_PATH):
    with open(path, encoding="utf-8") as fh:
        data = json.load(fh)
    for key in ("reasoning", "workflows", "strategies"):
        items = data.get(key) or []
        if not items:
            raise ArenaError("strategies.json has no '%s' entries" % key)
        ids = [it["id"] for it in items]
        if len(set(ids)) != len(ids):
            raise ArenaError("strategies.json has a duplicate id in '%s'" % key)
        for it in items:
            if not it.get("name") or not it.get("how"):
                raise ArenaError("strategies.json entry '%s' needs a name and a how" % it["id"])
    return data


def combo_count(data):
    return len(data["reasoning"]) * len(data["workflows"]) * len(data["strategies"])


def _edge_colour(edges, k):
    """Properly edge-colour a bipartite (multi)graph with k colours, then balance it.

    edges are (row, col) pairs and k must be at least the largest degree. Proper
    means no two edges at the same row, or at the same col, share a colour. Every
    bipartite graph has one (Konig), found here with alternating-path swaps. Then
    de Werra's swaps even the colour classes out until each is used floor or ceil
    of len(edges) / k times.
    """
    colour = [None] * len(edges)
    at = ({}, {})

    def slot(side, node):
        return at[side].setdefault(node, {})

    def put(e, c):
        u, v = edges[e]
        colour[e] = c
        slot(0, u)[c] = e
        slot(1, v)[c] = e

    def take(e):
        u, v = edges[e]
        del slot(0, u)[colour[e]]
        del slot(1, v)[colour[e]]

    def walk(side, node, first, other):
        path, c = [], first
        while True:
            e = slot(side, node).get(c)
            if e is None or e in path:
                return path
            path.append(e)
            node = edges[e][1 - side]
            side = 1 - side
            c = other if c == first else first

    def swap(path, a, b):
        new = {e: (b if colour[e] == a else a) for e in path}
        for e in path:
            take(e)
        for e in path:
            put(e, new[e])

    for e, (u, v) in enumerate(edges):
        free_u = [c for c in range(k) if c not in slot(0, u)]
        free_v = set(c for c in range(k) if c not in slot(1, v))
        c = next((c for c in free_u if c in free_v), None)
        if c is None:
            a, b = free_u[0], min(free_v)
            swap(walk(1, v, a, b), a, b)
            c = a
        put(e, c)

    while True:
        count = [0] * k
        for c in colour:
            count[c] += 1
        hi = max(range(k), key=lambda c: (count[c], -c))
        lo = min(range(k), key=lambda c: (count[c], c))
        if count[hi] - count[lo] <= 1:
            return colour
        swapped = False
        for side in (0, 1):
            for node in sorted(at[side]):
                s = at[side][node]
                if hi in s and lo not in s:
                    path = walk(side, node, hi, lo)
                    if sum(colour[e] == hi for e in path) > sum(colour[e] == lo for e in path):
                        swap(path, hi, lo)
                        swapped = True
                        break
            if swapped:
                break
        if not swapped:
            raise ArenaError("could not balance the strategy cards")


def deal(n, seed, data):
    """Deal n distinct (reasoning, workflow, strategy) index triples, one per agent.

    Deterministic for a given seed and strategies.json. Guarantees:
      - no card is dealt twice
      - every reasoning mode, workflow and strategy is dealt as evenly as possible
        (any two counts differ by at most 1), so 100 agents use all of them
      - while every reasoning mode and every workflow has no more agents than there
        are strategies (up to 144 agents with the shipped cards): no two agents share
        a reasoning mode and a workflow, a reasoning mode and a strategy, or a
        workflow and a strategy. Any two agents differ in at least two of the three.

    How: agent slot i gets reasoning i mod R and workflow (i + i // lcm(R, W)) mod W,
    which never repeats a workflow inside a reasoning mode and stays balanced. The
    strategies are then a balanced proper edge colouring of that reasoning x
    workflow grid. The seed shuffles every list's labels and who gets which card.
    """
    R, W, S = len(data["reasoning"]), len(data["workflows"]), len(data["strategies"])
    total = R * W * S
    if n < 1 or n > total:
        raise ArenaError("can deal between 1 and %d cards, not %d" % (total, n))
    rng = random.Random("arena-deal:%s" % seed)
    pr, pw, ps = list(range(R)), list(range(W)), list(range(S))
    rng.shuffle(pr)
    rng.shuffle(pw)
    rng.shuffle(ps)
    lcm = R * W // math.gcd(R, W)
    cells = [(i % R, (i + i // lcm) % W) for i in range(n)]
    deg_r = max(sum(1 for r, _ in cells if r == x) for x in range(R))
    deg_w = max(sum(1 for _, w in cells if w == x) for x in range(W))
    if deg_r <= S and deg_w <= S:
        order = list(range(n))
        rng.shuffle(order)
        colours = _edge_colour([cells[i] for i in order], S)
        strategy_of = {order[j]: colours[j] for j in range(n)}
        triples = [(r, w, strategy_of[i]) for i, (r, w) in enumerate(cells)]
    else:
        # Past that size a repeat pair is unavoidable. Stay balanced and never repeat a card.
        count, pairs_rs, pairs_ws, used, triples = [0] * S, {}, {}, set(), []
        for r, w in cells:
            low = min(count)
            s = min((c for c in range(S) if (r, w, c) not in used),
                    key=lambda c: (count[c] - low, pairs_rs.get((r, c), 0), pairs_ws.get((w, c), 0), c))
            used.add((r, w, s))
            count[s] += 1
            pairs_rs[(r, s)] = pairs_rs.get((r, s), 0) + 1
            pairs_ws[(w, s)] = pairs_ws.get((w, s), 0) + 1
            triples.append((r, w, s))
    dealt = [(pr[r], pw[w], ps[s]) for r, w, s in triples]
    rng.shuffle(dealt)
    return dealt


def agent_ids(n):
    width = max(3, len(str(n)))
    return ["a%0*d" % (width, i) for i in range(1, n + 1)]


def bracket_sizes(n):
    """Alive count at the start of each round, ending at 1. 100 -> 50 -> 25 -> 13 -> 7 -> 4 -> 2 -> 1."""
    sizes = [n]
    while sizes[-1] > 1:
        sizes.append((sizes[-1] + 1) // 2)
    return sizes


# ---------------------------------------------------------------- paths

def spawn_out(d, aid):
    return os.path.join(d, "r0", aid + ".md")


def why_out(d, aid):
    return os.path.join(d, "r0", aid + ".why.md")


def shape_out(d):
    return os.path.join(d, "r0", "shape.json")


def screen_out(d, gid):
    return os.path.join(d, "r0", "screen.%s.json" % gid)


def attack_out(d, rnd, mid, attacker):
    return os.path.join(d, "r%d" % rnd, "%s.%s.attack.md" % (mid, attacker))


def defense_out(d, rnd, mid, aid):
    return os.path.join(d, "r%d" % rnd, "%s.%s.defense.md" % (mid, aid))


def revised_out(d, rnd, mid, aid):
    return os.path.join(d, "r%d" % rnd, "%s.%s.solution.md" % (mid, aid))


def verdict_out(d, rnd, mid, k):
    return os.path.join(d, "r%d" % rnd, "%s.verdict%d.json" % (mid, k))


def final_out(d):
    return os.path.join(d, "final.verdict.json")


def synth_out(d):
    return os.path.join(d, "synth", "merged.md")


def synth_verdict_out(d, k):
    return os.path.join(d, "synth", "verdict%d.json" % k)


def prompt_path(d, rnd, job_id):
    sub = "final" if rnd is None else "r%d" % rnd
    return os.path.join(d, "prompts", sub, job_id + ".md")


def flag_out(d, job_id):
    return os.path.join(d, "flags", job_id + ".md")


def flags(state):
    """[(job id, first line)] for every job that saw text in its material trying to direct it."""
    folder = os.path.join(state["dir"], "flags")
    if not os.path.isdir(folder):
        return []
    found = []
    for name in sorted(os.listdir(folder)):
        path = os.path.join(folder, name)
        if name.endswith(".md") and os.path.isfile(path):
            with open(path, encoding="utf-8", errors="replace") as fh:
                found.append((name[:-3], next((l.strip() for l in fh if l.strip()), "(no text)")))
    return found


def _has_output(path):
    return os.path.isfile(path) and os.path.getsize(path) > 0


# ---------------------------------------------------------------- the bracket

def screen_groups(ids, seed):
    """Deal the competitors into balanced screening groups of at most SCREEN_GROUP,
    each in a shuffled order so the order a judge reads them in means nothing."""
    ids = list(ids)
    random.Random("arena-screen:%s" % seed).shuffle(ids)
    k = math.ceil(len(ids) / SCREEN_GROUP)
    return [ids[i::k] for i in range(k)]


def shape_sample(ids, seed):
    """At most SHAPE_SAMPLE solutions for the shape judge, dealt by the seed, in a shuffled
    order so the order the judge reads them in means nothing."""
    ids = list(ids)
    random.Random("arena-shape:%s" % seed).shuffle(ids)
    return ids[:SHAPE_SAMPLE]


def screen_entrants(n):
    return SCREEN_KEEP * math.ceil(n / SCREEN_GROUP)


def bracket_n(state):
    """How many competitors entered round 1: all of them, or the ones the screening kept."""
    return state.get("bracket_n") or state["agents_n"]


def new_state(n, seed, data, run_dir, wave=DEFAULT_WAVE, has_baseline=False, screen=False, pick=False):
    run_dir = os.path.abspath(run_dir)
    ids = agent_ids(n)
    agents = {}
    for aid, (r, w, s) in zip(ids, deal(n, seed, data)):
        agents[aid] = {
            "card": {
                "reasoning": dict(data["reasoning"][r]),
                "workflow": dict(data["workflows"][w]),
                "strategy": dict(data["strategies"][s]),
            },
            "solution": spawn_out(run_dir, aid),
            "alive": True,
            "eliminated_in": None,
            "eliminated_by": None,
            "byes": 0,
        }
    state = {
        "version": 1,
        "created": time.strftime("%Y-%m-%d %H:%M:%S"),
        "seed": seed,
        "agents_n": n,
        "cards_available": combo_count(data),
        "wave": wave,
        "dir": run_dir,
        "has_baseline": bool(has_baseline),
        "agents": agents,
        "rounds": [],
        "champion": None,
        "final": None,
        "shape": {"sample": shape_sample(ids, seed), "result": None, "decision": None} if n > 1 else None,
        "screen": {"groups": screen_groups(ids, seed), "result": None} if screen else None,
        "bracket_n": screen_entrants(n) if screen else n,
        "pick": bool(pick),
    }
    if not screen and not pick:
        open_round(state, ids)
    return state


def pair_round(state, rnd, alive):
    """Seeded pairing. An odd pool gives one bye, to an agent with the fewest byes so far.
    Where it can, it pairs agents with different reasoning modes, so every attack comes
    from a genuinely different angle. The first-listed side is random, which is the
    order the judge reads them in."""
    agents = state["agents"]
    rng = random.Random("arena-pair:%s:%d" % (state["seed"], rnd))
    pool = sorted(alive)
    rng.shuffle(pool)
    bye = None
    if len(pool) % 2:
        fewest = min(agents[a]["byes"] for a in pool)
        bye = next(a for a in pool if agents[a]["byes"] == fewest)
        pool.remove(bye)
    width = max(2, len(str(len(pool) // 2)))
    matches = []
    while pool:
        a = pool.pop(0)
        mode = agents[a]["card"]["reasoning"]["id"]
        j = next((k for k, b in enumerate(pool) if agents[b]["card"]["reasoning"]["id"] != mode), 0)
        b = pool.pop(j)
        if rng.random() < 0.5:
            a, b = b, a
        matches.append({
            "id": "r%d-m%0*d" % (rnd, width, len(matches) + 1),
            "a": a, "b": b,
            "winner": None, "loser": None, "reason": None,
            "survived": [], "scores": None, "source": None,
        })
    return matches, bye


def open_round(state, alive):
    """Open the next round, or crown the champion when one agent is left."""
    alive = sorted(alive)
    if len(alive) == 1:
        state["champion"] = alive[0]
        if state.get("has_baseline") and not state.get("final"):
            rng = random.Random("arena-final:%s" % state["seed"])
            x = "champion" if rng.random() < 0.5 else "baseline"
            state["final"] = {"X": x, "Y": "baseline" if x == "champion" else "champion", "result": None}
        return None
    rnd = len(state["rounds"]) + 1
    matches, bye = pair_round(state, rnd, alive)
    rd = {"n": rnd, "alive": alive, "matches": matches, "bye": bye, "closed": False}
    state["rounds"].append(rd)
    return rd


def current_round(state):
    if state["champion"] or not state["rounds"]:
        return None
    rd = state["rounds"][-1]
    return None if rd["closed"] else rd


def norm_agent(state, raw):
    raw = str(raw).strip().lower()
    if raw in state["agents"]:
        return raw
    digits = raw.lstrip("a")
    if digits.isdigit():
        for aid in state["agents"]:
            if int(aid[1:]) == int(digits):
                return aid
    raise ArenaError("no agent called '%s'" % raw)


def find_match(state, mid):
    rd = current_round(state)
    if rd is None:
        raise ArenaError("no round is open" + (" (the arena has a champion)" if state["champion"] else ""))
    raw = str(mid).strip().lower()
    for m in rd["matches"]:
        if m["id"] == raw:
            return rd, m
    tail = raw.split("-m")[-1].lstrip("m")
    if tail.isdigit():
        for m in rd["matches"]:
            if int(m["id"].split("-m")[-1]) == int(tail):
                return rd, m
    raise ArenaError("no match '%s' in round %d (run pairings)" % (mid, rd["n"]))


def record(state, mid, winner, reason=None, survived=None, scores=None, source="manual"):
    rd, m = find_match(state, mid)
    winner = norm_agent(state, winner)
    if winner not in (m["a"], m["b"]):
        raise ArenaError("%s is not in %s (%s vs %s)" % (winner, m["id"], m["a"], m["b"]))
    previous = m["winner"]
    m["winner"] = winner
    m["loser"] = m["b"] if winner == m["a"] else m["a"]
    m["reason"] = reason or None
    m["survived"] = list(survived or [])
    m["scores"] = scores
    m["source"] = source
    return m, previous


def advance(state):
    """Close the current round: eliminate every loser, carry the winners' revised
    solutions forward, give the bye its free pass, and open the next round."""
    rd = current_round(state)
    if rd is None:
        raise ArenaError("no round is open" + (" (the arena has a champion)" if state["champion"] else ""))
    unrecorded = [m["id"] for m in rd["matches"] if not m["winner"]]
    if unrecorded:
        raise ArenaError("round %d has %d unrecorded match(es): %s"
                         % (rd["n"], len(unrecorded), ", ".join(unrecorded)))
    survivors = []
    for m in rd["matches"]:
        loser = state["agents"][m["loser"]]
        loser["alive"] = False
        loser["eliminated_in"] = rd["n"]
        loser["eliminated_by"] = m["winner"]
        for aid in (m["a"], m["b"]):
            rev = revised_out(state["dir"], rd["n"], m["id"], aid)
            if _has_output(rev):
                state["agents"][aid]["solution"] = rev
        survivors.append(m["winner"])
    if rd["bye"]:
        state["agents"][rd["bye"]]["byes"] += 1
        survivors.append(rd["bye"])
    rd["closed"] = True
    open_round(state, survivors)
    return survivors


def rounds_played(state):
    return sum(1 for rd in state["rounds"] if rd["closed"])


def alive_ids(state):
    return sorted(a for a, v in state["agents"].items() if v["alive"])


# ---------------------------------------------------------------- the shape check

def shape_open(state):
    sh = state.get("shape")
    return bool(sh and not sh.get("result"))


def shape_stopped(state):
    """True when the shape check stopped the run and the user has not decided yet."""
    sh = state.get("shape")
    return bool(sh and sh.get("result") and not sh.get("decision"))


def champion_taken(state):
    """True when the champion is the shape judge's first pick, with no bracket."""
    return (state.get("shape") or {}).get("decision") in ("take", "pick")


def _assumption(raw):
    """The reading every solution took because the task leaves it open, or None. A malformed
    one is dropped, not rerun: it is optional, and a rerun costs a call."""
    if not isinstance(raw, dict) or not str(raw.get("reading") or "").strip():
        return None
    alts = raw.get("alternatives") if isinstance(raw.get("alternatives"), list) else []
    return {"reading": str(raw["reading"]).strip()[:300],
            "alternatives": [str(a).strip()[:200] for a in alts if str(a).strip()][:3]}


def _shape_verdict(path, sample):
    """The shape judge's verdict, checked: a known shape, at least one reading, and a ranking
    of every sampled solution. Ids outside the sample are dropped."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        v = extract_json(fh.read())
    if not isinstance(v, dict):
        raise ArenaError("verdict is not a JSON object")
    shape = str(v.get("shape") or "").strip().lower()
    if shape not in SHAPES:
        raise ArenaError("shape is not one of %s" % ", ".join(SHAPES))

    def ids(raw):
        out = []
        for x in raw if isinstance(raw, list) else []:
            aid = str(x).strip().lower()
            if aid in sample and aid not in out:
                out.append(aid)
        return out
    ranking = ids(v.get("ranking"))
    if len(ranking) != len(sample):
        raise ArenaError("the ranking names %d of the %d solutions it was given" % (len(ranking), len(sample)))
    readings = []
    for r in v.get("readings") if isinstance(v.get("readings"), list) else []:
        text = str(r.get("reading") or "").strip() if isinstance(r, dict) else ""
        if text:
            readings.append({"reading": text[:300], "ids": ids(r.get("ids"))})
    if not readings:
        raise ArenaError("verdict has no readings")
    return {"shape": shape, "readings": readings,
            "assumption": None if shape == "diverged" else _assumption(v.get("assumption")),
            "ranking": ranking, "reason": str(v.get("reason") or "")[:400]}


def collect_shape(state):
    """Read the shape judge's verdict. Varied goes on to the bracket; converged, diverged and a
    shared assumption stop the run until the user decides (`shape --take` or `shape --ack`).
    With --pick the first pick is the champion, and only diverged stops."""
    sh = state["shape"]
    path = shape_out(state["dir"])
    if not _has_output(path):
        return [("shape", "missing", "")]
    try:
        sh["result"] = _shape_verdict(path, sh["sample"])
    except ArenaError as e:
        os.replace(path, path + ".unreadable")
        return [("shape", "unreadable", str(e))]
    res = sh["result"]
    if state.get("pick"):
        if res["shape"] != "diverged":
            take_first(state, "pick")
    elif res["shape"] == "varied" and not res["assumption"]:
        sh["decision"] = "bracket"
    return [("shape", "recorded", "%s, %d reading(s), %s%s first%s"
             % (res["shape"], len(res["readings"]), "a shared assumption, " if res["assumption"] else "",
                res["ranking"][0], "" if sh["decision"] else ". The run stops until the user decides"))]


def take_first(state, decision="take"):
    """The shape judge's first pick is the champion (the user took it, or --pick): the screening
    and the bracket are skipped. The synthesis and the final check still run."""
    sh = state["shape"]
    champ = sh["result"]["ranking"][0]
    sh["decision"] = decision
    for aid, a in state["agents"].items():
        if aid != champ:
            a["alive"], a["eliminated_in"], a["eliminated_by"] = False, 0, "shape"
    state["rounds"], state["screen"] = [], None
    open_round(state, [champ])


# ---------------------------------------------------------------- screening

def screen_open(state):
    scr = state.get("screen")
    return bool(scr and not scr.get("result"))


def _gid(i):
    return "g%02d" % (i + 1)


def _ranking(path, group):
    """A screening judge's ranking, reduced to the ids of its group, best first."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        v = extract_json(fh.read())
    if not isinstance(v, dict) or not isinstance(v.get("ranking"), list):
        raise ArenaError("verdict has no ranking list")
    order = []
    for x in v["ranking"]:
        aid = str(x).strip().lower()
        if aid in group and aid not in order:
            order.append(aid)
    if len(order) < min(SCREEN_KEEP, len(group)):
        raise ArenaError("the ranking names fewer than %d solutions of its group" % SCREEN_KEEP)
    return order, str(v.get("reason") or "")[:400]


def collect_screen(state):
    """Read every group's ranking. Only when all are readable: the top SCREEN_KEEP of each
    group go on, the rest are out in round 0, and round 1 opens."""
    scr = state["screen"]
    results, ranked = [], {}
    for i, group in enumerate(scr["groups"]):
        path = screen_out(state["dir"], _gid(i))
        if not _has_output(path):
            results.append(("screen." + _gid(i), "missing", ""))
            continue
        try:
            ranked[_gid(i)] = _ranking(path, group)
        except ArenaError as e:
            os.replace(path, path + ".unreadable")
            results.append(("screen." + _gid(i), "unreadable", str(e)))
    if results:
        return results
    kept = []
    for i, group in enumerate(scr["groups"]):
        top = ranked[_gid(i)][0][:SCREEN_KEEP]
        kept.extend(top)
        for aid in group:
            if aid not in top:
                a = state["agents"][aid]
                a["alive"], a["eliminated_in"], a["eliminated_by"] = False, 0, "screen"
    scr["result"] = {gid: {"ranking": order, "reason": reason} for gid, (order, reason) in ranked.items()}
    open_round(state, kept)
    return [("screen", "recorded", "%d of %d go on to the bracket" % (len(kept), state["agents_n"]))]


# ---------------------------------------------------------------- synthesis

def runners_up(state):
    """The synthesis editor borrows from these. After a bracket: the agents eliminated in the
    last two rounds, latest first (the finalist and the semifinalists). After `shape --take` or
    with --pick: the next RANKED_RUNNERS_UP in the shape judge's ranking."""
    if champion_taken(state):
        return state["shape"]["result"]["ranking"][1:1 + RANKED_RUNNERS_UP]
    last = rounds_played(state)
    out = [(-v["eliminated_in"], aid) for aid, v in state["agents"].items()
           if v["eliminated_in"] is not None and v["eliminated_in"] >= last - 1]
    return [aid for _, aid in sorted(out)]


def synth_labels(state):
    """Which blind label, X or Y, is the champion as it won and which the edited version."""
    x = "champion" if random.Random("arena-synth:%s" % state["seed"]).random() < 0.5 else "merged"
    return {"X": x, "Y": "merged" if x == "champion" else "champion"}


def synth_open(state):
    syn = state.get("synth")
    return bool(state["champion"] and syn is not None and not syn.get("result"))


def synth_unchanged(state):
    """True when the editor handed back the champion as it was: there is nothing to judge."""
    def text(path):
        with open(path, encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    return text(synth_out(state["dir"])) == text(state["agents"][state["champion"]]["solution"])


def champion_solution(state):
    """The solution that leaves the arena: the edited one if it beat the champion."""
    if ((state.get("synth") or {}).get("result") or {}).get("better") == "merged":
        return synth_out(state["dir"])
    return state["agents"][state["champion"]]["solution"]


# ---------------------------------------------------------------- verdicts

_WEIGHT_RE = re.compile(r"^\| (\w+) \| (\d+) \|", re.M)


def rubric_path(name):
    """rubric.md when name is None, otherwise rubric-<name>.md next to this file."""
    if name is None:
        return RUBRIC_PATH
    path = os.path.join(HERE, "rubric-%s.md" % name)
    if not os.path.isfile(path):
        have = sorted(f[len("rubric-"):-len(".md")] for f in os.listdir(HERE)
                      if f.startswith("rubric-") and f.endswith(".md"))
        raise ArenaError("no rubric called '%s' (there is: %s)" % (name, ", ".join(have) or "nothing"))
    return path


def load_weights(path):
    """The criteria and their weights, read from the rubric's table in table order."""
    with open(path, encoding="utf-8") as fh:
        weights = [(k.lower(), int(w)) for k, w in _WEIGHT_RE.findall(fh.read())]
    keys = [k for k, _ in weights]
    if not weights or len(set(keys)) != len(keys) or "fatal" in keys:
        raise ArenaError("%s needs a criteria table with distinct names, none called fatal" % path)
    total = sum(w for _, w in weights)
    if total != 100:
        raise ArenaError("the weights in %s add up to %d, not 100" % (path, total))
    return weights


def judges_in(agents_n, rnd):
    """One judge per match, and a panel in the last PANEL_ROUNDS rounds."""
    rounds = len(bracket_sizes(agents_n)) - 1
    return PANEL_JUDGES if rnd > rounds - PANEL_ROUNDS else 1


def weighted_total(scores, weights):
    """0 to 100 from 0 to 10 scores, weighted as in the rubric. None if any is missing."""
    if not isinstance(scores, dict):
        return None
    total = 0.0
    for key, weight in weights:
        v = scores.get(key)
        if isinstance(v, bool):
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        total += max(0.0, min(10.0, v)) * weight
    return round(total / 10.0, 2)


def _truthy(v):
    if isinstance(v, str):
        return v.strip().lower() in ("true", "yes", "1")
    return bool(v)


def extract_json(text):
    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    i, j = text.find("{"), text.rfind("}")
    if i != -1 and j > i:
        try:
            return json.loads(text[i:j + 1])
        except ValueError:
            return None
    return None


def decide(verdict, a, b, weights):
    """Apply the rubric's arithmetic to a judge's verdict.

    The winner is the higher weighted total. A fatal solution cannot beat a
    non-fatal one. On an exact tie: fewer standing attacks, then the higher score
    on the heaviest criterion, then the judge's own pick. If the judge's pick
    disagrees with its own scores, the scores win and the note says so.
    Returns (winner, {a: total, b: total}, note).
    """
    if not isinstance(verdict, dict):
        raise ArenaError("verdict is not a JSON object")
    raw_scores = verdict.get("scores") or {}
    scores = {str(k).strip().lower(): v for k, v in raw_scores.items()} if isinstance(raw_scores, dict) else {}
    sa, sb = scores.get(a), scores.get(b)
    pick_raw = str(verdict.get("winner") or "").strip().lower()
    in_a = re.search(r"\b%s\b" % re.escape(a), pick_raw) is not None
    in_b = re.search(r"\b%s\b" % re.escape(b), pick_raw) is not None
    pick = a if (in_a and not in_b) else b if (in_b and not in_a) else None
    ta, tb = weighted_total(sa, weights), weighted_total(sb, weights)
    totals = {a: ta, b: tb}
    if ta is None or tb is None:
        if pick:
            return pick, totals, "scores incomplete, used the judge's pick"
        raise ArenaError("verdict has neither complete scores nor a clear winner")
    fa, fb = _truthy(sa.get("fatal")), _truthy(sb.get("fatal"))
    if fa != fb:
        winner = b if fa else a
    elif ta != tb:
        winner = a if ta > tb else b
    else:
        standing = verdict.get("standing") if isinstance(verdict.get("standing"), dict) else {}
        standing = {str(k).strip().lower(): v for k, v in standing.items()}
        na = len(standing.get(a) or []) if isinstance(standing.get(a), list) else None
        nb = len(standing.get(b) or []) if isinstance(standing.get(b), list) else None
        heaviest = max(weights, key=lambda kw: kw[1])[0]
        ca, cb = float(sa.get(heaviest, 0)), float(sb.get(heaviest, 0))
        if na is not None and nb is not None and na != nb:
            winner = a if na < nb else b
        elif ca != cb:
            winner = a if ca > cb else b
        elif pick:
            winner = pick
        else:
            raise ArenaError("exact tie and the judge did not pick a winner")
    note = ""
    if pick and pick != winner:
        note = "judge picked %s but its own scores favour %s, so the scores win" % (pick, winner)
    return winner, totals, note


def _xy_verdict(path, weights):
    """A blind X/Y verdict, decided by the rubric. Returns (verdict, winner label, totals, note)."""
    with open(path, encoding="utf-8", errors="replace") as fh:
        v = extract_json(fh.read())
    if isinstance(v, dict) and isinstance(v.get("scores"), dict):
        v = dict(v, scores={str(k).strip().lower(): s for k, s in v["scores"].items()})
    return (v,) + decide(v, "x", "y", weights)


def collect_synth(state):
    syn = state["synth"]
    if not runners_up(state):
        syn["result"] = {"better": "champion", "reason": "no runners-up to borrow from"}
        return [("synth", "recorded", syn["result"]["reason"])]
    if not _has_output(synth_out(state["dir"])):
        return [("synth", "missing", "")]
    if synth_unchanged(state):
        syn["result"] = {"better": "champion", "reason": "the editor found nothing worth taking"}
        return [("synth", "recorded", syn["result"]["reason"])]
    labels = synth_labels(state)
    verdicts, results = [], []
    for k in range(1, PANEL_JUDGES + 1):
        path = synth_verdict_out(state["dir"], k)
        if not _has_output(path):
            results.append(("synth.judge%d" % k, "missing", ""))
            continue
        try:
            verdicts.append(_xy_verdict(path, state["weights"]))
        except ArenaError as e:
            os.replace(path, path + ".unreadable")
            results.append(("synth.judge%d" % k, "unreadable", str(e)))
    if results:
        return results
    merged_votes = sum(1 for _, w, _, _ in verdicts if labels[w.upper()] == "merged")
    better = "merged" if merged_votes * 2 > len(verdicts) else "champion"
    v = next(x[0] for x in verdicts if labels[x[1].upper()] == better)
    totals = {}
    for label, who in labels.items():
        given = [t[label.lower()] for _, _, t, _ in verdicts if t[label.lower()] is not None]
        totals[who] = round(sum(given) / len(given), 2) if given else None
    votes = merged_votes if better == "merged" else len(verdicts) - merged_votes
    syn["result"] = {"better": better, "votes": "%d-%d" % (votes, len(verdicts) - votes),
                     "champion_total": totals["champion"], "merged_total": totals["merged"],
                     "reason": str(v.get("reason") or "")[:400]}
    return [("synth", "recorded", "%s is better, %s" % (better, syn["result"]["votes"]))]


def collect(state):
    """Record every verdict the judges have written for the open round (or the synthesis
    or the final check). An unreadable verdict is set aside as <name>.unreadable so the
    judge job shows up as missing again and gets re-run."""
    d = state["dir"]
    results = []
    if shape_open(state):
        return collect_shape(state)
    if screen_open(state):
        return collect_screen(state)
    if synth_open(state):
        return collect_synth(state)
    if state["champion"]:
        fin = state.get("final")
        if not fin or fin.get("result"):
            return results
        path = final_out(d)
        if not _has_output(path):
            return [("final", "missing", "")]
        try:
            v, w, totals, note = _xy_verdict(path, state["weights"])
        except ArenaError as e:
            os.replace(path, path + ".unreadable")
            return [("final", "unreadable", str(e))]
        better = fin[w.upper()]
        fin["result"] = {
            "better": better,
            "champion_total": totals["x" if fin["X"] == "champion" else "y"],
            "baseline_total": totals["x" if fin["X"] == "baseline" else "y"],
            "reason": str(v.get("reason") or "")[:400],
            "fixed": [str(x) for x in (v.get("fixed") or [])][:10] if isinstance(v.get("fixed"), list) else [],
        }
        return [("final", "recorded", ("%s is better. %s" % (better, note)).strip())]
    rd = current_round(state)
    if rd is None:
        return results
    judges = judges_in(bracket_n(state), rd["n"])
    for m in rd["matches"]:
        if m["winner"]:
            continue
        verdicts, complete = [], True
        for k in range(1, judges + 1):
            path = verdict_out(d, rd["n"], m["id"], k)
            label = "%s.judge%d" % (m["id"], k)
            if not _has_output(path):
                results.append((label, "missing", ""))
                complete = False
                continue
            with open(path, encoding="utf-8", errors="replace") as fh:
                v = extract_json(fh.read())
            try:
                verdicts.append((v,) + decide(v, m["a"], m["b"], state["weights"]))
            except ArenaError as e:
                os.replace(path, path + ".unreadable")
                results.append((label, "unreadable", str(e)))
                complete = False
        if not complete:
            continue
        votes = [w for _, w, _, _ in verdicts]
        winner = m["a"] if votes.count(m["a"]) > votes.count(m["b"]) else m["b"]
        v, _, _, note = next(x for x in verdicts if x[1] == winner)
        totals = {}
        for aid in (m["a"], m["b"]):
            given = [t[aid] for _, _, t, _ in verdicts if t[aid] is not None]
            totals[aid] = round(sum(given) / len(given), 2) if given else None
        source = "judge" if judges == 1 else "panel %d-%d" % (votes.count(winner), judges - votes.count(winner))
        survived = v.get("survived") if isinstance(v.get("survived"), list) else []
        record(state, m["id"], winner,
               reason=str(v.get("reason") or "")[:400],
               survived=[str(x) for x in survived][:10],
               scores=totals, source=source)
        loser = m["loser"]
        line = "%s beat %s, %s to %s" % (winner, loser, _fmt(totals[winner]), _fmt(totals[loser]))
        if judges > 1:
            line += " (%s)" % source
        results.append((m["id"], "recorded", line + (". " + note if note else "")))
    return results


def _fmt(x):
    return "?" if x is None else ("%g" % x)


# ---------------------------------------------------------------- jobs and prompts

def phase_jobs(state, phase):
    """Every sub-agent job for a phase, with its prompt file and the outputs it must write.
    Matches that already have a recorded winner are skipped."""
    if phase not in PHASES:
        raise ArenaError("unknown phase '%s' (one of: %s)" % (phase, ", ".join(PHASES)))
    d = state["dir"]
    jobs = []
    if phase == "spawn":
        for aid in sorted(state["agents"]):
            jobs.append({"id": aid + ".spawn", "kind": "competitor", "round": 0, "agent": aid,
                         "outputs": [spawn_out(d, aid), why_out(d, aid)]})
    elif phase == "shape":
        if shape_open(state):
            jobs.append({"id": "shape.judge", "kind": "shape", "round": 0, "sample": state["shape"]["sample"],
                         "outputs": [shape_out(d)]})
    elif phase == "final":
        fin = state.get("final")
        if state["champion"] and fin and not fin.get("result"):
            jobs.append({"id": "final.judge", "kind": "final", "round": None, "outputs": [final_out(d)]})
    elif phase == "screen":
        if screen_open(state):
            for i, group in enumerate(state["screen"]["groups"]):
                jobs.append({"id": "screen." + _gid(i), "kind": "screen", "round": 0, "group": group,
                             "outputs": [screen_out(d, _gid(i))]})
    elif phase == "synth":
        if synth_open(state) and runners_up(state):
            jobs.append({"id": "synth.merge", "kind": "synth", "round": None, "outputs": [synth_out(d)]})
    elif phase == "synthjudge":
        if synth_open(state) and runners_up(state) and _has_output(synth_out(d)) and not synth_unchanged(state):
            # Like a panel: the judges alternate which version they read first.
            for k in range(1, PANEL_JUDGES + 1):
                first, second = ("X", "Y") if k % 2 else ("Y", "X")
                jobs.append({"id": "synth.judge%d" % k, "kind": "synthjudge", "round": None,
                             "a": first, "b": second, "outputs": [synth_verdict_out(d, k)]})
    else:
        rd = current_round(state)
        if rd is None:
            return []
        n = rd["n"]
        for m in rd["matches"]:
            if m["winner"]:
                continue
            a, b = m["a"], m["b"]
            if phase == "attack":
                for me, opp in ((a, b), (b, a)):
                    jobs.append({"id": "%s.%s.attack" % (m["id"], me), "kind": "attacker", "round": n,
                                 "agent": me, "opponent": opp, "match": m["id"],
                                 "outputs": [attack_out(d, n, m["id"], me)]})
            elif phase == "defend":
                for me, opp in ((a, b), (b, a)):
                    jobs.append({"id": "%s.%s.defend" % (m["id"], me), "kind": "defender", "round": n,
                                 "agent": me, "opponent": opp, "match": m["id"],
                                 "outputs": [defense_out(d, n, m["id"], me), revised_out(d, n, m["id"], me)]})
            else:
                # A panel's judges alternate which solution they read first.
                for k in range(1, judges_in(bracket_n(state), n) + 1):
                    first, second = (a, b) if k % 2 else (b, a)
                    jobs.append({"id": "%s.judge%d" % (m["id"], k), "kind": "judge", "round": n,
                                 "match": m["id"], "a": first, "b": second,
                                 "outputs": [verdict_out(d, n, m["id"], k)]})
    for j in jobs:
        j["prompt"] = prompt_path(d, j["round"], j["id"])
    return jobs


def missing_jobs(jobs):
    return [j for j in jobs if not all(_has_output(p) for p in j["outputs"])]


def fail_job(state, job_id):
    """Write stand-ins for the missing outputs of a job that failed twice, so the arena
    can move on. A failed defense keeps the solution as it was. Judges are refused:
    a match is only ever decided by a judge. Returns (job, paths written)."""
    job = None
    for phase in ("spawn", "attack", "defend", "synth"):
        job = next((j for j in phase_jobs(state, phase) if j["id"] == job_id), None)
        if job:
            break
    if job is None:
        if any(j["id"] == job_id for phase in JUDGES for j in phase_jobs(state, phase)):
            raise ArenaError("%s is a judge. Never decide a match yourself: give it a fresh run" % job_id)
        raise ArenaError("no open job called '%s'" % job_id)
    written = []
    for i, path in enumerate(job["outputs"]):
        if _has_output(path):
            continue
        body = "NO OUTPUT\n"
        if job["kind"] == "defender" and i == 1:
            with open(state["agents"][job["agent"]]["solution"], encoding="utf-8", errors="replace") as fh:
                body = fh.read()
        if job["kind"] == "synth":
            with open(state["agents"][state["champion"]]["solution"], encoding="utf-8", errors="replace") as fh:
                body = fh.read()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(body)
        written.append(path)
    return job, written


_PLACEHOLDER_RE = re.compile(r"\{\{(\w+)\}\}")


def load_templates(folder=TEMPLATES_DIR):
    found, missing = {}, []
    for name in TEMPLATES:
        path = os.path.join(folder, name + ".md")
        if not os.path.isfile(path):
            missing.append(name)
            continue
        with open(path, encoding="utf-8") as fh:
            found[name] = fh.read().rstrip("\n")
    if missing:
        raise ArenaError("%s is missing prompt templates: %s" % (folder, ", ".join(missing)))
    return found


def fill(template, values):
    """One pass, so a task that itself contains {{braces}} is left exactly as written."""
    wanted = set(_PLACEHOLDER_RE.findall(template))
    missing = sorted(wanted - set(values))
    if missing:
        raise ArenaError("no value for placeholder(s): %s" % ", ".join(missing))
    return _PLACEHOLDER_RE.sub(lambda m: str(values[m.group(1)]), template)


def read_task(state):
    """The task exactly as init stored it (init adds one trailing newline to the file)."""
    with open(os.path.join(state["dir"], "task.md"), encoding="utf-8") as fh:
        return fh.read().rstrip("\n")


def _card_values(card):
    return {
        "reasoning_name": card["reasoning"]["name"], "reasoning_how": card["reasoning"]["how"],
        "workflow_name": card["workflow"]["name"], "workflow_how": card["workflow"]["how"],
        "strategy_name": card["strategy"]["name"], "strategy_how": card["strategy"]["how"],
    }


def _words(path):
    if not os.path.isfile(path):
        return 0
    with open(path, encoding="utf-8", errors="replace") as fh:
        return len(fh.read().split())


def render_job(state, job, templates, task):
    d = state["dir"]
    agents = state["agents"]
    v = {"task": task, "arena_dir": d, "rubric": os.path.join(d, "rubric.md"), "n": state["agents_n"],
         "flag_out": flag_out(d, job["id"])}
    kind = job["kind"]
    if kind == "competitor":
        aid = job["agent"]
        v.update(_card_values(agents[aid]["card"]))
        # Half the field never sees the rejected answer, so it cannot pull all of them toward it.
        if state.get("has_baseline") and int(aid[1:]) % 2 == 0:
            v["baseline_note"] = (
                "The user already got an answer to this task and was NOT satisfied with it. The task "
                "says what they disliked about it. You are not shown that answer, so that you start "
                "fresh instead of from it: do not look for it. The winner of this arena is compared "
                "with it at the end.")
        elif state.get("has_baseline"):
            v["baseline_note"] = (
                "The user already got an answer to this task and was NOT satisfied with it. It is at "
                "%s. Read it first and work out exactly why it fell short. Then beat it. Do not just "
                "polish it: the winner of this arena is compared with that answer at the end."
                % os.path.join(d, "baseline.md"))
        else:
            v["baseline_note"] = "There is no earlier answer to beat. Start from the task."
        v.update(agent=aid, out=job["outputs"][0], why_out=job["outputs"][1])
    elif kind == "attacker":
        me, opp = job["agent"], job["opponent"]
        v.update(_card_values(agents[me]["card"]))
        v.update(agent=me, target=opp, match=job["match"], round=job["round"],
                 own_solution=agents[me]["solution"], target_solution=agents[opp]["solution"],
                 out=job["outputs"][0])
    elif kind == "defender":
        me, opp = job["agent"], job["opponent"]
        v.update(_card_values(agents[me]["card"]))
        v.update(agent=me, attacker=opp, match=job["match"], round=job["round"],
                 own_solution=agents[me]["solution"],
                 attacks=attack_out(d, job["round"], job["match"], opp),
                 defense_out=job["outputs"][0], solution_out=job["outputs"][1])
    if kind in JUDGES:
        v["scores_blank"] = "{%s, \"fatal\": false}" % ", ".join("\"%s\": 0" % k for k, _ in state["weights"])
    if kind == "judge":
        n, mid, a, b = job["round"], job["match"], job["a"], job["b"]
        v.update(match=mid, round=n, first=a, second=b, job=job["id"],
                 first_solution=revised_out(d, n, mid, a), second_solution=revised_out(d, n, mid, b),
                 first_attacks=attack_out(d, n, mid, b), second_attacks=attack_out(d, n, mid, a),
                 first_defense=defense_out(d, n, mid, a), second_defense=defense_out(d, n, mid, b),
                 first_words=_words(revised_out(d, n, mid, a)), second_words=_words(revised_out(d, n, mid, b)),
                 first_words_before=_words(agents[a]["solution"]),
                 second_words_before=_words(agents[b]["solution"]),
                 out=job["outputs"][0])
    elif kind == "shape":
        sample = job["sample"]
        v.update(count=len(sample), job=job["id"], out=job["outputs"][0],
                 solutions="\n".join("- %s: %s (note: %s)" % (aid, agents[aid]["solution"], why_out(d, aid))
                                     for aid in sample))
    elif kind == "screen":
        group = job["group"]
        v.update(count=len(group), keep=SCREEN_KEEP, job=job["id"], out=job["outputs"][0],
                 solutions="\n".join("- %s: %s" % (aid, agents[aid]["solution"]) for aid in group))
    elif kind == "synth":
        champ = state["champion"]
        if champion_taken(state):
            v.update(how="%d competitors each wrote a solution to one task. A judge ranked %d of them, and the "
                         "champion came first. The runners-up came next, but one of them may still do some "
                         "single thing better." % (state["agents_n"], len(state["shape"]["sample"])),
                     order="in the judge's order",
                     verdicts="There was no bracket, so nothing attacked the champion. The judge's ranking, "
                              "with its reason: %s" % shape_out(d))
        else:
            last = rounds_played(state)
            m = next(m for m in state["rounds"][last - 1]["matches"] if champ in (m["a"], m["b"]))
            v.update(how="%d competitors fought over one task, and one solution survived %d rounds. The "
                         "runners-up it outlasted lost on their totals, but one of them may still do some "
                         "single thing better." % (state["agents_n"], last),
                     order="latest eliminated first",
                     verdicts="The judges' verdicts on the champion's last match, with the attacks still "
                              "standing against it:\n" + "\n".join(
                                  "- %s" % verdict_out(d, last, m["id"], k)
                                  for k in range(1, judges_in(bracket_n(state), last) + 1)))
        v.update(out=job["outputs"][0], champion_solution=agents[champ]["solution"], champion_why=why_out(d, champ),
                 runners_up="\n".join("- %s (note: %s)" % (agents[aid]["solution"], why_out(d, aid))
                                      for aid in runners_up(state)))
    elif kind == "synthjudge":
        a, b = job["a"], job["b"]
        path = lambda label: os.path.join(d, "synth", label + ".md")
        v.update(first=a, second=b, first_solution=path(a), second_solution=path(b),
                 first_words=_words(path(a)), second_words=_words(path(b)), job=job["id"],
                 out=job["outputs"][0])
    elif kind == "final":
        if champion_taken(state):
            how = ("%d competitors each wrote a solution to one task, and a judge ranked one of them first of %d."
                   % (state["agents_n"], len(state["shape"]["sample"])))
        else:
            how = ("%d competitors fought over one task and a single solution survived %d rounds."
                   % (state["agents_n"], rounds_played(state)))
        v.update(how=how,
                 x_solution=os.path.join(d, "final", "X.md"),
                 y_solution=os.path.join(d, "final", "Y.md"),
                 out=job["outputs"][0])
    return fill(templates[kind], v)


def write_prompts(state, phase):
    jobs = phase_jobs(state, phase)
    if not jobs:
        return jobs
    templates = load_templates()
    task = read_task(state)
    os.makedirs(os.path.join(state["dir"], "flags"), exist_ok=True)
    for j in jobs:
        for p in j["outputs"] + [j["prompt"]]:
            os.makedirs(os.path.dirname(p), exist_ok=True)
        body = render_job(state, j, templates, task)
        with open(j["prompt"], "w", encoding="utf-8") as fh:
            fh.write(body + "\n")
    if phase == "spawn":
        for aid in state["agents"]:
            os.makedirs(os.path.join(state["dir"], "scratch", aid), exist_ok=True)
    if phase in ("final", "synthjudge"):
        # Blind copies: the judges see X and Y, never which one is the champion.
        if phase == "final":
            labels = state["final"]
            sources = {"champion": champion_solution(state), "baseline": os.path.join(state["dir"], "baseline.md")}
        else:
            labels = synth_labels(state)
            sources = {"champion": state["agents"][state["champion"]]["solution"], "merged": synth_out(state["dir"])}
        folder = os.path.join(state["dir"], "final" if phase == "final" else "synth")
        os.makedirs(folder, exist_ok=True)
        for label in ("X", "Y"):
            with open(sources[labels[label]], encoding="utf-8", errors="replace") as src, \
                    open(os.path.join(folder, label + ".md"), "w", encoding="utf-8") as dst:
                dst.write(src.read())
    return jobs


def next_action(state):
    """(phase, jobs_left, jobs_total). phase is one of flags, spawn, shape, decide, screen,
    attack, defend, judge, synth, synthjudge, final, collect, advance, done."""
    # The first flag stops the run until the user says go on; after that, flags are only reported.
    if not state.get("flags_ack") and flags(state):
        return "flags", [], []
    spawn = phase_jobs(state, "spawn")
    left = missing_jobs(spawn)
    if left:
        return "spawn", left, spawn
    if shape_open(state):
        jobs = phase_jobs(state, "shape")
        left = missing_jobs(jobs)
        return ("shape", left, jobs) if left else ("collect", [], jobs)
    # Converged or diverged stops the run once, until the user decides.
    if shape_stopped(state):
        return "decide", [], []
    if screen_open(state):
        jobs = phase_jobs(state, "screen")
        left = missing_jobs(jobs)
        return ("screen", left, jobs) if left else ("collect", [], jobs)
    if synth_open(state):
        for phase in ("synth", "synthjudge"):
            jobs = phase_jobs(state, phase)
            left = missing_jobs(jobs)
            if left:
                return phase, left, jobs
        return "collect", [], []
    if state["champion"]:
        fin = state.get("final")
        if fin and not fin.get("result"):
            jobs = phase_jobs(state, "final")
            left = missing_jobs(jobs)
            return ("final", left, jobs) if left else ("collect", [], jobs)
        return "done", [], []
    for phase in ("attack", "defend", "judge"):
        jobs = phase_jobs(state, phase)
        left = missing_jobs(jobs)
        if left:
            return phase, left, jobs
    rd = current_round(state)
    if any(not m["winner"] for m in rd["matches"]):
        return "collect", [], []
    return "advance", [], []


# ---------------------------------------------------------------- plan

def plan_rows(n, wave=DEFAULT_WAVE):
    rows = []
    for rnd, alive in enumerate(bracket_sizes(n)[:-1], start=1):
        m = alive // 2
        judges = judges_in(n, rnd) * m
        waves = 2 * math.ceil(2 * m / wave) + math.ceil(judges / wave)
        rows.append({"round": rnd, "alive": alive, "matches": m, "bye": alive % 2,
                     "calls": CALLS_BEFORE_JUDGING * m + judges, "waves": waves})
    return rows


def plan_totals(n, wave=DEFAULT_WAVE, screen=False, pick=False):
    shape = 1 if n > 1 else 0
    groups = math.ceil(n / SCREEN_GROUP) if screen else 0
    entrants = screen_entrants(n) if screen else n
    rows = [] if pick else plan_rows(entrants, wave)
    calls = n + shape + groups + sum(r["calls"] for r in rows)
    waves = math.ceil(n / wave) + shape + math.ceil(groups / wave) + sum(r["waves"] for r in rows)
    return {"agents": n, "pick": pick, "shape": shape, "screen_groups": groups, "entrants": entrants, "rounds": len(rows),
            "calls": calls, "waves": waves, "rows": rows}


def _check_screen(n, screen):
    if screen and n <= SCREEN_GROUP:
        raise ArenaError("--screen needs more than %d agents: with fewer there is nothing to screen" % SCREEN_GROUP)


# ---------------------------------------------------------------- state io

def run_dir_from(args):
    if getattr(args, "dir", None):
        return os.path.abspath(args.dir)
    latest = os.path.join(ROOT, LATEST)
    if os.path.isfile(latest):
        with open(latest, encoding="utf-8") as fh:
            return fh.read().strip()
    raise ArenaError("no arena here. Run init first, or pass --dir")


def load_state(args):
    d = run_dir_from(args)
    path = os.path.join(d, STATE_FILE)
    if not os.path.isfile(path):
        raise ArenaError("no %s in %s" % (STATE_FILE, d))
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_state(state):
    path = os.path.join(state["dir"], STATE_FILE)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=1)
        fh.write("\n")
    os.replace(tmp, path)


def _cmd(run_dir, *parts):
    return 'python3 "%s" %s --dir "%s"' % (SELF, " ".join(parts), run_dir)


def _card_line(card):
    return "%s + %s + %s" % (card["reasoning"]["name"], card["workflow"]["name"], card["strategy"]["name"])


# ---------------------------------------------------------------- headless runner

def find_claude(given):
    """The claude CLI to run jobs with, checked for every flag `run` passes it."""
    path = given or os.environ.get("ARENA_CLAUDE") or shutil.which("claude")
    if not path or not shutil.which(path):
        raise ArenaError("no claude CLI found. Pass --claude <path>, or run the arena in the chat")
    try:
        p = subprocess.run([path, "--help"], capture_output=True, text=True, timeout=60,
                           stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise ArenaError("%s --help failed: %s" % (path, e))
    lacking = [f for f in NEEDED_FLAGS if not re.search(r"(^|\s)%s\b" % re.escape(f), p.stdout)]
    if lacking:
        raise ArenaError("%s lacks %s. Update it, or run the arena in the chat" % (path, ", ".join(lacking)))
    return path


def worker_rules():
    """The worker agent's instructions without its frontmatter, or "" when the skill
    was installed without the agents folder."""
    if not os.path.isfile(WORKER_AGENT):
        return ""
    with open(WORKER_AGENT, encoding="utf-8") as fh:
        text = fh.read()
    parts = text.split("---", 2)
    return parts[2].strip() if text.startswith("---") and len(parts) == 3 else text.strip()


def job_argv(state, job, claude, rules):
    # Writes are allowed only under the run folder (//abs is an absolute path in a permission
    # rule); anything else that would ask for permission is refused, since nobody is there to answer.
    argv = [claude, "-p", "Read %s and follow it exactly. It is your whole brief." % job["prompt"],
            "--safe-mode", "--tools", WORKER_TOOLS,
            "--allowedTools", "WebSearch Edit(/%s/**)" % state["dir"],
            "--add-dir", state["dir"], "--permission-prompts", "none",
            "--no-session-persistence", "--output-format", "json"]
    if rules:
        argv += ["--append-system-prompt", rules]
    model = state.get("models", {}).get("judge" if job["kind"] in JUDGES else "competitor")
    if model:
        argv += ["--model", model]
    return argv


def _result_info(out):
    """(cost in USD, refused tool calls) from claude -p --output-format json, which is one
    result object in some versions and a list of messages ending in it in others."""
    try:
        data = json.loads(out)
    except ValueError:
        return 0.0, 0
    if isinstance(data, list):
        data = next((m for m in reversed(data) if isinstance(m, dict) and m.get("type") == "result"), {})
    if not isinstance(data, dict):
        return 0.0, 0
    return float(data.get("total_cost_usd") or 0), len(data.get("permission_denials") or [])


def _run_job(argv, cwd, timeout, log, live):
    with subprocess.Popen(argv, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as p:
        live.add(p)
        try:
            out, err = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            out, err = p.communicate()
            err += "\narena: timed out after %ds\n" % timeout
        finally:
            live.discard(p)
    os.makedirs(os.path.dirname(log), exist_ok=True)
    with open(log, "w", encoding="utf-8") as fh:
        fh.write(out + ("\n--- stderr\n" + err if err else ""))
    return _result_info(out)


def run_arena(run_dir, claude, parallel, timeout):
    """Drive the arena to DONE with one claude -p process per job. Only missing outputs are
    run, so a stopped run picks up where it was. Returns (cost, refused job ids, stand-ins,
    stopped): stopped is "flags" when a flag the user has not acknowledged stopped it after a
    phase, "decide" when the shape check stopped it for the user, else None."""
    rules = worker_rules()
    tries = collections.Counter()
    cost, refused, stand_ins = 0.0, [], []
    live = set()
    while True:
        state = load_state(argparse.Namespace(dir=run_dir))
        phase, left, _ = next_action(state)
        rd = current_round(state)
        if phase in ("done", "flags", "decide"):
            return cost, refused, stand_ins, None if phase == "done" else phase
        if phase == "collect":
            for mid, what, note in collect(state):
                if what != "recorded":
                    print("  %s %s, judging it again. %s" % (mid, what, note))
                elif mid in ("shape", "screen", "synth"):
                    print("%s: %s" % (mid, note), flush=True)
            save_state(state)
            continue
        if phase == "advance":
            survivors = advance(state)
            save_state(state)
            print("round %d done: %d of %d left" % (rd["n"], len(survivors), state["agents_n"]), flush=True)
            continue
        write_prompts(state, phase)
        todo = []
        for j in left:
            judge = j["kind"] in JUDGES
            if tries[j["id"]] < (JUDGE_TRIES if judge else 2):
                todo.append(j)
            elif judge:
                raise ArenaError("%s failed %d times, see %s. Run again to retry"
                                 % (j["id"], JUDGE_TRIES, os.path.join(state["dir"], "logs")))
            else:
                fail_job(state, j["id"])
                stand_ins.append(j["id"])
        start = time.time()
        with concurrent.futures.ThreadPoolExecutor(max_workers=parallel) as pool:
            futures = {}
            for j in todo:
                tries[j["id"]] += 1
                log = os.path.join(state["dir"], "logs", "%s.try%d.json" % (j["id"], tries[j["id"]]))
                futures[pool.submit(_run_job, job_argv(state, j, claude, rules),
                                    state.get("workdir") or os.getcwd(), timeout, log, live)] = j
            try:
                for f in concurrent.futures.as_completed(futures):
                    c, denials = f.result()
                    cost += c
                    if denials:
                        refused.append(futures[f]["id"])
            except BaseException:
                for p in list(live):
                    p.kill()
                raise
        if todo:
            where = "round %d %s" % (rd["n"], phase) if phase in ("attack", "defend", "judge") else phase
            gone = len(missing_jobs(todo))
            print("%s: %d job(s) in %ds%s" % (where, len(todo), time.time() - start,
                                             ", %d without output" % gone if gone else ""), flush=True)


def _stop(signum, frame):
    raise KeyboardInterrupt


# ---------------------------------------------------------------- commands

def _agents_arg(args):
    if sum((args.quick, args.full, args.agents is not None)) > 1:
        raise ArenaError("pass only one of --quick, --full and --agents")
    if args.pick:
        if args.full or args.quick or args.screen:
            raise ArenaError("--pick has no bracket: it takes --agents 2 to %d, without --full, --quick or --screen"
                             % SHAPE_SAMPLE)
        n = PICK_AGENTS if args.agents is None else args.agents
        if not 2 <= n <= SHAPE_SAMPLE:
            raise ArenaError("--pick takes 2 to %d agents: the shape judge reads every one" % SHAPE_SAMPLE)
        return n
    if args.full:
        return FULL_AGENTS
    if args.quick:
        return QUICK_AGENTS
    return DEFAULT_AGENTS if args.agents is None else args.agents


def _sizes_line(t):
    sizes = " -> ".join(str(s) for s in bracket_sizes(t["entrants"]))
    return "%d, screened to %s" % (t["agents"], sizes) if t["screen_groups"] else sizes


def cmd_plan(args):
    n = _agents_arg(args)
    if n < 1:
        raise ArenaError("--agents must be at least 1")
    _check_screen(n, args.screen)
    t = plan_totals(n, args.wave, args.screen, args.pick)
    if args.json:
        print(json.dumps(t, indent=1))
        return 0
    if args.pick:
        print("%d agents, pick mode: no bracket, waves of %d" % (n, args.wave))
    else:
        print("%d agents, %d rounds, waves of %d" % (n, t["rounds"], args.wave))
    print("")
    print("  round  alive  matches  bye  sub-agent calls  waves")
    print("  spawn  %5d  %7s  %3s  %15d  %5d" % (n, "-", "-", n, math.ceil(n / args.wave)))
    if t["shape"]:
        print("  shape  %5d  %7s  %3s  %15d  %5d" % (n, "-", "-", 1, 1))
    if t["screen_groups"]:
        print("  screen %5d  %7s  %3s  %15d  %5d" % (n, "-", "-", t["screen_groups"],
                                                    math.ceil(t["screen_groups"] / args.wave)))
    for r in t["rows"]:
        print("  %5d  %5d  %7d  %3s  %15d  %5d"
              % (r["round"], r["alive"], r["matches"], "yes" if r["bye"] else "-", r["calls"], r["waves"]))
    print("  total                     %15d  %5d" % (t["calls"], t["waves"]))
    print("")
    if args.pick:
        print("  the shape judge reads all %d solutions and ranks them; its first pick is the champion" % n)
        print("  diverged (the solutions read the task in different ways) stops the run for the user")
        print("  plus %d calls with --synth, and 1 for the final check when there is a rejected answer to beat"
              % (1 + PANEL_JUDGES))
        return 0
    print("  alive per round: %s" % _sizes_line(t))
    if t["shape"]:
        print("  shape check: one judge reads %d of the %d solutions; converged or diverged stops the run"
              " for the user" % (min(n, SHAPE_SAMPLE), n))
    if t["screen_groups"]:
        print("  screening: %d groups of at most %d, one judge each, the best %d of each go on"
              % (t["screen_groups"], SCREEN_GROUP, SCREEN_KEEP))
    print("  the last %d rounds have %d judges per match, and the majority decides" % (PANEL_ROUNDS, PANEL_JUDGES))
    print("  plus 1 call for the final check when there is a rejected answer to beat")
    return 0


def cmd_init(args):
    n = _agents_arg(args)
    if args.wave < 1:
        raise ArenaError("--wave must be at least 1")
    data = load_strategies()
    if n < 1 or n > combo_count(data):
        raise ArenaError("--agents must be between 1 and %d (the number of distinct cards)" % combo_count(data))
    _check_screen(n, args.screen)
    if args.task_file:
        with open(args.task_file, encoding="utf-8") as fh:
            task = fh.read()
    else:
        task = args.task or ""
    task = task.strip()
    if not task:
        raise ArenaError("the task is empty. Pass --task-file or --task")
    baseline = None
    if args.baseline_file:
        with open(args.baseline_file, encoding="utf-8") as fh:
            baseline = fh.read().strip()
        if not baseline:
            raise ArenaError("the baseline file is empty")
    rubric = rubric_path(args.rubric)
    weights = load_weights(rubric)
    seed = args.seed if args.seed is not None else random.SystemRandom().randrange(1, 1000000)
    default_dir = not args.dir
    d = os.path.abspath(args.dir or os.path.join(ROOT, "run-%s-s%s" % (time.strftime("%Y%m%d-%H%M%S"), seed)))
    if os.path.exists(os.path.join(d, STATE_FILE)):
        raise ArenaError("%s already has an arena in it. Pick another --dir" % d)
    os.makedirs(d, exist_ok=True)
    # Keeps hundreds of run files out of the user's git status.
    ignore = os.path.join(ROOT if default_dir else d, ".gitignore")
    if not os.path.exists(ignore):
        with open(ignore, "w", encoding="utf-8") as fh:
            fh.write("*\n")
    with open(os.path.join(d, "task.md"), "w", encoding="utf-8") as fh:
        fh.write(task + "\n")
    if baseline:
        with open(os.path.join(d, "baseline.md"), "w", encoding="utf-8") as fh:
            fh.write(baseline + "\n")
    # The run gets its own copy of the rubric: frozen for this run, and inside the
    # working directory, so judges can read it without a permission prompt each.
    with open(rubric, encoding="utf-8") as src, \
            open(os.path.join(d, "rubric.md"), "w", encoding="utf-8") as dst:
        dst.write(src.read())
    state = new_state(n, seed, data, d, wave=args.wave, has_baseline=bool(baseline), screen=args.screen,
                      pick=args.pick)
    state["rubric"] = args.rubric or "default"
    state["weights"] = weights
    state["models"] = {"competitor": args.model, "judge": args.judge_model or args.model}
    state["workdir"] = os.getcwd()
    state["synth"] = {"result": None} if args.synth else None
    save_state(state)
    if default_dir:
        os.makedirs(ROOT, exist_ok=True)
        with open(os.path.join(ROOT, LATEST), "w", encoding="utf-8") as fh:
            fh.write(d + "\n")
    t = plan_totals(n, args.wave, args.screen, args.pick)
    extras, calls, waves = [], t["calls"], t["waves"]
    if args.synth and n > 1:
        extras.append("the synthesis")
        calls, waves = calls + 1 + PANEL_JUDGES, waves + 2
    if baseline:
        extras.append("the final check")
        calls, waves = calls + 1, waves + 1
    print("arena ready: %s" % d)
    print("seed %s. %d agents, %d distinct cards dealt from %d, no repeats."
          % (seed, n, n, combo_count(data)))
    print("%s. %d sub-agent calls in %d waves of %d%s."
          % ("No bracket: the shape judge's first pick is the champion" if args.pick
             else "%d rounds (%s)" % (t["rounds"], _sizes_line(t)),
             calls, waves, args.wave, ", including " + " and ".join(extras) if extras else ""))
    print("next: %s" % _cmd(state["dir"], "next"))
    return 0


def print_flags(fl):
    print("%d job(s) saw text in their material that tried to direct them, and did not follow it:" % len(fl))
    for jid, line in fl:
        print("  %-26s %s" % (jid, line))


_DECISIONS = {"bracket": "the bracket runs", "ack": "the user said run the bracket",
              "take": "the user took the first pick, with no bracket",
              "pick": "pick mode, so the first pick is the champion"}


def shape_lines(state):
    """What the shape judge found, for the user."""
    sh = state["shape"]
    res = sh["result"]
    lines = ["shape: %s. A judge read %d of the %d solutions." % (res["shape"], len(sh["sample"]), state["agents_n"])]
    for k, r in enumerate(res["readings"], start=1):
        lines.append("  reading %d (%s): %s" % (k, ", ".join(r["ids"]) or "no ids", r["reading"]))
    asm = res.get("assumption")
    if asm:
        lines.append("  assumed: every solution took this reading, which the task leaves open: %s" % asm["reading"])
        if asm["alternatives"]:
            lines.append("  other readings: %s" % "; ".join(asm["alternatives"]))
    lines.append("  first pick: %s. %s" % (res["ranking"][0], res["reason"]))
    if sh["decision"]:
        lines.append("  decided: %s" % _DECISIONS[sh["decision"]])
    return lines


def shape_stop_lines(state):
    """The choice the user gets when the shape check stopped the run."""
    d, res = state["dir"], state["shape"]["result"]
    other = "  another reading: stop here, and start a new run with the task made clear."
    if res["shape"] == "converged":
        skipped = sum(r["calls"] for r in plan_rows(bracket_n(state))) + len((state.get("screen") or {}).get("groups") or [])
        lines = ["The solutions agree. Tell the user and ask: take the first pick now, or run the bracket. "
                 "Launch nothing before they answer.",
                 "  take %s as the champion, with no bracket (%d sub-agent calls fewer): %s"
                 % (res["ranking"][0], skipped, _cmd(d, "shape", "--take")),
                 "  run the bracket: %s" % _cmd(d, "shape", "--ack")]
        if res.get("assumption"):
            lines[0] = ("The solutions agree, on a reading the task leaves open. Tell the user and ask: is that "
                        "reading what they meant? Then: take the first pick now, or run the bracket. Launch "
                        "nothing before they answer.")
            lines.append(other)
        return lines
    if res.get("assumption"):
        return ["Every solution took the same reading, and the task leaves it open. Show the user that reading "
                "and the other ones, and ask whether it is what they meant. Launch nothing before they answer.",
                "  yes, run the bracket: %s" % _cmd(d, "shape", "--ack"),
                other]
    return ["The solutions read the task in different ways. Show the user the readings and ask which one "
            "they meant. Launch nothing before they answer.",
            "  one of them: stop here, and start a new run with the task made clear.",
            "  %s anyway: %s" % ("go on with the first pick" if state.get("pick") else "run the bracket",
                                 _cmd(d, "shape", "--ack"))]


def cmd_next(args):
    state = load_state(args)
    phase, left, jobs = next_action(state)
    rd = current_round(state)
    total_rounds = len(bracket_sizes(bracket_n(state))) - 1
    if phase == "spawn" and state.get("pick"):
        print("spawn: %d competitors, then the shape judge picks one" % state["agents_n"])
    elif phase == "spawn":
        print("spawn: %d competitors, then %s%d round(s)"
              % (state["agents_n"], "screening to %d, then " % bracket_n(state) if state.get("screen") else "",
                 total_rounds))
    elif phase in ("shape", "decide"):
        print("shape check: one judge reads %d of the %d solutions"
              % (len(state["shape"]["sample"]), state["agents_n"]))
    elif rd:
        print("round %d of %d, %d alive" % (rd["n"], total_rounds, len(rd["alive"])))
    elif state["champion"]:
        print("champion: %s, %s" % (state["champion"], "the shape judge's first pick" if champion_taken(state)
                                    else "after %d round(s)" % rounds_played(state)))
    if phase == "flags":
        print("STOP: flags.")
        print_flags(flags(state))
        print("Tell the user what was flagged and ask whether to go on. Launch nothing before they answer.")
        print("  go on: %s" % _cmd(state["dir"], "flags", "--ack"))
        print("  stop: leave the run as it is. %s shows this again." % _cmd(state["dir"], "next"))
    elif phase == "decide":
        print("STOP: shape.")
        for line in shape_lines(state) + shape_stop_lines(state):
            print(line)
    elif phase in PHASES:
        print("NEXT: %s. %d of %d job(s) to run." % (phase, len(left), len(jobs)))
        print("  1. %s" % _cmd(state["dir"], "prompts", phase))
        print("  2. launch the jobs it lists, one wave of %d at a time" % state["wave"])
        print("  3. %s" % _cmd(state["dir"], "next"))
    elif phase == "collect":
        print("NEXT: collect. Every verdict for this step is on disk.")
        print("  %s" % _cmd(state["dir"], "collect"))
    elif phase == "advance":
        print("NEXT: advance. Every match in round %d has a winner." % rd["n"])
        print("  %s" % _cmd(state["dir"], "advance"))
    else:
        print("DONE. %s" % _cmd(state["dir"], "winner"))
    return 0


def cmd_prompts(args):
    state = load_state(args)
    jobs = write_prompts(state, args.phase)
    if not jobs:
        print("nothing to run for %s right now. %s" % (args.phase, _cmd(state["dir"], "next")))
        return 0
    left = missing_jobs(jobs)
    w = state["wave"]
    rd = current_round(state)
    where = "round 0" if args.phase in ("spawn", "shape", "screen") else ("round %d" % rd["n"] if rd else "after the bracket")
    waves = [left[i:i + w] for i in range(0, len(left), w)]
    print("%s, %s: %d job(s), %d still to run, %d wave(s) of up to %d"
          % (where, args.phase, len(jobs), len(left), len(waves), w))
    for k, wave in enumerate(waves, start=1):
        print("wave %d" % k)
        for j in wave:
            print("  %-26s %s" % (j["id"], j["prompt"]))
    if left:
        print("")
        print("Each job is one Agent call: subagent_type arena-worker (see SKILL.md step 4), description")
        print("\"arena <job id>\", prompt \"Read <prompt path> and follow it exactly. It is your whole brief.\"")
        model = state.get("models", {}).get("judge" if args.phase in JUDGES else "competitor")
        if model:
            print("model: %s, on every Agent call in this phase." % model)
        print("A wave is one message with all of its Agent calls. Let it finish before the next wave.")
    print("then: %s" % _cmd(state["dir"], "next"))
    return 0


def cmd_check(args):
    state = load_state(args)
    jobs = phase_jobs(state, args.phase)
    left = missing_jobs(jobs)
    print("%s: %d of %d job(s) done" % (args.phase, len(jobs) - len(left), len(jobs)))
    for j in left:
        gone = [p for p in j["outputs"] if not _has_output(p)]
        print("  missing %-26s %s" % (j["id"], ", ".join(gone)))
    return 1 if left else 0


def cmd_fail(args):
    state = load_state(args)
    job, written = fail_job(state, args.job_id.strip().lower())
    if not written:
        print("%s already has all its outputs." % job["id"])
    for path in written:
        print("  stand-in %s" % path)
    print("then: %s" % _cmd(state["dir"], "next"))
    return 0


def cmd_flags(args):
    state = load_state(args)
    fl = flags(state)
    if not fl:
        print("no flags.")
        return 0
    print_flags(fl)
    if state.get("flags_ack"):
        print("the user said go on: the run does not stop for flags again, and winner lists them all.")
    elif args.ack:
        state["flags_ack"] = True
        save_state(state)
        print("acknowledged: the run does not stop for flags again, and winner lists them all.")
        print("then: %s" % _cmd(state["dir"], "next"))
    else:
        print("the run is stopped until the user says go on: %s" % _cmd(state["dir"], "flags", "--ack"))
    return 0


def cmd_shape(args):
    state = load_state(args)
    sh = state.get("shape")
    if not sh:
        print("this run has no shape check: it has one agent.")
        return 0
    if not sh.get("result"):
        print("the shape check has not run yet. %s" % _cmd(state["dir"], "next"))
        return 0
    if args.ack or args.take:
        if sh["decision"]:
            raise ArenaError("already decided: %s" % _DECISIONS[sh["decision"]])
        if args.take and sh["result"]["shape"] != "converged":
            raise ArenaError("--take is only for a converged shape. These solutions read the task in different "
                             "ways: start a new run with the task made clear, or run the bracket with --ack")
        if args.take:
            take_first(state)
        elif state.get("pick"):
            take_first(state, "pick")
        else:
            sh["decision"] = "ack"
        save_state(state)
    for line in shape_lines(state):
        print(line)
    if shape_stopped(state):
        for line in shape_stop_lines(state):
            print(line)
    else:
        print("then: %s" % _cmd(state["dir"], "next"))
    return 0


def cmd_pairings(args):
    state = load_state(args)
    rd = current_round(state)
    if rd is None:
        if state["champion"]:
            print("No matches left. %s is the last one standing." % state["champion"])
            return 0
        raise ArenaError("no round is open")
    if args.json:
        print(json.dumps(rd, indent=1))
        return 0
    agents = state["agents"]
    print("round %d: %d alive, %d match(es), bye: %s"
          % (rd["n"], len(rd["alive"]), len(rd["matches"]), rd["bye"] or "none"))
    for m in rd["matches"]:
        ra = agents[m["a"]]["card"]["reasoning"]["name"]
        rb = agents[m["b"]]["card"]["reasoning"]["name"]
        res = ("winner %s" % m["winner"]) if m["winner"] else "open"
        print("  %s  %s vs %s  (%s vs %s)  %s" % (m["id"], m["a"], m["b"], ra, rb, res))
    if rd["bye"]:
        print("  bye     %s goes through without a match" % rd["bye"])
    return 0


def cmd_record(args):
    state = load_state(args)
    m, previous = record(state, args.match_id, args.winner_id, reason=args.reason,
                         survived=args.survived, source="manual")
    save_state(state)
    extra = " (was %s)" % previous if previous and previous != m["winner"] else ""
    print("%s: %s beat %s%s" % (m["id"], m["winner"], m["loser"], extra))
    return 0


def cmd_collect(args):
    state = load_state(args)
    results = collect(state)
    save_state(state)
    if not results:
        print("nothing to collect. %s" % _cmd(state["dir"], "next"))
        return 0
    bad = 0
    for mid, what, note in results:
        if what != "recorded":
            bad += 1
        print("  %-10s %-10s %s" % (mid, what, note))
    rd = current_round(state)
    if rd and results[0][0] != "shape":
        done = sum(1 for m in rd["matches"] if m["winner"])
        print("round %d: %d of %d match(es) recorded" % (rd["n"], done, len(rd["matches"])))
    if bad:
        print("%d verdict(s) missing or unreadable. Re-run those judges: %s" % (bad, _cmd(state["dir"], "next")))
        return 1
    print("then: %s" % _cmd(state["dir"], "next"))
    return 0


def cmd_advance(args):
    state = load_state(args)
    rd = current_round(state)
    closing = rd["n"] if rd else None
    survivors = advance(state)
    save_state(state)
    print("round %s closed: %d through, %d eliminated"
          % (closing, len(survivors), len(rd["matches"])))
    if state["champion"]:
        print("CHAMPION: %s. %s" % (state["champion"], _cmd(state["dir"], "next")))
    else:
        nr = state["rounds"][-1]
        print("round %d open: %d match(es)%s. %s"
              % (nr["n"], len(nr["matches"]), ", bye %s" % nr["bye"] if nr["bye"] else "", _cmd(state["dir"], "next")))
    return 0


def status_rows(state):
    rows = []
    for rd in state["rounds"]:
        recorded = sum(1 for m in rd["matches"] if m["winner"])
        rows.append({"round": rd["n"], "alive": len(rd["alive"]), "matches": len(rd["matches"]),
                     "bye": rd["bye"], "eliminated": recorded,
                     "state": "closed" if rd["closed"] else "open, %d of %d recorded" % (recorded, len(rd["matches"]))})
    return rows


def cmd_status(args):
    state = load_state(args)
    rows = status_rows(state)
    alive = alive_ids(state)
    sh = state.get("shape")
    if args.json:
        shape = {"shape": (sh["result"] or {}).get("shape"), "assumption": (sh["result"] or {}).get("assumption"),
                 "decision": sh["decision"]} if sh else None
        print(json.dumps({"dir": state["dir"], "seed": state["seed"], "agents": state["agents_n"],
                          "alive": len(alive), "eliminated": state["agents_n"] - len(alive),
                          "champion": state["champion"], "shape": shape, "rounds": rows,
                          "flags": [jid for jid, _ in flags(state)]}, indent=1))
        return 0
    print("arena %s" % state["dir"])
    print("seed %s, %d agents, waves of %d, %d distinct cards available"
          % (state["seed"], state["agents_n"], state["wave"], state["cards_available"]))
    if sh:
        print("shape: %s" % ("open" if not sh["result"] else "%s, %s%s" % (
            sh["result"]["shape"], "a shared assumption, " if sh["result"].get("assumption") else "",
            _DECISIONS.get(sh["decision"], "stopped until the user decides"))))
    scr = state.get("screen")
    if scr:
        print("screen: %d groups, %s" % (len(scr["groups"]), "%d went on" % bracket_n(state) if scr["result"] else "open"))
    fl = flags(state)
    if fl:
        print("flags: %d job(s), %s. %s" % (len(fl), "the user said go on" if state.get("flags_ack") else "stopped",
                                            _cmd(state["dir"], "flags")))
    print("  round  alive  matches  bye     eliminated  state")
    for r in rows:
        print("  %5d  %5d  %7d  %-6s  %10d  %s"
              % (r["round"], r["alive"], r["matches"], r["bye"] or "-", r["eliminated"], r["state"]))
    print("now: %d alive, %d eliminated%s"
          % (len(alive), state["agents_n"] - len(alive),
             ", champion %s" % state["champion"] if state["champion"] else ""))
    return 0


def winner_report(state):
    champ = state["champion"]
    if not champ:
        return None
    agent = state["agents"][champ]
    path = []
    survived = []
    for rd in state["rounds"]:
        if rd["bye"] == champ:
            path.append({"round": rd["n"], "bye": True})
        for m in rd["matches"]:
            if champ in (m["a"], m["b"]):
                opp = m["b"] if m["a"] == champ else m["a"]
                sc = m.get("scores") or {}
                path.append({"round": rd["n"], "bye": False, "beat": opp, "match": m["id"],
                             "score": sc.get(champ), "opponent_score": sc.get(opp),
                             "reason": m.get("reason"), "survived": m.get("survived") or []})
                survived.extend(m.get("survived") or [])
    screen = None
    scr = (state.get("screen") or {}).get("result")
    if scr:
        gid, res = next((g, r) for g, r in scr.items() if champ in r["ranking"])
        group = state["screen"]["groups"][int(gid[1:]) - 1]
        screen = {"group": gid, "rank": res["ranking"].index(champ) + 1, "of": len(group), "reason": res["reason"]}
    shape = None
    sh = state.get("shape")
    if sh and sh.get("result"):
        res = sh["result"]
        shape = {"shape": res["shape"], "readings": res["readings"], "assumption": res.get("assumption"),
                 "decision": sh["decision"],
                 "rank": res["ranking"].index(champ) + 1 if champ in res["ranking"] else None,
                 "of": len(res["ranking"]), "reason": res["reason"]}
    return {"champion": champ, "card": agent["card"], "card_line": _card_line(agent["card"]), "shape": shape,
            "screen": screen,
            "solution": champion_solution(state), "rounds": rounds_played(state), "agents": state["agents_n"],
            "matches_won": sum(1 for p in path if not p["bye"]), "path": path, "attacks_survived": survived,
            "synth": (state.get("synth") or {}).get("result"), "final": (state.get("final") or {}).get("result"),
            "flags": [{"job": jid, "text": text} for jid, text in flags(state)]}


def cmd_winner(args):
    state = load_state(args)
    rep = winner_report(state)
    if rep is None:
        rd = current_round(state)
        print("no winner yet: round %s, %d alive. %s"
              % (rd["n"] if rd else "?", len(alive_ids(state)), _cmd(state["dir"], "next")))
        return 1
    if args.json:
        print(json.dumps(rep, indent=1))
        return 0
    print("CHAMPION  %s" % rep["champion"])
    print("card      %s" % rep["card_line"])
    print("solution  %s" % rep["solution"])
    sp = rep["shape"]
    if champion_taken(state):
        print("rounds    none: %s the shape judge's first pick of %d, %d agents in"
              % ("pick mode took" if sp["decision"] == "pick" else "the user took", sp["of"], rep["agents"]))
    else:
        print("rounds    %d played, %d agents in, 1 left, %d match(es) won"
              % (rep["rounds"], rep["agents"], rep["matches_won"]))
    if sp:
        print("  shape    %s, %d reading(s), %s. %s"
              % (sp["shape"], len(sp["readings"]),
                 "ranked %d of %d" % (sp["rank"], sp["of"]) if sp["rank"] else "not in the judge's sample",
                 sp["reason"]))
        if sp["assumption"]:
            print("  assumed  every solution took one reading the task leaves open: %s%s"
                  % (sp["assumption"]["reading"], ". Other readings: %s" % "; ".join(sp["assumption"]["alternatives"])
                     if sp["assumption"]["alternatives"] else ""))
    if rep["screen"]:
        sc = rep["screen"]
        print("  screen   ranked %d of %d in its group. %s" % (sc["rank"], sc["of"], sc["reason"]))
    for p in rep["path"]:
        if p["bye"]:
            print("  round %d  bye" % p["round"])
            continue
        print("  round %d  beat %s, %s to %s. %s"
              % (p["round"], p["beat"], _fmt(p["score"]), _fmt(p["opponent_score"]), p["reason"] or ""))
        for s in p["survived"]:
            print("           survived: %s" % s)
    syn = rep["synth"]
    if syn and "votes" in syn:
        print("synthesis: %s, judges %s, edited %s to as won %s. %s"
              % ("the edited version beat the champion as it won" if syn["better"] == "merged"
                 else "the champion as it won beat the edited version",
                 syn["votes"], _fmt(syn["merged_total"]), _fmt(syn["champion_total"]), syn["reason"]))
    elif syn:
        print("synthesis: kept the champion as it won, %s" % syn["reason"])
    fin = rep["final"]
    if fin:
        verdict = ("the winner beats it" if fin["better"] == "champion"
                   else "the answer you rejected scored higher. Say so")
        print("vs the answer you rejected: winner %s, rejected %s, %s. %s"
              % (_fmt(fin["champion_total"]), _fmt(fin["baseline_total"]), verdict, fin["reason"]))
    if rep["flags"]:
        print_flags([(f["job"], f["text"]) for f in rep["flags"]])
    return 0


def cmd_card(args):
    state = load_state(args)
    aid = norm_agent(state, args.agent_id)
    a = state["agents"][aid]
    c = a["card"]
    print("%s  %s" % (aid, "alive" if a["alive"] else "eliminated in round %s by %s"
                      % (a["eliminated_in"], a["eliminated_by"])))
    for part in ("reasoning", "workflow", "strategy"):
        print("  %-9s %s. %s" % (part, c[part]["name"], c[part]["how"]))
    print("  solution  %s" % a["solution"])
    return 0


def cmd_run(args):
    state = load_state(args)
    if args.parallel < 1 or args.timeout < 1:
        raise ArenaError("--parallel and --timeout must be at least 1")
    claude = find_claude(args.claude)
    signal.signal(signal.SIGTERM, _stop)
    print("running %s: claude -p, %d at a time" % (state["dir"], args.parallel), flush=True)
    try:
        cost, refused, stand_ins, stopped = run_arena(state["dir"], claude, args.parallel, args.timeout)
    except KeyboardInterrupt:
        print("stopped. %s continues where it stopped." % _cmd(state["dir"], "run"))
        return 130
    state = load_state(args)
    if stopped == "flags":
        print("STOPPED for flags. Sub-agent cost so far about $%.2f at API prices." % cost)
    elif stopped == "decide":
        print("STOPPED for the shape check. Sub-agent cost so far about $%.2f at API prices." % cost)
    else:
        print("DONE. Sub-agent cost about $%.2f at API prices." % cost)
    if stand_ins:
        print("%d job(s) failed twice and got stand-ins: %s" % (len(stand_ins), ", ".join(stand_ins)))
    if refused:
        print("%d job(s) were refused a tool call, for example a write outside the run folder. Logs: %s. %s"
              % (len(refused), os.path.join(state["dir"], "logs"), ", ".join(refused)))
    if stopped == "flags":
        print_flags(flags(state))
        print("Ask the user whether to go on. Yes: %s, then %s again."
              % (_cmd(state["dir"], "flags", "--ack"), _cmd(state["dir"], "run")))
        return 3
    if stopped == "decide":
        for line in shape_lines(state) + shape_stop_lines(state):
            print(line)
        print("After the user decides, run %s again." % _cmd(state["dir"], "run"))
        return 4
    print("next: %s" % _cmd(state["dir"], "winner"))
    return 0


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--dir", help="the arena run directory (default: the one in .arena/LATEST)")
    p = argparse.ArgumentParser(prog="bracket.py", description="Tournament state for /arena.")
    sub = p.add_subparsers(dest="cmd")
    sub.required = True

    s = sub.add_parser("plan", help="rounds, sub-agent calls and waves for N agents")
    s.add_argument("--agents", type=int)
    s.add_argument("--quick", action="store_true")
    s.add_argument("--full", action="store_true")
    s.add_argument("--wave", type=int, default=DEFAULT_WAVE)
    s.add_argument("--screen", action="store_true")
    s.add_argument("--pick", action="store_true")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_plan)

    s = sub.add_parser("init", parents=[common], help="deal the cards and write arena.json")
    s.add_argument("--agents", type=int, help="number of competitors (default %d)" % DEFAULT_AGENTS)
    s.add_argument("--quick", action="store_true", help="%d competitors, the default" % QUICK_AGENTS)
    s.add_argument("--full", action="store_true", help="%d competitors" % FULL_AGENTS)
    s.add_argument("--seed", type=int, help="fixes the cards and the pairings (default: random, recorded)")
    s.add_argument("--task-file", help="the task, word for word, as every competitor will get it")
    s.add_argument("--task", help="the task as a string, instead of --task-file")
    s.add_argument("--baseline-file", help="the answer the user was not satisfied with")
    s.add_argument("--rubric", help="score with rubric-<name>.md instead of rubric.md, e.g. creative")
    s.add_argument("--model", help="the Agent model for every sub-agent, e.g. sonnet (default: the session's)")
    s.add_argument("--judge-model", help="the Agent model for judges and the final check (default: --model)")
    s.add_argument("--screen", action="store_true",
                   help="after the spawn, one judge per group of %d keeps the best %d for the bracket"
                   % (SCREEN_GROUP, SCREEN_KEEP))
    s.add_argument("--synth", action="store_true",
                   help="after the bracket, let an editor borrow from the runners-up; 3 blind judges keep the better version")
    s.add_argument("--pick", action="store_true",
                   help="no bracket: %d to %d agents (default %d), the shape judge's first pick is the champion"
                   % (2, SHAPE_SAMPLE, PICK_AGENTS))
    s.add_argument("--wave", type=int, default=DEFAULT_WAVE, help="parallel sub-agents per wave (default 10)")
    s.set_defaults(func=cmd_init)

    s = sub.add_parser("next", parents=[common], help="what to do now")
    s.set_defaults(func=cmd_next)

    for name, fn, hlp in (("prompts", cmd_prompts, "write the briefs for a phase and list the jobs left"),
                          ("check", cmd_check, "list the jobs whose outputs are missing")):
        s = sub.add_parser(name, parents=[common], help=hlp)
        s.add_argument("phase", choices=PHASES)
        s.set_defaults(func=fn)

    s = sub.add_parser("fail", parents=[common], help="write stand-ins for a job that failed twice")
    s.add_argument("job_id")
    s.set_defaults(func=cmd_fail)

    s = sub.add_parser("flags", parents=[common], help="jobs that saw text trying to direct them")
    s.add_argument("--ack", action="store_true", help="the user said go on: do not stop for flags again")
    s.set_defaults(func=cmd_flags)

    s = sub.add_parser("shape", parents=[common], help="what the shape judge found, and the user's decision")
    g = s.add_mutually_exclusive_group()
    g.add_argument("--ack", action="store_true", help="the user said run the bracket")
    g.add_argument("--take", action="store_true", help="converged: the judge's first pick is the champion, no bracket")
    s.set_defaults(func=cmd_shape)

    s = sub.add_parser("pairings", parents=[common], help="this round's matches, including the bye")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_pairings)

    s = sub.add_parser("record", parents=[common], help="record a match result by hand")
    s.add_argument("match_id")
    s.add_argument("winner_id")
    s.add_argument("--reason")
    s.add_argument("--survived", action="append", help="an attack the winner survived (repeatable)")
    s.set_defaults(func=cmd_record)

    s = sub.add_parser("collect", parents=[common], help="record every verdict the judges wrote")
    s.set_defaults(func=cmd_collect)

    s = sub.add_parser("advance", parents=[common], help="close the round and pair the survivors")
    s.set_defaults(func=cmd_advance)

    s = sub.add_parser("status", parents=[common], help="alive and eliminated, per round")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_status)

    s = sub.add_parser("winner", parents=[common], help="the survivor and how it got there")
    s.add_argument("--json", action="store_true")
    s.set_defaults(func=cmd_winner)

    s = sub.add_parser("card", parents=[common], help="one competitor's strategy card")
    s.add_argument("agent_id")
    s.set_defaults(func=cmd_card)

    s = sub.add_parser("run", parents=[common], help="run the whole arena outside the chat, with claude -p")
    s.add_argument("--parallel", type=int, default=DEFAULT_PARALLEL, help="jobs at once (default 10)")
    s.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT, help="seconds per job (default 1200)")
    s.add_argument("--claude", help="the claude CLI (default: $ARENA_CLAUDE, then claude on PATH)")
    s.set_defaults(func=cmd_run)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except ArenaError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
