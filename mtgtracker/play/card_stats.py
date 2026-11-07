"""Folds a match's stat events into card_stats (forge-gui-web PROTOCOL.md "Results", docs/CARD-STATS.md).

The game server writes the events. This is the only place they become totals, and it must stay in step
with forge.web.CardStats: tools/card-stats-fixture.json in that repo is the shared example.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import NamedTuple

from mtgtracker.importers.decklist_text import parse as parse_decklist

KEYS = ("damage", "life", "kills", "casts", "games", "wins")
_DAMAGE, _LIFE, _KILLS, _CASTS, _GAMES, _WINS = range(6)
_LEFT = ("graveyard", "exile", "command")


def fold(seats, events) -> dict[str, dict[str, dict[str, int]]]:
    """Person to card name to the stats that are above zero. A seat with no person collects nothing.
    Two seats for one person are summed."""
    person: dict[int, str] = {}
    for seat in seats or []:
        if not isinstance(seat, dict):
            continue
        who = seat.get("person")
        index = seat.get("index")
        if isinstance(who, str) and who and isinstance(index, int) and not isinstance(index, bool):
            person[index] = who
    out: dict[str, dict[str, dict[str, int]]] = {}
    for seat, cards in _accumulate(events).items():
        who = person.get(seat)
        if who is None:
            continue
        for name, counts in cards.items():
            stats = _stats_of(counts)
            if not stats:
                continue
            out.setdefault(who, {})[name] = _sum(out.get(who, {}).get(name), stats)
    return out


def payload(result: dict) -> str | None:
    """What play_games.events stores: the seats that have a person, and the event list. None when the
    result carries no events, which an older game server doesn't."""
    events = result.get("events")
    if not isinstance(events, list):
        return None
    seats = []
    for seat in result.get("seats") or []:
        if not isinstance(seat, dict):
            continue
        who = seat.get("person")
        index = seat.get("index")
        if isinstance(who, str) and who and isinstance(index, int) and not isinstance(index, bool):
            seats.append({"index": index, "person": who})
    return json.dumps({"seats": seats, "events": events}, separators=(",", ":"))


LABELS = (
    ("damage", "Damage"),
    ("life", "Life"),
    ("kills", "Kills"),
    ("casts", "Casts"),
    ("games", "Games"),
    ("wins", "Wins"),
)


def for_person(conn: sqlite3.Connection, person: str) -> dict[str, dict[str, int]]:
    """Every card this person has a total for. Zeros are left out."""
    out: dict[str, dict[str, int]] = {}
    if not person:
        return out
    for row in conn.execute("SELECT * FROM card_stats WHERE person = ?", (person,)):
        stats = {key: row[key] for key in KEYS if row[key]}
        if stats:
            out[row["card_name"]] = stats
    return out


def attach(rows, records: dict[str, dict[str, int]]) -> None:
    """Set `record` on rows this person has totals for. A double-faced name matches its front face."""
    if not records:
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = row.get("card_name")
        if not isinstance(name, str) or not name:
            continue
        found = records.get(name) or records.get(name.split(" // ", 1)[0])
        if found:
            row["record"] = found


def leaders(
    conn: sqlite3.Connection, person: str, limit: int = 8
) -> list[tuple[str, str, list[tuple[str, int]]]]:
    """Top cards for each stat: (key, label, [(name, total)]). An empty stat is an empty list."""
    if limit < 1:
        limit = 1
    out = []
    for key, label in LABELS:
        rows = conn.execute(
            f"SELECT card_name, {key} AS n FROM card_stats WHERE person = ? AND {key} > 0"
            f" ORDER BY {key} DESC, card_name COLLATE NOCASE LIMIT ?",
            (person, limit),
        ).fetchall()
        out.append((key, label, [(row["card_name"], row["n"]) for row in rows]))
    return out


def for_deck(conn: sqlite3.Connection, person: str, decklist: str) -> dict[str, dict[str, int]]:
    """That person's lifetime totals for names in this deck. Other cards they've played stay out: the
    spec would otherwise be a list of them. A double-faced list name matches its front face."""
    names: set[str] = set()
    for entry in parse_decklist(decklist or "").entries:
        names.add(entry.name)
        names.add(entry.name.split(" // ", 1)[0])
    names.discard("")
    if not person or not names:
        return {}
    out: dict[str, dict[str, int]] = {}
    for row in conn.execute("SELECT * FROM card_stats WHERE person = ?", (person,)):
        if row["card_name"] not in names:
            continue
        stats = {key: row[key] for key in KEYS if row[key]}
        if stats:
            out[row["card_name"]] = stats
    return out


