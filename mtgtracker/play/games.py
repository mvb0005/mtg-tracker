"""The play_games history (migration 0013): one row per match, written when the play page starts it and
completed by the game server's result, matched by match_id."""

from __future__ import annotations

import gzip
import json
import re
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from mtgtracker.play import card_stats

STATUSES = ("finished", "ended", "abandoned")


MATCH_ID = re.compile(r"[0-9a-f]{16}")
MAX_REPLAY = 64 << 20
GZIP_MAGIC = b"\x1f\x8b"


def replay_path(db_path: str | Path, match_id: str, seat: int) -> Path | None:
    """Where a seat's replay of a match lives: replays/ beside the database. None for an id that isn't one
    (it becomes part of a file name)."""
    if not MATCH_ID.fullmatch(match_id) or not 0 <= seat < 8:
        return None
    return Path(db_path).parent / "replays" / f"{match_id}-{seat}.jsonl.gz"


def table_replay_path(db_path: str | Path, match_id: str) -> Path | None:
    """Where a game's one replay lives (forge-gui-web docs/REPLAYS.md D-R6): replays/<match>.jsonl.gz."""
    if not MATCH_ID.fullmatch(match_id):
        return None
    return Path(db_path).parent / "replays" / f"{match_id}.jsonl.gz"


def has_table_replay(db_path: str | Path, match_id: str) -> bool:
    path = table_replay_path(db_path, match_id)
    return path is not None and path.exists()


def save_replay(db_path: str | Path, match_id: str, seat: int | None, data: bytes | bytearray) -> Path:
    """A seat's replay (the old per-seat files), or with seat None the game's one replay."""
    path = table_replay_path(db_path, match_id) if seat is None else replay_path(db_path, match_id, seat)
    if path is None:
        raise ValueError("Not a match id and seat")
    if not data.startswith(GZIP_MAGIC):
        raise ValueError("A replay is gzipped")
    if len(data) > MAX_REPLAY:
        raise ValueError("Replay too large")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".part")
    tmp.write_bytes(data)
    tmp.replace(path)
    return path


def is_over(conn: sqlite3.Connection, match_id: str) -> bool:
    """Whether the game has its result, or was given up on. Its replay is then final: a table sends the file
    once the match is over, and only ever those same bytes again. The two are sent apart, so either can be
    here first, and until the result is, who sat where isn't known."""
    row = conn.execute("SELECT status FROM play_games WHERE match_id = ?", (match_id,)).fetchone()
    return row is not None and row["status"] in STATUSES


def replay_seats(db_path: str | Path, match_id: str) -> list[int]:
    """The seats with a replay of this match: every seat when the game has one replay for all of them."""
    table = table_replay_path(db_path, match_id)
    if table is not None and table.exists():
        with gzip.open(table) as f:
            return [s["index"] for s in json.loads(f.readline()).get("seats", [])]
    return [s for s in range(8) if (p := replay_path(db_path, match_id, s)) is not None and p.exists()]


def has_replay(db_path: str | Path, match_id: str) -> bool:
    """Whether any replay of this match was kept, without opening one."""
    return has_table_replay(db_path, match_id) or bool(replay_seats(db_path, match_id))


def _now() -> str:
    return datetime.now(UTC).isoformat()


def person_keys(conn: sqlite3.Connection, person_id: int) -> list[str]:
    """What a seat's `person` says when this tracker person sits in it: their id, or in a game from the
    Discord Activity their linked Discord account's."""
    row = conn.execute("SELECT discord_id FROM users WHERE id = ?", (person_id,)).fetchone()
    return [str(person_id)] + ([f"discord:{row['discord_id']}"] if row and row["discord_id"] else [])


# A game someone sat down in: a seat of its result (play_games.events, card_stats.payload) is theirs. The
# instr only spares parsing the other games' events, which can be hundreds of kilobytes each.
_SAT_IN = (
    "(instr(events, ?) AND EXISTS (SELECT 1 FROM json_each(events, '$.seats') s"
    " WHERE json_extract(s.value, '$.person') = ?))"
)


def _sat_in(keys: list[str]) -> tuple[str, list[str]]:
    params = [p for key in keys for p in (f'"person":{json.dumps(key)}', key)]
    return "(" + " OR ".join([_SAT_IN] * len(keys)) + ")", params


def may_watch(conn: sqlite3.Connection, match_id: str, person_id: int) -> bool:
    """Whether this person hosted the game or sat down in it. Who sat down comes with the result, so a
    game still being played is its host's only."""
    sat_in, params = _sat_in(person_keys(conn, person_id))
    sql = f"SELECT 1 FROM play_games WHERE match_id = ? AND (host_id = ? OR {sat_in})"
    return conn.execute(sql, (match_id, person_id, *params)).fetchone() is not None


