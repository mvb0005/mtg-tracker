"""One deck's finished games as the per-game facts mtgtracker/efficiency.py reports on, from what is already
stored: each game's events (card_stats) and text log. Reads only, one game at a time, and never a replay.
A newer game server's events say what was in hand (stat_walk.py). For a game from before them `hand` stays
None here, and the skill's efficiency.py adds it from the replay on the caller's machine."""

from __future__ import annotations

import json
import re
import sqlite3
from collections import Counter
from datetime import UTC, datetime
from functools import cache

from mtgtracker import cardinfo, deckmods, decktags, efficiency
from mtgtracker.decktags import card_key
from mtgtracker.play import card_stats, games, stat_walk
from mtgtracker.play.stat_walk import Kind, blank, played

_TURN = re.compile(r"Turn: Turn (\d+) \((.*)\)\s*")
_LAND = re.compile(r"(.*) \((\d+)\)")
DRAW = "The game is a draw"  # the game server's summary (WebGuiGame.summary); a loss to nobody has another
EXCLUDED = ("not_finished", "older_version", "other_pilot", "incomplete_events", "no_data")


def _when(text: str) -> datetime:
    at = datetime.fromisoformat(text)
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def _is_seat(stored: str, name: str) -> bool:
    """Whether a stored opponent is this player of the log; old rows say "Neyali (go-wide aggro)"."""
    return stored == name or stored.startswith(f"{name} (")


def _my_name(turns: list[tuple[int, str]], opponents: list[dict], side: int) -> str | None:
    """What the log calls the person: their place among the row's opponents, else the one player who isn't
    one of them. None when that isn't certain."""
    names = dict.fromkeys(who for _, who in turns)
    if side:
        mine = [n for n in names if _is_seat(opponents[side - 1]["name"], n)]
    else:
        mine = [n for n in names if not any(_is_seat(o["name"], n) for o in opponents)]
    return mine[0] if len(mine) == 1 else None


class _Log:
    """The person's own turns, land drops and casts, from the game's text log."""

    def __init__(self, lines: list[str], opponents: list[dict], side: int):
        turns = [(int(m[1]), m[2]) for line in lines if (m := _TURN.fullmatch(line))]
        self.name = _my_name(turns, opponents, side)
        self.starts: list[tuple[int, int]] = []  # (table turn, own turns begun by then)
        self.own_turns = self.lands_played = self.mulligans = None
        self.lands: list[tuple[str, int]] = []  # (name, own turn)
        self.casts: list[tuple[str, int]] = []
        if self.name is None:
            return
        own = self.mulligans = 0
        drops: Counter = Counter()
        for line in lines:
            if turn := _TURN.fullmatch(line):
                own += turn[2] == self.name
                self.starts.append((int(turn[1]), own))
            elif line.startswith(f"Land: {self.name} played "):
                land = line.removeprefix(f"Land: {self.name} played ")
                self.lands.append(((m[1] if (m := _LAND.fullmatch(land)) else land), own))
                drops[own] += 1
            elif line.startswith(f"Add To Stack: {self.name} cast "):
                spell = line.removeprefix(f"Add To Stack: {self.name} cast ").split(" targeting ")[0]
                self.casts.append((spell.strip(), own))
            elif line.startswith(f"Mulligan: {self.name} has mulliganed"):
                self.mulligans += 1
        self.own_turns = own
        self.lands_played = [sum(n for turn, n in drops.items() if turn <= t) for t in range(1, own + 1)]

    def own_turn(self, table_turn) -> int | None:
        """How many of their own turns had begun by a turn of the table's."""
        if self.name is None or not isinstance(table_turn, int):
            return None
        return max((own for turn, own in self.starts if turn <= table_turn), default=0)


def _kind(name: str) -> Kind:
    card = cardinfo.lookup(None, name)
    if not card.type_line:
        return Kind()
    cost = card.faces[0]["mana_cost"] if card.faces else ""  # an uncached basic has no faces
    return Kind("Land" in card.type_line.split("//")[0], "Land" in card.type_line, cost, card.cmc)


def from_events(
    events: list[dict], seat: int, log: _Log, fronts: dict[str, str], kind_of=_kind
) -> dict | None:
    """{listed, names, cards} for one seat of a game, and from a newer server's events also its turns, mana
    and hand; None when the events don't say what was in its deck, or never got to the end. A stolen card
    isn't in the thief's deck, so what they did with it is left out."""
    names: dict[str, str] = {}
    for event in events:
        if event.get("t") == "deck" and event.get("seat") == seat:
            names |= {card_key(name): name for name in event.get("cards") or []}
    end = next((e for e in reversed(events) if e.get("t") == "end"), None)
    if not names or end is None:
        return None
    if full := stat_walk.is_full(events, seat):
        said = stat_walk.walk(events, seat, names, kind_of)
    else:
        said = {"cards": _old_events(events, seat, log, names, end)}
        for name, turn in log.lands:
            if (key := _front(name, fronts)) in names:
                played(said["cards"], key, turn)
    totals = card_stats.fold([{"index": seat, "person": "me"}], events).get("me", {})
    for name, stats in totals.items():
        if card_key(name) in names and (stats.get("kills") or stats.get("life")):
            card = said["cards"].setdefault(card_key(name), blank())
            card["kills"] += stats.get("kills", 0)
            card["life"] += stats.get("life", 0)
    return {"listed": sorted(names), "names": names, "full_events": full, **said}


