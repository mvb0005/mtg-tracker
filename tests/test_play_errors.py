"""Play when something is wrong: the game server down, refusing or busy, bad posts from it, replays with
nothing to play on, and the cluster's own errors. What people are told, and that no game is lost for it."""

import html
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, users
from mtgtracker.play import games, tables
from mtgtracker.play.forge import Busy, GameServer
from mtgtracker.services import ServiceError, UpstreamError
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import DEV_COOKIE, AuthConfig

from .conftest import install_transport
from .test_play import SECRET, _deck, _lobby, _new_lobby, _start, _upload, forge  # noqa: F401 (fixture)
from .test_play_replays import FILE, MATCH
from .test_play_tables import cluster  # noqa: F401 (fixture)

AUTH = {"Authorization": f"Bearer {SECRET}"}


def _down(request):
    raise httpx.ConnectError("refused", request=request)


def _game(db_path, match_id=MATCH, host_id=1, **extra):
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id=match_id, host_id=host_id, format="commander", deck_id=None,
        deck_name="Reign of Dragons", opponents=[{"name": "Bot", "deck": "B"}], ticket="t",
    )
    if extra:
        games.record_result(conn, {"matchId": match_id, **extra})
    conn.close()


def _status(db_path, match_id):
    conn = db.connect(db_path)
    row = conn.execute("SELECT status, summary FROM play_games WHERE match_id = ?", (match_id,)).fetchone()
    conn.close()
    return tuple(row)


@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (_down, "The game server isn't answering"),
        (httpx.Response(500, text="boom"), "The game server refused (500)"),
        (httpx.Response(401, json={"error": "no"}), "The game server refused (401)"),
        (httpx.Response(200, text="<html>"), "The game server sent something unreadable"),
    ],
)
def test_a_game_server_that_fails_is_an_upstream_error(monkeypatch, answer, message):
    handler = answer if callable(answer) else lambda _request: answer
    install_transport(monkeypatch, httpx.MockTransport(handler))
    with pytest.raises(UpstreamError) as err:
        GameServer("http://forge.test", SECRET).status()
    assert str(err.value) == message


def test_a_start_the_game_server_refuses(monkeypatch):
    answers = [httpx.Response(400, json={"error": "Unknown card: Blorp"}), httpx.Response(409, json={}),
               httpx.Response(418, json={})]
    install_transport(monkeypatch, httpx.MockTransport(lambda _request: answers.pop(0)))
    server = GameServer("http://forge.test", SECRET)
    with pytest.raises(ServiceError, match="Unknown card: Blorp"):
        server.start({})
    with pytest.raises(Busy, match="A game is already running"):
        server.start({})
    with pytest.raises(ServiceError, match="refused \\(418\\)"):
        server.start({})


def test_the_lobby_says_the_game_server_is_down_and_a_start_can_be_tried_again(
    client, forge, db_path, monkeypatch  # noqa: F811
):
    install_transport(monkeypatch, httpx.MockTransport(_down))
    code = _new_lobby(client)
    deck = _deck(db_path)["id"]
    view = _lobby(client, code, deckId=deck, opponents=[f"deck:{deck}"]).json()
    assert view["problem"] == "The game server isn't answering"
    assert view["roster"] == []
    assert view["decks"], "your decks don't come from the game server"
    failed = _lobby(client, code, start=True).json()
    assert (failed["error"], failed["started"], failed["starting"]) == (view["problem"], None, False)
    install_transport(monkeypatch, httpx.MockTransport(forge))
    again = _lobby(client, code, start=True).json()
    assert again["started"]["matchId"] == "m1"
    assert (again["error"], again["problem"]) == (None, None)


def test_a_game_isnt_given_up_while_its_server_doesnt_answer(client, forge, db_path, monkeypatch):  # noqa: F811
    _start(client, _deck(db_path)["id"], "neyali")
    install_transport(monkeypatch, httpx.MockTransport(_down))
    assert client.get("/play").status_code == 200
    ended = client.post("/play/end", data={"match_id": "m1"}, follow_redirects=False)
    assert "error=The+game+server+isn%27t+answering" in ended.headers["location"]
    assert _status(db_path, "m1")[0] == "playing"
    install_transport(monkeypatch, httpx.MockTransport(forge))
    assert "Back to the table" in client.get("/play").text


