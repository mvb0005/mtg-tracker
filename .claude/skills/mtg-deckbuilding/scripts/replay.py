"""What happened in the games you played on the site: list them, or report on
one from its replay.

    python3 scripts/replay.py                       # your games, newest first, with their ids
    python3 scripts/replay.py --deck DECK_ID        # the ones played with that deck
    python3 scripts/replay.py GAME_ID [--seat N]    # one game's report (by default your own seat)
    python3 scripts/replay.py GAME_ID --log 12-15 [--type STACK_ADD,DAMAGE]    # the log of those table turns
    python3 scripts/replay.py GAME_ID --board 12    # everyone's board as table turn 12 began
    python3 scripts/replay.py --file REPLAY.jsonl.gz    # the same, from a downloaded replay
    python3 scripts/replay.py ... --json            # either, as JSON
    python3 scripts/replay.py GAME_ID --fresh       # download it again instead of using the kept copy
    python3 scripts/replay.py --clear-cache         # forget every kept replay (or GAME_ID's)

The report counts YOUR turns (the site's turn number counts everyone's) and
says what you played on each, when your commander left the battlefield, the
damage you dealt, and which cards sat in your hand. Plays taken back with undo
are left out, and so is a hand you mulliganed. For a whole deck over all its
games, see efficiency.py. For your own questions, `replay.load(GAME_ID)` in
Python gives the game's states, card moves, counters and log (SKILL.md,
"Asking your own questions").

It is read from the game's log and the boards the replay recorded. Life lost
without damage (a drain) is not in the damage numbers: compare life totals.
"""
import argparse
import gzip
import json
import os
import re
import sys
import zlib
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

import _api
from _common import emit_json

from mtgtracker import scryfall
from mtgtracker.efficiency import mana_value

LOG_WINDOW = 200  # a full state carries at most this many log entries, the newest ones
WAITED = 3  # own turns in hand before a card that did leave is worth listing

TURN = re.compile(r"Turn (\d+) \((.*)\)")
ENTITY = re.compile(r"(.*) \((\w+)\)")
DAMAGE = re.compile(r"(?P<source>.+) deals (?P<n>\d+) (?:(?P<kind>combat|non-combat) )?damage"
                    r"(?: \([^)]*\))? to (?P<target>.+)\.")
PHASES = {  # how a PHASE line of the log ends -> what the boards call it
    "Untap step": "UNTAP", "Upkeep step": "UPKEEP", "Draw step": "DRAW", "Main phase, precombat": "MAIN1",
    "Beginning of Combat Step": "COMBAT_BEGIN", "Declare Attackers Step": "COMBAT_DECLARE_ATTACKERS",
    "Declare Blockers Step": "COMBAT_DECLARE_BLOCKERS",
    "First Strike Damage Step": "COMBAT_FIRST_STRIKE_DAMAGE", "Combat Damage Step": "COMBAT_DAMAGE",
    "End of Combat Step": "COMBAT_END", "Main phase, postcombat": "MAIN2", "End step": "END_OF_TURN",
    "Cleanup step": "CLEANUP"}


# --- reading the replay -------------------------------------------------------------

def read(data: bytes) -> list[dict]:
    try:
        text = gzip.decompress(data).decode("utf-8")
        lines = [json.loads(line) for line in text.splitlines() if line.strip()]
    except (OSError, EOFError, ValueError, zlib.error):
        raise SystemExit("replay: that isn't a replay file (gzipped JSON lines)") from None
    if not lines or lines[0].get("replay") != 1:
        raise SystemExit("replay: not one seat's replay; get it by GAME_ID")
    return lines


def _kept(game_id: str, seat: int | None) -> Path:
    """Where a finished game's replay is kept: under who asked too, since each player gets their own view.
    In a subdirectory: cached_cards() reads every CACHE_DIR/*.json as cards."""
    view = "own" if seat is None else seat
    return scryfall.CACHE_DIR / "replays" / f"{game_id}-{view}-{_api.identity()}.jsonl.gz"


def fetch(game_id: str, seat: int | None = None, *, fresh: bool = False) -> list[dict]:
    """A game's replay as `read` gives it, by default from your own seat. A finished game's is downloaded
    once and kept; `fresh` downloads it again."""
    path = _kept(game_id, seat) if re.fullmatch(r"[0-9a-f]{16}", game_id) else None
    if path and not fresh:
        try:
            return read(path.read_bytes())
        except (OSError, SystemExit):
            pass  # not kept yet, or damaged
    asked = "" if seat is None else f"?seat={seat}"
    data, headers = _api.download_with_headers(f"/games/{game_id}/replay{asked}")
    lines = read(data)
    over = bool(lines[-1].get("snapshot")) and (lines[-1].get("result") or {}).get("status") == "finished"
    # the site says no-store until it knows the result, and with it whose seat was whose
    if path and over and "no-store" not in headers.get("cache-control", ""):
        path.parent.mkdir(parents=True, exist_ok=True)
        part = path.with_suffix(f".{os.getpid()}.part")
        part.write_bytes(data)
        os.replace(part, path)
    return lines


def clear_cache(game_id: str | None = None) -> int:
    """Forget the kept replays, or one game's. How many files that was."""
    kept = [p for p in (scryfall.CACHE_DIR / "replays").glob("*")
            if game_id is None or p.name.startswith(f"{game_id}-")]
    for path in kept:
        path.unlink()
    return len(kept)


def _same(a: dict, b: dict) -> bool:
    return a["type"] == b["type"] and a["message"] == b["message"]


def merge(log: list[dict], window: list[dict]) -> tuple[list[dict], int]:
    """The log after a full state, and how much of the old one still stands.
    `window` is the log's newest LOG_WINDOW entries, or all of it when there
    are fewer. After an undo it ends earlier than the log so far, so it is
    laid where it agrees with the old log longest."""
    def agree(at: int) -> int:
        n = 0
        while n < len(window) and at + n < len(log) and _same(log[at + n], window[n]):
            n += 1
        return n

    at = 0
    if len(window) >= LOG_WINDOW:
        best = max(range(len(log) + 1), key=lambda p: (agree(p), p))
        at = best if agree(best) else len(log)
    kept = at + agree(at)
    return log[:kept] + [dict(e) for e in window[kept - at:]], kept


def _is_land(c: dict) -> bool:
    return "Land" in (c.get("typeLine") or "").split(" // ")[0]


def _id_of(entity: str) -> int | None:
    match = ENTITY.fullmatch(entity)
    return int(match[2]) if match and match[2].isdigit() else None


def _me(lines: list[dict]) -> tuple[int, str]:
    """The player this replay was recorded for: their id and name."""
    me, names = None, {}
    for line in lines[1:]:
        m = line.get("m") or {}
        if m.get("t") == "state":
            local = (m.get("game") or {}).get("localPlayerIds")
            me = local[0] if local else me
            names |= {p["id"]: p["name"] for p in m.get("players") or []}
    if me is None or me not in names:
        raise SystemExit("replay: this replay isn't from a seat at the table; pass --seat")
    return me, names[me]


