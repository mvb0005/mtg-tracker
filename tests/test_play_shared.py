"""Games with friends (mtgtracker/play), from each side of the table: the way back to your own seat, the
history and the replay of everyone who sat down, and ending a game others are in."""

import json
import re

import pytest

from mtgtracker import db
from mtgtracker.discord import routes as activity
from mtgtracker.play import games, lobbies

from .test_play import _deck, _friend, _lobby, _new_lobby, _start, _upload, forge  # noqa: F401 (fixture)
from .test_play_errors import AUTH
from .test_play_replays import FILE, MATCH
from .test_play_tables import cluster  # noqa: F401 (fixture)


def _shared_game(client, alex, alex_deck, db_path, starter=None):
    """Owner sits down first, then Alex, against an AI; `starter` (Owner) presses Start. The match's id."""
    code = _new_lobby(client)
    _lobby(client, code, deckId=_deck(db_path)["id"], opponents=["neyali"])
    _lobby(alex, code, deckId=alex_deck)
    return _lobby(starter or client, code, start=True).json()["started"]["matchId"]


def _tables(page):
    """The page's running games, each a chunk of HTML."""
    section = page.split('class="play-running"')[1].split("</section>")[0]
    return section.split('<div class="play-game">')[1:]


def test_a_friend_gets_back_to_their_own_seat(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    sam, _, _ = _friend(db_path, "Sam", "sam@example.com")
    _shared_game(client, alex, alex_deck, db_path)
    [game] = _tables(alex.get("/play").text)
    assert "You and Owner are playing." in game
    assert '<a class="btn primary" href="/play/table/m1/?ticket=' + "t11" * 4 + '">Rejoin game</a>' in game
    assert "Spectate" not in game
    assert "End" not in game, "ending it is still its host's"
    [game] = _tables(sam.get("/play").text)
    assert "Owner, Alex are playing." in game
    assert ">Spectate</a>" in game
    assert "Rejoin" not in game
    assert "t1" not in game, "no seat's ticket"


def test_an_admin_in_a_friends_game_may_still_end_it(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path, starter=alex)
    [game] = _tables(client.get("/play").text)
    assert "You and Alex are playing." in game
    assert "Rejoin game" in game
    assert "End their game" in game


def test_your_own_seat_comes_before_other_games(client, cluster, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    sam, _, sam_deck = _friend(db_path, "Sam", "sam@example.com")
    other = _start(sam, sam_deck, "neyali")["started"]["matchId"]
    ours = _shared_game(client, alex, alex_deck, db_path)
    for match in cluster.matches.values():
        match["watchTicket"] = "watch"
    first, second = _tables(alex.get("/play").text)
    assert f"/play/table/{ours}/" in first
    assert "Rejoin game" in first
    assert f"/play/table/{other}/" in second
    assert "Spectate" in second
    assert "btn primary" in first
    assert "btn primary" not in second


def test_a_friend_gets_back_to_their_seat_after_a_tracker_restart(client, forge, db_path):  # noqa: F811
    """The lobbies are gone with the old process, but the game server still knows whose seat is whose."""
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path)
    lobbies.clear()
    [game] = _tables(alex.get("/play").text)
    assert '<a class="btn primary" href="/play/table/m1/?ticket=' + "t11" * 4 + '">Rejoin game</a>' in game
    assert "t10" not in game, "not Owner's"


def test_your_own_game_is_never_one_to_spectate(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path)
    lobbies.clear()
    for seat in forge.seats:
        seat.pop("ticket", None)
    [game] = _tables(alex.get("/play").text)
    assert "You and Owner are playing." in game
    assert "Spectate" not in game
    assert "Rejoin" not in game
    assert "The link to your seat isn't available." in game


def _finish(client, match_id, seats, **extra):
    """The game server's result, as it posts it: the seats say who sat in each."""
    result = {
        "matchId": match_id, "status": "finished", "summary": "Alex won on turn 9",
        "seats": seats, "events": [],
        **extra,
    }
    assert client.post("/play/results", json=result, headers=AUTH).status_code == 204


def _history(client):
    """The Recent games table's rows as (deck, against, result)."""
    page = client.get("/play").text
    if "No games yet." in page:
        return []
    rows = page.split("<tbody>")[1].split("</tbody>")[0].split("<tr>")[1:]
    return [tuple(re.sub(r"<[^>]+>", "", c).strip() for c in r.split("<td")[2:]) for r in rows]


def _cells(*rows):
    return [tuple(">" + c for c in row) for row in rows]


@pytest.mark.parametrize("alex_starts", [False, True])
def test_everyone_seated_has_the_game_in_their_history(client, forge, db_path, alex_starts):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    sam, _, _ = _friend(db_path, "Sam", "sam@example.com")
    match = _shared_game(client, alex, alex_deck, db_path, starter=alex if alex_starts else client)
    seats, forge.match = forge.seats, None
    _finish(client, match, seats)
    assert _history(client) == _cells(("Reign of Dragons", "Alex, Neyali", "Alex won on turn 9"))
    assert _history(alex) == _cells(("Alex&#39;s deck", "Owner, Neyali", "Alex won on turn 9"))
    assert _history(sam) == []


def test_a_running_shared_game_shows_your_own_deck(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path, starter=alex)
    [game] = _tables(alex.get("/play").text)
    assert "<strong>Alex&#39;s deck</strong> against Owner, Neyali" in game
    assert _history(alex) == _cells(("Alex&#39;s deck", "Owner, Neyali", "Playing"))


def test_everyone_seated_may_watch_the_replay_and_nobody_else(client, forge, db_path):  # noqa: F811
    alex, friend, _ = _friend(db_path)
    sam, _, _ = _friend(db_path, "Sam", "sam@example.com")
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="A",
        opponents=[{"name": "Alex", "deck": "B"}], ticket="t",
    )
    conn.close()
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    replay = f"/play/games/{MATCH}/replay"
    assert alex.get(replay).status_code == 404, "not while the game may still be on"
    _finish(client, MATCH, [
        {"index": 0, "kind": "human", "name": "Owner", "person": "1"},
        {"index": 1, "kind": "human", "name": "Alex", "person": str(friend.id)},
    ])
    for url in (replay, replay + "/0", replay + "/1"):
        assert [c.get(url).status_code for c in (client, alex, sam)] == [200, 200, 404], url
    assert f'href="/play/table/{MATCH}/replay/"' in alex.get("/play").text
    refused = sam.post(replay + "/play", json={"turn": 1, "seat": 0})
    assert refused.status_code == 404
    assert alex.post("/play/end", data={"match_id": MATCH}, follow_redirects=False).status_code == 403