def deck_person(deck_name: str) -> str:
    """The card_stats key for one bot deck. Every total under it belongs to that deck."""
    return "deck:" + deck_name.strip()


def deck_boards(
    conn: sqlite3.Connection, limit: int = 8
) -> list[tuple[str, list[tuple[str, str, list[tuple[str, int]]]]]]:
    """Each bot deck that has totals, by deck name, with the same top-cards boards as a person."""
    rows = conn.execute(
        "SELECT DISTINCT person FROM card_stats WHERE person LIKE 'deck:%' ORDER BY person COLLATE NOCASE"
    ).fetchall()
    out = []
    for row in rows:
        name = row["person"].removeprefix("deck:")
        if name:
            out.append((name, leaders(conn, row["person"], limit)))
    return out


class Rebuild(NamedTuple):
    events: int  # games folded from the structured event log
    logs: int  # older games folded from the text log
    skipped: int  # text logs that named nothing we could credit


def apply(conn: sqlite3.Connection, seats, events) -> None:
    """Add one match's totals onto card_stats. The caller owns the transaction."""
    for who, cards in fold(seats, events).items():
        for name, stats in cards.items():
            _insert(conn, who, name, stats)


def rebuild(conn: sqlite3.Connection, *, commit: bool = True) -> Rebuild:
    """Delete card_stats and fold every stored game again. A game with events uses those.
    An older game, with only the text log, counts the casts, damage and damage-kills that log
    can actually name. Life, games and wins stay unset: the text log doesn't say them."""
    conn.execute("DELETE FROM card_stats")
    from_events = 0
    from_logs = 0
    skipped = 0
    for row in conn.execute("SELECT events FROM play_games WHERE events IS NOT NULL"):
        body = json.loads(row["events"])
        if not isinstance(body, dict):
            continue
        apply(conn, body.get("seats") or [], body.get("events") or [])
        from_events += 1
    query = (
        "SELECT host_id, opponents, log FROM play_games"
        " WHERE events IS NULL AND log IS NOT NULL AND status != 'playing'"
    )
    for row in conn.execute(query):
        if _apply_text_log(conn, row["host_id"], row["opponents"], row["log"]):
            from_logs += 1
        else:
            skipped += 1
    if commit:
        conn.commit()
    return Rebuild(from_events, from_logs, skipped)


def _insert(conn: sqlite3.Connection, who: str, name: str, stats: dict[str, int]) -> None:
    values = [int(stats.get(key, 0) or 0) for key in KEYS]
    if not who or not name or not any(values):
        return
    conn.execute(
        "INSERT INTO card_stats (person, card_name, damage, life, kills, casts, games, wins)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (person, card_name) DO UPDATE SET"
        " damage = damage + excluded.damage, life = life + excluded.life,"
        " kills = kills + excluded.kills, casts = casts + excluded.casts,"
        " games = games + excluded.games, wins = wins + excluded.wins",
        (who, name, *values),
    )