def walk(lines: list[dict]):
    """Lay each state message onto the ones before it and yield the table after each: `ms`, `phase`,
    `players` and `cards` by id, `stack`, the `log` without what was taken back by then, `known` (how much
    of the log before still stands), `new` (its entries since) and `changed` (the cards this message sent).
    Nothing yielded changes later. Every log entry gets its time, turn and phase, and `by`: who controlled
    what dealt the damage or made the mana."""
    name = _me(lines)[1]
    log, stack, phase = [], [], None
    players: dict[int, dict] = {}
    cards: dict[int, dict] = {}
    control: dict[int, int] = {}  # of cards that have left too
    for line in lines[1:]:
        m = line.get("m") or {}
        if m.get("t") != "state":
            continue
        phase = (m.get("game") or {}).get("phase", phase)
        stack = m.get("stack", stack)
        # someone who is out may drop from the list: keep their last
        players = players | {p["id"]: p for p in m.get("players") or []}
        changed, before = m.get("cards") or [], control
        gone = set(m.get("removedCards") or [])
        cards = ({} if m.get("full") else cards) | {c["id"]: c for c in changed}
        cards = {i: c for i, c in cards.items() if i not in gone} if gone else cards
        control = control | {c["id"]: c.get("controllerId") for c in changed}

        known, window = len(log), m.get("logAppend") or []
        if m.get("logReset"):
            log, known = merge(log, window)
        else:
            log = log + [dict(e) for e in window]
        last = log[known - 1] if known else {"table_turn": 0, "your_turn": 0, "yours": False, "phase": None}
        for entry in log[known:]:
            entry |= {k: last[k] for k in ("table_turn", "your_turn", "yours", "phase")}
            entry["ms"] = line.get("ms")
            text = entry["message"]
            if entry["type"] == "TURN" and (turn := TURN.fullmatch(text)):
                yours = turn[2] == name
                entry |= {"table_turn": int(turn[1]), "your_turn": last["your_turn"] + yours,
                          "yours": yours, "phase": "UNTAP"}
            elif entry["type"] == "PHASE":
                entry["phase"] = next((p for step, p in PHASES.items() if text.endswith(step)), last["phase"])
            elif entry["type"] == "DAMAGE" and (hit := DAMAGE.fullmatch(text)):
                source = _id_of(hit["source"])
                entry["by"] = before.get(source, control.get(source))
            elif entry["type"] == "MANA":
                source = _id_of(text.partition(" - ")[0])
                entry["by"] = before.get(source, control.get(source))
            last = entry
        yield {"ms": line.get("ms"), "phase": phase, "players": players, "cards": cards, "stack": stack,
               "log": log, "known": known, "new": log[known:], "changed": changed}


def track(lines: list[dict]) -> dict:
    """Play the replay through: the log without what was taken back, and a
    step per board that still stands: `n` (the log's length by then), my
    hand, the lands in play I control, my own cards in play or on the stack,
    where my commanders were, and whether I was out. `boards` has the first
    board of each turn."""
    me, _ = _me(lines)
    log: list[dict] = []
    boards: list[dict] = []
    steps: list[dict] = []
    players: dict[int, dict] = {}
    names: dict[int, str] = {}  # the face first seen, so a double-faced commander's front
    texts: dict[str, str] = {}  # a card's rules text, as first seen
    faces: dict[int, set[str]] = {}  # what it may have been cast as; not what it copies on the battlefield
    costs: dict[int, str | None] = {}  # as first seen; None for a land
    control: dict[int, int] = {}
    tokens: set[int] = set()
    commanders: set[int] = set()
    for table in walk(lines):
        log, players, cards, known = table["log"], table["players"], table["cards"], table["known"]
        for c in table["changed"]:
            control[c["id"]] = c.get("controllerId")
            if c.get("token"):
                tokens.add(c["id"])
            if c.get("name") and not c.get("hidden"):
                names.setdefault(c["id"], c["name"])
                costs.setdefault(c["id"], None if _is_land(c) else c.get("manaCost") or "")
                if c.get("text"):
                    texts.setdefault(c["name"], c["text"])
                if c.get("zone") != "battlefield":
                    faces.setdefault(c["id"], set()).add(c["name"])
        while steps and steps[-1]["n"] > known:
            steps.pop()
        while boards and boards[-1]["at"] >= known:
            boards.pop()
        for i, entry in enumerate(table["new"], known):
            if entry["type"] == "TURN" and (turn := TURN.fullmatch(entry["message"])):
                boards.append({"at": i, "table_turn": int(turn[1]), "whose": turn[2], "phase": table["phase"],
                               "players": players, "cards": cards})

        mine = players.get(me) or {}
        commanders |= {c["cardId"] for c in mine.get("commanders") or []}
        hand = list((mine.get("zones") or {}).get("hand") or [])
        was = steps[-1]["hand"] if steps else []
        zones = {i: c.get("zone") for i, c in cards.items()}
        steps.append({
            "n": len(log), "hand": hand, "out": bool(mine.get("hasLost")),
            "lands": sum(c.get("zone") == "battlefield" and c.get("controllerId") == me and _is_land(c)
                         for c in cards.values()),
            "in_play": {i for i, c in cards.items() if c.get("zone") in ("battlefield", "stack")
                        and c.get("ownerId") == me and i not in tokens},
            "left": {c: zones.get(c) for c in was if c not in hand},
            "commanders": {c: (zones.get(c), control.get(c)) for c in commanders},
        })
    rewinds = sum((line.get("m") or {}).get("t") == "notice" and line["m"].get("title") == "Rewound"
                  for line in lines[1:])
    return {"log": log, "steps": steps, "boards": boards, "players": players, "names": names, "faces": faces,
            "texts": texts, "me": me, "costs": costs,
            "commanders": sorted(commanders), "rewinds": rewinds}


# --- the report -----------------------------------------------------------------

class Turns:
    """Whose turn it was at a place in the log, and which of my turns."""

    def __init__(self, log: list[dict], name: str):
        # (index in the log, game turn, whose, my turns so far)
        self.starts = [(i, int(match[1]), match[2], entry["your_turn"]) for i, entry in enumerate(log)
                       if entry["type"] == "TURN" and (match := TURN.fullmatch(entry["message"]))]
        self.log, self.name = log, name
        self.own = self.starts[-1][3] if self.starts else 0
        self.own_ends = [after[0] for turn, after in zip(self.starts, self.starts[1:], strict=False)
                         if turn[2] == name]

    def at(self, i: int) -> dict:
        if not self.log:
            return {"table_turn": 0, "your_turn": 0, "yours": False}
        entry = self.log[min(i, len(self.log) - 1)]
        return {k: entry[k] for k in ("table_turn", "your_turn", "yours")}


