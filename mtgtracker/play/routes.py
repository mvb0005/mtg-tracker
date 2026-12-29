"""/play: a lobby (lobbies.py) where you and friends pick decks and AIs and start a game on a game server
(tables.py), rejoin or end it, and the games so far. /play/results and /play/replays/<match>/<seat> are
where a game server posts each match's result and each seat's replay (its shared secret, no sign-in)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response

from mtgtracker import cardinfo, db
from mtgtracker.play import card_stats, games, lobbies, replays, tables
from mtgtracker.play.forge import Busy
from mtgtracker.services import ServiceError, UpstreamError
from mtgtracker.web import queries
from mtgtracker.web.auth import LOOPBACK
from mtgtracker.web.deps import get_conn, me, redirect, render

router = APIRouter()
RESULTS_PATH = "/play/results"
REPLAYS_PATH = "/play/replays"
# A month, not a year: `immutable` keeps a browser from asking, so a fix to how replays are projected reaches
# someone who watched the game before only when this runs out.
REPLAY_FINAL = "private, max-age=2592000, immutable"


def _settle(conn: sqlite3.Connection, where: tables.OneServer | tables.Pods) -> None:
    """Games the tracker thinks are running but no game server is: take the result it kept, or call them
    abandoned (a server that stopped lost its game). A server that doesn't answer right now is left alone,
    unless it was asked to end its game and had its time (Pods.close_stuck): then its table is closed and the
    game abandoned. Asks every table first and writes after: a write holds the database's lock until the
    commit, and a table can take many seconds not to answer."""
    try:
        closed = where.close_stuck()
    except UpstreamError:
        closed = set()
    results = []
    for g in games.playing(conn):
        lost = {"matchId": g["match_id"], "status": "abandoned"}
        if g["match_id"] in closed:
            results.append(lost | {"summary": "The table stopped answering"})
            continue
        try:
            table = where.status(g["match_id"])
        except UpstreamError:
            continue
        if table and table.get("state") == "playing":
            continue
        result = (table or {}).get("result") or {}
        if result.get("matchId") == g["match_id"]:
            # a kept result has its seats beside it, not in it as a posted one does
            results.append({"seats": table.get("seats"), **result})
        else:
            results.append(lost | {"summary": "The game server stopped without a result"})
    for result in results:
        games.record_result(conn, result, commit=False)


def settle_games(db_path: str | Path, where: tables.Pods) -> None:
    """_settle for the sweeper, which has no request's connection."""
    conn = db.connect(db_path)
    try:
        _settle(conn, where)
        conn.commit()
    finally:
        conn.close()


def _who(table: dict | None) -> str:
    humans = [s["name"] for s in (table or {}).get("seats", []) if s.get("kind") == "human"]
    return ", ".join(humans) or "Someone"


def _players(table: dict, you: list[str]) -> str:
    """The people in a game as `you` (games.person_keys) would say it: "you and Alex", "Alex and Sam"."""
    seats = [s for s in table.get("seats") or [] if s.get("kind") == "human"]
    names = [s["name"] for s in seats if s.get("person") not in you]
    if len(names) < len(seats):
        names.insert(0, "you")
    return " and ".join(filter(None, [", ".join(names[:-1]), *names[-1:]]))


def _against(table: dict | None) -> str:
    ais = [s["name"] for s in (table or {}).get("seats", []) if s.get("kind") == "ai"]
    return ", ".join(ais)


DECK_BLURBS: dict[str, tuple[str, str]] = {
    "Reign of Dragons": (
        "Dragon tribal",
        "Ramps into big red dragons while Lathliss spawns a 5/5 Dragon token for every one you cast.",
    ),
    "Keen Engineering": (
        "Artifact tokens",
        "Casts cheap artifacts to flood the air with 1/1 Thopters, then sacrifices them to draw cards.",
    ),
    "Saheeli's Workshop": (
        "Artifact clone",
        "Makes hasty artifact copies of your best creatures and artifacts for explosive value turns.",
    ),
    "Heliod's Eclipse": (
        "Flash group draw",
        "Lets everyone draw extra cards, then flips Heliod to cast big X spells at instant speed for cheap.",
    ),
    "Animar, Soul of Elements": (
        "Creature engine",
        "Casts and bounces ETB creatures to grow Animar and discount big creatures down to their colored pips.",
    ),
    "Atla Palani Eggs": (
        "Egg polymorph",
        "Hatches Egg tokens into sacrifice outlets to cheat massive creatures straight from the library.",
    ),
    "Crimson Wedding": (
        "Blood & vampires",
        "Drains the table to make Blood tokens, then sacrifices two on attack to drop huge vampires in.",
    ),
    "Nine Lives": (
        "Cat aristocrats",
        "Recasts cheap cats from the graveyard every turn to fuel sacrifice drains and token lords.",
    ),
}


