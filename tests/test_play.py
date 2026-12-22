"""Play (mtgtracker/play): the play page, starting and ending games on a fake game server, results coming
back, usernames and the people list, and importing the game server's old history."""

import gzip
import json
import threading

import httpx
import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, users
from mtgtracker.play import games
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import DEV_COOKIE, AuthConfig

from .conftest import install_transport
from .test_multiuser import _cf_client, signer  # noqa: F401 (fixture)

SECRET = "s3cret-for-tests"
ROSTER = [
    {
        "id": "neyali",
        "commander": "Neyali, Suns' Vanguard",
        "archetype": "Go-wide aggro",
        "plan": "Makes tokens and attacks.",
        "deck": "Rebellion Rising",
        "colors": "RW",
        "profile": "Reckless",
    },
    {
        "id": "jeleva",
        "commander": "Jeleva, Nephalia's Scourge",
        "archetype": "Control",
        "plan": "Counters and steals.",
        "deck": "Mind Seize",
        "colors": "UBR",
        "profile": "Cautious",
    },
]


class FakeGameServer:
    """The game server's control API (forge-gui-web PROTOCOL.md), one table."""

    def __init__(self):
        self.calls = []
        self.match = None  # the running match's id
        self.result = None
        self.seats = None
        self.ends_later = False  # an end is only accepted: the match is still playing when it answers
        self.specs = []
        self.n = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "forge.test", request.url
        self.calls.append((request.method, request.url.path, request.headers.get("authorization")))
        if request.headers.get("authorization") != f"Bearer {SECRET}":
            return httpx.Response(401, json={"error": "Missing or wrong control secret"})
        path, method = request.url.path, request.method
        if path == "/opponents":
            return httpx.Response(200, json={"opponents": ROSTER})
        if path == "/decks/import-url" and method == "POST":
            body = json.loads(request.content)
            url = body.get("url", "")
            if "bad" in url:
                return httpx.Response(200, json={"ok": False, "error": "Only Moxfield, Archidekt, TappedOut, MTGGoldfish deck URLs are supported."})
            return httpx.Response(200, json={
                "ok": True,
                "name": "Moxfield Dragons",
                "commander": "Miirym, Sentinel Wyrm",
                "colors": "URG",
                "manaCost": "{3}{G}{U}{R}",
                "typeLine": "Legendary Creature — Dragon Spirit",
                "oracleText": "Ward {2}",
                "pt": "6/6",
                "list": "Commander\n1 Miirym, Sentinel Wyrm\n\nDeck\n99 Mountain\n",
                "sourceUrl": url,
            })
        if path == "/match" and method == "GET":
            if self.match:
                return httpx.Response(
                    200,
                    json={
                        "state": "playing",
                        "matchId": self.match,
                        "watchTicket": f"w{self.n}" * 16,
                        "seats": self.seats
                        or [{"index": 0, "kind": "human", "name": "Owner", "person": "1"}],
                    },
                )
            body = {"state": "finished" if self.result else "idle"}
            if self.result:
                # as MatchHost.status(): the seats are beside the result it kept, not in it
                body.update(matchId=self.result["matchId"], result=self.result, seats=self.seats)
            return httpx.Response(200, json=body)
        if path == "/match" and method == "POST":
            if self.match:
                return httpx.Response(409, json={"error": "A game is already running here"})
            spec = json.loads(request.content)
            self.specs.append(spec)
            self.n += 1
            self.match = f"m{self.n}"
            seats = [
                {
                    "index": i,
                    "kind": s["kind"],
                    "name": s.get("name") or s.get("opponent", "AI").title(),
                    **({"person": s["person"]} if s.get("person") else {}),
                    **({"ticket": f"t{self.n}{i}" * 4} if s["kind"] == "human" else {}),
                }
                for i, s in enumerate(spec["seats"])
            ]
            self.seats = seats
            return httpx.Response(201, json={"matchId": self.match, "watchTicket": f"w{self.n}" * 16, "seats": seats})
        if path.startswith("/match/") and method == "DELETE":
            if self.match != path.split("/")[-1]:
                return httpx.Response(404, json={"error": "No running match with that id"})
            if self.ends_later:
                return httpx.Response(202, json={"ok": True})
            self.result = {"matchId": self.match, "status": "ended", "summary": "Ended", "turn": 3}
            self.match = None
            return httpx.Response(202, json={"ok": True})
        return httpx.Response(404, json={"error": "Not found"})