def plays(log: list[dict], name: str) -> list[tuple[int, str, str]]:
    """(index in the log, "cast" or "land", card) for everything I played.
    The log has a line for each copy of a spell too, just like a cast's."""
    out = []
    for i, entry in enumerate(log):
        text = entry["message"]
        if entry["type"] == "STACK_ADD" and text.startswith(f"{name} cast "):
            out.append((i, "cast", text.removeprefix(f"{name} cast ").split(" targeting ")[0]))
        elif entry["type"] == "LAND" and text.startswith(f"{name} played "):
            land = text.removeprefix(f"{name} played ")
            match = ENTITY.fullmatch(land)
            out.append((i, "land", match[1] if match else land))
    return out


def damage(log: list[dict], turns: Turns, players: dict[int, dict], me: int) -> dict:
    """What my cards dealt, by who controlled the source at the time."""
    ids = {p["name"]: i for i, p in players.items()}
    out = {"to_opponents": 0, "combat": 0, "by_opponent": {}, "to_permanents": 0, "to_yourself": 0,
           "unknown_source": 0, "by_your_turn": {}}
    for i, entry in enumerate(log):
        if entry["type"] != "DAMAGE" or not (hit := DAMAGE.fullmatch(entry["message"])):
            continue
        n, target = int(hit["n"]), hit["target"].removesuffix("(as poison counters)").strip()
        player = ids.get(target)
        if entry.get("by") is None and player not in (None, me):
            out["unknown_source"] += n
        if entry.get("by") != me:
            continue
        if player is None:
            out["to_permanents"] += n
        elif player == me:
            out["to_yourself"] += n
        else:
            out["to_opponents"] += n
            out["combat"] += n if hit["kind"] == "combat" else 0
            out["by_opponent"][target] = out["by_opponent"].get(target, 0) + n
            turn = turns.at(i)["your_turn"]
            out["by_your_turn"][turn] = out["by_your_turn"].get(turn, 0) + n
    return out


def _just_before(log: list[dict], i: int, card: int) -> list[str]:
    """What the log says led up to entry `i`, in the same step of the turn:
    the damage this card took and the last thing cast or resolved."""
    hits, last = [], None
    for entry in reversed(log[:i]):
        if entry["type"] in ("PHASE", "TURN"):
            break
        text = entry["message"].splitlines()[0]
        if entry["type"] == "DAMAGE" and text.endswith(f"({card})."):
            hits.insert(0, text)
        elif last is None and entry["type"] in ("STACK_ADD", "STACK_RESOLVE"):
            last = text
    return ([last] if last else []) + hits


def _sacrifices(cost: str, source: str) -> bool:
    """Whether an ability's cost is to sacrifice something other than its own source."""
    return bool(re.search(rf"\bSacrifice (?!this\b|{re.escape(source)})", cost))


def _must_sacrifice(text: str, kind: str, source: str) -> bool:
    """Whether casting this card, or activating it whichever ability that was, always sacrifices something."""
    text = re.sub(r'\([^()]*\)|"[^"]*"', "", text)
    if kind == "cast":
        cost = re.search(r"additional cost to cast this spell, sacrifice ([^.]*)", text)
        other = r"\b(pay|discard|exile|reveal|return|remove|put|tap)\b"  # "... or pay {3}"
        return bool(cost) and not re.search(other, cost[1])
    lines = [line.strip() for line in text.splitlines()]
    if any(re.match(r"[A-Z][a-z]+( [a-z]+)? ?—?[{\d]|[A-Z][a-z]+—[A-Z]", line) for line in lines):
        return False  # Equip {1}, Cycling {2}, Crew 3: activated too
    costs = [line.partition(":")[0] for line in lines if ":" in line and ": Add " not in line]
    return bool(costs) and all(_sacrifices(cost, source) for cost in costs)


def _sacrificed_to(t: dict, i: int, card: int) -> str | None:
    """What of mine this card was sacrificed to pay for, when that is certain. The log has no line for a
    sacrifice. A cost is paid before the log says what for, so the last card to go right before a spell or
    ability that must sacrifice one was the cost."""
    log, name = t["log"], t["players"][t["me"]]["name"]
    if i + 1 == len(log):
        return None
    after = log[i + 1]
    if after["type"] == "MANA" and after.get("by") == t["me"]:
        entity, _, ability = after["message"].partition(" - ")
        source = ENTITY.fullmatch(entity)
        return source[1] if source and _sacrifices(ability.partition(":")[0], source[1]) else None
    played = re.match(rf"{re.escape(name)} (cast|activated) (.+)", after["message"].split(" targeting ")[0])
    if after["type"] != "STACK_ADD" or not played:
        return None
    kind, source = played.groups()
    if kind == "activated" and source in t["faces"].get(card, ()):
        return source  # it was gone by the time its own ability was on the stack
    for entry in reversed(log[:i]):
        if entry["type"] in ("PHASE", "TURN"):
            break
        if kind == "cast" and entry["message"].split(" targeting ")[0] == played[0]:
            return None  # this one may be a copy, which has the same line and costs nothing
    return source if _must_sacrifice(t["texts"].get(source, ""), kind, source) else None


GONE = {"hand": "returned to hand", "library": "put into the library", "command": "went to the command zone",
        "graveyard": "died", "exile": "exiled"}


def commander_moves(t: dict, turns: Turns) -> list[dict]:
    """Each time a commander of mine left the battlefield, or someone took it.
    The log tells deaths and exiles; the boards tell the rest."""
    log, steps, out = t["log"], t["steps"], []
    for card in t["commanders"]:
        name = t["names"].get(card, "your commander")
        logged = []
        for i, entry in enumerate(log):
            if entry["type"] == "ZONE_CHANGE" and f"({card}) was put into " in entry["message"]:
                logged.append(i)
                to = "died" if " into Graveyard" in entry["message"] else "exiled"
                before = _just_before(log, i, card)
                if source := _sacrificed_to(t, i, card):
                    own = source in t["faces"].get(card, ())
                    to = "sacrificed for its own ability" if own else f"sacrificed to {source}"
                    before = [text for text in before if f"({card})" in text]  # the rest didn't cause it
                out.append({"commander": name, "what": to, "at": i, "before": before})
        for k in range(1, len(steps)):
            zone, by = steps[k - 1]["commanders"].get(card, (None, None))
            now, now_by = steps[k]["commanders"].get(card, (None, None))
            if steps[k]["out"]:
                break  # my cards leave the table with me
            if zone != "battlefield":
                continue
            at = max(steps[k]["n"] - 1, 0)
            what = None
            if now != "battlefield":
                # the log's line may come one board before or after the move
                since = steps[k - 2]["n"] if k > 1 else 0
                until = steps[min(k + 1, len(steps) - 1)]["n"]
                if not any(since <= i < until for i in logged):
                    what = GONE.get(now, "left the battlefield")
            elif by == t["me"] != now_by:
                what = f"taken by {t['players'].get(now_by, {}).get('name', 'someone')}"
            if what:
                out.append({"commander": name, "what": what, "at": at,
                            "before": _just_before(log, at + 1, card)})
    out.sort(key=lambda e: e["at"])
    return [{**{k: v for k, v in e.items() if k != "at"}, **turns.at(e["at"])} for e in out]