def deck_blurb(deck: dict, own: bool = False) -> tuple[str, str]:
    """(archetype, one-sentence plan) for a tracker deck. Notes are private: only `own`, a view nobody but
    the deck's owner gets, takes the plan from them."""
    known = DECK_BLURBS.get(deck.get("name") or "")
    if known:
        return known
    notes = (deck.get("notes") or "").strip() if own else ""
    for line in notes.splitlines():
        s = line.strip()
        if not s or s.upper() in ("PLAN", "RULES", "STATUS"):
            continue
        if s.lower().startswith("plan:"):
            s = s[5:].strip()
        first = s.split(". ")[0].rstrip(".")
        if first:
            return ("Commander", first + ".")
    return ("Commander", "Custom Commander list.")


def with_blurb(deck: dict, own: bool = False) -> dict:
    archetype, plan = deck_blurb(deck, own)
    cmd = deck.get("commander") or ""
    info = cardinfo.lookup(None, cmd, "nonfoil") if cmd else None
    face = info.faces[0] if info and info.faces else {}
    return {
        **deck,
        "archetype": archetype,
        "plan": plan,
        "img": info.image if info else None,
        "manaCost": face.get("mana_cost") or "",
        "typeLine": face.get("type_line") or (info.type_line if info else "") or "",
        "oracleText": face.get("oracle_text") or "",
        "pt": face.get("stats") or "",
    }


_IMPORTED: dict[str, dict] = {}


def _imported_file(conn: sqlite3.Connection) -> Path | None:
    row = conn.execute("PRAGMA database_list").fetchone()
    db_file = row[2] if row and len(row) > 2 else ""
    return Path(db_file).parent / "imported_decks.json" if db_file else None


def imported_decks(conn: sqlite3.Connection) -> list[dict]:
    path = _imported_file(conn)
    if not _IMPORTED and path and path.is_file():
        try:
            for item in json.loads(path.read_text()):
                if isinstance(item, dict) and item.get("id"):
                    _IMPORTED[item["id"]] = item
        except Exception:
            pass
    return list(reversed(_IMPORTED.values()))


def import_deck_url(conn: sqlite3.Connection, url: str, by: str) -> dict:
    """Imports a Commander deck from a Moxfield, Archidekt, TappedOut or MTGGoldfish URL via the game server.
    `by` is who imported it (`importer()`): the deck is listed as theirs only."""
    where = tables.from_env()
    if where is None:
        raise ServiceError("No game server is set up for this tracker")
    imported_decks(conn)
    raw = where.lobby().import_url(url)
    src = raw.get("sourceUrl") or url
    host = (urlsplit(src).hostname or "URL").removeprefix("www.")
    did = "url:" + hashlib.sha256(src.encode()).hexdigest()[:12]
    entry = {
        "id": did,
        "name": raw["name"],
        "commander": raw["commander"],
        "archetype": "Imported",
        "plan": f"Imported from {host}.",
        "colors": raw.get("colors") or "",
        "img": None,
        "manaCost": raw.get("manaCost") or "",
        "typeLine": raw.get("typeLine") or "",
        "oracleText": raw.get("oracleText") or "",
        "pt": raw.get("pt") or "",
        "list": raw["list"],
        "sourceUrl": src,
        "by": sorted({*(_IMPORTED.get(did) or {}).get("by", ()), by}),
    }
    _IMPORTED[did] = entry
    path = _imported_file(conn)
    if path:
        try:
            path.write_text(json.dumps(list(_IMPORTED.values())))
        except Exception:
            pass
    return entry


@router.get("/play")
def play_page(request: Request):
    """Play is a lobby: a new one each time, to share or to play alone against AIs."""
    query = request.url.query
    path = f"/play/lobby/{lobbies.new_code()}"
    return RedirectResponse(f"{path}?{query}" if query else path, status_code=303)


def _problem(request: Request, status: int, heading: str, text: str) -> HTMLResponse:
    """A page for someone whose link or button leads nowhere, with the way back to Play."""
    return render(request, "play_problem.html", status_code=status, heading=heading, text=text)


def _tables(request: Request, conn: sqlite3.Connection, person) -> dict:
    """The lobby page's games: running ones (a friend's you sit in, yours to rejoin or end, others' to
    spectate) and your recent ones. Settles games that ended while nobody was looking."""
    where = tables.from_env()
    running: list[dict] = []
    ending: set[str] = set()
    if where is not None:
        _settle(conn, where)  # first: what it closes isn't listed, and a failing sweep doesn't stop it
        conn.commit()
        try:
            where.sweep()
            running = where.running()
            ending = where.ending()
        except ServiceError:
            pass  # the lobby's poll says what's wrong
    keys = games.person_keys(conn, person.id)
    seats = {t.get("matchId"): t.get("seats") or [] for t in running}
    players = {t.get("matchId"): _players(t, keys) for t in running}
    # Also yours whose table doesn't answer: End is how it gets closed.
    mine = [
        games.seen_by(conn, g, seats.get(g["match_id"], []), person.id)
        | {"quiet": g["match_id"] not in seats}
        for g in (games.playing(conn, person.id) if where else [])
    ]
    my_ids = {g["match_id"] for g in mine}
    seated, others = [], []
    for t in running:
        if t.get("matchId") in my_ids:
            continue
        yours = next((s for s in t.get("seats") or [] if s.get("person") in keys), None)
        if yours:
            you = yours["person"].removeprefix("discord:")
            ticket = yours.get("ticket") or lobbies.ticket_for(t["matchId"], you)
            seated.append(dict(t, against=_against(t), ticket=ticket))
        else:
            others.append(dict(t, who=_who(t), against=_against(t)))
    capacity = where.capacity if where else 0
    return {
        "players": players,
        "seated": seated,
        "mine": mine,
        "others": others,
        "ending": ending,
        "full": len(running) >= capacity,
        "capacity": capacity,
        "can_end_any": person.is_admin,
        "table_link": where.table_link if where else None,
        "recent": [
            dict(
                g,
                replays=games.replay_seats(request.app.state.db_path, g["match_id"]),
                one_replay=games.has_table_replay(request.app.state.db_path, g["match_id"]),
            )
            for g in games.recent(conn, person.id, running=seats)
        ],
    }


