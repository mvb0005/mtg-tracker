"""Discord (mtgtracker/discord): the Activity's sign-in through a fake Discord, guild membership, sessions,
the shared lobby per Activity instance (players, decks, AI opponents, starting a game for everyone), and
/discord being reachable without Cloudflare Access while nothing else is."""

import json
import time

import httpx
import pytest

from mtgtracker import db
from mtgtracker.discord import auth
from mtgtracker.play import lobbies
from mtgtracker.play import routes as play

from .conftest import install_transport
from .test_multiuser import _cf_client, signer  # noqa: F401 (fixture)
from .test_play import SECRET, FakeGameServer, _deck, _start

GUILD = "616087028823621642"
INSTANCE = "i-1566323350148616243-gc-616087028823621642-616087028823621653"


class FakeDiscord:
    """discord.com: the code exchange, /users/@me and guild membership."""

    def __init__(self):
        self.codes = {}  # code -> user id
        self.users = {}  # user id -> {id, username, global_name}
        self.members = set()
        self.exchanges = []

    def add(self, user_id, name, *, member=True):
        self.users[user_id] = {"id": user_id, "username": name.lower(), "global_name": name, "avatar": None}
        if member:
            self.members.add(user_id)
        code = f"code-{user_id}"
        self.codes[code] = user_id
        return code

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v10")
        if path == "/oauth2/token":
            form = dict(x.split("=", 1) for x in request.content.decode().split("&"))
            self.exchanges.append(form)
            assert form["client_secret"] == "client-secret"
            user_id = self.codes.pop(form.get("code"), None)  # a code works once
            if user_id is None:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": f"tok-{user_id}", "token_type": "Bearer"})
        token = request.headers.get("authorization", "").removeprefix("Bearer tok-")
        if token not in self.users:
            return httpx.Response(401, json={"message": "401: Unauthorized"})
        if path == "/users/@me":
            return httpx.Response(200, json=self.users[token])
        if path == f"/users/@me/guilds/{GUILD}/member":
            if token in self.members:
                return httpx.Response(200, json={"nick": None, "user": self.users[token]})
            return httpx.Response(404, json={"message": "Unknown Guild"})
        return httpx.Response(404, json={"message": "Not found"})