# The text log is "Caption: message" (GameLogEntry.toString). A cast names the player and the card,
# with no id. A damage line names the card and its id, but not who controlled it. Credit that card's
# damage and kills only when exactly one player in the game cast that name; otherwise drop it.
_TURN = re.compile(r"^Turn (\d+) \((.*)\)\s*$")
_DMG_PLAYER = re.compile(
    r"^(.+) deals (\d+) (?:combat|non-combat) damage to (.+?)(?: ?\(as poison counters\))?\.$"
)
_DMG_CARD = re.compile(
    r"^(.+) deals (\d+)(?: \([^)]*\))? damage(?: \([^)]*\))? to (.+)\.$"
)
_DIED = re.compile(r"^(.+) was put into Graveyard from Battlefield\.$")
_CARD_ID = re.compile(r"^(.*) \((\d+)\)$")
_AI_SEAT = re.compile(r"^AI (\d+)$")
_SEAT_SUFFIX = re.compile(r" \d+$")
# Commander short name (the seat name Forge gives a curated precon) to that precon's deck name.
# Used only when an old text log has no events. A person's own name never matches, so their games
# stay off the bot's totals.
_COMMANDERS = {
    "Neyali": "Rebellion Rising",
    "Pantlaza": "Veloci-Ramp-Tor",
    "Galea": "Aura of Courage",
    "Lathril": "Elven Empire",
    "Wilhelt": "Undead Unleashed",
    "Valgavoth": "Endless Punishment",
    "Zaffai": "Prismari Performance",
    "Jeleva": "Mind Seize",
    "Ms. Bumbleflower": "Peace Offering",
    "Hakbal of the Surging Soul": "Explorers of the Deep",
    "Bello": "Animated Army",
    "Hazel of the Rootbloom": "Squirreled Away",
    "Zinnia": "Family Matters",
    "Stella Lee": "Quick Draw",
    "Gonti": "Grand Larceny",
    "Olivia": "Most Wanted",
    "Yuma": "Desert Bloom",
    "The Wise Mothman": "Mutant Menace",
    "Caesar": "Hail, Caesar",
    "Dogmeat": "Scrappy Survivors",
    "Dr. Madison Li": "Science!",
    "Nelly Borca": "Blame Game",
    "Morska": "Deep Clue Sea",
    "Mirko": "Revenant Recon",
    "Clavileño": "Blood Rites",
    "Admiral Brass": "Ahoy Mateys",
    "Ellivere of the Wild Court": "Virtue and Valor",
    "Tegwyll": "Fae Dominion",
    "Sidar Jabari of Zhalfir": "Cavalry Charge",
    "Ixhel": "Corrupting Influence",
    "Urza": "Urza's Iron Alliance",
    "Mishra": "Mishra's Burnished Banner",
    'Henzie "Toolbox" Torre': "Riveteer Rampage",
    "Kamiz": "Obscura Operation",
    "Prosper": "Planar Portal",
    "Osgir": "Lorehold Legacies",
    "Breena": "Silverquill Statement",
    "Aesi": "Reap the Tides",
    "Meren of Clan Nel Toth": "Plunder the Graves",
    "Edgar Markov": "Vampiric Bloodlust",
    "Lathliss": "Reign of Dragons",
    "Strefan": "Crimson Wedding",
    "Lurrus of the Dream-Den": "Nine Lives",
    "Saheeli": "Saheeli's Workshop",
    "Atla Palani": "Atla Palani Eggs",
}


def parse_text_log(lines) -> dict[str, dict[str, dict[str, int]]]:
    """Player name to card name to damage, casts and kills. Life, games and wins are absent."""
    messages: list[tuple[str, str]] = []
    names: list[str] = []
    seen: set[str] = set()
    for line in lines or []:
        if not isinstance(line, str):
            continue
        caption, sep, message = line.strip().partition(": ")
        if not sep:
            continue
        messages.append((caption, message))
        if caption == "Turn":
            turn = _TURN.match(message)
            if turn and turn.group(2) not in seen:
                seen.add(turn.group(2))
                names.append(turn.group(2))
    if not names:
        for caption, message in messages:
            if caption != "Add To Stack":
                continue
            who, _, _rest = message.partition(" cast ")
            if who and who not in seen:
                seen.add(who)
                names.append(who)
    casters: dict[str, set[str]] = {}
    for caption, message in messages:
        if caption != "Add To Stack":
            continue
        who, rest = _speaker(message, names)
        if who is None or not rest.startswith("cast "):
            continue
        card = _cast_name(rest[len("cast "):])
        if card:
            casters.setdefault(card, set()).add(who)
    owner = {card: next(iter(players)) for card, players in casters.items() if len(players) == 1}

    totals: dict[str, dict[str, dict[str, int]]] = {}
    turn_n = 0
    last_hit: dict[int, tuple[int, str, str]] = {}
    for caption, message in messages:
        if caption == "Turn":
            turn = _TURN.match(message)
            if turn:
                turn_n = int(turn.group(1))
            continue
        if caption == "Add To Stack":
            who, rest = _speaker(message, names)
            if who is not None and rest.startswith("cast "):
                card = _cast_name(rest[len("cast "):])
                if card:
                    _bump(totals, who, card, "casts")
            continue
        if caption != "Damage" and caption != "Zone Change":
            continue
        if caption == "Damage":
            dealt = _DMG_PLAYER.match(message) or _DMG_CARD.match(message)
            if not dealt:
                continue
            source, amount, _dest = dealt.group(1), int(dealt.group(2)), dealt.group(3)
            source_name, source_id = _card(source)
            player = owner.get(source_name)
            if player is None or amount <= 0:
                continue
            _bump(totals, player, source_name, "damage", amount)
            dest_name, dest_id = _card(_dest)
            if source_id is not None and dest_id is not None and owner.get(dest_name) not in (None, player):
                last_hit[dest_id] = (turn_n, player, source_name)
            continue
        died = _DIED.match(message)
        if not died:
            continue
        _name, dest_id = _card(died.group(1))
        hit = last_hit.get(dest_id) if dest_id is not None else None
        if hit is not None and hit[0] == turn_n:
            _bump(totals, hit[1], hit[2], "kills")
    return totals


