"""A game's one replay (forge-gui-web docs/REPLAYS.md D-R6, D-R7): kept as uploaded, served as one
perspective."""

import contextlib
import gzip
import json
import os

import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, users
from mtgtracker.play import games, replays
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import DEV_COOKIE, AuthConfig, NotSignedIn, resolve, vary_on
from tests.test_play import _upload, forge  # noqa: F401  (a fixture)

MATCH = "0123456789abcdef"
HIDDEN = {"id": 10, "zone": "hand", "hidden": True, "name": ""}
LINES = [
    {
        "replay": 2,
        "matchId": MATCH,
        "version": 2,
        "caps": [],
        "format": "commander",
        "startedAt": "x",
        "seats": [
            {"index": 0, "kind": "human", "name": "Ann", "deck": "A"},
            {"index": 1, "kind": "ai", "name": "Bot", "deck": "B"},
        ],
    },
    {
        "ms": 1,
        "m": {
            "t": "state",
            "seq": 1,
            "full": True,
            "game": {"turn": 1, "localPlayerIds": []},
            "players": [{"id": 7, "name": "Ann"}, {"id": 8, "name": "Bot"}],
            "cards": [
                {"id": 10, "zone": "hand", "hidden": False, "name": "Forest", "as": {"1": HIDDEN}},
                {"id": 11, "zone": "battlefield", "hidden": False, "name": "Island"},
            ],
        },
    },
    {"ms": 2, "s": 0, "m": {"t": "prompt", "message": "Your move"}},
    {"ms": 3, "board": {"turn": 1, "seq": 1, "players": ["Ann", "Bot"], "state": "turn=1"}},
    {"ms": 4, "m": {"t": "gameOver", "winner": "Ann"}},
    {"ms": 4, "s": 0, "m": {"t": "gameOver", "winner": "Ann"}},
    {
        "ms": 5,
        "snapshot": True,
        "result": {"status": "finished"},
        "m": {
            "t": "state",
            "seq": 2,
            "full": True,
            "game": {"turn": 1, "localPlayerIds": []},
            "cards": [{"id": 10, "zone": "hand", "name": "Forest", "as": {"1": HIDDEN}}],
        },
    },
]
FILE = gzip.compress("".join(json.dumps(x) + "\n" for x in LINES).encode())


def test_a_seat_sees_its_own_versions_and_messages():
    ann = replays.project(LINES, 0)
    assert (ann[0]["replay"], ann[0]["seat"], ann[0]["who"], ann[0]["perspectives"]) == (1, 0, "Ann", True)
    assert ann[1]["m"]["game"]["localPlayerIds"] == [7]
    assert ann[1]["m"]["cards"][0] == {"id": 10, "zone": "hand", "hidden": False, "name": "Forest"}
    assert [x["m"]["t"] for x in ann[1:-1]] == ["state", "prompt", "gameOver"]
    bot = replays.project(LINES, 1)
    assert bot[1]["m"]["game"]["localPlayerIds"] == [8]
    assert bot[1]["m"]["cards"][0] == HIDDEN
    assert bot[-1]["m"]["cards"][0] == HIDDEN
    assert [x["m"]["t"] for x in bot[1:-1]] == ["state", "gameOver"]


def test_everyone_sees_every_card_and_no_seats_messages_and_boards_never_leave():
    every = replays.project(LINES, None)
    assert (every[0]["seat"], every[0]["who"]) == (-1, "Everyone")
    assert every[1]["m"]["game"]["localPlayerIds"] == []
    assert all("as" not in c for c in every[1]["m"]["cards"])
    assert [x["m"]["t"] for x in every[1:-1]] == ["state", "gameOver"]
    assert all("board" not in x for p in (0, 1, None) for x in replays.project(LINES, p))
    assert replays.boards(LINES)[0]["players"] == ["Ann", "Bot"]
    assert every[0]["boards"] == [1]


@pytest.mark.usefixtures("forge")
def test_the_one_replay_is_kept_and_served_per_perspective(client, db_path):
    conn = db.connect(db_path)
    games.record_start(
        conn,
        match_id=MATCH,
        host_id=1,
        format="commander",
        deck_id=None,
        deck_name="A",
        opponents=[{"name": "Bot", "deck": "B"}],
        ticket=None,
    )
    conn.close()
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    assert (db_path.parent / "replays" / f"{MATCH}.jsonl.gz").read_bytes() == FILE
    page = client.get("/play")
    assert f'href="/play/table/{MATCH}/replay/"' in page.text
    every = replays.read(client.get(f"/play/games/{MATCH}/replay").content)
    assert every[0]["who"] == "Everyone"
    bot = replays.read(client.get(f"/play/games/{MATCH}/replay/1").content)
    assert bot[1]["m"]["cards"][0] == HIDDEN
    assert client.get(f"/play/games/{MATCH}/replay/5").status_code == 404
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE, secret="wrong").status_code == 401


