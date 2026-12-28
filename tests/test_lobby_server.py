"""What a lobby's server side gives away and writes down: a member's deck notes stay theirs, in the web lobby
and in the Discord Activity, and a poll that changes nothing leaves nothing in the database."""

import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

import pytest

from mtgtracker import db
from mtgtracker.play import routes as play

from .test_discord import _room, _session, discord  # noqa: F401 (fixture)
from .test_multiuser import _cf_client, signer  # noqa: F401 (fixture)
from .test_play import _deck, _friend, _lobby, _new_lobby, forge  # noqa: F401 (fixture)

URL = "https://moxfield.com/decks/abc123"
FIRST, LATER = "FIRSTLINE of person {}", "LATERLINE of person {}"
# All a lobby tells one member about another's deck (play/routes.py LOBBY_DECK_KEYS).
DECK_KEYS = {
    "id", "name", "commander", "archetype", "plan", "colors",
    "img", "manaCost", "typeLine", "oracleText", "pt",
}


def _noted_deck(db_path, owner_id=1, name="Quiet Brew"):
    """A commander deck with private notes, and no hard-coded blurb to hide them."""
    conn = db.connect(db_path)
    cur = conn.execute(
        "INSERT INTO decks (name, format, commander, created_at, owner_id, notes)"
        " VALUES (?, 'Commander', 'Lathliss, Dragon Queen', '2026-11-01', ?, ?)",
        (name, owner_id, f"PLAN\n{FIRST}. More of it.\n{LATER}\n".format(owner_id, owner_id)),
    )
    conn.commit()
    conn.close()
    return cur.lastrowid


def _no_notes(res, owner_id=1):
    """The answer, which says nothing from this person's deck notes."""
    assert res.status_code == 200
    for secret in (FIRST, LATER):
        assert secret.format(owner_id) not in res.text
    return res


def test_a_lobby_keeps_everyones_deck_notes_from_the_others(client, forge, db_path):  # noqa: F811
    alex, friend, _ = _friend(db_path)
    owners, alexs = _noted_deck(db_path), _noted_deck(db_path, friend.id, "Alex's Brew")
    code = _new_lobby(client)

    shared = _no_notes(_lobby(alex, code)).json()["shared"]
    assert owners in [d["id"] for d in shared], "the owner's deck is offered, without its notes"
    _lobby(client, code, deckId=owners, opponents=[f"deck:{owners}"])
    view = _no_notes(_lobby(alex, code)).json()
    [picked] = [m["deck"] for m in view["members"] if m["id"] == "1"]
    assert set(picked) == DECK_KEYS
    assert (picked["name"], picked["commander"]) == ("Quiet Brew", "Lathliss, Dragon Queen")
    _no_notes(alex.get(f"/play/lobby/{code}"))
    _no_notes(_lobby(alex, code, deckId=owners))

    # And the other way round: an admin gets no more of a friend's deck than anyone else.
    _lobby(alex, code, deckId=alexs)
    view = _no_notes(_lobby(client, code), friend.id).json()
    [picked] = [m["deck"] for m in view["members"] if m["id"] == str(friend.id)]
    assert set(picked) == DECK_KEYS
    _no_notes(client.get(f"/play/lobby/{code}"), friend.id)

    _lobby(client, code, start=True)
    _no_notes(_lobby(alex, code))
    _no_notes(alex.get(f"/play/lobby/{_new_lobby(alex)}"))


def test_your_own_deck_list_still_says_your_plan(client, forge, db_path):  # noqa: F811
    deck = _noted_deck(db_path)
    [mine] = [d for d in _lobby(client, _new_lobby(client)).json()["decks"] if d["id"] == deck]
    assert mine["plan"] == f"{FIRST.format(1)}."


def test_a_picked_import_doesnt_carry_its_list_or_who_imported_it(client, forge, db_path):  # noqa: F811
    alex, _, _ = _friend(db_path)
    code = _new_lobby(client)
    _lobby(client, code, importUrl=URL)
    [owner] = [m for m in _lobby(alex, code).json()["members"] if m["id"] == "1"]
    assert owner["deck"]["name"] == "Moxfield Dragons"
    assert set(owner["deck"]) == DECK_KEYS


def test_an_activity_keeps_the_owners_deck_notes_too(client, discord, db_path):  # noqa: F811
    deck = _noted_deck(db_path)
    matt, alex = _session(client, discord, "111", "Matt"), _session(client, discord, "222", "Alex")
    assert deck in [d["id"] for d in _no_notes(_room(client, matt)).json()["decks"]]
    _no_notes(_room(client, matt, deckId=deck))
    _no_notes(_room(client, alex))