def _apply_text_log(conn: sqlite3.Connection, host_id, opponents, raw: str) -> bool:
    try:
        lines = json.loads(raw)
    except json.JSONDecodeError:
        return False
    if not isinstance(lines, list):
        return False
    by_player = parse_text_log(lines)
    if not by_player:
        return False
    try:
        seats = json.loads(opponents) if opponents else []
    except json.JSONDecodeError:
        seats = []
    people = _log_people(conn, host_id, seats, list(by_player))
    credited = False
    for player, cards in by_player.items():
        who = people.get(player)
        if not who:
            continue
        for name, stats in cards.items():
            before = credited
            _insert(conn, who, name, stats)
            credited = before or any(stats.get(key, 0) for key in KEYS)
    return credited


def _log_people(conn: sqlite3.Connection, host_id, opponents, players: list[str]) -> dict[str, str]:
    """Log name to a person id. The host is the name left once every opponent seat is accounted for.
    An opponent whose name is still a person's display name is that person. A seat named for a
    precon's commander is that deck, including an old row stored as "Neyali (go-wide aggro)" with no
    deck. A friend under their own name is not filed on the deck they happened to play."""
    by_name: dict[str, list[str]] = {}
    for row in conn.execute("SELECT id, display_name FROM users WHERE kind = 'person'"):
        by_name.setdefault(row["display_name"], []).append(str(row["id"]))
    host = str(host_id) if host_id is not None else None
    host_name = None
    if host_id is not None:
        row = conn.execute("SELECT display_name FROM users WHERE id = ?", (host_id,)).fetchone()
        host_name = row["display_name"] if row else None
    order: list[str] = []
    stored: dict[str, str | None] = {}
    for item in opponents or []:
        if isinstance(item, dict) and isinstance(item.get("name"), str):
            deck = item.get("deck")
            stored[item["name"]] = deck if isinstance(deck, str) and deck.strip() else None
            order.append(item["name"])
    used: set[str] = set()

    def take(player: str) -> str | None:
        if player in stored and player not in used:
            used.add(player)
            return stored[player]
        hits = [
            name for name in order
            if name not in used and (name.startswith(player + " (") or name.startswith(player + "("))
        ]
        if len(hits) == 1:
            used.add(hits[0])
            return stored[hits[0]]
        return None

    def credit(player: str, deck: str | None) -> str | None:
        ids = [i for i in by_name.get(player, []) if i != host]
        if len(ids) == 1:
            return ids[0]
        known = _COMMANDERS.get(_SEAT_SUFFIX.sub("", player))
        if known and (deck is None or deck == known):
            return deck_person(known)
        return None

    out: dict[str, str] = {}
    leftovers: list[str] = []
    pending_ai: list[str] = []
    matched = {player: take(player) for player in players}
    # take() returns None both for "no row" and for a row whose deck is null. Tell them apart by
    # whether the row was consumed.
    consumed = set(used)
    for player in players:
        if player not in consumed and all(
            not (name.startswith(player + " (") or name.startswith(player + "(")) for name in consumed
        ) and player not in stored:
            if _AI_SEAT.match(player):
                pending_ai.append(player)
            else:
                leftovers.append(player)
            continue
        who = credit(player, matched[player])
        if who:
            out[player] = who
    unused = [name for name in order if name not in used]
    if pending_ai and len(pending_ai) == len(unused):
        pending_ai.sort(key=lambda name: int(name.split()[1]))
        for player, name in zip(pending_ai, unused, strict=True):
            who = credit(player, stored[name])
            if who:
                out[player] = who
    else:
        leftovers.extend(pending_ai)
    if host is not None and len(leftovers) == 1:
        out[leftovers[0]] = host
    elif host is not None and host_name:
        for player in leftovers:
            if player == host_name:
                out[player] = host
    return out