def _how_it_left(t: dict, turns: Turns, played: list[tuple[int, str, str]], stay: dict, back: float) -> str:
    """How a card left the hand at board `stay["gone"]`. A spell leaves it
    while it is being paid for, before the log says it was cast."""
    steps, k = t["steps"], stay["gone"]
    since = steps[k - 2]["n"] if k > 1 else 0
    turn_ends = next((start for start, *_ in turns.starts if start >= steps[k]["n"]), len(t["log"]))
    faces = t["faces"].get(stay["id"], ())
    if any(since <= i < min(turn_ends, back) and what in faces for i, _, what in played):
        return "played"
    return {"battlefield": "put onto the battlefield", "graveyard": "discarded", "exile": "exiled",
            "library": "put back"}.get(stay["zone"], "")


def _kept_at(t: dict, turns: Turns) -> int:
    """The board with the hand I kept: the last one before the first turn. One
    board can cover both the end of the mulligans and the start of the turn,
    so when that hand isn't the size the log says, it's the next that is."""
    steps, begin = t["steps"], turns.starts[0][0] if turns.starts else 0
    first = max((k for k, s in enumerate(steps) if s["n"] <= begin), default=0)
    keep = re.compile(rf"{re.escape(turns.name)} has kept a hand of (\d+) cards?")
    sizes = [int(m[1]) for e in t["log"][:begin] if (m := keep.fullmatch(e["message"]))]
    second = turns.starts[1][0] if len(turns.starts) > 1 else len(t["log"])
    if sizes and turns.starts:
        for k in range(first, len(steps)):
            if steps[k]["n"] > second:
                break
            if len(steps[k]["hand"]) == sizes[-1]:
                return k
    return first


def _cancelled(t: dict, turns: Turns, played: list[tuple[int, str, str]], stay: dict, back: int) -> bool:
    """Whether a card is back in hand because its cast was called off: nothing
    happened meanwhile. A card shuffled away and drawn again looks the same
    (a library isn't in the replay), but something put it there."""
    if stay["zone"] not in (None, "stack") or _how_it_left(t, turns, played, stay, back):
        return False
    away = t["log"][t["steps"][stay["gone"] - 1]["n"]:back]
    return not any(entry["type"] in ("TURN", "PHASE", "STACK_RESOLVE") for entry in away)


def _board_at(steps: list[dict], end: int) -> dict:
    """The last board before a turn's end."""
    return next((s for s in reversed(steps) if s["n"] <= end), steps[0])


def hand_time(t: dict, turns: Turns, played: list[tuple[int, str, str]]) -> tuple[list[str], list[dict]]:
    """The hand I kept, and every stay of a card in my hand: when it came,
    how many of my turns ended with it still there (and with the lands in play
    to pay its mana value, colors aside and an X as 1), and how it left."""
    steps = t["steps"]
    first = _kept_at(t, turns)
    stays: list[dict] = []
    latest: dict[int, dict] = {}
    for k in range(first, len(steps)):
        step = steps[k]
        if step["out"]:
            break
        for card, stay in latest.items():
            if stay["gone"] is None and card not in step["hand"]:
                stay.update(gone=k, zone=step["left"].get(card))
        for card in step["hand"]:
            stay = latest.get(card)
            if stay and stay["gone"] is None:
                continue
            if stay and _cancelled(t, turns, played, stay, step["n"]):
                stay.update(gone=None, zone=None)  # it never really left
                continue
            latest[card] = {"id": card, "since": step["n"], "opening": k == first, "gone": None, "zone": None}
            stays.append(latest[card])
    ends = [(end, turns.at(end - 1)["your_turn"], _board_at(steps, end)["lands"]) for end in turns.own_ends]
    out = []
    for s in stays:
        until = float("inf") if s["gone"] is None else steps[s["gone"]]["n"]
        cost = t["costs"].get(s["id"])
        least = None if cost is None else mana_value(cost, x=1)  # an X of 0 rarely does anything
        waited = [(turn, lands) for end, turn, lands in ends if s["since"] <= end < until]
        playable = [turn for turn, lands in waited if least is not None and lands >= least]
        came = {"table_turn": 0, "your_turn": 0} if s["opening"] else turns.at(max(s["since"] - 1, 0))
        left = None
        if s["gone"] is not None:
            left = _how_it_left(t, turns, played, s, float("inf")) or "left your hand"
        out.append({"card": t["names"].get(s["id"], "a hidden card"), "opening_hand": s["opening"],
                    "drawn_table_turn": came["table_turn"], "drawn_your_turn": came["your_turn"],
                    "your_turns_waited": len(waited), "land": cost is None,
                    "mana_value": None if cost is None else mana_value(cost), "lands_needed": least,
                    "your_turns_playable": len(playable),
                    "playable_since_your_turn": min(playable, default=None),
                    "left_your_turn": None if s["gone"] is None else turns.at(max(until - 1, 0))["your_turn"],
                    "left": left})
    return [t["names"].get(c, "a hidden card") for c in steps[first]["hand"]], out


def report(lines: list[dict]) -> dict:
    """The whole report as data: what `--json` prints."""
    header, t = lines[0], track(lines)
    log, players, me = t["log"], t["players"], t["me"]
    name = players[me]["name"]
    result = lines[-1].get("result") or {}
    turns, played = Turns(log, name), plays(log, name)
    dealt = damage(log, turns, players, me)
    kept, stays = hand_time(t, turns, played)
    commander_names = {face for c in t["commanders"] for face in t["faces"].get(c, ())}

    by_turn = {n: {"your_turn": n, "table_turn": 0, "played": [], "on_others_turns": [],
                   "damage_to_opponents": dealt["by_your_turn"].get(n, 0)} for n in range(turns.own + 1)}
    for _, number, who, own in turns.starts:
        if who == name:
            by_turn[own]["table_turn"] = number
    for i, kind, card in played:
        when = turns.at(i)
        row = {"card": card, "kind": kind, "commander": card in commander_names}
        if when["yours"]:
            by_turn[when["your_turn"]]["played"].append(row)
        else:
            by_turn[when["your_turn"]]["on_others_turns"].append({**row, "table_turn": when["table_turn"]})
    before_first = by_turn.pop(0)
    if before_first["on_others_turns"]:
        by_turn = {0: before_first, **by_turn}

    seats = {s["name"]: s.get("deck") for s in header.get("seats") or []}
    # stopping a game early makes the server name a winner too, but that is no result
    winner = result.get("winner") if result.get("status") == "finished" else None
    commander_damage = [
        {"commander": t["names"].get(d["cardId"], d.get("name")), "to": p["name"], "damage": d["damage"]}
        for i, p in players.items() if i != me
        for d in p.get("commanderDamage") or [] if d["cardId"] in t["commanders"]
    ]
    del dealt["by_your_turn"]
    return {
        "game": header.get("matchId"), "format": header.get("format"), "status": result.get("status"),
        "you": name, "deck": seats.get(name), "winner": winner,
        "won": winner == name if winner else None,
        "your_turns": turns.own, "table_turns": turns.starts[-1][1] if turns.starts else 0,
        "undos": t["rewinds"],
        "mulligans": sum(e["type"] == "MULLIGAN" and e["message"].startswith(f"{name} has mulliganed")
                         for e in log),
        "kept_hand": kept, "turns": list(by_turn.values()),
        "commanders": [{"name": t["names"].get(c["cardId"]), "casts": c["casts"]}  # from the command zone
                       for c in players[me].get("commanders") or []],
        "commander_left": commander_moves(t, turns),
        "damage": {**dealt, "commander": commander_damage},
        "life": [{"name": p["name"], "deck": seats.get(p["name"]), "you": i == me, "life": p["life"],
                  "out": bool(p.get("hasLost"))} for i, p in players.items()],
        "hand": stays,
        "lands_in_hand": [sum(t["costs"].get(c, "") is None for c in _board_at(t["steps"], end)["hand"])
                          for end in turns.own_ends],  # at the end of each of your turns
        "cards_in_play": sorted({t["names"][c] for c in set().union(*(s["in_play"] for s in t["steps"]))
                                 if c in t["names"]}),
    }