def _counts(db_path):
    conn = db.connect(db_path)
    tables = ("audit_log", "changelog")
    counts = tuple(conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables)
    conn.close()
    return counts


@contextmanager
def _writing(db_path):
    """Another connection in the middle of a write, holding SQLite's one write lock."""
    conn = db.connect(db_path)
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        conn.rollback()
        conn.close()


@pytest.fixture
def no_waiting(monkeypatch):
    """A connection that finds the database locked says so at once, not after sqlite3's 5 seconds."""
    connect = sqlite3.connect
    monkeypatch.setattr(db.sqlite3, "connect", lambda *a, **kw: connect(*a, **{**kw, "timeout": 0}))


def test_polls_and_picks_write_nothing(client, forge, db_path, no_waiting, caplog):  # noqa: F811
    code, deck = _new_lobby(client), _deck(db_path)["id"]
    before = _counts(db_path)
    with _writing(db_path):
        for change in ({}, {"deckId": deck}, {"opponents": ["neyali"]}, *[{}] * 5):
            assert _lobby(client, code, **change).status_code == 200
    assert "locked" not in caplog.text, "nothing even tried to write"
    assert _counts(db_path) == before


def test_an_activitys_polls_write_nothing(client, discord, db_path, no_waiting, caplog):  # noqa: F811
    matt = _session(client, discord, "111", "Matt")
    before = _counts(db_path)
    with _writing(db_path):
        for _ in range(5):
            assert _room(client, matt).status_code == 200
    assert "locked" not in caplog.text
    assert _counts(db_path) == before


def test_a_start_and_an_import_are_still_audited(client, forge, db_path):  # noqa: F811
    code = _new_lobby(client)
    _lobby(client, code, deckId=_deck(db_path)["id"], opponents=["neyali"])
    before, _ = _counts(db_path)
    _lobby(client, code, importUrl=URL)
    assert _counts(db_path)[0] == before + 1
    assert _lobby(client, code, start=True).json()["started"]
    assert _counts(db_path)[0] == before + 2
    conn = db.connect(db_path)
    row = conn.execute(
        "SELECT a.action FROM changelog c JOIN audit_log a ON a.id = c.batch_id"
        " WHERE c.tbl = 'play_games' AND c.op = 'I'"
    ).fetchone()
    conn.close()
    assert row["action"] == "play_lobby_sync", "the game's row belongs to the start's audit row"


def test_a_signed_in_poll_takes_no_write_lock(db_path, forge, signer, no_waiting):  # noqa: F811
    """As on the live site, behind Cloudflare Access: each request records when the person was last seen."""
    _friend(db_path)
    client = _cf_client(db_path, signer)
    client.headers["Cf-Access-Jwt-Assertion"] = signer("alex@example.com")
    code = "0123abcd"
    assert _lobby(client, code).status_code == 200
    with _writing(db_path):
        assert _lobby(client, code).status_code == 200


def test_a_start_clears_the_lobbys_old_error(client, forge, monkeypatch, db_path):  # noqa: F811
    code = _new_lobby(client)
    _lobby(client, code, deckId=_deck(db_path)["id"], opponents=["neyali"])
    assert "Moxfield" in _lobby(client, code, importUrl="https://example.com/bad").json()["error"]
    seen = []
    real_start = play.start_table

    def start_table(*args, **kwargs):
        seen.append(_lobby(client, code).json())  # a poll while the table comes up
        return real_start(*args, **kwargs)

    monkeypatch.setattr(play, "start_table", start_table)
    assert _lobby(client, code, start=True).json()["error"] is None
    assert [(v["starting"], v["error"]) for v in seen] == [(True, None)]


def test_polls_read_their_decks_one_at_a_time(db_path, cache_dir, monkeypatch):
    """Side by side they wait on each other for seconds (play/routes.py _DECKS_LOCK)."""
    busy, most, real = [], [], play.queries.list_decks

    def list_decks(conn, person_id):
        busy.append(1)
        most.append(len(busy))
        time.sleep(0.02)
        try:
            return real(conn, person_id)
        finally:
            busy.pop()

    def poll(_):
        conn = db.connect(db_path)
        try:
            return play.lobby_decks(conn, 1, own=True)
        finally:
            conn.close()

    monkeypatch.setattr(play.queries, "list_decks", list_decks)
    with ThreadPoolExecutor(6) as pool:
        answers = list(pool.map(poll, range(6)))
    assert answers[0]
    assert all(a == answers[0] for a in answers)
    assert (len(most), max(most)) == (6, 1)
