"""Games and their replays over the JSON API: whose games a caller sees, from their own side of the table,
and the deck filter. The play pages' rules (test_play_shared.py), for scripts."""

import gzip
import json

import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, users
from mtgtracker.play import games, replays
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import AuthConfig
from tests.test_api import API, error, person, snapshot, system, two_users, world  # noqa: F401
from tests.test_multiuser import AUD, TEAM, _FakeJWKS
from tests.test_play_replays import FILE, HIDDEN
from tests.test_play_replays import MATCH as SHARED

SOLO, ON = "aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb"


@pytest.fixture
def played(world):  # noqa: F811
    """Three games: Owner's own, one Owner and Alex (seat 1) sat in, started by Owner, with a replay, and one
    of Owner's still on."""
    friend = world["friend"]
    conn = db.connect(world["db_path"])
    keen = world["keen"]

    def start(match, at, deck, opponents, **kw):
        games.record_start(conn, match_id=match, host_id=1, format="commander", deck_id=deck[0],
                           deck_name=deck[1], opponents=opponents, ticket="t0p-s3cret", **kw)
        conn.execute("UPDATE play_games SET started_at = ? WHERE match_id = ?", (at, match))

    def finish(match, seats, winner):
        games.record_result(conn, {
            "matchId": match, "status": "finished" if winner else "abandoned", "winner": winner, "turn": 9,
            "summary": "It ended", "endedAt": "2026-12-02T10:00:00Z", "log": ["Turn: Turn 1 (Owner)"],
            "seats": seats, "events": [{"t": "deck", "seat": 0, "cards": ["Private Tech"]}],
        })

    mine = (keen, "Keen Engineering")
    start(SOLO, "2026-12-01", mine, [{"name": "Bot", "deck": "B"}])
    finish(SOLO, [{"index": 0, "kind": "human", "person": "1"}], "Bot")
    start(SHARED, "2026-12-02", mine, [{"name": "Alex", "deck": "Alex Blue"}, {"name": "Bot", "deck": "B"}])
    finish(SHARED, [{"index": 0, "person": "1"}, {"index": 1, "person": str(friend.id)},
                    {"index": 2, "person": "deck:B"}], "Alex")
    start(ON, "2026-12-03", (None, "A Precon"), [{"name": "Bot", "deck": "B"}])
    conn.commit()
    conn.close()
    games.save_replay(world["db_path"], SHARED, None, FILE)
    return world


def _ids(client, **params):
    return [g["id"] for g in client.get(f"{API}/games", params=params).json()["games"]]


def test_a_game_as_its_host_played_it(played):
    assert _ids(person(played)) == [ON, SHARED, SOLO], "newest first"
    on, shared, solo = person(played).get(f"{API}/games").json()["games"]
    assert shared == {
        "id": SHARED, "format": "commander", "status": "finished", "started_at": "2026-12-02",
        "ended_at": "2026-12-02T10:00:00Z", "deck": {"id": played["keen"], "name": "Keen Engineering"},
        "opponents": [{"name": "Alex", "deck": "Alex Blue"}, {"name": "Bot", "deck": "B"}],
        "seat": 0, "winner": "Alex", "won": False, "table_turns": 9, "summary": "It ended",
        "replay": f"{API}/games/{SHARED}/replay",
    }
    assert (solo["won"], solo["replay"]) == (False, None)
    assert (on["status"], on["seat"], on["won"], on["deck"]["id"]) == ("playing", None, None, None)


def test_a_friend_sees_only_the_game_they_sat_in_from_their_own_side(played):
    [game] = person(played, played["friend"].id).get(f"{API}/games").json()["games"]
    assert (game["id"], game["seat"], game["won"]) == (SHARED, 1, True)
    assert game["deck"] == {"id": None, "name": "Alex Blue"}
    assert [o["name"] for o in game["opponents"]] == ["Owner", "Bot"]


def test_the_list_never_carries_a_ticket_the_log_or_the_cards(played):
    for client in (person(played), person(played, played["friend"].id)):
        text = client.get(f"{API}/games").text
        for private in ("t0p-s3cret", "Private Tech", "Turn 1", "@"):
            assert private not in text


def test_filter_by_deck_and_limit(played):
    alex = person(played, played["friend"].id)
    assert _ids(person(played), deck_id=played["keen"]) == [SHARED, SOLO]
    assert _ids(person(played), deck_id=played["keen"], limit=1) == [SHARED]
    assert _ids(person(played), deck_id=played["friend_deck"]) == [], "an opponent's deck isn't yours"
    assert _ids(alex, deck_id=played["friend_deck"]) == [SHARED], "by name: only the first seat's id is kept"
    assert _ids(alex, deck_id=played["keen"]) == []
    assert _ids(person(played), deck_id=999) == []
    assert person(played).get(f"{API}/games?limit=0").status_code == 422
    assert person(played).get(f"{API}/games?limit=201").status_code == 422