def _when(e: dict) -> str:
    whose = "your turn" if e["yours"] else "after your turn"
    return f"{whose} {e['your_turn']} (table turn {e['table_turn']})"


def _cards(rows: list[dict]) -> str:
    names = [("land " if r["kind"] == "land" else "") + r["card"] + (" (commander)" if r["commander"] else "")
             + (f" (table turn {r['table_turn']})" if "table_turn" in r else "") for r in rows]
    return ", ".join(name + (f" x{names.count(name)}" if names.count(name) > 1 else "")
                     for name in dict.fromkeys(names))


def _stay(s: dict) -> str:
    came = "opening hand" if s["opening_hand"] else f"came on table turn {s['drawn_table_turn']}"
    n = s["your_turns_waited"]
    return f"  {s['card']}: {came}" + (f", waited {n} of your turns" if n else "")


def render(r: dict) -> str:
    end = {True: "you won", False: f"{r['winner']} won",
           None: "nobody won" if r["status"] == "finished" else "no result"}[r["won"]]
    out = [f"Game {r['game']} ({r['format']}, {r['status']}): {end}",
           f"You: {r['you']}, playing {r['deck']}. {r['your_turns']} turns of your own"
           f" ({r['table_turns']} at the table).",
           f"Kept {len(r['kept_hand'])} after {r['mulligans']} mulligan(s): {', '.join(r['kept_hand'])}"]
    if r["undos"]:
        out.append(f"{r['undos']} undo(s): plays that were taken back are left out.")

    out.append("\nWHAT YOU PLAYED (a spell's copies count in its x2, x3)")
    for turn in r["turns"]:
        if turn["your_turn"]:
            dealt = f"  [{turn['damage_to_opponents']} damage]" if turn["damage_to_opponents"] else ""
            out.append(f"  {turn['your_turn']} (table turn {turn['table_turn']}):"
                       f" {_cards(turn['played']) or 'nothing'}{dealt}")
        if turn["on_others_turns"]:
            out.append(f"     on others' turns: {_cards(turn['on_others_turns'])}")

    out.append("\nCOMMANDER")
    for c in r["commanders"]:
        out.append(f"  {c['name']}: cast {c['casts']} time(s) from the command zone")
    for e in r["commander_left"]:
        out.append(f"  {e['commander']} {e['what']}, {_when(e)}")
        out += [f"      just before: {text}" for text in e["before"]]
    if not r["commander_left"]:
        out.append("  never left the battlefield once it was there")

    d = r["damage"]
    out.append("\nDAMAGE YOU DEALT (life lost without damage isn't here)")
    out.append(f"  {d['to_opponents']} to opponents, {d['combat']} of it combat;"
               f" {d['to_permanents']} to permanents; {d['to_yourself']} to yourself")
    out += [f"  {who}: {n}" for who, n in d["by_opponent"].items()]
    out += [f"  commander damage: {c['commander']} dealt {c['damage']} to {c['to']}" for c in d["commander"]]
    if d["unknown_source"]:
        out.append(f"  {d['unknown_source']} more to opponents came from sources the replay doesn't place")
    out.append("  Life at the end: " + ", ".join(
        f"{p['name']} {p['life']}{' (out)' if p['out'] else ''}" for p in r["life"]))

    stays = sorted(r["hand"], key=lambda s: -s["your_turns_waited"])
    left = [s for s in stays if s["left"] is None]
    out.append(f"\nSTILL IN HAND AT THE END ({len(left)})")
    out += [_stay(s) for s in left]
    waited = [s for s in stays if s["left"] and s["your_turns_waited"] >= WAITED]
    if waited:
        out.append(f"\nWAITED {WAITED}+ OF YOUR TURNS, THEN LEFT YOUR HAND")
        out += [f"{_stay(s)}, then {s['left']}" for s in waited]
    return "\n".join(out)


# --- the log and the boards -----------------------------------------------------

def turn_range(text: str) -> tuple[int, float]:
    match = re.fullmatch(r"(\d+)(-(\d*))?", text)
    if not match:
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't table turns: 12, 12-15 or 12- (a GAME_ID goes first)")
    first = int(match[1])
    return first, first if match[2] is None else int(match[3]) if match[3] else float("inf")


def log_part(lines: list[dict], span: tuple[int, float], types: set[str]) -> dict:
    """The log of some table turns (0 is before the first), without what was
    taken back. `by` is who controlled what dealt the damage or made the mana."""
    t = track(lines)
    names = {i: p["name"] for i, p in t["players"].items()}
    turns = Turns(t["log"], names[t["me"]])
    entries = [{**turns.at(i), "type": e["type"], "message": e["message"], "by": names.get(e.get("by"))}
               for i, e in enumerate(t["log"])]
    return {"game": lines[0].get("matchId"), "you": names[t["me"]],
            "types": sorted({e["type"] for e in entries}),
            "log": [e for e in entries if span[0] <= e["table_turn"] <= span[1]
                    and (not types or e["type"] in types)]}


def render_log(r: dict) -> str:
    if not r["log"]:
        return f"no such entries; this game's log has {', '.join(r['types'])}"
    out, turn = [], None
    for e in r["log"]:
        if e["table_turn"] != turn:
            turn = e["table_turn"]
            out.append(_when(e).capitalize() if turn else "Before the first turn")
        by = f"  [{e['by']}'s]" if e["by"] else ""
        out.append(f"  {e['type']:<13} {' / '.join(e['message'].split(chr(10)))}{by}")
    return "\n".join(out)


def _shown(c: dict) -> str:
    """A card's name if this replay's seat could see it. Whatever a face-down
    permanent says of itself, only its back is on the table."""
    if c.get("faceDown") and _unseen(c):
        return "a face-down card"
    return c.get("name") if c.get("name") and not c.get("hidden") else "a hidden card"


def _unseen(c: dict) -> bool:
    return bool(c.get("hidden") or (c.get("faceDown") and c.get("zone") == "battlefield"))


def _card_row(c: dict) -> dict:
    size = [c.get("power"), c.get("toughness")]
    return {"card": _shown(c), "size": None if None in size else "/".join(map(str, size)),
            "tapped": bool(c.get("tapped")), "token": bool(c.get("token")),
            "counters": c.get("counters") or {}}


