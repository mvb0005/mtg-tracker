"""A card name against cards that carry it as a face: "Brainstorm" is
Brainstorm, never Harmonized Trio // Brainstorm, while a face name nothing
else has still finds its card."""

import json

import httpx
import pytest

from mtgtracker import db, deckmods, scryfall
from tests.conftest import install_transport
from tests.test_api import API, error, person, rows, snapshot
from tests.test_api import world as _world
from tests.test_multiuser import two_users  # noqa: F401

world = _world


def _card(number, name, layout="normal", type_line="Instant"):
    card = {"id": f"00000000-0000-4000-8000-{number:012}", "name": name, "set": "tst", "layout": layout,
            "collector_number": str(number), "type_line": type_line, "cmc": 1, "colors": ["U"],
            "color_identity": ["U"], "finishes": ["nonfoil"], "image_uris": {"normal": "https://img/x.jpg"}}
    if " // " in name:
        card["card_faces"] = [{"name": n} for n in name.split(" // ")]
    return card


TRIO = _card(1, "Harmonized Trio // Brainstorm", "prepare")
BRAINSTORM = _card(2, "Brainstorm")
FIRESINGER = _card(3, "Blazing Firesinger // Seething Song", "prepare")
SEETHING_SONG = _card(4, "Seething Song")
DINO_TREASURE = _card(5, "Dinosaur // Treasure", "double_faced_token", "Token Creature // Token Artifact")
TREASURE = _card(6, "Treasure", "token", "Token Artifact")
DELVER = _card(7, "Delver of Secrets // Insectile Aberration", "transform")
BRAINSTORM_ART = _card(8, "Brainstorm // Brainstorm", "art_series", "Card // Card")
BRAINSTORM_REVERSIBLE = _card(10, "Brainstorm // Brainstorm", "reversible_card", "Instant // Instant")
EVERY = (TRIO, FIRESINGER, DINO_TREASURE, DELVER, BRAINSTORM_ART, BRAINSTORM, SEETHING_SONG)


def _answer(name):
    """Scryfall's: the card with that whole name, else one with a face of it. (For "Treasure" it really
    answers Dinosaur // Treasure, so TREASURE isn't in EVERY.)"""
    wanted = name.casefold()
    return next((c for c in EVERY if c["name"].casefold() == wanted), None) or next(
        (c for c in EVERY if wanted in c["name"].casefold().split(" // ")), None)


@pytest.fixture
def scryfall_api(monkeypatch, cache_dir):
    asked = []

    def handler(request):
        if request.url.path != "/cards/collection":
            return httpx.Response(404, json={"object": "error", "details": "No cards found"})
        idents = json.loads(request.content)["identifiers"]
        asked.extend(i.get("name") or i["id"] for i in idents)
        found = [_answer(i["name"]) if "name" in i else next((c for c in EVERY if c["id"] == i["id"]), None)
                 for i in idents]
        return httpx.Response(200, json={"data": [c for c in found if c], "not_found": []})

    install_transport(monkeypatch, httpx.MockTransport(handler))
    return asked


def _names(*names):
    return [c and c["name"] for c in scryfall.fetch_collection([{"name": n} for n in names])]


def _cache(*cards):
    for card in cards:
        scryfall._cache_single(card)


@pytest.mark.parametrize(("name", "carrier", "real"), [
    ("Brainstorm", TRIO, BRAINSTORM), ("Seething Song", FIRESINGER, SEETHING_SONG),
    ("Treasure", DINO_TREASURE, TREASURE)])
def test_the_whole_name_wins_in_the_cache(scryfall_api, name, carrier, real):
    _cache(carrier, real)
    assert _names(name) == [real["name"]]
    assert scryfall_api == []


@pytest.mark.parametrize(("name", "carrier"), [
    ("Brainstorm", TRIO), ("Seething Song", FIRESINGER), ("Brainstorm", BRAINSTORM_ART),
    ("Brainstorm", BRAINSTORM_REVERSIBLE)])
def test_a_cached_card_that_only_carries_the_name_is_not_the_answer(scryfall_api, name, carrier):
    """The reported bug: the cache knew the carrier but not the card itself."""
    _cache(carrier)
    assert _names(name) == [name]
    assert scryfall_api == [name]


