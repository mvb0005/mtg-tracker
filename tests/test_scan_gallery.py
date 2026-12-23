"""scripts/scan_gallery.py: which cards a --cards file puts in the gallery (no network, no pictures)."""

import importlib.util
import json
from pathlib import Path

import httpx
import pytest

from mtgtracker import scryfall

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scan_gallery.py"


@pytest.fixture
def gallery():
    spec = importlib.util.spec_from_file_location("scan_gallery", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def card(id, set="aaa", art=None, **extra):
    return {"id": id, "name": "Forest", "set": set, "illustration_id": art or f"art-{id}",
            "image_status": "highres_scan", **extra}


def test_every_picture_of_a_card_is_used(gallery):
    one = {"name": "A", "image_uris": {"normal": "a"}}
    two = {"name": "B // C", "card_faces": [{"name": "B", "image_uris": {"normal": "b"}},
                                            {"name": "C", "image_uris": {"normal": "c"}}]}
    assert list(gallery.faces(one)) == [(0, "A", "a")]
    assert list(gallery.faces(two)) == [(0, "B", "b"), (1, "C", "c")]


def test_a_bare_name_gets_one_printing_per_illustration(gallery):
    prints = [card("1", art="x"), card("2", art="x"), card("3", art="y"), card("4", art="owned"),
              card("5", image_status="placeholder")]
    picked, total = gallery.distinct_art(prints, [card("0", set="zzz", art="owned")], 10)
    assert [c["id"] for c in picked] == ["1", "3"]
    assert total == 2


def test_the_cap_keeps_sets_already_in_the_list_first_then_the_newest(gallery):
    prints = [card("new", "n"), card("mid", "m"), card("owned set", "o"), card("old", "p")]
    picked, total = gallery.distinct_art(prints, [card("0", "o")], 3)
    assert [c["id"] for c in picked] == ["owned set", "new", "mid"]
    assert total == 4


def test_cards_without_an_illustration_id_are_not_the_same_art(gallery):
    prints = [card("1", illustration_id=None), card("2", illustration_id=None)]
    assert len(gallery.distinct_art(prints, [], 10)[0]) == 2
    assert gallery.artwork({"id": "3", "card_faces": [{"illustration_id": "front"}, {}]}) == "front"


def test_a_list_asks_in_batches_and_says_what_is_missing(gallery, monkeypatch, tmp_path, capsys):
    ids = [f"id-{n}" for n in range(80)]
    asked = []

    def scryfall_says(request):
        if request.url.path == "/cards/collection":
            batch = [i["id"] for i in json.loads(request.content)["identifiers"]]
            asked.append(len(batch))
            found = [card(i, image_status="missing" if i == "id-1" else "lowres")
                     for i in batch if i != "id-0"]
            return httpx.Response(200, json={"data": found})
        if "page=2" in str(request.url):
            return httpx.Response(200, json={"data": [card("p2")]})
        if "Nothing" in request.url.params["q"]:
            return httpx.Response(404, json={})
        assert request.url.params["q"] == '!"Forest" game:paper'
        return httpx.Response(200, json={
            "data": [card("p1")], "next_page": "https://api.scryfall.com/cards/search?q=x&page=2"})

    real, transport = httpx.Client, httpx.MockTransport(scryfall_says)
    monkeypatch.setattr(httpx, "Client", lambda **kw: real(transport=transport, **kw))
    monkeypatch.setattr(scryfall, "CACHE_DIR", tmp_path)
    cards = gallery.listed_cards({"ids": ids + ids[:3], "names": ["Forest", "Nothing"]}, 60)
    assert asked == [75, 5]
    assert [c["id"] for c in cards] == [*ids[2:], "p1", "p2"]
    said = capsys.readouterr().out
    assert "NOT FOUND: id-0" in said
    assert "NO PICTURE: id-1" in said
    assert "78 of 80 ids" in said
    assert "NOT FOUND: Nothing" in said