def board(lines: list[dict], table_turn: int) -> dict:
    """The table at the first board the replay has of a turn, as my seat saw
    it. Of another player's hand only the size is given."""
    t = track(lines)
    found = next((b for b in t["boards"] if b["table_turn"] == table_turn), None)
    if found is None:
        last = t["boards"][-1]["table_turn"] if t["boards"] else 0
        raise SystemExit(f"replay: no table turn {table_turn}; the game had {last}")
    me, players, cards = t["me"], found["players"], found["cards"]
    zones = players[me].get("zones") or {}
    return {
        "game": lines[0].get("matchId"), **Turns(t["log"], players[me]["name"]).at(found["at"]),
        "whose": found["whose"], "phase": found["phase"],
        "players": [{"name": p["name"], "you": i == me, "life": p["life"], "out": bool(p.get("hasLost")),
                     "library": p.get("libraryCount"), "hand": len((p.get("zones") or {}).get("hand") or []),
                     "counters": (p.get("counters") or {})
                     | ({"poison": p["poison"]} if p.get("poison") else {}),
                     "permanents": [_card_row(c) for c in cards.values()
                                    if c.get("zone") == "battlefield" and c.get("controllerId") == i]}
                    for i, p in players.items()],
        "your_hand": [_card_row(cards[c]) for c in zones.get("hand") or [] if c in cards],
        "your_exile": [_card_row(c) for c in cards.values()
                       if c.get("zone") == "exile" and c.get("ownerId") == me],
    }


def _counters(counters: dict) -> str:
    return ", ".join(f"{n} {kind}" for kind, n in counters.items())


def _rows(rows: list[dict]) -> str:
    texts = []
    for r in rows:
        notes = [_counters(r["counters"])] if r["counters"] else []
        notes += ["tapped"] if r["tapped"] else []
        size = f" {r['size']}" if r["size"] else ""
        texts.append(r["card"] + size + (f" ({'; '.join(notes)})" if notes else ""))
    return ", ".join(text + (f" x{texts.count(text)}" if texts.count(text) > 1 else "")
                     for text in dict.fromkeys(texts)) or "nothing"


def render_board(r: dict) -> str:
    out = [f"{_when(r).capitalize()}, {r['whose']}'s, at {r['phase'] or 'its start'}"]
    for p in r["players"]:
        state = f"{p['life']} life, {p['library']} in library, {p['hand']} in hand"
        state += f", {_counters(p['counters'])}" if p["counters"] else ""
        out.append(f"\n{p['name']}{' (you)' if p['you'] else ''}: {'out' if p['out'] else state}")
        if not p["out"]:
            out.append(f"  in play: {_rows(p['permanents'])}")
        if p["you"]:
            out.append(f"  hand: {_rows(r['your_hand'])}")
            out.append(f"  exile: {_rows(r['your_exile'])}")
    return "\n".join(out)


# --- asking your own questions --------------------------------------------------

@dataclass(frozen=True)
class Card:
    """A card or token as my seat saw it at one moment."""
    id: int  # the same card in every zone; two copies have two
    name: str  # "a hidden card" or "a face-down card" when only its back showed
    hidden: bool  # its face wasn't shown: the fields down to `keywords` say little or nothing
    types: tuple[str, ...]
    type_line: str
    mana_cost: str
    mana_value: int | None  # of the cost shown, X as 0; None when it shows none (a back face, a hidden card)
    text: str
    power: int | None
    toughness: int | None
    loyalty: int | None
    keywords: tuple[str, ...]  # on the battlefield, and only the ones the table shows as badges
    counters: dict[str, int] = field(hash=False)
    zone: str
    owner: str | None
    controller: str | None
    tapped: bool
    sick: bool
    phased_out: bool
    token: bool
    commander: bool
    attached_to: int | None  # a card's id
    exiled_with: int | None  # the id of the card that holds it in exile

    def __str__(self) -> str:
        return self.name


def _card(c: dict, names: dict[int, str]) -> Card:
    unseen = _unseen(c)
    cost, types = c.get("manaCost") or "", tuple(c.get("types") or ())
    free = _is_land(c) or bool(c.get("token"))
    return Card(
        id=c["id"], name=_shown(c), hidden=unseen, types=types,
        type_line=c.get("typeLine") or "", mana_cost="" if unseen else cost,
        mana_value=None if unseen else mana_value(cost) if cost else 0 if free else None,
        text="" if unseen else c.get("text") or "", power=c.get("power"), toughness=c.get("toughness"),
        loyalty=c.get("loyalty"), keywords=tuple(c.get("keywords") or ()),
        counters=dict(c.get("counters") or {}), zone=c.get("zone"),
        owner=names.get(c.get("ownerId")), controller=names.get(c.get("controllerId")),
        tapped=bool(c.get("tapped")), sick=bool(c.get("sick")), phased_out=bool(c.get("phasedOut")),
        token=bool(c.get("token")), commander=bool(c.get("commander")),
        attached_to=c.get("attachedToId"), exiled_with=c.get("exiledWithId"))


@dataclass(frozen=True)
class Player:
    """A player at one moment. The lists are the cards in that zone, `library` only their number."""
    name: str
    life: int
    out: bool
    library: int | None
    poison: int
    counters: dict[str, int]
    hand: list[Card]
    battlefield: list[Card]  # what they control
    graveyard: list[Card]  # what they own, like the next two
    exile: list[Card]
    command: list[Card]

    @property
    def creatures(self) -> list[Card]:
        return [c for c in self.battlefield if "Creature" in c.types]

    @property
    def lands(self) -> list[Card]:
        return [c for c in self.battlefield if "Land" in c.types]


@dataclass(frozen=True, kw_only=True)
class Moment:
    """When something was. `table_turn` counts everyone's turns. `my_turn` counts my own so far, so it
    stays 9 through the others' turns until my 10th begins: `is_my_turn` says whether the turn was mine."""
    ms: int  # milliseconds since the game started
    table_turn: int  # 0 before the first turn, like my_turn
    my_turn: int
    is_my_turn: bool
    phase: str | None  # "UPKEEP", "MAIN1", "COMBAT_DAMAGE"...; None before the first turn
    undone: bool = False  # taken back with undo

    @property
    def when(self) -> str:
        if not self.table_turn:
            return "before the first turn"
        whose = "my turn" if self.is_my_turn else "after my turn"
        return f"{whose} {self.my_turn} (table turn {self.table_turn}), {self.phase}"


@dataclass(frozen=True, kw_only=True)
class LogEntry(Moment):
    type: str
    message: str
    by: str | None  # who controlled what dealt the DAMAGE or made the MANA

    def __str__(self) -> str:
        return f"{self.when}: {self.type} {self.message}"


@dataclass(frozen=True, kw_only=True)
class Move(Moment):
    """A card went from one zone to another. None is no zone the replay shows: mostly the library, but
    also a token that is new or gone."""
    card: Card  # as it was after the move, or before it when its face didn't show any more
    from_zone: str | None
    to_zone: str | None

    def __str__(self) -> str:
        return f"{self.when}: {self.card} ({self.card.id}) {self.from_zone} -> {self.to_zone}"