@pytest.fixture
def forge(monkeypatch, cache_dir):
    monkeypatch.setenv("FORGE_CONTROL_URL", "http://forge.test")
    monkeypatch.setenv("FORGE_CONTROL_SECRET", SECRET)
    monkeypatch.setenv("PLAY_RESULTS_URL", "http://tracker.test")
    from mtgtracker.play import lobbies, routes as play
    play._IMPORTED.clear()
    play._roster = (0.0, [])
    lobbies.clear()
    fake = FakeGameServer()
    install_transport(monkeypatch, httpx.MockTransport(fake))
    yield fake
    lobbies.clear()
    play._IMPORTED.clear()
    play._roster = (0.0, [])


def _deck(db_path, name="Reign of Dragons"):
    conn = db.connect(db_path)
    row = conn.execute("SELECT id, commander FROM decks WHERE name = ?", (name,)).fetchone()
    conn.close()
    return row


def _new_lobby(client):
    return client.post("/play/lobby", follow_redirects=False).headers["location"].rsplit("/", 1)[-1]


def _start(client, deck_id, *opponents):
    """Starts a game alone in a new lobby: its view, with the lobby's code."""
    code = _new_lobby(client)
    client.post(f"/play/lobby/{code}", json={"deckId": deck_id, "opponents": list(opponents)})
    return client.post(f"/play/lobby/{code}", json={"start": True}).json()


def _error(view):
    return view["error"] or ""


def test_play_is_a_new_lobby_with_your_decks_and_the_roster(client, forge):
    res = client.get("/play?notice=Hi", follow_redirects=False)
    assert res.status_code == 303
    path, _, query = res.headers["location"].partition("?")
    assert path.startswith("/play/lobby/")
    assert query == "notice=Hi"
    assert client.get("/play", follow_redirects=False).headers["location"] != res.headers["location"]
    page = client.get(res.headers["location"])
    assert page.status_code == 200
    assert 'href="/play" aria-current="page"' in page.text
    assert 'href="/play/stats"' in page.text
    assert "Recent games" in page.text
    invite = page.text.split('id="lobby-link"')[1].split(">")[0]
    assert invite == f' readonly value="http://testserver{path}"', "the invite link drops the notice"
    view = client.post(path, json={}).json()
    assert "Lathliss, Dragon Queen" in [d["commander"] for d in view["decks"]]
    assert view["shared"] == [], "the owner's decks are already theirs"
    assert [o["id"] for o in view["roster"]] == ["neyali", "jeleva"]
    assert client.post("/play/start").status_code in (404, 405)
    assert client.post("/play/import").status_code in (404, 405)


def test_play_without_a_game_server(client, cache_dir, monkeypatch):
    from mtgtracker.play import routes as play

    monkeypatch.setattr(play, "_roster", (0.0, []))  # another test's game server may have filled it
    monkeypatch.delenv("FORGE_CONTROL_URL", raising=False)
    view = _start(client, _deck(client.app.state.db_path)["id"], "neyali")
    assert view["problem"].startswith("No game server")
    assert view["roster"] == []
    assert view["started"] is None


def test_a_deck_sends_only_its_own_lifetime_stats(client, forge, db_path):
    conn = db.connect(db_path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO card_stats (person, card_name, damage, kills) VALUES"
        " ('1', 'Lathliss, Dragon Queen', 12, 2), ('1', 'Black Lotus', 9, 0)"
    )
    conn.commit()
    conn.close()
    _start(client, _deck(db_path)["id"], "neyali")
    stats = forge.specs[-1]["seats"][0]["cardStats"]
    assert stats == {"Lathliss, Dragon Queen": {"damage": 12, "kills": 2}}
    assert "Black Lotus" not in stats