@pytest.fixture
def discord(monkeypatch, cache_dir):
    monkeypatch.setenv("DISCORD_CLIENT_ID", "662512381221535764")
    monkeypatch.setenv("DISCORD_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("DISCORD_GUILD_ID", GUILD)
    monkeypatch.setenv("FORGE_CONTROL_URL", "http://forge.test")
    monkeypatch.setenv("FORGE_CONTROL_SECRET", SECRET)
    monkeypatch.setenv("PLAY_RESULTS_URL", "http://tracker.test")
    monkeypatch.setattr(auth, "EXCHANGES", auth.Limiter())
    monkeypatch.setattr(play, "_roster", (0.0, []))
    lobbies.clear()
    play._IMPORTED.clear()
    fake, forge = FakeDiscord(), FakeGameServer()
    fake.forge = forge
    install_transport(
        monkeypatch,
        httpx.MockTransport(lambda r: fake(r) if r.url.host == "discord.com" else forge(r)),
    )
    yield fake
    lobbies.clear()
    play._IMPORTED.clear()


def _sign_in(client, code):
    return client.post("/discord/api/session", json={"code": code})


def _bearer(session):
    return {"Authorization": f"Bearer {session}"}


def _session(client, discord, user_id, name):
    return _sign_in(client, discord.add(user_id, name)).json()["session"]


def _room(client, session, instance=INSTANCE, **change):
    return client.post("/discord/api/room", json={"instanceId": instance, **change}, headers=_bearer(session))


def test_the_activity_page_loads_its_own_files(client, discord):
    page = client.get("/discord/")
    assert page.status_code == 200
    assert 'data-client-id="662512381221535764"' in page.text
    assert 'href="static/activity.css?v=' in page.text
    assert 'src="static/activity.js?v=' in page.text
    assert 'data-lobby="' in page.text, "activity.js imports the shared lobby at the page's version"
    assert 'href="static/lobby.css?v=' in page.text
    assert page.headers["cache-control"] == "no-cache"
    assert '<a href="terms">' in page.text and '<a href="privacy">' in page.text
    assert 'data-legal="https://testserver/discord/"' in page.text
    assert client.get("/discord", follow_redirects=False).headers["location"] == "/discord/"
    script = client.get("/discord/static/activity.js?v=x")
    assert script.status_code == 200
    assert "immutable" in script.headers["cache-control"]
    assert client.get("/discord/static/activity.js").headers["cache-control"] == "no-cache"
    sdk = client.get("/discord/static/discord-sdk.js")
    assert sdk.status_code == 200
    assert "DiscordSDK" in sdk.text


def test_the_activity_asks_for_voice_on_the_first_sign_in(client, discord):
    """A second authenticate is "Already authenticated" and speaking never starts."""
    js = client.get("/discord/static/activity.js").text
    assert "rpc.voice.read" in js
    assert js.count("commands.authenticate") == 1


def test_a_member_signs_in_by_their_discord_id(client, discord):
    res = _sign_in(client, discord.add("111", "Matt"))
    assert res.status_code == 200
    body = res.json()
    assert body["accessToken"] == "tok-111"
    assert (body["id"], body["name"]) == ("111", "Matt")
    assert body["avatar"].startswith("https://cdn.discordapp.com/embed/avatars/")


def test_everyone_in_an_activity_shares_one_room(client, discord, db_path):
    matt = _session(client, discord, "111", "Matt")
    alex = _session(client, discord, "222", "Alex")
    first = _room(client, matt).json()
    assert [m["name"] for m in first["members"]] == ["Matt"]
    assert any(d["name"] == "Reign of Dragons" for d in first["decks"]), "everyone plays the owner's decks"
    assert all(d["commander"] for d in first["decks"])
    assert [o["id"] for o in first["roster"]] == ["neyali", "jeleva"]

    view = _room(client, alex, deckId=_deck(db_path)["id"]).json()
    assert view["you"] == "222"
    assert [(m["name"], m["deck"] and m["deck"]["name"]) for m in view["members"]] == [
        ("Matt", None), ("Alex", "Reign of Dragons")
    ]
    _room(client, matt, opponents=["neyali", "made-up"])
    assert _room(client, alex).json()["opponents"] == ["neyali"], "Alex sees the AI Matt added"
    other = _room(client, alex, instance="another-instance").json()
    assert [m["name"] for m in other["members"]] == ["Alex"], "another Activity is another room"


# What lobby.js reads of a lobby and of each member's deck: both the web lobby and the Activity's send it.
LOBBY_KEYS = {
    "you", "members", "opponents", "maxSeats", "decks", "roster", "starting", "started", "error", "problem",
}
MEMBER_KEYS = {"id", "name", "avatar", "guest", "deck"}
DECK_KEYS = {"id", "name", "commander", "archetype", "plan", "manaCost", "typeLine", "oracleText", "pt"}


def test_both_lobbies_send_what_the_shared_lobby_draws(client, discord, db_path):
    deck = _deck(db_path)["id"]
    activity = _room(client, _session(client, discord, "111", "Matt"), deckId=deck).json()
    code = client.post("/play/lobby", follow_redirects=False).headers["location"].rsplit("/", 1)[-1]
    web = client.post(f"/play/lobby/{code}", json={"deckId": deck}).json()
    for view in (activity, web):
        assert LOBBY_KEYS.issubset(view)
        [member] = view["members"]
        assert MEMBER_KEYS.issubset(member)
        assert DECK_KEYS.issubset(member["deck"])
        assert all(DECK_KEYS.issubset(d) for d in view["decks"])
    assert activity["members"][0]["deck"]["name"] == web["members"][0]["deck"]["name"] == "Reign of Dragons"


def test_starting_seats_everyone_with_a_deck(client, discord, db_path):
    matt = _session(client, discord, "111", "Matt")
    alex = _session(client, discord, "222", "Alex")
    sam = _session(client, discord, "333", "Sam")
    deck = _deck(db_path)["id"]
    _room(client, matt, deckId=deck)
    _room(client, alex, deckId=deck)
    _room(client, sam)  # here without a deck: watches
    _room(client, matt, opponents=["neyali"])
    started = _room(client, alex, start=True).json()
    assert started["error"] is None
    assert started["started"] == {"matchId": "m1", "ticket": "t11" * 4}
    spec = discord.forge.specs[-1]
    assert spec["returnUrl"] == "/", "back from the table is the Activity's lobby"
    assert [(s["kind"], s.get("name"), s.get("person")) for s in spec["seats"]] == [
        ("human", "Matt", "discord:111"), ("human", "Alex", "discord:222"),
        ("ai", None, "deck:Rebellion Rising"),
    ]
    # No picture of their own: Discord's default one for their id, on Discord's CDN.
    assert spec["seats"][0]["avatar"] == f"https://cdn.discordapp.com/embed/avatars/{(111 >> 22) % 6}.png"
    assert _room(client, matt).json()["started"] == {"matchId": "m1", "ticket": "t10" * 4}
    sam_view = _room(client, sam).json()
    assert sam_view["started"] == {"matchId": "m1", "ticket": None}
    assert [m["name"] for m in sam_view["members"]] == ["Sam"], "players in a game are not in the lobby"
    assert sam_view["live"] == [{
        "matchId": "m1",
        "who": "Matt, Alex",
        "against": "Neyali",
        "seats": [
            {"name": "Matt", "kind": "human", "deck": None},
            {"name": "Alex", "kind": "human", "deck": None},
            {"name": "Neyali", "kind": "ai", "deck": None},
        ],
        "watchTicket": "w1" * 16,
        "ticket": None,
        "seated": False,
    }]
    conn = db.connect(db_path)
    row = conn.execute("SELECT host_id, deck_name, opponents, status FROM play_games").fetchone()
    conn.close()
    assert (row["host_id"], row["deck_name"], row["status"]) == (1, "Reign of Dragons", "playing")
    assert [o["name"] for o in json.loads(row["opponents"])] == ["Alex", "Neyali"]
    assert _room(client, matt, start=True).json()["started"]["matchId"] == "m1", "one game per room"


def test_a_room_picks_again_once_its_game_is_over(client, discord, db_path):
    matt = _session(client, discord, "111", "Matt")
    _room(client, matt, deckId=_deck(db_path)["id"], opponents=["neyali"])
    assert _room(client, matt, start=True).json()["started"]["matchId"] == "m1"
    result = {"matchId": "m1", "status": "finished"}
    res = client.post("/play/results", json=result, headers={"Authorization": f"Bearer {SECRET}"})
    assert res.status_code == 204
    assert _room(client, matt).json()["started"] is None


def test_importing_a_deck_url_adds_and_selects_it(client, discord):
    matt = _session(client, discord, "111", "Matt")
    bad = _room(client, matt, importUrl="https://example.com/bad").json()
    assert "Moxfield" in bad["error"]
    ok = _room(client, matt, importUrl="https://moxfield.com/decks/abc123").json()
    assert ok["error"] is None
    me = ok["members"][0]
    assert me["deck"]["name"] == "Moxfield Dragons"
    assert me["deck"]["commander"] == "Miirym, Sentinel Wyrm"
    assert any(d["name"] == "Moxfield Dragons" for d in ok["decks"])
    _room(client, matt, opponents=[f"deck:{me['deck']['id']}"])
    started = _room(client, matt, start=True).json()
    assert started["started"]["matchId"] == "m1"


def test_an_import_is_listed_for_whoever_imported_it(client, discord):
    matt = _session(client, discord, "111", "Matt")
    alex = _session(client, discord, "222", "Alex")
    _room(client, matt)
    picked = _room(client, alex, importUrl="https://moxfield.com/decks/abc123").json()
    assert any(d["name"] == "Moxfield Dragons" for d in picked["decks"])
    view = _room(client, matt).json()
    assert all(d["name"] != "Moxfield Dragons" for d in view["decks"]), "not Matt's to pick"
    assert [(m["name"], m["deck"] and m["deck"]["name"]) for m in view["members"]] == [
        ("Matt", None), ("Alex", "Moxfield Dragons")
    ]
    assert "list" not in view["members"][1]["deck"]
    lobby = client.post("/play/lobby", follow_redirects=False).headers["location"]
    web = client.post(lobby, json={}).json()
    assert all(d["name"] != "Moxfield Dragons" for d in web["decks"]), "nor the owner's on the web"


def test_a_room_needs_two_seats_and_a_deck(client, discord, db_path):
    matt = _session(client, discord, "111", "Matt")
    assert _room(client, matt, start=True).json()["error"] == "Pick a deck first"
    _room(client, matt, deckId=_deck(db_path)["id"])
    assert _room(client, matt, start=True).json()["error"].startswith("A game needs 2 to 4 players")
    me = _room(client, matt, deckId=999999).json()["members"][0]
    assert me["deck"]["name"] == "Reign of Dragons", "a deck that isn't offered is ignored"
    assert client.post("/discord/api/room", json={}, headers=_bearer(matt)).status_code == 400
    assert _room(client, matt, instance="../etc").status_code == 400


def test_a_room_forgets_people_who_left(client, discord, monkeypatch):
    matt = _session(client, discord, "111", "Matt")
    alex = _session(client, discord, "222", "Alex")
    _room(client, alex)
    later = time.time() + lobbies.STALE + 1
    monkeypatch.setattr(lobbies.time, "time", lambda: later)
    assert [m["name"] for m in _room(client, matt).json()["members"]] == ["Matt"]


def test_sign_in_is_refused_without_a_good_code(client, discord):
    assert _sign_in(client, "made-up").status_code == 401
    assert _sign_in(client, "").status_code == 401
    code = discord.add("333", "Twice")
    assert _sign_in(client, code).status_code == 200
    assert _sign_in(client, code).status_code == 401, "Discord takes a code once"


def test_a_guest_signs_in_and_picks_from_the_owners_decks(client, discord, db_path):
    res = _sign_in(client, discord.add("222", "Sam", member=False))
    assert res.status_code == 200
    body = res.json()
    assert body["guest"] is True
    assert (body["id"], body["name"]) == ("222", "Sam")
    sam = body["session"]
    view = _room(client, sam).json()
    assert view["guest"] is True
    assert view["members"][0]["guest"] is True
    assert any(d["name"] == "Reign of Dragons" for d in view["decks"])
    owner_deck = _deck(db_path)["id"]
    picked = _room(client, sam, deckId=owner_deck).json()
    assert picked["members"][0]["deck"]["name"] == "Reign of Dragons"


def test_the_api_needs_a_session(client, discord):
    assert client.post("/discord/api/room", json={"instanceId": INSTANCE}).status_code == 401
    assert _room(client, "nonsense").status_code == 401
    good = _session(client, discord, "111", "Matt")
    sig = good.split(".")[1]
    forged = auth._b64(json.dumps({"d": "999", "n": "x", "exp": 9_999_999_999}).encode()) + "." + sig
    assert _room(client, forged).status_code == 401


def test_sessions_expire():
    d = auth.Discord("id", "secret", GUILD)
    now = time.time()
    token = d.session("111", "Matt", now=now)
    assert d.read_session(token, now=now + 60)["d"] == "111"
    assert d.read_session(token, now=now + auth.SESSION_SECONDS + 1) is None
    assert auth.Discord("id", "other secret", GUILD).read_session(token, now=now) is None


def test_sign_ins_are_rate_limited(client, discord, monkeypatch):
    monkeypatch.setattr(auth, "EXCHANGES", auth.Limiter(limit=2))
    assert _sign_in(client, "a").status_code == 401
    assert _sign_in(client, "b").status_code == 401
    assert _sign_in(client, "c").status_code == 429
    assert len(discord.exchanges) == 2


def test_only_discord_paths_skip_access(db_path, discord, signer):  # noqa: F811
    client = _cf_client(db_path, signer)
    assert client.get("/discord/").status_code == 200
    assert client.get("/discord/static/activity.js").status_code == 200
    for page in ("/discord/terms", "/discord/privacy"):
        res = client.get(page)
        assert res.status_code == 200, page
        assert "mtg.support@mattbonsall.com" in res.text
        assert 'href="static/activity.css?v=' in res.text
    assert client.post("/discord/api/room", json={"instanceId": INSTANCE}).status_code == 401
    session = _session(client, discord, "111", "Matt")
    assert _room(client, session).status_code == 200
    for path in ("/", "/play", "/decks", "/api/v1/me", "/discordx", "/profile"):
        assert client.get(path).status_code == 401, path


def test_the_api_takes_calls_from_discords_proxy_origin(client, discord):
    proxy = {"Origin": "https://662512381221535764.discordsays.com", "Sec-Fetch-Site": "cross-site"}
    res = client.post("/discord/api/session", json={"code": discord.add("111", "Matt")}, headers=proxy)
    assert res.status_code == 200
    headers = {**proxy, **_bearer(res.json()["session"])}
    room = client.post("/discord/api/room", json={"instanceId": INSTANCE}, headers=headers)
    assert room.status_code == 200
    other = client.post("/profile", data={"display_name": "x"}, headers=proxy)
    assert other.status_code == 403, "the rest of the tracker, which rides on cookies, refuses other origins"


def test_without_discord_configured(client, monkeypatch, cache_dir):
    for key in ("DISCORD_CLIENT_ID", "DISCORD_CLIENT_SECRET", "DISCORD_GUILD_ID"):
        monkeypatch.delenv(key, raising=False)
    assert 'data-client-id=""' in client.get("/discord/").text
    assert client.post("/discord/api/session", json={"code": "x"}).status_code == 503
    assert client.post("/discord/api/room", json={"instanceId": INSTANCE}).status_code == 401


def test_ending_a_game_from_the_activity(client, discord, db_path):
    ann = _session(client, discord, "111", "Ann")
    _room(client, ann, deckId=_deck(db_path)["id"], opponents=["neyali"])
    match_id = _room(client, ann, start=True).json()["started"]["matchId"]
    assert [g["matchId"] for g in _room(client, ann).json()["live"]] == [match_id]
    ended = _room(client, ann, endMatchId=match_id).json()
    assert discord.forge.match is None
    assert (ended["live"], ended["started"]) == ([], None)
    conn = db.connect(db_path)
    assert conn.execute("SELECT status FROM play_games").fetchone()["status"] == "ended"
    conn.close()


def _status(db_path):
    conn = db.connect(db_path)
    row = conn.execute("SELECT status, summary, events FROM play_games").fetchone()
    conn.close()
    return tuple(row)


def test_a_failed_end_keeps_the_game(client, discord, db_path, monkeypatch):
    ann = _session(client, discord, "111", "Ann")
    _room(client, ann, deckId=_deck(db_path)["id"], opponents=["neyali"])
    match_id = _room(client, ann, start=True).json()["started"]["matchId"]

    def down(request):
        raise httpx.ConnectError("refused", request=request)

    install_transport(monkeypatch, httpx.MockTransport(down))
    failed = _room(client, ann, endMatchId=match_id).json()
    assert failed["error"] == "The game server isn't answering"
    assert failed["started"]["matchId"] == match_id, "the way back to the table stays"
    assert _status(db_path)[0] == "playing"
    install_transport(monkeypatch, httpx.MockTransport(discord.forge))
    ended = _room(client, ann, endMatchId=match_id).json()
    assert (ended["error"], ended["started"]) == (None, None)
    assert _status(db_path)[0] == "ended"


def test_an_ended_game_keeps_the_result_its_server_sends(client, discord, db_path):
    """The server takes a moment to end a game, then posts its result: the seats and card events are in it."""
    ann = _session(client, discord, "111", "Ann")
    _room(client, ann, deckId=_deck(db_path)["id"], opponents=["neyali"])
    match_id = _room(client, ann, start=True).json()["started"]["matchId"]
    discord.forge.ends_later = True
    ended = _room(client, ann, endMatchId=match_id).json()
    assert ended["started"] is None, "the lobby picks again at once"
    result = {
        "matchId": match_id, "status": "ended", "summary": "Ended on turn 4", "events": [],
        "seats": [{"index": 0, "kind": "human", "name": "Ann", "person": "discord:111"}],
    }
    res = client.post("/play/results", json=result, headers={"Authorization": f"Bearer {SECRET}"})
    assert res.status_code == 204
    status, summary, events = _status(db_path)
    assert (status, summary) == ("ended", "Ended on turn 4")
    assert json.loads(events)["seats"] == [{"index": 0, "person": "discord:111"}]


def _seat_of(view):
    """What the Activity's one live game says of the reader's own seat."""
    [game] = view["live"]
    return game["ticket"], game["seated"]


def test_a_seat_is_never_given_out_by_name(client, discord, db_path):
    """Display names aren't unique, and anyone may change theirs."""
    ann = _session(client, discord, "111", "Ann")
    _room(client, ann, deckId=_deck(db_path)["id"], opponents=["neyali"])
    _room(client, ann, start=True)
    namesake = _session(client, discord, "999", "Ann")
    for instance in ("another-activity", INSTANCE):
        view = _room(client, namesake, instance=instance).json()
        assert _seat_of(view) == (None, False), instance
        assert "t10" not in json.dumps(view), instance
        assert "999" in [m["id"] for m in view["members"]], "in the lobby, not in the game"
    # An AI's seat that a spectator took over keeps the AI's name, and has a ticket.
    discord.forge.seats[1].update(kind="human", ticket="taken")
    neyali = _session(client, discord, "888", discord.forge.seats[1]["name"])
    assert _seat_of(_room(client, neyali, instance="another-activity").json()) == (None, False)


def test_a_web_players_seat_is_not_their_discord_namesakes(client, discord, db_path):
    _start(client, _deck(db_path)["id"], "neyali")
    assert discord.forge.seats[0]["name"] == "Owner"
    namesake = _session(client, discord, "999", "Owner")
    assert _seat_of(_room(client, namesake).json()) == (None, False)


@pytest.mark.parametrize("instance", [INSTANCE, "another-activity"])
def test_your_own_seat_is_yours_after_a_tracker_restart(client, discord, db_path, instance):
    """The lobby and its tickets are gone: the game server's seat says whose it is, by Discord id."""
    ann = _session(client, discord, "111", "Ann")
    _room(client, ann, deckId=_deck(db_path)["id"], opponents=["neyali"])
    _room(client, ann, start=True)
    lobbies.clear()
    renamed = _session(client, discord, "111", "Annie")
    assert _seat_of(_room(client, renamed, instance=instance).json()) == ("t10" * 4, True)


def test_your_own_seat_is_yours_from_the_lobbys_ticket(client, discord, db_path):
    """A game server that doesn't send seat tickets: the lobby kept them."""
    ann = _session(client, discord, "111", "Ann")
    _room(client, ann, deckId=_deck(db_path)["id"], opponents=["neyali"])
    _room(client, ann, start=True)
    for seat in discord.forge.seats:
        seat.pop("ticket", None)
    assert _seat_of(_room(client, ann, instance="another-activity").json()) == ("t10" * 4, True)