def _people(seats: list[dict]) -> dict[int, str]:
    """Seat index -> the person in it; an AI's seat (its deck's id) isn't one."""
    people = {s["index"]: s.get("person") or "" for s in seats}
    return {i: who for i, who in people.items() if who and not who.startswith("deck:")}


def _side(game: dict, people: dict[int, str], keys: list[str]) -> int:
    """Whose side of the stored row a person is: 0 for the row's own (deck_name), else their place in
    `opponents`, counted from 1 (see seen_by)."""
    mine = next((i for i, who in people.items() if who in keys), 0)
    return mine if len(people) >= 2 and 0 < mine <= len(game["opponents"]) else 0


def seen_by(conn: sqlite3.Connection, game: dict, seats: list[dict], person_id: int) -> dict:
    """The game as this person played it: their own deck, against everyone else. A lobby's game is stored
    from its first seat's side (deck_name is that seat's, opponents the other seats in order), whoever
    pressed Start. `seats` are {index, person}. A game with one person in it is stored from their side,
    wherever they sat (play from here)."""
    people = _people(seats)
    mine = _side(game, people, person_keys(conn, person_id))
    if not mine:
        return game
    row = conn.execute(
        "SELECT display_name FROM users WHERE CAST(id AS TEXT) = ?1 OR 'discord:' || discord_id = ?1",
        (people.get(0),),
    ).fetchone()
    first = {"name": row["display_name"] if row else "Someone", "deck": game["deck_name"]}
    others = [o for i, o in enumerate(game["opponents"], 1) if i != mine]
    return game | {
        "deck_id": None, "deck_name": game["opponents"][mine - 1]["deck"], "opponents": [first, *others],
    }


def own_seat(conn: sqlite3.Connection, db_path: str | Path, match_id: str, person_id: int) -> int | None:
    """The seat this person sat in. When the result didn't say (or they weren't at the table), the first
    human seat of the game's replay, None if it has none."""
    row = conn.execute(
        "SELECT json_extract(events, '$.seats') AS seats FROM play_games WHERE match_id = ?", (match_id,)
    ).fetchone()
    keys = person_keys(conn, person_id)
    people = _people(json.loads(row["seats"])) if row and row["seats"] else {}
    mine = next((i for i, who in people.items() if who in keys), None)
    if mine is not None:
        return mine
    table = table_replay_path(db_path, match_id)
    if table is not None and table.exists():
        with gzip.open(table) as f:
            seats = json.loads(f.readline()).get("seats", [])
        return next((s["index"] for s in seats if s.get("kind") == "human"), None)
    return next(iter(replay_seats(db_path, match_id)), None)


def record_start(
    conn: sqlite3.Connection,
    *,
    match_id: str,
    host_id: int,
    format: str,
    deck_id: int | None,
    deck_name: str,
    opponents: list[dict],
    ticket: str | None,
    commit: bool = True,
) -> int:
    cur = conn.execute(
        "INSERT INTO play_games (match_id, host_id, format, deck_id, deck_name, opponents, ticket, status,"
        " started_at) VALUES (?, ?, ?, ?, ?, ?, ?, 'playing', ?)",
        (match_id, host_id, format, deck_id, deck_name, json.dumps(opponents), ticket, _now()),
    )
    if commit:
        conn.commit()
    return cur.lastrowid


def record_result(conn: sqlite3.Connection, result: dict, *, commit: bool = True) -> bool:
    """Complete a playing game from the game server's result. Idempotent: a game already completed, or a
    match this tracker never started, changes nothing (False). The ticket is dropped: the seat is gone.
    Card stats are folded here, in this same transaction, and only when the update matches."""
    status = result.get("status")
    if status not in STATUSES:
        status = "abandoned"
    log = result.get("log")
    events = card_stats.payload(result)
    cur = conn.execute(
        "UPDATE play_games SET status = ?, winner = ?, turn = ?, summary = ?, ended_at = ?, log = ?,"
        " events = ?, ticket = NULL WHERE match_id = ? AND status = 'playing'",
        (
            status,
            result.get("winner"),
            result.get("turn"),
            result.get("summary"),
            result.get("endedAt") or _now(),
            json.dumps(log) if isinstance(log, list) else None,
            events,
            str(result.get("matchId", "")),
        ),
    )
    changed = cur.rowcount > 0
    if changed and events is not None:
        body = json.loads(events)
        card_stats.apply(conn, body["seats"], body["events"])
    if commit:
        conn.commit()
    return changed


def _game(row: sqlite3.Row) -> dict:
    g = dict(row)
    g["opponents"] = json.loads(g["opponents"])
    g.pop("log", None)
    g.pop("events", None)  # every card in the deck; the page doesn't show it
    return g