def test_a_bot_deck_sends_its_own_stats_and_not_yours(client, forge, db_path):
    conn = db.connect(db_path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO card_stats (person, card_name, damage, kills) VALUES"
        " ('deck:Rebellion Rising', 'Sol Ring', 7, 0),"
        " ('1', 'Sol Ring', 50, 0),"
        " ('deck:Mind Seize', 'Black Lotus', 3, 0)"
    )
    conn.commit()
    conn.close()
    _start(client, _deck(db_path)["id"], "neyali")
    human, ai = forge.specs[-1]["seats"]
    assert ai["person"] == "deck:Rebellion Rising"
    assert ai["opponent"] == "neyali"
    assert ai["cardStats"] == {"Sol Ring": {"damage": 7}}
    assert "Black Lotus" not in ai["cardStats"]
    ring = human.get("cardStats", {}).get("Sol Ring")
    assert ring is None or ring == {"damage": 50}


def test_start_hands_the_game_server_your_decklist_and_sends_you_to_the_table(client, forge, db_path):
    deck = _deck(db_path)
    res = _start(client, deck["id"], "neyali", "jeleva")
    assert res["started"]["tableUrl"] == "/play/table/m1/?ticket=" + "t10" * 4
    spec = forge.specs[0]
    assert spec["version"] == 1
    assert spec["format"] == "commander"
    human, *ais = spec["seats"]
    assert human["person"] == "1"
    assert human["name"] == "Owner"
    assert human["deck"]["name"] == "Reign of Dragons"
    assert human["deck"]["list"].startswith("Commander\n1 Lathliss, Dragon Queen")
    assert ais == [
        {"kind": "ai", "opponent": "neyali", "person": "deck:Rebellion Rising"},
        {"kind": "ai", "opponent": "jeleva", "person": "deck:Mind Seize"},
    ]
    assert spec["returnUrl"] == f"/play/lobby/{res['code']}"
    assert spec["resultsUrl"] == "http://tracker.test/play/results"
    assert spec["replayUrl"] == "http://tracker.test/play/replays"
    conn = db.connect(db_path)
    row = conn.execute("SELECT * FROM play_games").fetchone()
    assert (row["match_id"], row["host_id"], row["status"], row["ticket"]) == ("m1", 1, "playing", "t10" * 4)
    assert [o["deck"] for o in json.loads(row["opponents"])] == ["Rebellion Rising", "Mind Seize"]
    conn.close()
    # The lobby page now offers the way back to the table, and to end it.
    page = client.get("/play")
    assert "Back to the table" in page.text
    assert "/play/table/m1/?ticket=" in page.text
    assert "t10" * 4 in page.text
    assert "End this game" in page.text


def test_a_busy_table_names_who_is_playing(client, forge, db_path):
    deck = _deck(db_path)
    _start(client, deck["id"], "neyali")
    second = _start(client, deck["id"], "jeleva")
    assert _error(second) == "Owner is playing on the game server right now. It hosts one game at a time."


def test_a_friends_deck_is_not_anothers_to_pick(db_path, forge):
    _, _, alex_deck = _friend(db_path)
    sam, _, _ = _friend(db_path, "Sam", "sam@example.com")
    code = _new_lobby(sam)
    view = sam.post(f"/play/lobby/{code}", json={"deckId": alex_deck}).json()
    assert view["members"][0]["deck"] is None
    assert all(d["id"] != alex_deck for d in view["decks"] + view["shared"])


def test_friends_play_the_owners_shared_decks(db_path, forge):
    alex, friend, _ = _friend(db_path)
    owner_deck = _deck(db_path)["id"]
    code = _new_lobby(alex)
    view = alex.post(f"/play/lobby/{code}", json={}).json()
    assert "Reign of Dragons" in [d["name"] for d in view["shared"]]
    assert view["sharedBy"] == "Owner"
    assert all(d["name"] != "Reign of Dragons" for d in view["decks"]), "not listed as Alex's own"
    change = {"deckId": owner_deck, "opponents": [f"deck:{owner_deck}", "neyali"]}
    picked = alex.post(f"/play/lobby/{code}", json=change)
    assert picked.json()["members"][0]["deck"]["name"] == "Reign of Dragons"
    assert picked.json()["opponents"] == [f"deck:{owner_deck}", "neyali"]
    started = alex.post(f"/play/lobby/{code}", json={"start": True}).json()
    assert started["error"] is None
    human, bot, _ = forge.specs[-1]["seats"]
    assert (human["person"], human["deck"]["name"]) == (str(friend.id), "Reign of Dragons")
    assert human["deck"]["list"].startswith("Commander\n1 Lathliss, Dragon Queen")
    assert bot["deck"]["name"] == "Reign of Dragons"