def test_opening_play_settles_a_game_from_the_result_its_server_kept(client, forge, db_path):  # noqa: F811
    _start(client, _deck(db_path)["id"], "neyali")
    forge.match = None
    forge.result = {"matchId": "m1", "status": "finished", "summary": "Owner won on turn 7", "turn": 7}
    page = client.get("/play").text
    assert "Owner won on turn 7" in page
    assert "Back to the table" not in page
    assert _status(db_path, "m1") == ("finished", "Owner won on turn 7")


def test_recent_games_say_how_each_ended(client, forge, db_path):  # noqa: F811
    _game(db_path, "a" * 16, status="ended", summary="Ended")
    _game(db_path, "b" * 16, status="abandoned", summary="The game server stopped without a result")
    _game(db_path, "c" * 16, status="finished")
    page = client.get("/play").text
    assert '<span class="tag">Ended</span>' in page
    assert '<span class="tag">Abandoned</span>' in page
    assert "<td>Finished</td>" in page


def test_ending_a_game_without_a_game_server(client, cache_dir, monkeypatch):
    monkeypatch.delenv("FORGE_CONTROL_URL", raising=False)
    form = {"match_id": "m1", "back": "https://evil.test/"}
    res = client.post("/play/end", data=form, follow_redirects=False)
    assert res.headers["location"].startswith("/play?error=No+game+server"), "back is only ever a lobby"


def test_who_may_end_a_game_the_tracker_doesnt_know(db_path, forge):  # noqa: F811
    """A game with no row (started elsewhere) is an admin's to end, nobody else's."""
    conn = db.connect(db_path)
    friend = users.create(conn, "Alex", "alex@example.com")
    conn.close()
    forge.match = "m7"
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    assert other.post("/play/end", data={"match_id": "m7"}, follow_redirects=False).status_code == 403
    assert forge.match == "m7"
    owner = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    res = owner.post(
        "/play/end", data={"match_id": "m7", "back": "/play/lobby/0123abcd"}, follow_redirects=False
    )
    assert res.headers["location"].startswith("/play/lobby/0123abcd?notice=The+game+is+ending")
    assert forge.match is None


def test_bad_posts_from_the_game_server_change_nothing(client, forge, db_path, monkeypatch):  # noqa: F811
    _game(db_path)
    assert client.post("/play/results", content=b"{", headers=AUTH).status_code == 400
    assert client.post("/play/results", json=["matchId"], headers=AUTH).status_code == 400
    assert client.post("/play/results", json={"status": "finished"}, headers=AUTH).status_code == 400
    assert _upload(client, f"/play/replays/{MATCH}", body=b"not gzip").status_code == 400
    monkeypatch.setattr(games, "MAX_REPLAY", 10)
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 400
    assert not (db_path.parent / "replays").exists()
    monkeypatch.delenv("FORGE_CONTROL_SECRET")
    # With no secret configured only loopback may post, and TestClient isn't.
    assert client.post("/play/results", json={"matchId": MATCH, "status": "finished"}).status_code == 401
    assert _status(db_path, MATCH)[0] == "playing"


def test_play_from_here_refusals(client, forge, db_path, monkeypatch):  # noqa: F811
    _game(db_path, status="finished")
    url = f"/play/games/{MATCH}/replay/play"
    said = lambda res: (res.status_code, res.json()["error"]["message"])  # noqa: E731
    assert said(client.post(url, content=b"[]")) == (400, "Say which turn")
    here = {"turn": 1, "seat": 0}
    assert said(client.post(url, json=here)) == (404, "That game's replay has no saved boards")
    assert client.get(f"/play/games/{MATCH}/replay").status_code == 404
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    assert said(client.post(url, json={"turn": 5, "seat": 0})) == (404, "No board saved at turn 5")
    forge.match = "m9"
    status, message = said(client.post(url, json=here))
    assert status == 409
    assert "is playing on the game server right now" in message
    monkeypatch.delenv("FORGE_CONTROL_URL")
    assert said(client.post(url, json=here)) == (503, "No game server is set up for this tracker")