def _old_events(
    events: list[dict], seat: int, log: _Log, names: dict[str, str], end: dict
) -> dict[str, dict]:
    """What each card did, from the events every server has written. Nothing in them says that a card entered,
    so a stay in play starts at the cast, and one that nothing ends is left out."""
    cards: dict[str, dict] = {}
    standing = {card_key(name) for row in end.get("battlefield") or [] if row.get("seat") == seat
                for name in row.get("cards") or []}
    stays: dict[int, tuple[str, int | None]] = {}  # id -> (key, own turn it was cast)
    hurt: dict[int, int] = {}  # id -> the last turn it was dealt damage

    def close(card: int, how: str, turn: int | None) -> None:
        key, since = stays.pop(card)
        lasted = turn - since if turn is not None and since is not None else None
        cards[key]["stays"].append({"left": how, "turns": lasted})

    for event in events:
        kind, mine = event.get("t"), event.get("seat") == seat
        key = card_key(event["card"]) if isinstance(event.get("card"), str) else None
        if kind == "damage":
            target = event.get("target") or {}
            if target.get("kind") == "card":
                hurt[target.get("id")] = event.get("turn")
            elif mine and key in names and target.get("seat") != seat:
                cards.setdefault(key, blank())["damage_players"] += event.get("amount") or 0
            if mine and key in names and target.get("kind") == "card":
                cards.setdefault(key, blank())["damage_permanents"] += event.get("amount") or 0
        elif kind == "cast" and mine and key in names:
            turn = log.own_turn(event.get("turn"))
            played(cards, key, turn)["casts"] += 1
            stays[event.get("id")] = (key, turn)
        elif kind == "leave":
            cause = event.get("cause")
            if cause and mine and event.get("creature") and cause.get("seat") == seat \
                    and event.get("to") in stat_walk.LOST:
                source = card_key(cause.get("card") or "")
                if source in names:
                    cards.setdefault(source, blank())["own_creatures_lost"] += 1
            if event.get("id") in stays:
                if cause:
                    how = stat_walk.moved_by(cause.get("seat") == seat, event.get("to"))
                else:
                    how = "damage" if hurt.get(event["id"]) == event.get("turn") else "other"
                close(event["id"], how, log.own_turn(event.get("turn")))
    for card in reversed(list(stays)):  # the latest cast of a name is the one still there
        if stays[card][0] in standing:
            standing.discard(stays[card][0])
            close(card, "still_there", log.own_turns)
    return cards


def from_log(log: _Log, names: dict[str, str], fronts: dict[str, str]) -> dict:
    """The same for a game from before events, with the list the deck had then. The log has a line for each
    copy of a spell just like a cast's, so it says that a card was played, not how often."""
    cards: dict[str, dict] = {}
    for name, turn in (*log.casts, *log.lands):
        if (key := _front(name, fronts)) in names:
            played(cards, key, turn)
    return {"listed": sorted(names), "names": names, "cards": cards}


def _front(name: str, fronts: dict[str, str]) -> str:
    key = card_key(name)
    return fronts.get(key, key)


def _fronts(names) -> dict[str, str]:
    """The key of a double-faced card's other faces -> the card's own. A card named like someone's back is
    itself."""
    whole = {card_key(name) for name in names}
    return {face: card_key(name) for name in names if "//" in name
            for part in name.split("//")[1:] if (face := card_key(part)) not in whole}