def recent(
    conn: sqlite3.Connection, person_id: int, limit: int = 12, running: dict[str, list[dict]] | None = None
) -> list[dict]:
    """A person's games, newest first, without the log: the ones they hosted and the ones they sat down in,
    each as they played it. `running` is the seats of the games still on, by match id."""
    sat_in, params = _sat_in(person_keys(conn, person_id))
    rows = conn.execute(
        f"SELECT * FROM play_games WHERE host_id = ? OR {sat_in} ORDER BY started_at DESC, id DESC LIMIT ?",
        (person_id, *params, limit),
    ).fetchall()
    out = []
    for r in rows:
        seats = json.loads(r["events"])["seats"] if r["events"] else (running or {}).get(r["match_id"], [])
        out.append(seen_by(conn, _game(r), seats, person_id))
    return out


def history(
    conn: sqlite3.Connection, person_id: int, *, deck_id: int | None = None, limit: int | None = 50
) -> list[dict]:
    """`recent` for the JSON API, without the seat ticket: each game also says the person's `seat` (None
    until a result says who sat where, so a game still on is told from its first seat's side) and whether
    they `won` (None when nobody did). As on the lobby page, a game that was ended or abandoned has no result:
    the winner the server names for one is left out, and so is its summary saying so. `deck_id` keeps the
    games they played with that deck. Only the first seat's deck id is stored: from any other seat, a game
    counts when its deck has that deck's name."""
    keys = person_keys(conn, person_id)
    sat_in, params = _sat_in(keys)
    deck = conn.execute("SELECT name FROM decks WHERE id = ?", (deck_id,)).fetchone()
    rows = conn.execute(
        "SELECT match_id, format, deck_id, deck_name, opponents, status, winner, turn, summary, started_at,"
        f" ended_at, json_extract(events, '$.seats') AS seats FROM play_games WHERE host_id = ? OR {sat_in}"
        " ORDER BY started_at DESC, id DESC",
        (person_id, *params),
    )
    out: list[dict] = []
    for row in rows:
        stored = dict(row)
        seats = json.loads(stored.pop("seats") or "[]")
        stored["opponents"] = json.loads(stored["opponents"])
        if stored["status"] != "finished" and stored["winner"]:
            stored |= {"winner": None, "summary": None}
        people = _people(seats)
        side = _side(stored, people, keys)
        game = seen_by(conn, stored, seats, person_id)
        if deck_id is not None and game["deck_id"] != deck_id:
            by_name = side and deck is not None and game["deck_name"] == deck["name"]
            if not by_name:
                continue
        names = [o["name"] for o in stored["opponents"]]
        winner = stored["winner"]
        winning_side = names.index(winner) + 1 if winner in names else 0
        out.append(game | {
            "seat": next((i for i, who in people.items() if who in keys), None),
            "won": winning_side == side if winner else None,
        })
        if len(out) == limit:
            break
    return out


def playing(conn: sqlite3.Connection, host_id: int | None = None) -> list[dict]:
    """Games the tracker still thinks are running (the game server's result hasn't arrived)."""
    sql = "SELECT * FROM play_games WHERE status = 'playing'"
    rows = conn.execute(
        sql + (" AND host_id = ?" if host_id is not None else "") + " ORDER BY id",
        (host_id,) if host_id is not None else (),
    ).fetchall()
    return [_game(r) for r in rows]


def get(conn: sqlite3.Connection, game_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM play_games WHERE id = ?", (game_id,)).fetchone()
    if row is None:
        return None
    g = _game(row)
    g["log"] = json.loads(row["log"]) if row["log"] else []
    return g


def import_history(
    conn: sqlite3.Connection, data: dict, *, owner_by_email, commit: bool = True
) -> tuple[int, int]:
    """The game server's old play log (play/games.json, `{version: 1, games: [...]}`), from before games
    lived here. Each game goes to the person its email names (`owner_by_email(email) -> id | None`, None
    for a game with no email or an unknown one, which is skipped). Re-importing skips games already here.
    Returns (imported, skipped)."""
    imported = skipped = 0
    for g in data.get("games", []):
        owner = owner_by_email(g.get("email"))
        match_id = f"legacy:{g.get('id')}"
        if (
            owner is None
            or conn.execute("SELECT 1 FROM play_games WHERE match_id = ?", (match_id,)).fetchone()
        ):
            skipped += 1
            continue
        status = g.get("status") if g.get("status") in STATUSES else "abandoned"
        opponents = [
            {"name": n.strip(), "deck": None}
            for n in str(g.get("opponentDeckName") or "").split(",")
            if n.strip()
        ]
        conn.execute(
            "INSERT INTO play_games (match_id, host_id, format, deck_id, deck_name, opponents, status,"
            " winner, turn, summary, started_at, ended_at, log)"
            " VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                match_id,
                owner,
                g.get("format") or "constructed",
                g.get("deckName") or "?",
                json.dumps(opponents),
                status,
                g.get("winner"),
                g.get("turn"),
                g.get("summary"),
                g.get("startedAt") or _now(),
                g.get("endedAt"),
                json.dumps(g["log"]) if isinstance(g.get("log"), list) else None,
            ),
        )
        imported += 1
    if commit:
        conn.commit()
    return imported, skipped
