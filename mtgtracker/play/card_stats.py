"""Folds a match's stat events into card_stats (forge-gui-web PROTOCOL.md "Results", docs/CARD-STATS.md).

The game server writes the events. This is the only place they become totals, and it must stay in step
with forge.web.CardStats: tools/card-stats-fixture.json in that repo is the shared example.
"""

from __future__ import annotations

import json
import sqlite3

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


def apply(conn: sqlite3.Connection, seats, events) -> None:
    """Add one match's totals onto card_stats. The caller owns the transaction."""
    for who, cards in fold(seats, events).items():
        for name, stats in cards.items():
            values = [stats.get(key, 0) for key in KEYS]
            conn.execute(
                "INSERT INTO card_stats (person, card_name, damage, life, kills, casts, games, wins)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
                " ON CONFLICT (person, card_name) DO UPDATE SET"
                " damage = damage + excluded.damage, life = life + excluded.life,"
                " kills = kills + excluded.kills, casts = casts + excluded.casts,"
                " games = games + excluded.games, wins = wins + excluded.wins",
                (who, name, *values),
            )


def rebuild(conn: sqlite3.Connection, *, commit: bool = True) -> int:
    """Delete card_stats and fold every stored log again. Returns how many games had events."""
    conn.execute("DELETE FROM card_stats")
    folded = 0
    for row in conn.execute("SELECT events FROM play_games WHERE events IS NOT NULL"):
        body = json.loads(row["events"])
        if not isinstance(body, dict):
            continue
        apply(conn, body.get("seats") or [], body.get("events") or [])
        folded += 1
    if commit:
        conn.commit()
    return folded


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