def test_one_answer_holding_both_cards_is_told_apart(scryfall_api):
    assert _names("Harmonized Trio", "Brainstorm", "Blazing Firesinger", "Seething Song") == [
        TRIO["name"], "Brainstorm", FIRESINGER["name"], "Seething Song"]


def test_a_face_name_no_card_has_still_finds_its_card(scryfall_api):
    assert _names("Delver of Secrets", "Insectile Aberration") == [DELVER["name"]] * 2
    scryfall_api.clear()
    assert _names("Delver of Secrets") == [DELVER["name"]]  # a front face is answered from the cache
    assert scryfall_api == []


def test_a_cached_face_is_the_answer_when_scryfall_has_nothing_else(scryfall_api):
    other = _card(9, "Front Half // Back Half", "modal_dfc")
    _cache(other)
    assert _names("Back Half") == [other["name"]]


def test_adding_brainstorm_to_a_deck(world, scryfall_api):
    _cache(TRIO)
    keen, client = world["keen"], person(world)
    before = snapshot(world)
    done = client.post(f"{API}/decks/{keen}/changes?dry_run=1", json={
        "adds": [{"name": "Brainstorm"}, {"name": "Delver of Secrets"}], "expect_version": 1})
    assert done.status_code == 200, done.text
    assert done.json()["added"] == ["Brainstorm", DELVER["name"]]
    assert snapshot(world) == before


def test_suggesting_brainstorm(world, scryfall_api):
    _cache(TRIO)
    done = person(world).post(f"{API}/decks/{world['keen']}/suggestions?dry_run=1",
                              json={"suggestions": [{"name": "Brainstorm"}]})
    assert [s["card_name"] for s in done.json()["suggestions"]] == ["Brainstorm"]


def test_a_list_with_the_carrier_leaves_your_copy_of_the_other_card_alone(world, scryfall_api):
    conn = db.connect(world["db_path"])
    lot = conn.execute("SELECT id FROM lots WHERE owner_id = 1 LIMIT 1").fetchone()[0]
    conn.execute("UPDATE lots SET card_name = 'Brainstorm' WHERE id = ?", (lot,))
    trio = deckmods.create_deck_from_list(conn, "Trio", "1 Harmonized Trio", commit=False)
    assert (trio.owned, trio.wanted) == ({}, 1)
    plain = deckmods.create_deck_from_list(conn, "Plain", "1 Brainstorm", commit=False)
    assert (sum(plain.owned.values()), plain.wanted) == (1, 0)
    queued = deckmods.import_list(conn, plain.deck_id, "1 Harmonized Trio", commit=False)
    assert (queued.planned, queued.in_deck) == ([TRIO["name"]], [])
    conn.rollback()


def test_an_add_can_name_the_exact_printing(world, scryfall_api):
    keen, client = world["keen"], person(world)
    url = f"{API}/decks/{keen}/changes"
    body = {"adds": [{"name": "Delver of Secrets"}, {"scryfall_id": BRAINSTORM["id"]}],
            "cuts": [{"name": "Counterspell"}], "expect_version": 1}
    before = snapshot(world)
    dry = client.post(f"{url}?dry_run=1", json=body)
    assert dry.status_code == 200, dry.text
    assert snapshot(world) == before
    done = client.post(url, json=body)
    assert done.json()["added"] == ["Brainstorm", DELVER["name"]]
    wants = rows(world, "SELECT card_name, scryfall_id FROM deck_wants WHERE deck_id = ? ORDER BY id", keen)
    assert wants == [
        (DELVER["name"], DELVER["id"]), ("Brainstorm", BRAINSTORM["id"])]


def test_a_printing_id_that_cannot_be_added(world, scryfall_api):
    keen, client = world["keen"], person(world)
    before = snapshot(world, restore_dir=False)

    def add(**entry):
        return client.post(f"{API}/decks/{keen}/changes", json={
            "adds": [{"name": "Brainstorm"}, entry], "expect_version": 1})
    unknown = add(scryfall_id="00000000-0000-4000-8000-000000000099")
    assert (unknown.status_code, error(unknown)["code"]) == (422, "rejected")
    assert "00000000-0000-4000-8000-000000000099" in error(unknown)["message"]
    assert add(scryfall_id="not-an-id").status_code == 422
    assert add(name="Brainstorm", scryfall_id=BRAINSTORM["id"]).status_code == 422
    assert snapshot(world, restore_dir=False) == before