@router.get("/play/stats", response_class=HTMLResponse)
def play_stats(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """This person's lifetime card totals, then each bot commander's deck on its own."""
    person = me(request)
    boards = card_stats.leaders(conn, str(person.id))
    decks = card_stats.deck_boards(conn)
    return render(
        request, "play_stats.html", active="play", leaders=boards, decks=decks,
        any_stats=any(rows for _, _, rows in boards) or bool(decks),
    )


MAX_SEATS = 4


@dataclass(frozen=True)
class Seat:
    """A human seat: who sits there (a tracker person id, or another id the game server only echoes back),
    their name at the table, the deck they play (a tracker deck id or curated precon id) and, from Discord,
    their picture."""

    name: str
    person: str
    deck_id: int | str
    avatar: str | None = None


def _load_tracker_deck(conn: sqlite3.Connection, deck_id: int, who: str) -> tuple[sqlite3.Row, str]:
    deck = conn.execute("SELECT * FROM decks WHERE id = ?", (deck_id,)).fetchone()
    if deck is None:
        raise ServiceError(f"{who} hasn't picked a deck")
    if not deck["commander"]:
        raise ServiceError(f"{deck['name']} has no commander. Pick one on its deck page.")
    detail = queries.get_deck(conn, deck_id, viewer_id=deck["owner_id"])
    return deck, queries.deck_exports(detail)["decklist"]


def _start_spec(conn: sqlite3.Connection, where: tables.OneServer | tables.Pods, spec: dict) -> dict:
    """Starts a match from `spec` (forge-gui-web PROTOCOL.md "Control API"), with this tracker as where its
    result and replay go. Raises ServiceError with a message for the people at the table."""
    try:
        _settle(conn, where)
        conn.commit()  # a start can wait a minute for a table: not with the database locked
        # Where the game server reaches this tracker in-cluster (e.g. http://mtgtracker.mtgtracker.svc.cluster.local).
        results_base = os.environ.get("PLAY_RESULTS_URL", "").strip()
        if results_base:
            base = results_base.rstrip("/")
            spec = dict(spec, resultsUrl=base + RESULTS_PATH, replayUrl=base + REPLAYS_PATH)
        return where.start(spec)
    except Busy as exc:
        conn.commit()
        if where.capacity > 1:
            raise ServiceError(
                f"All {where.capacity} tables are in use. Try again when a game ends."
            ) from exc
        try:
            who = ", ".join(_who(t) for t in where.running()) or "Someone"
        except ServiceError:
            who = "Someone"
        raise ServiceError(
            f"{who} is playing on the game server right now. It hosts one game at a time."
        ) from exc
    except ServiceError:
        conn.commit()
        raise


def _seat_spec(conn: sqlite3.Connection, seat: Seat, deck_name: str, decklist: str) -> dict:
    """A human seat whose deck we have as a list, with that person's lifetime stats for its cards."""
    spec = {
        "kind": "human",
        "name": seat.name,
        "person": seat.person,
        "deck": {"name": deck_name, "list": decklist},
        **({"avatar": seat.avatar} if seat.avatar else {}),
    }
    found = card_stats.for_deck(conn, seat.person, decklist)
    if found:
        spec["cardStats"] = found
    return spec


def _bot_spec(conn: sqlite3.Connection, spec: dict, deck_name: str) -> dict:
    """An AI seat. Its totals belong to the deck it is playing, not to anyone at the table."""
    person = card_stats.deck_person(deck_name)
    spec = {**spec, "person": person}
    found = card_stats.for_person(conn, person)
    if found:
        spec["cardStats"] = found
    return spec


def start_table(
    conn: sqlite3.Connection, host, seats: list[Seat], picked: list[str], *, return_url: str
) -> tuple[dict, dict[str, str]]:
    """Starts a Commander game: the human seats, then the AI opponents in `picked`, 2 to MAX_SEATS
    seats in all, recorded in play_games under `host` (a tracker person) with the first seat's deck. Deck
    access is the caller's to check. Returns the game server's answer and each human seat's ticket by its
    `person`. Raises ServiceError with a message for the people at the table (the play page and the Discord
    Activity both start games)."""
    if not seats:
        raise ServiceError("Nobody is sitting down")
    if not 2 <= len(seats) + len(picked) <= MAX_SEATS:
        raise ServiceError(f"A game needs 2 to {MAX_SEATS} players, AIs included")
    preloaded: dict[int, tuple[sqlite3.Row, str]] = {}
    url_decks = {d["id"]: d for d in imported_decks(conn)}
    for seat in seats:
        if isinstance(seat.deck_id, int):
            preloaded[seat.deck_id] = _load_tracker_deck(conn, seat.deck_id, seat.name)
    where = tables.from_env()
    if where is None:
        raise ServiceError("No game server is set up for this tracker")
    try:
        roster = {o["id"]: o for o in where.lobby().opponents()}
        human_specs = []
        human_meta: list[tuple[int | None, str]] = []
        for seat in seats:
            if isinstance(seat.deck_id, int):
                deck, decklist = preloaded[seat.deck_id]
                human_specs.append(_seat_spec(conn, seat, deck["name"], decklist))
                human_meta.append((deck["id"], deck["name"]))
            elif str(seat.deck_id) in url_decks:
                imp = url_decks[str(seat.deck_id)]
                human_specs.append(_seat_spec(conn, seat, imp["name"], imp["list"]))
                human_meta.append((None, imp["name"]))
            else:
                pid = str(seat.deck_id).removeprefix("precon:")
                if pid not in roster:
                    raise ServiceError(f"{seat.name} hasn't picked a deck")
                human_specs.append({
                    "kind": "human",
                    "name": seat.name,
                    "person": seat.person,
                    "opponent": pid,
                    **({"avatar": seat.avatar} if seat.avatar else {}),
                })
                human_meta.append((None, roster[pid]["deck"]))
        ai_specs = []
        ai_decks: list[str] = []
        for o in picked:
            if o.startswith("deck:") and o.removeprefix("deck:") in url_decks:
                imp = url_decks[o.removeprefix("deck:")]
                cmd = (imp["commander"] or imp["name"]).split(",")[0]
                ai_specs.append(_bot_spec(conn, {
                    "kind": "ai", "name": cmd, "deck": {"name": imp["name"], "list": imp["list"]},
                }, imp["name"]))
                ai_decks.append(imp["name"])
            elif o in url_decks:
                imp = url_decks[o]
                cmd = (imp["commander"] or imp["name"]).split(",")[0]
                ai_specs.append(_bot_spec(conn, {
                    "kind": "ai", "name": cmd, "deck": {"name": imp["name"], "list": imp["list"]},
                }, imp["name"]))
                ai_decks.append(imp["name"])
            elif o.startswith("deck:") and o.removeprefix("deck:").isdigit():
                did = int(o.removeprefix("deck:"))
                deck, decklist = preloaded.get(did) or _load_tracker_deck(conn, did, "AI")
                cmd = (deck["commander"] or deck["name"]).split(",")[0]
                ai_specs.append(_bot_spec(conn, {
                    "kind": "ai", "name": cmd, "deck": {"name": deck["name"], "list": decklist},
                }, deck["name"]))
                ai_decks.append(deck["name"])
            elif o in roster:
                ai_specs.append(_bot_spec(conn, {"kind": "ai", "opponent": o}, roster[o]["deck"]))
                ai_decks.append(roster[o]["deck"])
            else:
                raise ServiceError(f"Unknown opponent {o}")
    except ServiceError:
        conn.commit()
        raise
    spec = {"format": "commander", "seats": human_specs + ai_specs, "returnUrl": return_url}
    started = _start_spec(conn, where, spec)
    tickets = {s["person"]: s["ticket"] for s in started["seats"] if s.get("ticket") and s.get("person")}
    others = [s for s in started["seats"] if s["kind"] == "human"][1:]
    games.record_start(
        conn,
        match_id=started["matchId"],
        host_id=host.id,
        format="commander",
        deck_id=human_meta[0][0],
        deck_name=human_meta[0][1],
        opponents=[{"name": s["name"], "deck": m[1]} for s, m in zip(others, human_meta[1:], strict=True)]
        + [
            {"name": s["name"], "deck": dname}
            for s, dname in zip([s for s in started["seats"] if s["kind"] == "ai"], ai_decks, strict=True)
        ],
        ticket=tickets.get(str(host.id)),
    )
    started["deckName"] = human_meta[0][1]
    return started, tickets


ROSTER_SECONDS = 60.0
_roster: tuple[float, list[dict]] = (0.0, [])
ROSTER_KEYS = (
    "id", "commander", "archetype", "plan", "deck", "colors",
    "manaCost", "typeLine", "oracleText", "pt", "img",
)


def opponents() -> list[dict]:
    """The curated AI opponents, asked of a game server at most once a ROSTER_SECONDS (not on every poll)."""
    global _roster
    fetched, roster = _roster
    if time.time() - fetched > ROSTER_SECONDS or not roster:
        where = tables.from_env()
        if where is None:
            raise ServiceError("No game server is set up for this tracker")
        roster = [{k: o.get(k) for k in ROSTER_KEYS} for o in where.lobby().opponents()]
        _roster = (time.time(), roster)
    return roster


def roster_deck(o: dict) -> dict:
    """A curated AI opponent's deck, as a player who picks it plays it."""
    rest = {k: o.get(k) for k in ROSTER_KEYS if k not in ("id", "deck")}
    return {"id": o["id"], "name": o.get("deck"), **rest}


LOBBY_DECK_KEYS = (
    "id", "name", "commander", "archetype", "plan", "colors",
    "img", "manaCost", "typeLine", "oracleText", "pt",
)


# One poll at a time reads its decks: a few dozen ms of work that keeps letting go of Python's interpreter
# lock and then waits for whoever else is busy to give it back. With 1,000 cards in decks, 14 polls took 3.7 s
# side by side and 0.6 s in turn. Nothing under it waits for a network.
_DECKS_LOCK = threading.Lock()


def _tracker_decks(conn: sqlite3.Connection, person_id: int, own: bool = False) -> list[dict]:
    with _DECKS_LOCK:
        rows = queries.list_decks(conn, person_id)
    out = []
    for d in rows:
        if d["commander"]:
            enriched = with_blurb(d, own)
            colors = "".join(d.get("identity") or ())
            out.append({k: enriched.get(k) for k in LOBBY_DECK_KEYS} | {"colors": colors})
    return out


def importer(person_id: int | None = None, discord_id: str | None = None) -> str:
    """Who an import is listed for: a tracker person, or a Discord member without one."""
    return f"person:{person_id}" if person_id is not None else f"discord:{discord_id}"


def lobby_decks(
    conn: sqlite3.Connection, person_id: int, by: str | None = None, own: bool = False
) -> list[dict]:
    """The decks a lobby offers: the ones `by` imported (the person's own by default), then this person's
    with a commander. Others' imports stay playable by id (a lobby member's pick) but aren't listed. `own`:
    the list is for this person alone (see deck_blurb)."""
    by = by or importer(person_id)
    out = [{k: imp.get(k) for k in LOBBY_DECK_KEYS} for imp in imported_decks(conn) if by in imp.get("by", ())]
    return out + _tracker_decks(conn, person_id, own)


def shared_decks(conn: sqlite3.Connection, person_id: int) -> tuple[list[dict], str | None]:
    """The tracker owner's commander decks, which anyone in a web lobby may play, and whose they are. The
    owner's own lobby already lists them as theirs."""
    from mtgtracker.discord.auth import deck_owner

    owner = deck_owner(conn)
    if owner is None or owner.id == person_id:
        return [], None
    return _tracker_decks(conn, owner.id), owner.display_name


def _picked_deck(conn: sqlite3.Connection, deck_id: int | str | None, roster: list[dict]) -> dict | None:
    """A web lobby member's deck: each picks from their own decks, so look it up wherever it is. Everyone in
    the lobby gets it, so only LOBBY_DECK_KEYS."""
    if deck_id is None:
        return None
    if isinstance(deck_id, int) or (isinstance(deck_id, str) and str(deck_id).isdigit()):
        row = conn.execute("SELECT id, name, commander FROM decks WHERE id = ?", (int(deck_id),)).fetchone()
        if row is None:
            return None
        deck = with_blurb(dict(row))
        return {k: deck.get(k) for k in LOBBY_DECK_KEYS}
    for imp in imported_decks(conn):
        if imp["id"] == deck_id:
            return {k: imp.get(k) for k in LOBBY_DECK_KEYS}
    for o in roster:
        if o["id"] == deck_id:
            return roster_deck(o)
    return None


def lobby_import(conn: sqlite3.Connection, body: dict, by: str) -> tuple[int | str | None, str | None]:
    """A poll's {importUrl}: the imported deck's id, or why it couldn't be imported."""
    url = body.get("importUrl")
    if not isinstance(url, str) or not url.strip():
        return None, None
    try:
        return import_deck_url(conn, url.strip(), by)["id"], None
    except ServiceError as exc:
        return None, str(exc)


def lobby_view(
    lobby: lobbies.Lobby,
    you: str,
    deck_of,
    decks: list[dict],
    roster: list[dict],
    problem: str | None,
    shown=lambda m: not m.in_game,
) -> dict:
    """What a lobby page polls. The web lobby and the Discord Activity's draw it with the same script
    (discord/static/lobby.js), so both send this shape; each adds its own keys."""
    started = lobby.started
    return {
        "you": you,
        "members": [
            {"id": m.id, "name": m.name, "avatar": m.avatar, "guest": m.guest, "deck": deck_of(m.deck_id)}
            for m in sorted(lobby.members.values(), key=lambda m: m.joined)
            if shown(m)
        ],
        "opponents": lobby.opponents,
        "maxSeats": MAX_SEATS,
        "decks": decks,
        "roster": roster,
        "starting": lobby.starting,
        "started": (
            {"matchId": started["matchId"], "ticket": started["tickets"].get(you)} if started else None
        ),
        "error": lobby.error,
        "problem": problem,
    }


def start_lobby(
    conn: sqlite3.Connection,
    lobby: lobbies.Lobby,
    host,
    seated: list[lobbies.Member],
    picked: list[str],
    return_url: str,
    person=lambda m: m.id,
) -> None:
    """Starts a lobby's game: a seat per member with a deck, then its AIs, recorded under `host`. `person`
    is who a member is to the game server."""
    error, started = None, None
    try:
        if host is None:
            raise ServiceError("This tracker has no owner to play decks from")
        if not seated:
            raise ServiceError("Pick a deck first")
        seats = [Seat(m.name, person(m), m.deck_id, m.avatar) for m in seated]
        answer, tickets = start_table(conn, host, seats, picked, return_url=return_url)
        started = {"matchId": answer["matchId"], "tickets": {m.id: tickets.get(person(m)) for m in seated}}
    except ServiceError as exc:
        error = str(exc)
    lobbies.finish_start(lobby, seated, started, error)


@router.post("/play/lobby")
def play_lobby_create(request: Request):
    """A new shareable lobby. Friends open the link while signed in."""
    me(request)
    return RedirectResponse(f"/play/lobby/{lobbies.new_code()}", status_code=303)


@router.get("/play/lobby/{code}", response_class=HTMLResponse)
def play_lobby_page(
    code: str,
    request: Request,
    notice: str = "",
    error: str = "",
    ended: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    if not lobbies.valid_code(code):
        text = "Part of it may be missing. Ask your friend to copy it again, or open a lobby of your own."
        return _problem(request, 404, "That lobby link isn't right", text)
    person = me(request)
    shown = _tables(request, conn, person)
    if ended:  # the game End was pressed for: the notice in the address outlives the ending
        game = conn.execute("SELECT status FROM play_games WHERE match_id = ?", (ended,)).fetchone()
        if game is not None and game["status"] != "playing":
            notice = "The game is over."
    return render(
        request,
        "lobby.html",
        active="play",
        code=code,
        notice=notice,
        error=error,
        **shown,
    )


@router.post("/play/lobby/{code}")
async def play_lobby_sync(code: str, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Poll and act on a web lobby: pick a deck, set AIs, import a URL, start."""
    if not lobbies.valid_code(code):
        raise HTTPException(status_code=404, detail="No such lobby")
    person = me(request)
    try:
        body = await request.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    # Polls, picks and AIs change only the lobby, in memory. An audit row for each (every open tab polls
    # each 1.5 s) would bury everything else a person did.
    request.state.no_audit = not (body.get("start") or body.get("importUrl"))
    # The rest blocks (a deck import, the opponent roster, starting a table can take many seconds while a
    # game server pod comes up), so it runs in a worker thread: on the event loop it would stall every
    # request, including this lobby's own polls, which then can't show "Starting…".
    return await run_in_threadpool(_lobby_sync, conn, code, person, body)


def _lobby_sync(conn: sqlite3.Connection, code: str, person, body: dict) -> dict:
    you = str(person.id)
    imported = lobby_import(conn, body, importer(person.id))
    decks = lobby_decks(conn, person.id, own=True)
    shared, shared_by = shared_decks(conn, person.id)
    try:
        roster, problem = opponents(), None
    except ServiceError as exc:
        roster, problem = [], str(exc)
    with lobbies.LOCK:
        lobby = lobbies.touch(code, you, person.display_name)
        start = lobbies.apply(conn, lobby, you, body, decks + shared, roster, MAX_SEATS, imported)
    if start:
        start_lobby(conn, lobby, person, *start, return_url=f"/play/lobby/{code}")
    with lobbies.LOCK:
        view = lobby_view(
            lobby, you, lambda deck_id: _picked_deck(conn, deck_id, roster), decks, roster, problem
        )
    view["code"] = code
    view["shared"] = shared
    view["sharedBy"] = shared_by
    where = tables.from_env()
    if view["started"] and view["started"]["ticket"] and where:
        view["started"]["tableUrl"] = where.table_link(view["started"]["matchId"], view["started"]["ticket"])
    return view


def _end(conn: sqlite3.Connection, where: tables.OneServer | tables.Pods, match_id: str) -> bool:
    ended = where.end(match_id)
    if not ended:
        _settle(conn, where)
        conn.commit()
    return ended


@router.post("/play/end")
async def play_end(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """End a running game: your own, or anyone's for an admin."""
    person = me(request)
    form = await request.form()
    back = str(form.get("back", ""))
    if not (back.startswith("/play/lobby/") and lobbies.valid_code(back.removeprefix("/play/lobby/"))):
        back = "/play"
    where = tables.from_env()
    if where is None:
        return redirect(back, error="No game server is set up for this tracker")
    match_id = str(form.get("match_id", ""))
    game = conn.execute("SELECT host_id, status FROM play_games WHERE match_id = ?", (match_id,)).fetchone()
    if not person.is_admin and (game is None or game["host_id"] != person.id):
        text = "Only whoever started a game can end it."
        return _problem(request, 403, "That isn't your game", text)
    try:
        # In a worker thread: a table that doesn't answer takes many seconds not to.
        ended = await run_in_threadpool(_end, conn, where, match_id)
    except ServiceError as exc:
        return redirect(back, error=str(exc))
    request.state.audit_notice = "Ended a game"
    lobbies.clear_match(match_id)
    if not ended:
        return redirect(back, notice="That game had already ended.")
    return redirect(back, notice="The game is ending.", ended=match_id)


def _not_the_game_server(request: Request) -> JSONResponse | None:
    """None when the caller has the shared control secret (or, with no secret configured, is loopback: local
    development), else the 401 to send. These routes are outside the sign-in middleware: the game server
    is not a person."""
    secret = tables.control_secret()
    sent = request.headers.get("authorization", "").encode()
    if secret:
        if not hmac.compare_digest(sent, f"Bearer {secret}".encode()):
            return JSONResponse(
                {"error": {"code": "unauthorized", "message": "Wrong secret"}}, status_code=401
            )
    elif not (request.client and request.client.host in LOOPBACK):
        return JSONResponse(
            {"error": {"code": "unauthorized", "message": "No secret configured"}}, status_code=401
        )
    return None


@router.post(RESULTS_PATH)
async def play_results(request: Request):
    """The game server's result for a match (forge-gui-web PROTOCOL.md "Results")."""
    refused = _not_the_game_server(request)
    if refused:
        return refused
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": {"code": "bad_request", "message": "Not JSON"}}, status_code=400)
    if not isinstance(body, dict) or not body.get("matchId"):
        return JSONResponse({"error": {"code": "bad_request", "message": "No matchId"}}, status_code=400)
    conn = db.connect(request.app.state.db_path, check_same_thread=False)
    try:
        games.record_result(conn, body)
    finally:
        conn.close()
    return Response(status_code=204)


async def _replay_body(request: Request) -> bytearray:
    """An uploaded replay. One over MAX_REPLAY raises ValueError and is never held in memory: the pod has
    256 MB. It is still read to its end, since a server that answers and hangs up mid-upload can look like a
    broken connection to the table, which then sends it all again."""
    too_large = int(request.headers.get("content-length") or 0) > games.MAX_REPLAY
    body = bytearray()
    async for chunk in request.stream():
        too_large = too_large or len(body) + len(chunk) > games.MAX_REPLAY
        if too_large:
            body = bytearray()
        else:
            body += chunk
    if too_large:
        raise ValueError("Replay too large")
    return body


@router.post(REPLAYS_PATH + "/{match_id}/{seat}")
async def play_replay_upload(match_id: str, seat: int, request: Request):
    """One seat's replay of a match (forge-gui-web PROTOCOL.md "Replays"), gzipped JSON lines, kept as a
    file beside the database. A second upload of the same seat replaces the first."""
    refused = _not_the_game_server(request)
    if refused:
        return refused
    try:
        games.save_replay(request.app.state.db_path, match_id, seat, await _replay_body(request))
    except ValueError as exc:
        return JSONResponse({"error": {"code": "bad_request", "message": str(exc)}}, status_code=400)
    return Response(status_code=204)


@router.post(REPLAYS_PATH + "/{match_id}")
async def play_table_replay_upload(match_id: str, request: Request):
    """A game's one replay (forge-gui-web docs/REPLAYS.md D-R6): every seat's view in one file, projected
    for a perspective when served. A second upload replaces the first."""
    refused = _not_the_game_server(request)
    if refused:
        return refused
    try:
        games.save_replay(request.app.state.db_path, match_id, None, await _replay_body(request))
    except ValueError as exc:
        return JSONResponse({"error": {"code": "bad_request", "message": str(exc)}}, status_code=400)
    return Response(status_code=204)


def _may_watch(match_id: str, request: Request, conn: sqlite3.Connection) -> None:
    """The game's host, everyone who sat down in it, or an admin (docs/REPLAYS.md Q-R2, Q-R9: any
    perspective)."""
    person = me(request)
    known = conn.execute("SELECT 1 FROM play_games WHERE match_id = ?", (match_id,)).fetchone()
    if known is None or not (person.is_admin or games.may_watch(conn, match_id, person.id)):
        raise _no_replay("No such game")


def _replay_or_page(match_id: str, seat: int | None, request: Request, conn: sqlite3.Connection) -> Response:
    """The replay. When there is none to show, a page for a browser that came by a link; the replay page
    itself fetches this, and gets JSON."""
    try:
        return serve_replay(match_id, seat, request, conn)
    except HTTPException as exc:
        if exc.status_code != 404 or "text/html" not in request.headers.get("accept", ""):
            raise
        text = "That game has no replay, or it isn't one you played in."
        page = _problem(request, 404, "No replay here", text)
        page.headers["Cache-Control"] = "no-store"  # it may still be on its way
        return page


@router.get("/play/games/{match_id}/replay")
def play_replay_first(match_id: str, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """What the replay page (/play/table/<id>/replay/) shows without ?seat: everyone's view of a game with one
    replay, or the first seat's file of an older game."""
    return _replay_or_page(match_id, None, request, conn)


@router.get("/play/games/{match_id}/replay/{seat}")
def play_replay_download(
    match_id: str, seat: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)
):
    """A seat's view of the game, as a per-seat replay file."""
    return _replay_or_page(match_id, seat, request, conn)


def serve_replay(
    match_id: str, seat: int | None, request: Request, conn: sqlite3.Connection
) -> Response:
    """One perspective of a game's replay, for whoever may watch it (404 for anyone else). Once the game is
    over it never changes, and a browser may keep it; before that, and for a 404, it may not."""
    _may_watch(match_id, request, conn)
    final = games.is_over(conn, match_id)
    path = games.table_replay_path(request.app.state.db_path, match_id)
    table = path is not None and path.exists()
    if not table:
        if seat is None:  # the first seat whose file is here, which another's can still become
            final = False
            seat = next(iter(games.replay_seats(request.app.state.db_path, match_id)), 0)
        path = games.replay_path(request.app.state.db_path, match_id, seat)
        if path is None or not path.exists():
            raise _no_replay("No replay for that game")
    headers = {"Cache-Control": "no-store"}
    if final:
        # from the stored file, so a 304 opens nothing: projecting a long game takes much of the pod's memory
        stat = path.stat()
        view = f"{'all' if seat is None else seat}-{replays.PROJECTION}"
        headers = {"Cache-Control": REPLAY_FINAL, "Vary": "X-Act-For",  # whose own seat it is, on the API
                   "ETag": f'"{match_id}-{view}-{stat.st_size:x}-{stat.st_mtime_ns:x}"'}
        if _has_it(request, headers["ETag"]):
            return Response(status_code=304, headers=headers)
    if table:
        return _projected(path, match_id, seat, headers)
    return FileResponse(
        path, media_type="application/gzip", filename=f"forge-replay-{match_id}-seat{seat}.jsonl.gz",
        headers=headers,
    )


def _no_replay(detail: str) -> HTTPException:
    return HTTPException(status_code=404, detail=detail, headers={"Cache-Control": "no-store"})


def _has_it(request: Request, etag: str) -> bool:
    """If-None-Match: `*`, or a list of tags, any of which a proxy may have marked weak."""
    tags = [tag.strip().removeprefix("W/") for tag in request.headers.get("if-none-match", "").split(",")]
    return "*" in tags or etag in tags


def _refused(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": {"message": message}}, status_code=status)


@router.post("/play/games/{match_id}/replay/play")
async def play_from_here(match_id: str, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Play from here (forge-gui-web docs/REPLAYS.md D-R8): a new game on the board the game's replay saved at
    a turn's first main phase. JSON {turn, seat}: the person takes that seat (the first human seat for
    everyone's view) and AIs the others (Q-R10). Answers {url}, the new table."""
    person = me(request)
    _may_watch(match_id, request, conn)
    try:
        body = await request.json()
        turn, seat = body.get("turn"), body.get("seat")
    except (ValueError, AttributeError):
        return _refused(400, "Say which turn")
    path = games.table_replay_path(request.app.state.db_path, match_id)
    if path is None or not path.exists():
        return _refused(404, "That game's replay has no saved boards")
    lines = replays.read(path.read_bytes())
    board = next((b for b in replays.boards(lines) if b["turn"] == turn), None)
    if board is None:
        return _refused(404, f"No board saved at turn {turn}")
    names = board["players"]  # in the board's order, which a new game keeps
    header_seats = lines[0].get("seats") or []
    by_name = {s["name"]: s for s in header_seats}
    watched = next((s["name"] for s in header_seats if s["index"] == seat), None)
    if watched is None:  # everyone's view: the first human seat
        watched = next((s["name"] for s in header_seats if s.get("kind") == "human"), names[0])
    seat = names.index(watched) if watched in names else 0
    others = names[:seat] + names[seat + 1 :]
    mine = person.display_name if person.display_name not in others else names[seat]
    seats = [
        {"kind": "human", "name": mine, "person": str(person.id)} if i == seat else {"kind": "ai", "name": n}
        for i, n in enumerate(names)
    ]
    where = tables.from_env()
    if where is None:
        return _refused(503, "No game server is set up for this tracker")
    try:
        spec = {"stateText": board["state"], "seats": seats, "returnUrl": "/play"}
        started = _start_spec(conn, where, spec)
    except ServiceError as exc:
        return _refused(409, str(exc))
    ticket = next(s["ticket"] for s in started["seats"] if s.get("person") == str(person.id))
    deck = (by_name.get(names[seat]) or {}).get("deck") or "A saved board"
    games.record_start(
        conn,
        match_id=started["matchId"],
        host_id=person.id,
        format=lines[0].get("format") or "commander",
        deck_id=None,
        deck_name=f"{deck}, from turn {turn}",
        opponents=[
            {"name": s["name"], "deck": (by_name.get(names[i]) or {}).get("deck")}
            for i, s in enumerate(started["seats"])
            if i != seat
        ],
        ticket=ticket,
    )
    request.state.audit_notice = f"Played on from turn {turn} of game {match_id}"
    return {"url": where.table_link(started["matchId"], ticket)}


def _projected(path: Path, match_id: str, seat: int | None, headers: dict[str, str]) -> Response:
    try:
        body = replays.write(replays.project(replays.read(path.read_bytes()), seat))
    except ValueError:
        raise _no_replay("No such seat in that game") from None
    name = f"forge-replay-{match_id}-{'everyone' if seat is None else f'seat{seat}'}.jsonl.gz"
    disposition = f'attachment; filename="{name}"'
    headers = headers | {"Content-Disposition": disposition}
    return Response(body, media_type="application/gzip", headers=headers)