def test_only_the_seats_say_who_sat_down(client, forge, db_path):  # noqa: F811
    """Card events, names and AI decks may hold anything; none of it lets anyone in."""
    alex, friend, _ = _friend(db_path)
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="A",
        opponents=[{"name": "Alex", "deck": "B"}], ticket=None,
    )
    conn.close()
    _finish(
        client, MATCH,
        [{"index": 0, "kind": "human", "name": "Owner", "person": "1"},
         {"index": 1, "kind": "ai", "name": "Alex", "person": f"deck:{friend.id}"}],
        events=[{"k": "note", "person": str(friend.id)}],
    )
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    assert _history(alex) == []
    assert alex.get(f"/play/games/{MATCH}/replay").status_code == 404


def test_a_game_played_on_from_a_replay_keeps_its_own_deck(client, forge, db_path):  # noqa: F811
    """Its row leaves out the person's own seat, which needn't be the first, unlike a lobby's."""
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="B, from turn 1",
        opponents=[{"name": "Ann", "deck": "A"}], ticket=None,
    )
    conn.close()
    _finish(client, MATCH, [
        {"index": 0, "kind": "ai", "name": "Ann"},
        {"index": 1, "kind": "human", "name": "Owner", "person": "1"},
    ])
    assert _history(client) == _cells(("B, from turn 1", "Ann", "Alex won on turn 9"))