def test_a_system_actor_sees_its_principals_games_and_reading_writes_nothing(played):
    before = snapshot(played, skip=("service_credentials",))
    friend = played["friend"].id
    assert _ids(system(played)) == [ON, SHARED, SOLO]
    assert _ids(system(played, act_for=friend)) == [SHARED]
    assert system(played, act_for=friend).get(f"{API}/games/{SHARED}/replay").status_code == 200
    assert snapshot(played, skip=("service_credentials",)) == before


def test_a_replay_is_your_own_seats_view_unless_you_ask_for_another(played):
    def view(client, query=""):
        resp = client.get(f"{API}/games/{SHARED}/replay{query}")
        assert resp.headers["content-type"] == "application/gzip"
        return replays.read(resp.content)

    owner, alex = person(played), person(played, played["friend"].id)
    assert (view(owner)[0]["seat"], view(alex)[0]["seat"]) == (0, 1)
    assert view(alex)[1]["m"]["cards"][0] == HIDDEN
    assert view(alex, "?seat=0")[0]["seat"] == 0
    assert all("board" not in line for line in view(alex))
    assert error(owner.get(f"{API}/games/{SHARED}/replay?seat=5"))["code"] == "not_found"
    assert error(owner.get(f"{API}/games/{SOLO}/replay"))["code"] == "not_found", "none was kept"


def test_only_players_and_admins_get_a_replay(played):
    conn = db.connect(played["db_path"])
    sam = users.create(conn, "Sam", "sam@example.com").id
    conn.execute("UPDATE play_games SET host_id = ?, events = NULL WHERE match_id = ?",
                 (played["friend"].id, SHARED))
    conn.commit()
    conn.close()
    path = f"{API}/games/{SHARED}/replay"
    assert _ids(person(played, sam)) == []
    assert person(played, sam).get(path).status_code == 404
    assert error(person(played, sam).get(f"{API}/games/nope/replay"))["code"] == "not_found"
    assert person(played, played["friend"].id).get(path).status_code == 200
    assert _ids(person(played)) == [ON, SOLO], "an admin's list is still their own"
    got = person(played).get(path)  # an admin who wasn't in it: the first human seat
    assert replays.read(got.content)[0]["seat"] == 0


def test_an_old_per_seat_file_is_served_as_it_is(played):
    old = gzip.compress(json.dumps({"replay": 1, "seat": 0}).encode())
    games.save_replay(played["db_path"], SOLO, 0, old)
    assert person(played).get(f"{API}/games/{SOLO}/replay").content == old
    assert person(played).get(f"{API}/games").json()["games"][2]["replay"]


def test_signed_out_callers_get_nothing(played):
    auth = AuthConfig(mode="cloudflare", team_domain=TEAM, audience=AUD)
    client = TestClient(create_app(played["db_path"], auth=auth, jwks_client=_FakeJWKS(None)))
    for path in ("/games", f"/games/{SHARED}/replay"):
        resp = client.get(API + path)
        assert (resp.status_code, error(resp)["code"]) == (401, "unauthorized")


@pytest.mark.parametrize("status", ["abandoned", "ended"])
def test_a_game_that_was_not_played_out_has_no_winner(played, status):
    """The server still names a winner when it stops a game early. The lobby page shows only the status."""
    conn = db.connect(played["db_path"])
    games.record_result(conn, {
        "matchId": ON, "status": status, "winner": "Bot", "turn": 0, "summary": "Bot won on turn 0",
        "seats": [{"index": 0, "kind": "human", "person": "1"}], "events": []})
    stored = conn.execute("SELECT winner, summary FROM play_games WHERE match_id = ?", (ON,)).fetchone()
    conn.close()
    assert tuple(stored) == ("Bot", "Bot won on turn 0"), "what the server said is kept"
    game = person(played).get(f"{API}/games").json()["games"][0]
    assert (game["id"], game["status"], game["table_turns"]) == (ON, status, 0)
    assert (game["winner"], game["won"], game["summary"]) == (None, None, None)


def test_why_a_lost_game_has_no_result_is_kept(played):
    conn = db.connect(played["db_path"])
    games.record_result(conn, {"matchId": ON, "status": "abandoned", "summary": "The game server stopped"})
    conn.close()
    game = person(played).get(f"{API}/games").json()["games"][0]
    assert (game["won"], game["summary"]) == (None, "The game server stopped")