@dataclass(frozen=True, kw_only=True)
class Counters(Moment):
    """A card's counters just after they changed."""
    card: Card
    zone: str
    counters: dict[str, int]

    def __str__(self) -> str:
        now = _counters(self.counters) or "none"
        return f"{self.when}: {self.card} ({self.card.id}) in {self.zone}: {now}"


@dataclass(frozen=True, kw_only=True)
class State(Moment):
    """The whole table after one message of the replay."""
    stack: list[str]  # what the stack's items say, the top one first
    _game: "Game" = field(repr=False)
    _table: dict = field(repr=False)

    @cached_property
    def players(self) -> list[Player]:
        zones: dict[tuple, list[Card]] = {}
        listed = {i: (p.get("zones") or {}).get("command") for i, p in self._table["players"].items()}
        for c in self._table["cards"].values():
            zone = c.get("zone")
            whose = c.get("controllerId" if zone == "battlefield" else "ownerId")
            if zone == "command" and listed.get(whose) is not None and c["id"] not in listed[whose]:
                continue  # not a card: an effect the game keeps there
            zones.setdefault((whose, zone), []).append(self._game._see(c))
        return [Player(name=p["name"], life=p["life"], out=bool(p.get("hasLost")),
                       library=p.get("libraryCount"), poison=p.get("poison") or 0,
                       counters=dict(p.get("counters") or {}),
                       **{zone: zones.get((i, zone), [])
                          for zone in ("hand", "battlefield", "graveyard", "exile", "command")})
                for i, p in self._table["players"].items()]

    @property
    def me(self) -> Player:
        return next(p for p in self.players if p.name == self._game.me)

    @property
    def opponents(self) -> list[Player]:
        """Everyone else, those who are out too."""
        return [p for p in self.players if p.name != self._game.me]


def _zone(cards: dict[int, dict], card: int) -> str | None:
    """Where a card is, or None. A library's cards come and go in the replay as the table needs them, which
    is no move, and neither is what the game puts in the command zone that isn't a card."""
    c = cards.get(card)
    if c is None or c.get("zone") == "library" or (c.get("zone") == "command" and c.get("typeLine") == ""):
        return None
    return c.get("zone")


def _moved(before: dict[int, dict], after: dict[int, dict]) -> list[int]:
    return [i for i in {**before, **after} if before.get(i) is not after.get(i)
            and _zone(before, i) != _zone(after, i)]


def _fits(value, wanted) -> bool:
    return wanted is None or (value in wanted if isinstance(wanted, (list, tuple, set, range))
                              else value == wanted)


def _faces(name: str) -> set[str]:
    return {name.casefold(), name.casefold().split(" // ")[0]}


class Game:
    """A replay to ask questions of. `load` makes one; `Game(read(data))` does from a file's bytes.

    states(), moves(), counters() and log() give lists in the order things happened. All take these, each
    one value or a list, set or range of them:
      my_turn     only during my own turns with these numbers, not the others' turns after them
      my_round    from the start of my own turn until my next one: the others' turns too
      table_turn  the site's number, which counts everyone's turns
      phase       "MAIN1", "END_OF_TURN"...
      undone      True adds what was taken back with undo, marked `.undone`; otherwise it is left out
    """

    def __init__(self, lines: list[dict]):
        self.lines = lines
        self.id = lines[0].get("matchId")
        self.me = _me(lines)[1]
        result = lines[-1].get("result") or {}
        self.status = result.get("status")
        self.winner = result.get("winner") if self.status == "finished" else None
        self._cards: dict[int, Card] = {}
        self._names: dict[int, str] = {}
        self._play()

    def _see(self, c: dict) -> Card:
        if id(c) not in self._cards:  # the lines keep every one alive, so the id is its own
            self._cards[id(c)] = _card(c, self._names)
        return self._cards[id(c)]

    def _play(self) -> None:
        """Every table with the one it followed. After an undo that is the one it went back to, so what was
        taken back is a side branch and going back is no move of a card."""
        self._tables: list[dict] = []
        self._log: list[dict] = []
        self._faces: dict[int, set[str]] = {}
        self._board_faces: dict[int, set[str]] = {}
        self._moves: list[tuple] = []  # (table, card, from, to)
        standing: list[dict] = []
        for table in walk(self.lines):
            self._names |= {i: p["name"] for i, p in table["players"].items()}
            for c in table["changed"]:
                if not _unseen(c) and c.get("name"):
                    seen = self._board_faces if c.get("zone") == "battlefield" else self._faces
                    seen.setdefault(c["id"], set()).update(_faces(c["name"]))
            known = table["known"]
            if standing and known < len(standing[-1]["log"]):
                for entry in standing[-1]["log"][known:]:
                    entry["undone"] = True
                left = [s for s in standing if len(s["log"]) <= known]
                # a play can be under way before the log says so: go back to the board it began from
                same = next((k for k in reversed(range(len(left))) if len(left[k]["log"]) == known
                             and not _moved(left[k]["cards"], table["cards"])), len(left) - 1)
                for s in standing[len(left[:same + 1]):]:
                    s["undone"] = True
                standing = left[:same + 1]
            table["after"] = standing[-1] if standing else None
            table["undone"] = False
            standing.append(table)
            self._tables.append(table)
            self._log += table["new"]
        self._follow_cards()

    def _follow_cards(self) -> None:
        """Every move. Between two zones a card can be in none for a few boards: it is in "other", or not
        there at all while it is being paid for. That is one move, and a cast that was called off, back
        from there or from the stack before anything happened, is none."""
        trails: dict[tuple, list[tuple]] = {}  # (card, undone) -> its moves, and where they are in `moves`
        moves: list[tuple | None] = []
        for table in self._tables:
            if table["after"] is None:
                continue
            was, now = table["after"]["cards"], table["cards"]
            for i in _moved(was, now):
                start, end = _zone(was, i), _zone(now, i)
                trail = trails.setdefault((i, table["undone"]), [])
                while trail and start != end:
                    at, left, came_from, to = trail[-1]
                    quiet = not any(e["type"] in ("TURN", "PHASE", "STACK_RESOLVE")
                                    for e in table["log"][len(left["after"]["log"]):])
                    called_off = start == "stack" and end == came_from
                    if start != to or not (start == "other" or (quiet and (start is None or called_off))):
                        break
                    trail.pop()
                    moves[at], start = None, came_from
                if start != end:
                    trail.append((len(moves), table, start, end))
                    moves.append((table, i, start, end))
        for table, i, start, end in filter(None, moves):
            start, end = (None if zone == "other" else zone for zone in (start, end))
            if start != end:
                self._moves.append((table, i, start, end))

    def _moment(self, table: dict) -> dict:
        now = table["log"][-1] if table["log"] else {"table_turn": 0, "your_turn": 0, "yours": False}
        return {"ms": table["ms"], "table_turn": now["table_turn"], "my_turn": now["your_turn"],
                "is_my_turn": now["yours"], "phase": table["phase"], "undone": table["undone"]}

    @staticmethod
    def _asked(when: dict, my_turn, my_round, table_turn, phase, undone) -> bool:
        return ((undone or not when["undone"]) and (my_turn is None or when["is_my_turn"])
                and _fits(when["my_turn"], my_turn) and _fits(when["my_turn"], my_round)
                and _fits(when["table_turn"], table_turn) and _fits(when["phase"], phase))

    def states(self, *, my_turn=None, my_round=None, table_turn=None, phase=None,
               undone=False) -> list[State]:
        """The table after each message: many a turn, so take [0] or [-1] for how a turn began or ended."""
        found = ((t, self._moment(t)) for t in self._tables)
        return [State(**when, stack=[item.get("text") or "" for item in t["stack"]], _game=self, _table=t)
                for t, when in found if self._asked(when, my_turn, my_round, table_turn, phase, undone)]

    def _ids(self, card: str | int | None):
        """The ids of the cards with this name: a card that only copies it on the battlefield isn't one."""
        if card is None or isinstance(card, int):
            return None if card is None else {card}
        wanted = _faces(card)
        return ({i for i, names in self._faces.items() if names & wanted}
                or {i for i, names in self._board_faces.items() if names & wanted})

    def moves(self, card: str | int | None = None, *, my_turn=None, my_round=None, table_turn=None,
              phase=None, undone=False) -> list[Move]:
        """Each time a card changed zone; `card` is a name (every copy) or one card's id. [] for a name this
        seat never saw. The hands a game starts from aren't moves, and one that went out and back between
        two messages (a blink) doesn't show."""
        ids, out = self._ids(card), []
        for t, i, start, end in self._moves:
            when = self._moment(t)
            if (ids is None or i in ids) and self._asked(when, my_turn, my_round, table_turn, phase, undone):
                versions = [cards[i] for cards in (t["cards"], t["after"]["cards"]) if i in cards]
                shown = next((c for c in versions if not _unseen(c)), versions[0])
                out.append(Move(**when, card=self._see(shown), from_zone=start, to_zone=end))
        return out

    def counters(self, card: str | int | None = None, *, my_turn=None, my_round=None, table_turn=None,
                 phase=None, undone=False) -> list[Counters]:
        """Each time a card's counters changed while its face showed, such as time counters in exile."""
        ids, out = self._ids(card), []
        for t in self._tables:
            when = self._moment(t)
            if not self._asked(when, my_turn, my_round, table_turn, phase, undone):
                continue
            was = t["after"]["cards"] if t["after"] else {}
            for i, c in t["cards"].items():
                if c is was.get(i) or _unseen(c) or not (ids is None or i in ids):
                    continue
                if (c.get("counters") or {}) != (was.get(i, {}).get("counters") or {}):
                    seen = self._see(c)
                    out.append(Counters(**when, card=seen, zone=seen.zone, counters=seen.counters))
        return out

    def log(self, *, type=None, contains: str | None = None, my_turn=None, my_round=None, table_turn=None,
            phase=None, undone=False) -> list[LogEntry]:
        """The game's log. `type` is "STACK_ADD", "DAMAGE"...; `contains` is text in the message."""
        out = []
        for e in self._log:
            when = {"ms": e["ms"], "table_turn": e["table_turn"], "my_turn": e["your_turn"],
                    "is_my_turn": e["yours"], "phase": e["phase"], "undone": e.get("undone", False)}
            if (self._asked(when, my_turn, my_round, table_turn, phase, undone) and _fits(e["type"], type)
                    and (contains is None or contains.casefold() in e["message"].casefold())):
                out.append(LogEntry(**when, type=e["type"], message=e["message"],
                                    by=self._names.get(e.get("by"))))
        return out


