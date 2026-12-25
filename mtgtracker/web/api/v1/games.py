"""The principal's games at the Forge table (mtgtracker/play) and their
replays, by the play pages' own rules: a game belongs to its host and to
everyone who sat down in it. Read-only, and it never asks the game server."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response

from mtgtracker.play import games
from mtgtracker.play.routes import serve_replay
from mtgtracker.web.deps import get_conn, me

router = APIRouter()


def _game_json(game: dict, has_replay: bool) -> dict:
    return {
        "id": game["match_id"], "format": game["format"], "status": game["status"],
        "started_at": game["started_at"], "ended_at": game["ended_at"],
        "deck": {"id": game["deck_id"], "name": game["deck_name"]},
        "opponents": [{"name": o["name"], "deck": o.get("deck")} for o in game["opponents"]],
        "seat": game["seat"], "winner": game["winner"], "won": game["won"], "table_turns": game["turn"],
        "summary": game["summary"],
        "replay": f"/api/v1/games/{game['match_id']}/replay" if has_replay else None,
    }


@router.get("/games")
def list_games(
    request: Request, deck_id: int | None = None, limit: int = Query(50, ge=1, le=200),
    conn: sqlite3.Connection = Depends(get_conn),
):
    """The games the principal hosted or sat down in, newest first, each as
    they played it. `?deck_id=` keeps one deck's games. Only the first seat's
    deck is stored by id: from another seat `deck.id` is null, and such a game
    matches by the deck's current name. `table_turns` counts everyone's turns.
    `seat` is null until a result says who sat where; until then a game with
    friends is told from its first seat's side. `winner` and `won` are null
    when nobody won, and for a game that is still on or was ended or abandoned
    (see `status`). `replay` is the path of its replay, or null."""
    db_path = request.app.state.db_path
    return {"games": [
        _game_json(g, games.has_replay(db_path, g["match_id"]))
        for g in games.history(conn, me(request).id, deck_id=deck_id, limit=limit)
    ]}


@router.get("/games/{match_id}/replay", response_class=Response,
            responses={200: {"content": {"application/gzip": {}}}})
def game_replay(
    match_id: str, request: Request, seat: int | None = None, conn: sqlite3.Connection = Depends(get_conn),
):
    """A game's replay as one seat saw it (`?seat=`, by default the
    principal's own): gzipped JSON lines, the per-seat format of
    forge-gui-web's PROTOCOL.md "Replays". For whoever may watch it on the
    site: its host, everyone who sat down in it, or an admin. 404 for anyone
    else, and when no replay was kept."""
    if seat is None:
        seat = games.own_seat(conn, request.app.state.db_path, match_id, me(request).id)
    return serve_replay(match_id, seat, request, conn)