@pytest.mark.usefixtures("forge")
def test_play_from_here_starts_a_game_on_a_saved_board(client, db_path, forge):  # noqa: F811
    conn = db.connect(db_path)
    games.record_start(
        conn,
        match_id=MATCH,
        host_id=1,
        format="commander",
        deck_id=None,
        deck_name="A",
        opponents=[{"name": "Bot", "deck": "B"}],
        ticket=None,
    )
    conn.close()
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    assert client.post(f"/play/games/{MATCH}/replay/play", json={"turn": 2, "seat": 0}).status_code == 404
    res = client.post(f"/play/games/{MATCH}/replay/play", json={"turn": 1, "seat": 1})
    assert res.status_code == 200, res.text
    assert res.json()["url"] == "/play/table/m1/?ticket=" + "t11" * 4
    spec = forge.specs[-1]
    assert spec["stateText"] == "turn=1"
    assert [s["kind"] for s in spec["seats"]] == ["ai", "human"]
    assert spec["seats"][0]["name"] == "Ann"
    assert spec["seats"][1]["person"] == "1"
    assert spec["replayUrl"] == "http://tracker.test/play/replays"
    conn = db.connect(db_path)
    sql = "SELECT deck_name, opponents, host_id FROM play_games WHERE match_id = 'm1'"
    row = conn.execute(sql).fetchone()
    conn.close()
    assert (row["deck_name"], row["host_id"]) == ("B, from turn 1", 1)
    assert json.loads(row["opponents"]) == [{"name": "Ann", "deck": "A"}]
    # everyone's view: the first human seat
    forge.match = None
    client.post(f"/play/games/{MATCH}/replay/play", json={"turn": 1, "seat": -1})
    assert [s["kind"] for s in forge.specs[-1]["seats"]] == ["human", "ai"]


# --- what a browser may keep ------------------------------------------------------

FINAL = "private, max-age=2592000, immutable"


def _started(db_path):
    conn = db.connect(db_path)
    games.record_start(conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="A",
                       opponents=[{"name": "Bot", "deck": "B"}], ticket=None)
    conn.close()


def _over(db_path, status="finished"):
    conn = db.connect(db_path)
    games.record_result(conn, {"matchId": MATCH, "status": status, "winner": "Ann", "turn": 1, "events": [],
                               "seats": [{"index": 0, "person": "1"}]})
    conn.close()


@pytest.mark.usefixtures("forge")
@pytest.mark.parametrize("status", ["finished", "ended", "abandoned"])
@pytest.mark.parametrize("url", [
    f"/play/games/{MATCH}/replay", f"/play/games/{MATCH}/replay/1", f"/api/v1/games/{MATCH}/replay",
    f"/api/v1/games/{MATCH}/replay?seat=1"])
def test_a_final_replay_may_be_kept(client, db_path, monkeypatch, url, status):
    _started(db_path)
    games.save_replay(db_path, MATCH, None, FILE)
    _over(db_path, status)
    first = client.get(url)
    assert (first.status_code, first.headers["cache-control"]) == (200, FINAL)
    etag = first.headers["etag"]
    assert etag.startswith(f'"{MATCH}-')
    with monkeypatch.context() as patch:
        patch.setattr("time.time", lambda: 4e9)  # gzip writes the time into a file unless told not to
        assert client.get(url).content == first.content, "a strong ETag promises the same bytes"

    def never(*args):
        raise AssertionError("a 304 opens nothing")
    with monkeypatch.context() as patch:
        patch.setattr(replays, "read", never)
        for sent in (etag, f'"other", W/{etag}', "*"):
            again = client.get(url, headers={"If-None-Match": sent})
            assert (again.status_code, again.content) == (304, b"")
            assert (again.headers["etag"], again.headers["cache-control"]) == (etag, FINAL)
    assert client.get(url, headers={"If-None-Match": '"other"'}).status_code == 200