@pytest.mark.usefixtures("cluster")
@pytest.mark.parametrize(
    ("answer", "message"),
    [
        (_down, "The cluster isn't answering"),
        (httpx.Response(403, json={}), "The cluster refused (403)"),
        (httpx.Response(404, json={}), "No table template: deploy the game server first"),
    ],
)
def test_the_lobby_shows_what_the_cluster_said(client, monkeypatch, answer, message):
    handler = answer if callable(answer) else lambda _request: answer
    install_transport(monkeypatch, httpx.MockTransport(handler))
    assert _lobby(client, _new_lobby(client)).json()["problem"] == message
    assert client.get("/play").status_code == 200


def test_a_table_that_doesnt_answer_keeps_its_game_and_hides_no_other(client, cluster, db_path, monkeypatch):  # noqa: F811
    deck = _deck(db_path)["id"]
    quiet = _start(client, deck, "neyali")["started"]["matchId"]
    other = _start(client, deck, "jeleva")["started"]["matchId"]

    def handler(request):
        if request.url.host.startswith(quiet):
            return httpx.Response(500)
        return cluster(request)

    install_transport(monkeypatch, httpx.MockTransport(handler))
    where = tables.from_env()
    where.sweep()
    assert [t["matchId"] for t in where.running()] == [other]
    assert {p["metadata"]["labels"]["forge/table"] for p in cluster.by_state("playing")} == {quiet, other}
    client.get("/play")
    assert _status(db_path, quiet)[0] == "playing"


def test_a_start_that_loses_the_spare_to_another_takes_the_next(client, cluster, db_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FORGE_TABLES_SPARES", "2")
    client.get("/play")
    first = cluster.by_state("spare")[0]["metadata"]["labels"]["forge/table"]
    cluster.matches[first] = {"state": "playing", "matchId": first, "seats": []}
    started = _start(client, _deck(db_path)["id"], "neyali")
    assert started["error"] is None
    assert started["started"]["matchId"] != first


def test_a_poll_that_isnt_json_is_only_a_poll(client, forge):  # noqa: F811
    code = _new_lobby(client)
    for content in (b"{", json.dumps(["start"]).encode()):
        res = client.post(f"/play/lobby/{code}", content=content)
        assert res.status_code == 200
        assert (res.json()["started"], res.json()["members"][0]["deck"]) == (None, None)


PAGE = {"Accept": "text/html,application/xhtml+xml,*/*;q=0.8"}  # what a browser sends for a page


def _is_a_page(res, status, heading):
    assert res.status_code == status
    assert res.headers["content-type"].startswith("text/html")
    assert f"<h1>{heading}</h1>" in html.unescape(res.text)
    assert '<a class="btn primary" href="/play">' in res.text


def test_a_bad_lobby_link_is_a_page_with_a_way_on(client, forge):  # noqa: F811
    _is_a_page(client.get("/play/lobby/not-a-code"), 404, "That lobby link isn't right")
    poll = _lobby(client, "not-a-code")
    assert (poll.status_code, poll.json()) == (404, {"detail": "No such lobby"}), "the poll stays JSON"


def test_a_missing_replay_is_a_page_in_the_browser_and_json_to_the_viewer(client, forge, db_path):  # noqa: F811
    _game(db_path, status="finished")
    for path in (f"{MATCH}/replay", f"{MATCH}/replay/0", f"{'f' * 16}/replay"):
        url = f"/play/games/{path}"
        _is_a_page(client.get(url, headers=PAGE), 404, "No replay here")
        assert client.get(url).json()["detail"] in ("No such game", "No replay for that game")
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    _is_a_page(client.get(f"/play/games/{MATCH}/replay/5", headers=PAGE), 404, "No replay here")
    got = client.get(f"/play/games/{MATCH}/replay/0", headers=PAGE)
    assert (got.status_code, got.headers["content-type"]) == (200, "application/gzip")


def test_ending_someone_elses_game_is_refused_with_a_page(db_path, forge):  # noqa: F811
    conn = db.connect(db_path)
    friend = users.create(conn, "Alex", "alex@example.com")
    conn.close()
    _game(db_path)
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    for match_id in (MATCH, "f" * 16):
        _is_a_page(other.post("/play/end", data={"match_id": match_id}), 403, "That isn't your game")