def test_results_complete_the_game_once(client, forge, db_path):
    _start(client, _deck(db_path)["id"], "neyali")
    result = {
        "matchId": "m1",
        "status": "finished",
        "winner": "Owner",
        "turn": 9,
        "summary": "Owner won on turn 9",
        "endedAt": "2026-10-31T21:00:00Z",
        "log": ["Turn 1", "Turn 9"],
        "seats": [],
    }
    assert (
        client.post("/play/results", json=result, headers={"Authorization": "Bearer wrong"}).status_code
        == 401
    )
    assert client.post("/play/results", json=result).status_code == 401  # TestClient is not loopback
    ok = client.post("/play/results", json=result, headers={"Authorization": f"Bearer {SECRET}"})
    assert ok.status_code == 204
    again = client.post(
        "/play/results", json={**result, "winner": "Neyali"}, headers={"Authorization": f"Bearer {SECRET}"}
    )
    assert again.status_code == 204
    game = games.get(db.connect(db_path), 1)
    assert (game["status"], game["winner"], game["turn"], game["ticket"]) == ("finished", "Owner", 9, None)
    assert game["log"] == ["Turn 1", "Turn 9"]
    assert "Owner won on turn 9" in client.get("/play").text
    unknown = client.post(
        "/play/results",
        json={"matchId": "zzz", "status": "finished"},
        headers={"Authorization": f"Bearer {SECRET}"},
    )
    assert unknown.status_code == 204


def test_results_need_no_sign_in_but_everything_else_does(db_path, forge, signer):  # noqa: F811
    client = _cf_client(db_path, signer)
    assert client.get("/play").status_code == 401
    res = client.post(
        "/play/results",
        json={"matchId": "m9", "status": "finished"},
        headers={"Authorization": f"Bearer {SECRET}"},
    )
    assert res.status_code == 204


def test_ending_your_game_and_settling_stale_ones(client, forge, db_path):
    _start(client, _deck(db_path)["id"], "neyali")
    end = client.post("/play/end", data={"match_id": "m1"}, follow_redirects=False)
    assert "notice=The+game+is+ending" in end.headers["location"]
    assert ("DELETE", "/match/m1", f"Bearer {SECRET}") in forge.calls
    # The result never arrived (no resultsUrl reached us): the next start takes it from the game server.
    _start(client, _deck(db_path)["id"], "jeleva")
    conn = db.connect(db_path)
    statuses = [tuple(r) for r in conn.execute("SELECT match_id, status FROM play_games ORDER BY id")]
    assert statuses == [("m1", "ended"), ("m2", "playing")]
    # The game server restarted: m2 is gone without a result, so it is abandoned.
    forge.match, forge.result = None, None
    stale = client.post("/play/end", data={"match_id": "m2"}, follow_redirects=False)
    assert "already+ended" in stale.headers["location"]
    assert conn.execute("SELECT status FROM play_games WHERE match_id = 'm2'").fetchone()[0] == "abandoned"
    conn.close()


def test_only_the_host_or_an_admin_ends_a_game(db_path, forge):
    owner = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    owner.cookies.set(DEV_COOKIE, "1")
    _start(owner, _deck(db_path)["id"], "neyali")
    conn = db.connect(db_path)
    friend = users.create(conn, "Alex", "alex@example.com")
    conn.close()
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    page = other.get("/play")
    assert "Owner is playing." in page.text
    assert "End their game" not in page.text
    assert other.post("/play/end", data={"match_id": "m1"}, follow_redirects=False).status_code == 403
    assert forge.match == "m1"