def _speaker(message: str, names: list[str]) -> tuple[str | None, str]:
    for name in sorted(names, key=len, reverse=True):
        if message.startswith(name + " "):
            return name, message[len(name) + 1:]
    return None, message


def _cast_name(rest: str) -> str:
    head, sep, _target = rest.rpartition(" targeting ")
    return (head if sep else rest).strip()


def _card(text: str) -> tuple[str, int | None]:
    found = _CARD_ID.match(text.strip())
    if not found:
        return text.strip(), None
    return found.group(1), int(found.group(2))


def _bump(totals: dict[str, dict[str, dict[str, int]]], player: str, card: str, key: str, n: int = 1) -> None:
    if n <= 0 or not player or not card:
        return
    stats = totals.setdefault(player, {}).setdefault(card, {})
    stats[key] = stats.get(key, 0) + n


def _sum(old: dict[str, int] | None, new: dict[str, int]) -> dict[str, int]:
    if not old:
        return dict(new)
    merged = dict(old)
    for key, value in new.items():
        merged[key] = merged.get(key, 0) + value
    return merged


def _stats_of(counts: list[int]) -> dict[str, int]:
    return {key: counts[i] for i, key in enumerate(KEYS) if counts[i] > 0}


def _accumulate(events) -> dict[int, dict[str, list[int]]]:
    by_seat: dict[int, dict[str, list[int]]] = {}
    last_hit: dict[int, tuple[int, int, str]] = {}
    for event in events or []:
        if not isinstance(event, dict):
            continue
        kind = event.get("t")
        if kind == "deck":
            seen: set[str] = set()
            for name in event.get("cards") or []:
                if isinstance(name, str) and name not in seen:
                    seen.add(name)
                    _add(by_seat, _num(event, "seat"), name, _GAMES, 1)
        elif kind == "cast":
            _add(by_seat, _num(event, "seat"), _text(event, "card"), _CASTS, 1)
        elif kind == "damage":
            seat = _num(event, "seat")
            card = _text(event, "card")
            _add(by_seat, seat, card, _DAMAGE, _num(event, "amount"))
            target = event.get("target")
            if (
                isinstance(target, dict)
                and target.get("kind") == "card"
                and seat != _num(target, "seat")
            ):
                last_hit[_num(target, "id")] = (_num(event, "turn"), seat, card or "")
        elif kind == "life":
            _add(by_seat, _num(event, "seat"), _text(event, "card"), _LIFE, _num(event, "amount"))
        elif kind == "leave":
            if event.get("creature") is not True or _text(event, "to") not in _LEFT:
                continue
            cause = event.get("cause")
            victim = _num(event, "seat")
            if isinstance(cause, dict) and _num(cause, "seat") != victim:
                _add(by_seat, _num(cause, "seat"), _text(cause, "card"), _KILLS, 1)
            elif cause is None and event.get("to") == "graveyard":
                hit = last_hit.get(_num(event, "id"))
                if hit is not None and hit[0] == _num(event, "turn") and hit[2]:
                    _add(by_seat, hit[1], hit[2], _KILLS, 1)
        elif kind == "end":
            winner = event.get("winner")
            if isinstance(winner, bool) or not isinstance(winner, int) or not isinstance(
                event.get("battlefield"), list
            ):
                continue
            for row in event["battlefield"]:
                if not isinstance(row, dict) or _num(row, "seat") != winner:
                    continue
                seen = set()
                for name in row.get("cards") or []:
                    if isinstance(name, str) and name not in seen:
                        seen.add(name)
                        _add(by_seat, winner, name, _WINS, 1)
    return by_seat


def _add(by_seat: dict[int, dict[str, list[int]]], seat: int, card: str | None, stat: int, n: int) -> None:
    if not card or n == 0:
        return
    counts = by_seat.setdefault(seat, {}).get(card)
    if counts is None:
        counts = [0, 0, 0, 0, 0, 0]
        by_seat[seat][card] = counts
    counts[stat] += n


def _text(obj: dict, key: str) -> str | None:
    value = obj.get(key)
    return value if isinstance(value, str) and value else None


def _num(obj: dict, key: str) -> int:
    value = obj.get(key)
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return value
