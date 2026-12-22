"""What each seat plays in a lobby's game: precons, imported decks, decks without a commander, and the
commander pictures both lobbies show."""

import httpx
import pytest

from mtgtracker import db
from mtgtracker.discord import routes as discord_routes
from mtgtracker.play import routes as play

from .conftest import install_transport
from .test_play import _deck, _friend, _lobby, _new_lobby, _start, forge  # noqa: F401 (fixture)

URL = "https://moxfield.com/decks/abc123"


def test_you_can_play_a_precon_yourself(client, forge, db_path):  # noqa: F811
    code = _new_lobby(client)
    picked = _lobby(client, code, deckId="neyali", opponents=["jeleva"]).json()
    assert picked["members"][0]["deck"]["name"] == "Rebellion Rising"
    assert _lobby(client, code, start=True).json()["error"] is None
    human = forge.specs[-1]["seats"][0]
    assert (human["kind"], human["opponent"], human["person"]) == ("human", "neyali", "1")
    assert "deck" not in human, "the game server has the precon's list"
    conn = db.connect(db_path)
    row = conn.execute("SELECT deck_id, deck_name FROM play_games").fetchone()
    assert tuple(row) == (None, "Rebellion Rising")
    conn.close()


def test_an_imported_deck_outlives_a_restart_and_an_ai_can_play_it(client, forge):  # noqa: F811
    code = _new_lobby(client)
    deck = _lobby(client, code, importUrl=URL).json()["members"][0]["deck"]
    play._IMPORTED.clear()  # the tracker restarted: only the file beside the database is left
    view = _lobby(client, _new_lobby(client)).json()
    assert deck["id"] in [d["id"] for d in view["decks"]]
    _start(client, "neyali", f"deck:{deck['id']}")
    ai = forge.specs[-1]["seats"][1]
    assert (ai["kind"], ai["name"]) == ("ai", "Miirym")
    assert ai["person"] == "deck:Moxfield Dragons"
    assert ai["deck"]["list"].startswith("Commander\n1 Miirym, Sentinel Wyrm")


def test_an_import_is_listed_for_everyone_who_imported_it(client, forge, db_path):  # noqa: F811
    alex, _, _ = _friend(db_path)
    names = lambda c: [d["name"] for d in _lobby(c, _new_lobby(c)).json()["decks"]]  # noqa: E731
    _lobby(client, _new_lobby(client), importUrl=URL)
    assert "Moxfield Dragons" in names(client)
    assert "Moxfield Dragons" not in names(alex)
    _lobby(alex, _new_lobby(alex), importUrl=URL)
    assert "Moxfield Dragons" in names(client)
    assert "Moxfield Dragons" in names(alex)


def test_a_deck_with_no_commander_isnt_offered(client, forge, db_path):  # noqa: F811
    conn = db.connect(db_path)
    conn.execute("UPDATE decks SET commander = NULL WHERE name = 'Reign of Dragons'")
    conn.commit()
    conn.close()
    deck = _deck(db_path)["id"]
    view = _lobby(client, _new_lobby(client), deckId=deck, opponents=[f"deck:{deck}"]).json()
    assert deck not in [d["id"] for d in view["decks"]]
    assert (view["members"][0]["deck"], view["opponents"]) == (None, [])


@pytest.fixture
def pictures(client, monkeypatch):
    """Scryfall for the commander pictures: the hosts and paths asked for, in order."""
    monkeypatch.setattr(discord_routes, "_CMD_URLS", {})
    monkeypatch.setattr(play, "_roster", (0.0, []))
    asked = []

    def scryfall(request):
        asked.append(request.url.host + request.url.path)
        if request.url.path == "/cards/collection":
            card = {"name": "Krenko, Mob Boss", "image_uris": {"normal": "https://cards.test/krenko.jpg"}}
            return httpx.Response(200, json={"data": [card]})
        if request.url.path == "/cards/named":
            return httpx.Response(404, json={})
        return httpx.Response(200, content=b"jpeg", headers={"content-type": "image/jpeg"})

    install_transport(monkeypatch, httpx.MockTransport(scryfall))
    return asked


def test_a_commanders_picture_is_fetched_once(client, pictures):
    first = client.get("/discord/api/card-img?name=Krenko, Mob Boss")
    assert (first.status_code, first.content, first.headers["content-type"]) == (200, b"jpeg", "image/jpeg")
    assert pictures == ["api.scryfall.com/cards/collection", "cards.test/krenko.jpg"]
    again = client.get("/discord/api/card-img?name=krenko, mob boss // Anything")
    assert (again.status_code, again.content) == (200, b"jpeg")
    assert len(pictures) == 2, "kept beside the database, by its front face"


def test_a_picture_nobody_has_is_not_found(client, pictures):
    assert client.get("/discord/api/card-img").status_code == 404
    assert client.get("/discord/api/card-img?name=Nobody").status_code == 404