def test_a_discord_players_linked_account_has_the_game(client, forge, db_path):  # noqa: F811
    alex, friend, _ = _friend(db_path)
    conn = db.connect(db_path)
    conn.execute("UPDATE users SET discord_id = '222' WHERE id = ?", (friend.id,))
    conn.commit()
    games.record_start(
        conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="A",
        opponents=[{"name": "Alex", "deck": "B"}], ticket=None,
    )
    conn.close()
    _finish(client, MATCH, [
        {"index": 0, "kind": "human", "name": "Kim", "person": "discord:111"},
        {"index": 1, "kind": "human", "name": "Alex", "person": "discord:222"},
    ])
    assert _history(alex) == _cells(("B", "Someone", "Alex won on turn 9"))
    assert _history(client) == _cells(("A", "Alex", "Alex won on turn 9")), "as recorded"


def _end_step(html):
    """The confirm step behind an End button: its words. The button that posts is inside it."""
    step = html.split('<details class="play-end">')[1].split("</details>")[0]
    assert 'action="/play/end"' in step.split("</summary>")[1]
    assert html.count('action="/play/end"') == 1
    assert re.search(r'name="back" value="/play/lobby/[0-9a-f]{8}"', step)
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", step.split("</summary>")[1])).strip()


def test_ending_a_game_asks_first_and_names_who_is_in_it(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path, starter=alex)
    [game] = _tables(alex.get("/play").text)
    assert "This ends the game for you and Owner." in _end_step(game)
    [game] = _tables(client.get("/play").text)
    assert "This ends the game for you and Alex." in _end_step(game)


def test_ending_a_game_alone_or_as_an_admin_asks_too(client, forge, db_path):  # noqa: F811
    _start(client, _deck(db_path)["id"], "neyali")
    [game] = _tables(client.get("/play").text)
    assert "This ends the game for good." in _end_step(game)
    forge.match = None
    alex, _, alex_deck = _friend(db_path)
    _start(alex, alex_deck, "neyali")
    [game] = _tables(client.get("/play").text)
    assert "This ends the game for Alex." in _end_step(game)


@pytest.mark.parametrize(("ended_in", "status"), [
    ("the tracker", "ended"), ("Discord", "ended"), ("the tracker", "finished"),
])
def test_a_result_the_server_kept_still_says_who_sat_down(client, forge, db_path, ended_in, status):  # noqa: F811
    """The post never came. What GET /match keeps has the seats beside the result, not in it."""
    alex, friend, alex_deck = _friend(db_path)
    match = _shared_game(client, alex, alex_deck, db_path)
    forge.match = None
    forge.result = {
        "matchId": match, "status": status, "summary": "Ended on turn 4", "turn": 4,
        "events": [{"t": "deck", "seat": 1, "cards": ["Sol Ring"]}],
    }
    if ended_in == "Discord":
        conn = db.connect(db_path)
        assert activity._end_match(conn, match) is None
        conn.close()
    shown = "Ended on turn 4" if status == "finished" else "Ended"
    assert _history(alex) == _cells(("Alex&#39;s deck", "Owner, Neyali", shown))
    conn = db.connect(db_path)
    seats = json.loads(conn.execute("SELECT events FROM play_games").fetchone()["events"])["seats"]
    stats = [tuple(r) for r in conn.execute("SELECT person, card_name, games FROM card_stats")]
    conn.close()
    assert [s["person"] for s in seats] == ["1", str(friend.id), "deck:Rebellion Rising"]
    counted = [(str(friend.id), "Sol Ring", 1)] if status == "finished" else []
    assert stats == counted, "and the cards count for them, when the game was played out"


def test_a_namesake_only_spectates(client, forge, db_path):  # noqa: F811
    """A seat is its person's: someone else called Owner gets no way into Owner's."""
    alex, _, alex_deck = _friend(db_path)
    namesake, _, _ = _friend(db_path, "Owner", "other@example.com")
    _shared_game(client, alex, alex_deck, db_path)
    for _ in range(2):
        [game] = _tables(namesake.get("/play").text)
        assert ">Spectate</a>" in game
        assert "Rejoin" not in game
        assert "t1" not in game, "no seat's ticket"
        lobbies.clear()  # and again after a restart
