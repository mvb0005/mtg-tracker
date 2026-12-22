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


def save_replay(db_path: str | Path, match_id: str, seat: int | None, data: bytes) -> Path:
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


def replay_seats(db_path: str | Path, match_id: str) -> list[int]:
    """The seats with a replay of this match: every seat when the game has one replay for all of them."""
    table = table_replay_path(db_path, match_id)
    if table is not None and table.exists():
        with gzip.open(table) as f:
            return [s["index"] for s in json.loads(f.readline()).get("seats", [])]
    return [s for s in range(8) if (p := replay_path(db_path, match_id, s)) is not None and p.exists()]


def _now() -> str:
    return datetime.now(UTC).isoformat()


def person_keys(person) -> set[str]:
    """What a seat's `person` says when this tracker person sits in it: their id, or in a game from the
    Discord Activity their Discord account's."""
    return {str(person.id)} | ({f"discord:{person.discord_id}"} if person.discord_id else set())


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


def recent(conn: sqlite3.Connection, host_id: int, limit: int = 12) -> list[dict]:
    """A person's games, newest first, without the log."""
    rows = conn.execute(
        "SELECT * FROM play_games WHERE host_id = ? ORDER BY started_at DESC, id DESC LIMIT ?",
        (host_id, limit),
    ).fetchall()
    return [_game(r) for r in rows]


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