def test_usernames_on_the_profile_and_in_the_people_list(client, forge, db_path):
    conn = db.connect(db_path)
    users.create(conn, "Alex", "alex@example.com")
    users.set_username(conn, 2, "alex")
    conn.close()
    saved = client.post(
        "/profile", data={"display_name": "Matt", "username": "Matt_B"}, follow_redirects=False
    )
    assert "notice=Saved" in saved.headers["location"]
    taken = client.post("/profile", data={"display_name": "Matt", "username": "ALEX"}, follow_redirects=False)
    assert "is+taken" in taken.headers["location"]
    bad = client.post(
        "/profile", data={"display_name": "Matt", "username": "no spaces"}, follow_redirects=False
    )
    assert "usernames+are" in bad.headers["location"]
    people = client.get("/api/v1/people").json()["people"]
    assert [(p["name"], p["username"]) for p in people] == [("Matt", "matt_b"), ("Alex", "alex")]
    assert all("email" not in p for p in people)
    me = client.get("/api/v1/me").json()["principal"]
    assert me["username"] == "matt_b"
    cleared = client.put("/api/v1/profile", json={"display_name": "Matt", "username": ""}).json()
    assert cleared["profile"]["username"] is None


def test_import_the_game_servers_old_history(db_path):
    conn = db.connect(db_path)
    conn.execute("UPDATE users SET email = 'me@example.com' WHERE id = 1")
    conn.commit()
    data = {
        "version": 1,
        "games": [
            {
                "id": "a",
                "email": "me@example.com",
                "deckName": "Reign of Dragons",
                "opponentDeckName": "Neyali, Jeleva",
                "format": "commander",
                "status": "finished",
                "winner": "Neyali",
                "turn": 8,
                "summary": "Neyali won on turn 8",
                "startedAt": "2026-10-30T01:00:00Z",
                "endedAt": "2026-10-30T01:30:00Z",
                "log": ["x"],
            },
            {"id": "b", "deckName": "Random RG", "status": "finished", "startedAt": "2026-10-29T01:00:00Z"},
            {
                "id": "c",
                "email": "stranger@example.com",
                "deckName": "?",
                "status": "playing",
                "startedAt": "2026-10-29",
            },
        ],
    }
    by_email = lambda e: users.by_email(conn, e).id if e and users.by_email(conn, e) else None  # noqa: E731
    assert games.import_history(conn, data, owner_by_email=by_email) == (1, 2)
    assert games.import_history(conn, data, owner_by_email=by_email) == (0, 3)
    [game] = games.recent(conn, 1)
    assert (game["match_id"], game["deck_name"], game["status"]) == (
        "legacy:a",
        "Reign of Dragons",
        "finished",
    )
    assert [o["name"] for o in game["opponents"]] == ["Neyali", "Jeleva"]
    conn.close()


REPLAY = gzip.compress(b'{"replay":1,"matchId":"0123456789abcdef","seat":0}\n{"ms":5,"m":{"t":"state"}}\n')


def _upload(client, path, body=REPLAY, secret=SECRET):
    headers = {"Authorization": f"Bearer {secret}"} if secret else {}
    return client.post(path, content=body, headers=headers)


def test_a_replay_is_kept_and_its_host_can_download_it(client, forge, db_path):
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id="0123456789abcdef", host_id=1, format="commander", deck_id=None,
        deck_name="Reign of Dragons", opponents=[{"name": "Neyali", "deck": "Rebellion Rising"}], ticket=None,
    )
    conn.close()
    assert _upload(client, "/play/replays/0123456789abcdef/0").status_code == 204
    assert (db_path.parent / "replays" / "0123456789abcdef-0.jsonl.gz").read_bytes() == REPLAY
    page = client.get("/play")
    assert 'href="/play/games/0123456789abcdef/replay/0"' in page.text
    got = client.get("/play/games/0123456789abcdef/replay/0")
    assert got.status_code == 200
    assert got.content == REPLAY
    assert client.get("/play/games/0123456789abcdef/replay/1").status_code == 404
    assert 'href="/play/table/0123456789abcdef/replay/?seat=0"' in page.text
    assert client.get("/play/games/0123456789abcdef/replay").content == REPLAY


def test_replay_uploads_are_checked(client, forge, db_path):
    assert _upload(client, "/play/replays/0123456789abcdef/0", secret="wrong").status_code == 401
    assert _upload(client, "/play/replays/0123456789abcdef/0", secret=None).status_code == 401
    assert _upload(client, "/play/replays/..%2F..%2Fmtgtracker/0").status_code in (400, 404)
    assert _upload(client, "/play/replays/0123456789ABCDEF/0").status_code == 400
    assert _upload(client, "/play/replays/0123456789abcdef/9").status_code == 400
    assert _upload(client, "/play/replays/0123456789abcdef/0", body=b"not gzip").status_code == 400
    assert not (db_path.parent / "replays").exists()