def load(game_id: str, seat: int | None = None, *, fresh: bool = False) -> Game:
    """A game by its id, as your own seat (or `seat`) saw it. See `fetch` for what is kept."""
    return Game(fetch(game_id, seat, fresh=fresh))


# --- the list -----------------------------------------------------------------

def game_line(g: dict) -> str:
    """One game of `GET /api/v1/games`."""
    end = {True: "won", False: f"lost to {g['winner']}", None: g["status"]}[g["won"]]
    turns = f", {g['table_turns']} table turns" if g["table_turns"] else ""
    against = ", ".join(o["name"] for o in g["opponents"])
    replay = "" if g["replay"] else "  (no replay)"
    return f"{g['id']}  {g['started_at'][:10]}  {g['deck']['name']} vs {against}: {end}{turns}{replay}"


def list_games(deck_id: int | None, limit: int, as_json: bool) -> None:
    body = _api.get("/games", limit=limit, **({"deck_id": deck_id} if deck_id is not None else {}))
    if as_json:
        emit_json(body)
        return
    if not body["games"]:
        print("no games")
    for g in body["games"]:
        print(game_line(g))


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("game_id", nargs="?", help="a game's id from the list; without one, list your games")
    ap.add_argument("--deck", type=int, metavar="DECK_ID", help="list only the games played with this deck")
    ap.add_argument("--limit", type=int, default=20, help="how many games to list (at most 200)")
    ap.add_argument("--seat", type=int, help="report on this seat instead of yours")
    ap.add_argument("--log", nargs="?", type=turn_range, const=(0, float("inf")), metavar="FROM-TO",
                    help="print the game's log, or only these table turns of it (12, 12-15, 12-)")
    ap.add_argument("--type", metavar="TYPE,...", help="with --log, only entries of these types")
    ap.add_argument("--board", type=int, metavar="TURN",
                    help="show the table as this table turn began: life, permanents, your hand and exile")
    ap.add_argument("--file", help="report on a downloaded per-seat replay instead of a game id")
    ap.add_argument("--fresh", action="store_true", help="download the replay again, not the kept copy")
    ap.add_argument("--clear-cache", action="store_true", help="forget the kept replays, or GAME_ID's")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if args.clear_cache:
        print(f"forgot {clear_cache(args.game_id)} kept replay(s)")
        return
    if args.game_id and args.file:
        ap.error("give a GAME_ID or --file, not both")
    if args.log and args.board is not None:
        ap.error("give --log or --board, not both")
    if args.type and not args.log:
        ap.error("--type goes with --log")
    if not args.game_id and not args.file:
        if args.log or args.board is not None:
            ap.error("--log and --board go with a GAME_ID or --file")
        if args.seat is not None:
            ap.error("--seat goes with a GAME_ID")
        list_games(args.deck, args.limit, args.json)
        return
    if args.file:
        lines = read(Path(args.file).read_bytes())
    else:
        lines = fetch(args.game_id, args.seat, fresh=args.fresh)
    if args.log:
        types = {name.strip().upper() for name in (args.type or "").split(",") if name.strip()}
        found, text = log_part(lines, args.log, types), render_log
    elif args.board is not None:
        found, text = board(lines, args.board), render_board
    else:
        found, text = report(lines), render
    if args.json:
        emit_json(found)
    else:
        print(text(found))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"replay: {exc}")