@pytest.mark.usefixtures("forge")
def test_each_view_and_each_stored_file_has_its_own_etag(client, db_path, monkeypatch):
    _started(db_path)
    path = games.save_replay(db_path, MATCH, None, FILE)
    _over(db_path)

    def etag(view):
        return client.get(f"/play/games/{MATCH}/replay{view}").headers["etag"]
    before = [etag(view) for view in ("", "/0", "/1")]
    assert len(set(before)) == 3
    assert client.get(f"/api/v1/games/{MATCH}/replay").headers["etag"] == before[1], "the caller's own seat"
    os.utime(path, ns=(1, 1))  # sent and stored again
    assert etag("") != before[0]
    now = etag("")
    monkeypatch.setattr(replays, "PROJECTION", replays.PROJECTION + 1)
    assert etag("") != now


@pytest.mark.usefixtures("forge")
def test_a_replay_that_can_still_change_or_arrive_is_never_kept(client, db_path):
    """The result and the replay are sent apart: either can be here first."""
    urls = [f"/play/games/{MATCH}/replay", f"/play/games/{MATCH}/replay/0", f"/api/v1/games/{MATCH}/replay"]

    def headers(**kw):
        got = [client.get(url, **kw) for url in urls]
        return {(r.status_code, r.headers["cache-control"]) for r in got}
    assert headers() == {(404, "no-store")}, "no such game"
    _started(db_path)
    games.save_replay(db_path, MATCH, None, FILE)
    assert headers() == {(200, "no-store")}, "the replay came first"
    assert headers(headers={"If-None-Match": "*"}) == {(200, "no-store")}
    games.table_replay_path(db_path, MATCH).unlink()
    _over(db_path)
    assert headers() == {(404, "no-store")}, "the result came first"
    assert headers(headers={"Accept": "text/html"}) == {(404, "no-store")}, "the page that says so"
    games.save_replay(db_path, MATCH, None, FILE)
    assert headers() == {(200, FINAL)}


@pytest.mark.usefixtures("forge")
def test_an_old_games_seat_file_may_be_kept_but_not_the_first_one_there(client, db_path):
    _started(db_path)
    games.save_replay(db_path, MATCH, 1, FILE)
    _over(db_path)
    seat = client.get(f"/play/games/{MATCH}/replay/1")
    assert (seat.content, seat.headers["cache-control"]) == (FILE, FINAL)
    again = client.get(f"/play/games/{MATCH}/replay/1", headers={"If-None-Match": seat.headers["etag"]})
    assert again.status_code == 304
    assert client.get(f"/play/games/{MATCH}/replay").headers["cache-control"] == "no-store"


@pytest.mark.usefixtures("forge")
@pytest.mark.parametrize(("mode", "vary"), [
    ("single", "Cookie, X-Act-For"),
    ("dev", "Cookie, X-Act-For, X-Dev-Service"),
    ("cloudflare", "Cookie, X-Act-For, Cf-Access-Jwt-Assertion, Cf-Access-Client-Id"),
])
def test_a_kept_replay_is_only_for_the_same_credentials(db_path, mode, vary):
    _started(db_path)
    games.save_replay(db_path, MATCH, None, FILE)
    _over(db_path)
    config = AuthConfig(mode=mode, team_domain="team.example", audience="aud")
    browser = TestClient(create_app(db_path, auth=config), client=("127.0.0.1", 1))  # loopback is user 1
    for url in (f"/play/games/{MATCH}/replay/0", f"/api/v1/games/{MATCH}/replay"):
        got = browser.get(url)
        again = browser.get(url, headers={"If-None-Match": got.headers["etag"]})
        assert [(r.status_code, r.headers["vary"]) for r in (got, again)] == [(200, vary), (304, vary)]


def test_vary_names_every_header_an_identity_is_read_from():
    """resolve() reads request headers and cookies only through what it is handed."""
    class Noted(dict):
        def get(self, name, default=None):
            read.add(name)
            return default
    for mode in ("single", "dev", "cloudflare"):
        read, config = set(), AuthConfig(mode=mode, team_domain="team.example", audience="aud")
        conn = db.connect(":memory:")
        db.migrate(conn)
        for host in ("127.0.0.1", "10.0.0.1"):
            with contextlib.suppress(NotSignedIn):
                resolve(conn, config, None, client_host=host, headers=Noted(), cookies={})
        conn.close()
        assert read <= set(vary_on(config).lower().split(", ")), mode


@pytest.mark.usefixtures("forge")
def test_a_known_etag_opens_nothing_to_someone_who_may_not_watch(client, db_path):
    _started(db_path)
    games.save_replay(db_path, MATCH, None, FILE)
    _over(db_path)
    url = f"/play/games/{MATCH}/replay/0"
    etag = client.get(url).headers["etag"]
    conn = db.connect(db_path)
    friend = users.create(conn, "Alex", "alex@example.com")
    conn.close()
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    assert other.get(url, headers={"If-None-Match": etag}).status_code == 404