def test_someone_elses_replay_is_not_found(db_path, forge):
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id="0123456789abcdef", host_id=1, format="commander", deck_id=None,
        deck_name="Reign of Dragons", opponents=[], ticket=None,
    )
    friend = users.create(conn, "Alex", "alex@example.com")
    conn.close()
    games.save_replay(db_path, "0123456789abcdef", 0, REPLAY)
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    assert other.get("/play/games/0123456789abcdef/replay/0").status_code == 404


def test_replays_need_no_sign_in(db_path, forge, signer):  # noqa: F811
    client = _cf_client(db_path, signer)
    assert _upload(client, "/play/replays/0123456789abcdef/0").status_code == 204
    assert client.get("/play/games/0123456789abcdef/replay/0").status_code == 401


def _friend(db_path, name="Alex", email="alex@example.com"):
    conn = db.connect(db_path)
    friend = users.create(conn, name, email)
    cur = conn.execute(
        "INSERT INTO decks (name, format, commander, created_at, owner_id)"
        " VALUES (?, 'Commander', ?, '2026-11-01', ?)",
        (f"{name}'s deck", "Miirym, Sentinel Wyrm", friend.id),
    )
    deck_id = cur.lastrowid
    conn.commit()
    conn.close()
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    return other, friend, deck_id


def _lobby(client, code, **change):
    return client.post(f"/play/lobby/{code}", json=change)


def test_open_a_lobby_and_play_with_a_friend(client, forge, db_path):
    created = client.post("/play/lobby", follow_redirects=False)
    assert created.status_code == 303
    path = created.headers["location"]
    assert path.startswith("/play/lobby/")
    code = path.rsplit("/", 1)[-1]
    page = client.get(path)
    assert page.status_code == 200
    assert "play-lobby.js" in page.text
    assert client.get("/static/play-lobby.js").status_code == 200
    # The lobby itself is the Discord Activity's (discord/static/lobby.js), by a versioned name.
    assert 'data-lobby="' in page.text and "/discord/static/lobby.js?v=" in client.get("/static/play-lobby.js").text
    assert 'href="/discord/static/lobby.css?v=' in page.text
    assert "immutable" in client.get("/discord/static/lobby.js?v=x").headers["cache-control"]

    matt_deck = _deck(db_path)["id"]
    first = _lobby(client, code).json()
    assert first["you"] == "1"
    assert [m["name"] for m in first["members"]] == ["Owner"]
    assert any(d["name"] == "Reign of Dragons" for d in first["decks"])
    assert [o["id"] for o in first["roster"]] == ["neyali", "jeleva"]

    alex, friend, alex_deck = _friend(db_path)
    _lobby(client, code, deckId=matt_deck)
    view = _lobby(alex, code, deckId=alex_deck).json()
    assert view["you"] == str(friend.id)
    assert [(m["name"], m["deck"] and m["deck"]["name"]) for m in view["members"]] == [
        ("Owner", "Reign of Dragons"),
        ("Alex", "Alex's deck"),
    ]
    assert all(d["name"] != "Reign of Dragons" for d in view["decks"]), "Alex's own decks are hers"
    assert "Reign of Dragons" in [d["name"] for d in view["shared"]], "and Owner's are shared"
    _lobby(client, code, opponents=["neyali", "made-up"])
    assert _lobby(alex, code).json()["opponents"] == ["neyali"], "Alex sees the AI Owner added"

    started = _lobby(alex, code, start=True).json()
    assert started["error"] is None
    assert started["started"]["matchId"] == "m1"
    assert started["started"]["tableUrl"] == "/play/table/m1/?ticket=" + "t11" * 4
    spec = forge.specs[-1]
    assert spec["returnUrl"] == f"/play/lobby/{code}"
    assert [(s["kind"], s.get("name"), s.get("person")) for s in spec["seats"]] == [
        ("human", "Owner", "1"),
        ("human", "Alex", str(friend.id)),
        ("ai", None, "deck:Rebellion Rising"),
    ]
    matt_view = _lobby(client, code).json()
    assert matt_view["started"]["ticket"] == "t10" * 4
    assert matt_view["members"] == [], "players in a game are not in the lobby"
    conn = db.connect(db_path)
    row = conn.execute("SELECT host_id, deck_name, opponents, status FROM play_games").fetchone()
    conn.close()
    assert (row["host_id"], row["deck_name"], row["status"]) == (friend.id, "Reign of Dragons", "playing")
    assert [o["name"] for o in json.loads(row["opponents"])] == ["Alex", "Neyali"]
    assert _lobby(client, code, start=True).json()["started"]["matchId"] == "m1", "one game per lobby"