def deck_games(
    conn: sqlite3.Connection, person_id: int, deck: sqlite3.Row, *, since_version: int | None = None
) -> tuple[list[dict], dict[str, int], dict[str, dict]]:
    """(per-game facts newest first, how many games were left out and why, the cards' info) for the games
    `games.history` says this person played with their deck."""
    rows = conn.execute(
        "SELECT id, version, created_at FROM deck_versions WHERE deck_id = ? ORDER BY version", (deck["id"],))
    versions = [(_when(r["created_at"]), r["version"], r["id"]) for r in rows]
    lists = {row_id: deckmods.version_names(conn, row_id) for _, _, row_id in versions}
    current = decktags.list_names(conn, deck["id"])
    spelled = {name for names in lists.values() for name in names} | set(current.values())
    fronts = _fronts(spelled)
    names = {card_key(name): name for name in sorted(spelled)} | current
    if deck["commander"]:
        names.setdefault(card_key(deck["commander"]), deck["commander"])
    people = {r["display_name"] for r in conn.execute(
        "SELECT display_name FROM users WHERE kind = 'person' AND id != ?", (person_id,))}
    keys = games.person_keys(conn, person_id)

    left_out = dict.fromkeys(EXCLUDED, 0)
    facts: list[dict] = []
    kind_of = cache(_kind)  # the same names turn up in every game
    for game in games.history(conn, person_id, deck_id=deck["id"], limit=None):
        if game["status"] != "finished":
            left_out["not_finished"] += 1
            continue
        version = next((v for v in reversed(versions) if v[0] <= _when(game["started_at"])), None)
        if since_version is not None and (version is None or version[1] < since_version):
            left_out["older_version"] += 1
            continue
        found = _facts(conn, game, keys, people, lists[version[2]] if version else None, fronts,
                       kind_of)
        if isinstance(found, str):
            left_out[found] += 1
            continue
        for key, name in found.pop("names").items():
            names.setdefault(key, name)
        facts.append(found | {"version": version[1] if version else None})
    tags = decktags.for_deck(conn, deck["id"])
    used = {key for g in facts for key in g["listed"]} | set(current)
    if deck["commander"]:
        used.add(card_key(deck["commander"]))
    return facts, left_out, {key: _info(key, names[key], tags, current) for key in sorted(used)}


def _facts(
    conn: sqlite3.Connection, game: dict, keys: list[str], people: set[str], deck_list,
    fronts: dict[str, str], kind_of,
) -> dict | str:
    """One finished game's facts, or why it can't be used."""
    row = conn.execute(
        "SELECT opponents, events, log FROM play_games WHERE match_id = ?", (game["match_id"],)).fetchone()
    stored = json.loads(row["opponents"])
    body = json.loads(row["events"]) if row["events"] else None
    lines = [line for line in json.loads(row["log"] or "[]") if isinstance(line, str)]
    if body is not None:
        seats = games._people(body["seats"])
        if game["seat"] is None:
            return "other_pilot"
        log = _Log(lines, stored, games._side({"opponents": stored}, seats, keys))
        events = [event for event in body["events"] if isinstance(event, dict)]
        found = from_events(events, game["seat"], log, fronts, kind_of)
        if found is None:
            return "incomplete_events"
        group = "with_humans" if any(who not in keys for who in seats.values()) else "vs_bots"
    else:
        log = _Log(lines, stored, 0)
        if log.name in people:
            return "other_pilot"
        if not log.own_turns or not deck_list:
            return "no_data"
        found = from_log(log, {card_key(name): name for name in deck_list}, fronts)
        # only a replay's header says which seats were people
        group = "with_humans" if any(o["name"] in people for o in stored) else "unknown"
    won = game["won"]
    if game["winner"] and log.name:
        won = game["winner"] == log.name  # an old row's opponents may be spelled another way than its winner
    if won is None and (game["summary"] or "") != DRAW:
        won = False  # the last person was out, and the bots didn't play on
    return {
        "id": game["match_id"], "seat": game["seat"], "started_at": game["started_at"], "group": group,
        "source": "events" if body is not None else "log", "won": won,
        "opponent_decks": [o.get("deck") for o in game["opponents"]], "own_turns": log.own_turns,
        "table_turns": game["turn"], "mulligans": log.mulligans, "lands_played": log.lands_played,
        "full_events": False, "mana_turns": None, "hand": None, **found,
    }


def _info(key: str, name: str, tags: dict, current: dict) -> dict:
    card = cardinfo.lookup(None, name)
    land = "Land" in card.type_line.split("//")[0] if card.type_line else None
    return {"name": name, "mana_value": card.cmc, "land": land, "tags": tags.get(key, []),
            "on_list": key in current}


def for_deck(
    conn: sqlite3.Connection, person_id: int, deck: sqlite3.Row, *, since_version: int | None = None,
    detail: bool = False,
) -> dict:
    """The API's answer. `detail` adds what the skill needs to add the replays and count again."""
    facts, left_out, info = deck_games(conn, person_id, deck, since_version=since_version)
    commander = card_key(deck["commander"]) if deck["commander"] else None
    out = {
        "deck": {"id": deck["id"], "name": deck["name"], "version": deck["version"],
                 "commander": deck["commander"]},
        "since_version": since_version, "excluded": left_out,
        "slot_source": "tags" if any(card["tags"] for card in info.values()) else None,
        **efficiency.report(facts, info, commander),
    }
    if detail:
        out |= {"commander_key": commander, "card_info": info, "game_facts": facts}
    return out