def test_a_lobby_picks_again_once_its_game_is_over(client, forge, db_path):
    created = client.post("/play/lobby", follow_redirects=False)
    code = created.headers["location"].rsplit("/", 1)[-1]
    _lobby(client, code, deckId=_deck(db_path)["id"], opponents=["neyali"])
    assert _lobby(client, code, start=True).json()["started"]["matchId"] == "m1"
    result = {"matchId": "m1", "status": "finished"}
    res = client.post("/play/results", json=result, headers={"Authorization": f"Bearer {SECRET}"})
    assert res.status_code == 204
    assert _lobby(client, code).json()["started"] is None


def test_importing_a_deck_url_in_a_lobby_adds_and_selects_it(client, forge):
    created = client.post("/play/lobby", follow_redirects=False)
    code = created.headers["location"].rsplit("/", 1)[-1]
    bad = _lobby(client, code, importUrl="https://example.com/bad").json()
    assert "Moxfield" in bad["error"]
    ok = _lobby(client, code, importUrl="https://moxfield.com/decks/abc123").json()
    assert ok["error"] is None
    me = ok["members"][0]
    assert me["deck"]["name"] == "Moxfield Dragons"
    assert me["deck"]["commander"] == "Miirym, Sentinel Wyrm"
    assert any(d["name"] == "Moxfield Dragons" for d in ok["decks"])
    _lobby(client, code, opponents=[f"deck:{me['deck']['id']}"])
    started = _lobby(client, code, start=True).json()
    assert started["started"]["matchId"] == "m1"


def test_a_lobby_needs_two_seats_and_a_deck(client, forge, db_path):
    created = client.post("/play/lobby", follow_redirects=False)
    code = created.headers["location"].rsplit("/", 1)[-1]
    assert _lobby(client, code, start=True).json()["error"] == "Pick a deck first"
    _lobby(client, code, deckId=_deck(db_path)["id"])
    assert _lobby(client, code, start=True).json()["error"].startswith("A game needs 2 to 4 players")
    me = _lobby(client, code, deckId=999999).json()["members"][0]
    assert me["deck"]["name"] == "Reign of Dragons", "unknown deck ids are ignored"
    assert client.get("/play/lobby/not-a-code").status_code == 404
    assert _lobby(client, "not-a-code").status_code == 404


def test_a_slow_start_doesnt_stall_the_lobbys_polls(client, forge, monkeypatch):
    """Starting a table can take many seconds (a game server pod coming up). It runs off the event loop,
    so the lobby's polls are answered meanwhile and say it's starting, rather than waiting it out."""
    import asyncio

    from mtgtracker.play import routes as play

    real_start = play.start_table
    began, release = threading.Event(), threading.Event()

    def slow_start(*args, **kwargs):
        began.set()
        assert release.wait(30), "nothing else was answered while the table came up"
        return real_start(*args, **kwargs)

    monkeypatch.setattr(play, "start_table", slow_start)
    deck_id = _deck(client.app.state.db_path)["id"]

    async def go():
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            code = (await ac.post("/play/lobby")).headers["location"].rsplit("/", 1)[-1]
            url = f"/play/lobby/{code}"
            await ac.post(url, json={"deckId": deck_id, "opponents": ["neyali"]})
            starting = asyncio.create_task(ac.post(url, json={"start": True}))
            while not began.is_set():
                assert not starting.done(), "the start never reached the table"
                await asyncio.sleep(0.01)
            poll = (await ac.post(url, json={})).json()
            assert not starting.done()
            release.set()
            assert poll["starting"] is True
            assert poll["started"] is None
            done = (await starting).json()
            assert done["starting"] is False
            assert done["started"]["matchId"]

    asyncio.run(go())
