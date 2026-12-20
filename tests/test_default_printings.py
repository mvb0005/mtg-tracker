"""A printing is optional: a card with none chosen shows its default printing,
nothing nags about it, and the Printings page and POST /api/v1/printings
override any owned card's printing or put it back on the default."""

import json
import re

import httpx
import pytest
from fastapi.testclient import TestClient

from mtgtracker import cardinfo, db, printings, restore, scryfall
from mtgtracker.importers.collection_csv import import_collection
from mtgtracker.web.app import create_app
from tests.conftest import install_transport
from tests.test_api import API, error, person, rows, snapshot, system
from tests.test_multiuser import two_users  # noqa: F401
from tests.test_system_user import world  # noqa: F401

SOL_286 = "FDC #286"


@pytest.fixture
def client(db_path, cache_dir):
    with TestClient(create_app(db_path)) as c:
        yield c


def _sol(conn, deck="Keen Engineering") -> int:
    return conn.execute(
        "SELECT lots.id FROM lots JOIN deck_cards ON deck_cards.lot_id = lots.id"
        " JOIN decks ON decks.id = deck_cards.deck_id WHERE lots.card_name = 'Sol Ring' AND decks.name = ?",
        (deck,),
    ).fetchone()[0]


def _id(name: str, number: str) -> str:
    return next(c["id"] for c in printings.find_printings(name) if c["collector_number"] == number)


def _printing(conn, lot_id):
    return tuple(conn.execute(
        "SELECT set_code, collector_number, finish, scryfall_id IS NOT NULL FROM lots WHERE id = ?", (lot_id,)
    ).fetchone())


def _fake_set(cache_dir, code: str, cards: list[dict]) -> None:
    (cache_dir / f"{code}.json").write_text(json.dumps(cards))


def _bolt(code: str, number: str, released: str, **extra) -> dict:
    return {"id": f"{code}-{number}", "name": "Lightning Bolt", "set": code, "collector_number": number,
            "released_at": released, "finishes": ["nonfoil", "foil"],
            "image_uris": {"normal": f"https://img/{code}/{number}.jpg"}, **extra}


# --- the default printing ---------------------------------------------------------------

def test_default_printing_prefers_the_finish_then_no_promo_then_the_newest(cache_dir):
    _fake_set(cache_dir, "aaa", [_bolt("aaa", "10", "2010-01-01"), _bolt("aaa", "9", "2010-01-01")])
    _fake_set(cache_dir, "zzz", [
        _bolt("zzz", "1", "2024-01-01"),
        _bolt("zzz", "2", "2025-06-01", promo_types=["prerelease"]),
        _bolt("zzz", "3", "2026-01-01", finishes=["etched"]),
    ])
    assert cardinfo.default_printing("Lightning Bolt")["id"] == "zzz-1"  # newest regular nonfoil
    assert cardinfo.default_printing("lightning bolt", "etched")["id"] == "zzz-3"  # the finish comes first
    assert cardinfo.default_printing("Nope") is None
    (cache_dir / "zzz.json").unlink()
    scryfall.invalidate_cache()
    assert cardinfo.default_printing("Lightning Bolt")["id"] == "aaa-9"  # same day: 9 before 10


def test_lookup_says_which_printing_is_shown_and_whether_it_was_chosen(cache_dir):
    shown = cardinfo.lookup(None, "Sol Ring", "nonfoil")
    assert (shown.exact, shown.set_code, shown.collector_number) == (False, "fdc", "286")
    assert shown.printing == SOL_286
    assert shown.scryfall_id == cardinfo.default_printing("Sol Ring")["id"]
    promo = cardinfo.lookup(_id("Sol Ring", "2"), "Sol Ring", "nonfoil")  # a chosen printing wins
    assert (promo.exact, promo.printing) == (True, "FDC #2")
    nothing = cardinfo.lookup(None, "Island")  # no printing cached at all
    assert (nothing.printing, nothing.scryfall_id) == (None, None)


# --- printings: any lot, and back to the default ----------------------------------------------

def test_reset_goes_back_to_the_default_and_keeps_the_finish(db_path, cache_dir):
    conn = db.connect(db_path)
    lot = _sol(conn)
    printings.assign(conn, lot, [(_id("Sol Ring", "2"), "foil", 1)])
    assert _printing(conn, lot) == ("fdc", "2", "foil", 1)

    assert printings.reset(conn, lot) == 1
    assert _printing(conn, lot) == (None, None, "foil", 0)
    assert printings.group_for_lot(conn, lot).chosen is False
    with pytest.raises(printings.PrintingError, match="already shows its default"):
        printings.reset(conn, lot)
    with pytest.raises(printings.PrintingError, match="doesn't exist"):
        printings.reset(conn, 10**9)


def test_reset_can_take_part_of_a_group_and_commit_false_leaves_it_open(db_path, cache_dir):
    _fake_set(cache_dir, "fdn", [{"id": "isl", "name": "Island", "set": "fdn", "collector_number": "272",
                                  "finishes": ["nonfoil"]}])
    conn = db.connect(db_path)
    lot = conn.execute("SELECT MIN(id) FROM lots WHERE card_name = 'Island'").fetchone()[0]
    printings.assign(conn, lot, [("isl", "nonfoil", 10)])
    chosen = printings.group_for_lot(conn, lot)
    assert (chosen.qty, chosen.chosen) == (10, True)  # the other 24 are their own (default) group

    with pytest.raises(printings.PrintingError, match="there are 10 here"):
        printings.reset(conn, lot, 11)
    assert printings.reset(conn, lot, 4, commit=False) == 4
    assert printings.group_for_lot(conn, chosen.lot_ids[4]).qty == 6
    conn.rollback()
    assert printings.group_for_lot(conn, lot).qty == 10


def test_groups_filter_by_choice_and_name_and_count(db_path, cache_dir):
    conn = db.connect(db_path)
    total = conn.execute("SELECT COUNT(*) FROM lots WHERE owner_id = 1").fetchone()[0]
    chosen_before = printings.counts(conn, 1)["chosen"]
    lot = _sol(conn)
    default_group = next(g for g in printings.groups(conn, 1, q="sol r") if g["lot_id"] == lot)
    assert (default_group["chosen"], default_group["shown"].printing) == (False, SOL_286)

    printings.assign(conn, lot, [(_id("Sol Ring", "2"), "foil", 1)])
    sols = printings.groups(conn, 1, q="Sol Ring")
    assert sorted((g["chosen"], g["shown"].printing) for g in sols) == [(False, SOL_286), (True, "FDC #2")]
    assert [g["lot_id"] for g in printings.groups(conn, 1, q="sol ring", show="chosen")] == [lot]
    assert lot not in {g["lot_id"] for g in printings.groups(conn, 1, show="default")}
    assert printings.groups(conn, 1, q="100%_nothing") == []
    assert sum(g["qty"] for g in printings.groups(conn, 1)) == total
    assert printings.counts(conn, 1) == {
        "all": total, "chosen": chosen_before + 1, "default": total - chosen_before - 1}
    assert printings.groups(conn, 999) == []  # someone with no cards


def test_set_lots_overrides_any_lot_and_is_all_or_nothing(db_path, cache_dir):
    conn = db.connect(db_path)
    imported = import_collection(conn, b"Name\nSol Ring\n", owner_id=1, imported_by=1)
    [(from_import,)] = conn.execute(
        "SELECT id FROM lots WHERE collection_import_id = ?", (imported.import_id,)).fetchall()
    precon, other = _sol(conn), _sol(conn, "Reign of Dragons")
    printings.assign(conn, other, [(_id("Sol Ring", "286"), "nonfoil", 1)])

    result = printings.set_lots(conn, 1, pins=[
        {"lot_id": from_import, "set": "FDC", "collector_number": "286"},  # a lot from an import
        {"lot_id": precon, "set": "fdc", "collector_number": "0002", "finish": "foil"},  # padded number
    ], defaults=[other])  # and one that had a printing goes back
    assert [(p["lot_id"], p["set_code"], p["collector_number"], p["finish"]) for p in result["pins"]] == [
        (from_import, "fdc", "286", "nonfoil"), (precon, "fdc", "2", "foil")]
    assert result["defaults"] == [{
        "lot_id": other, "card": "Sol Ring", "finish": "nonfoil", "was_chosen": True,
        "default_printing": {"scryfall_id": _id("Sol Ring", "286"), "set": "fdc", "collector_number": "286"},
    }]
    assert _printing(conn, from_import) == ("fdc", "286", "nonfoil", 1)
    assert _printing(conn, precon) == ("fdc", "2", "foil", 1)
    assert _printing(conn, other) == (None, None, "nonfoil", 0)

    # A pin replaces a printing that was already chosen; one bad entry refuses them all.
    signet = conn.execute("SELECT id FROM lots WHERE card_name = 'Arcane Signet'").fetchone()[0]
    for pins, defaults, message in [
        ([{"lot_id": precon, "set": "fdc", "collector_number": "286"},
          {"lot_id": signet, "set": "fdc", "collector_number": "286"}], [], "FDC #286 isn't Arcane Signet"),
        ([{"lot_id": precon, "set": "fdc", "collector_number": "2", "finish": "nonfoil"}], [],
         "doesn't come in nonfoil"),
        ([{"lot_id": precon, "set": "fdc", "collector_number": "286", "finish": "shiny"}], [], "shiny"),
        ([{"lot_id": precon, "set": "fdc", "collector_number": "286"}], [precon], "more than once"),
        ([], [10**9], "isn't a card of yours"),
        ([], [], "nothing to change"),
    ]:
        with pytest.raises(printings.PrintingError, match=message):
            printings.set_lots(conn, 1, pins=pins, defaults=defaults, commit=False)
        conn.rollback()
        assert _printing(conn, precon) == ("fdc", "2", "foil", 1)
    printings.set_lots(conn, 1, pins=[{"lot_id": precon, "set": "fdc", "collector_number": "286",
                                       "finish": "nonfoil"}], defaults=[])
    assert _printing(conn, precon) == ("fdc", "286", "nonfoil", 1)
    with pytest.raises(printings.PrintingError, match="isn't a card of yours"):  # scoped to the owner
        printings.set_lots(conn, 2, pins=[], defaults=[precon])


# --- the web: no nags, and an override page ------------------------------------------------

def test_no_page_asks_for_a_printing(client, db_path):
    conn = db.connect(db_path)
    keen = conn.execute("SELECT id FROM decks WHERE name = 'Keen Engineering'").fetchone()[0]
    conn.close()
    for url in ("/", f"/decks/{keen}", f"/decks/{keen}?view=list", "/cards", "/cards?view=list",
                f"/decks/{keen}/assemble", "/printings"):
        html = client.get(url).text
        for nag in ("needs printing", "Needs your input", "Pick printing", "need a printing",
                    "needs-printing"):
            assert nag not in html, (url, nag)


def test_printings_page_lists_every_card_with_search_and_filters(client, db_path):
    page = client.get("/printings").text
    assert "<h1>Printings</h1>" in page
    assert re.search(r"All <span class=\"subtle\">200</span>", page)
    assert f"{SOL_286} · default" in page  # a card with none chosen shows its default
    assert "Lathliss, Dragon Queen" in page  # and one whose printing is known is listed too
    assert page.count("Change →") > 100

    found = client.get("/printings", params={"q": "sol ring"}).text
    assert found.count("Change →") == 2
    assert "Arcane Signet" not in found
    assert 'value="sol ring"' in found
    assert "No card of yours matches" in client.get("/printings", params={"q": "zzzz"}).text

    chosen = client.get("/printings", params={"show": "chosen", "q": "sol"}).text
    assert "Change →" not in chosen
    default = client.get("/printings", params={"show": "default"}).text
    assert "Sol Ring" in default
    assert "Lathliss, Dragon Queen" not in default
    assert client.get("/printings", params={"show": "bogus"}).status_code == 200


def test_a_card_with_a_printing_can_be_changed_and_put_back(client, db_path):
    conn = db.connect(db_path)
    lot = conn.execute("SELECT id FROM lots WHERE card_name = 'Lathliss, Dragon Queen'").fetchone()[0]
    was = _printing(conn, lot)
    assert was[3] == 1  # seeded with its printing
    page = client.get(f"/printings/{lot}").text
    assert "Printing chosen: <strong>FDC #" in page
    assert '<span class="tag ok">chosen</span>' in page
    assert "checked" in page  # its current printing is the selected radio

    back = client.post(f"/printings/{lot}/default", follow_redirects=False)
    assert back.status_code == 303
    assert back.headers["location"].startswith(f"/printings/{lot}?notice=")
    assert _printing(conn, lot) == (None, None, was[2], 0)
    after = client.get(back.headers["location"]).text
    assert "1 Lathliss, Dragon Queen back to the default printing." in after
    assert "Shown as the default printing" in after
    assert "Use the default printing" not in after

    again = client.post(f"/printings/{lot}/default", follow_redirects=False)  # already the default
    assert "error=" in again.headers["location"]
    assert client.post("/printings/999999/default").status_code == 404

    sol = _sol(conn)
    client.post(f"/printings/{sol}", data={"choice": f"{_id('Sol Ring', '286')}|nonfoil"})
    changed = client.post(f"/printings/{sol}", data={"choice": f"{_id('Sol Ring', '2')}|foil"},
                          follow_redirects=False)
    assert changed.status_code == 303  # a chosen printing is changed in place
    assert _printing(conn, sol) == ("fdc", "2", "foil", 1)
    other = client.get(f"/printings/{sol}").text
    assert "Your other copies" in other  # the Reign of Dragons Sol Ring, still on the default
    assert f"{SOL_286} · default" in other
    conn.close()


def test_someone_else_cannot_reset_your_printing(db_path, two_users):  # noqa: F811
    friend = person({"db_path": db_path}, two_users["friend"].id)
    resp = friend.post(f"/printings/{two_users['my_lot']}/default", follow_redirects=False)
    assert resp.status_code == 403


# --- the JSON API ----------------------------------------------------------------------------

def _import_sol(world) -> int:  # noqa: F811
    conn = db.connect(world["db_path"])
    summary = import_collection(conn, b"Name\nSol Ring\n", owner_id=1, imported_by=1)
    [(lot,)] = conn.execute("SELECT id FROM lots WHERE collection_import_id = ?", (summary.import_id,))
    conn.close()
    return lot


def test_api_overrides_a_lot_from_an_import_dry_run_first(world):  # noqa: F811
    client, lot = person(world), _import_sol(world)
    body = {"pins": [{"lot_id": lot, "set": "fdc", "collector_number": "2", "finish": "foil"}]}
    before = snapshot(world)
    dry = client.post(f"{API}/printings?dry_run=1", json=body)
    assert dry.status_code == 200, dry.text
    assert snapshot(world) == before  # no data, audit row, write log or restore point
    real = client.post(f"{API}/printings", json=body)
    assert real.status_code == 200, real.text
    dry_body = dry.json()
    assert dry_body.pop("dry_run") is True
    assert dry_body == real.json() == {
        "changed": 1,
        "pins": [{"lot_id": lot, "card": "Sol Ring", "scryfall_id": _id("Sol Ring", "2"),
                  "set_code": "fdc", "collector_number": "2", "finish": "foil"}],
        "defaults": [], "notice": "Set the printing of 1 card.",
    }
    assert rows(world, "SELECT set_code, collector_number, finish FROM lots WHERE id = ?", lot) == [
        ("fdc", "2", "foil")]
    [(audit_id, path, action, summary)] = rows(
        world, "SELECT id, path, action, summary_json FROM audit_log ORDER BY id DESC LIMIT 1")
    assert (path, action) == (f"{API}/printings", "override_printings")
    assert json.loads(summary)["notice"] == "Set the printing of 1 card."
    last_seq = max(r[0] for r in before["changelog"])
    assert {b for (b,) in rows(world, "SELECT DISTINCT batch_id FROM changelog WHERE seq > ?"
                               " AND tbl != 'audit_log'", last_seq)} == {audit_id}
    assert len(restore.list_points(restore.restore_dir(world["db_path"]))) == 1

    # Change it again, then back to the default: both work on a lot that has a printing.
    fixed = client.post(f"{API}/printings", json={
        "pins": [{"lot_id": lot, "set": "fdc", "collector_number": "286", "finish": "nonfoil"}]})
    assert fixed.json()["pins"][0]["collector_number"] == "286"
    back = client.post(f"{API}/printings", json={"defaults": [lot]}).json()
    assert back["notice"] == "1 card back to the default printing."
    assert back["defaults"][0]["default_printing"]["collector_number"] == "286"
    assert rows(world, "SELECT scryfall_id, set_code, collector_number, finish FROM lots WHERE id = ?",
                lot) == [(None, None, None, "nonfoil")]


def test_api_override_refusals_write_nothing(world):  # noqa: F811
    client, lot = person(world), _import_sol(world)
    theirs = world["friend_lots"][0]
    before = snapshot(world, restore_dir=False)
    good = {"lot_id": lot, "set": "fdc", "collector_number": "286"}
    for body, status, code in [
        ({"pins": [good, {"lot_id": theirs, "set": "fdc", "collector_number": "286"}]}, 403, "forbidden"),
        ({"defaults": [theirs]}, 403, "forbidden"),
        ({"defaults": [999999]}, 404, "not_found"),
        ({"pins": [good], "defaults": [lot]}, 422, "rejected"),
        ({"pins": [{**good, "collector_number": "245"}]}, 422, "rejected"),  # that's Arcane Signet
        ({"pins": [{**good, "collector_number": "2"}]}, 422, "rejected"),  # foil only
        ({}, 422, "rejected"),
        ({"pins": [{"lot_id": lot}]}, 422, "validation_error"),
        ({"pins": [good], "replace": True}, 422, "validation_error"),  # no such field here
    ]:
        resp = client.post(f"{API}/printings", json=body)
        assert (resp.status_code, error(resp)["code"]) == (status, code), body
    assert "FDC #245 isn't Sol Ring" in error(
        client.post(f"{API}/printings", json={"pins": [{**good, "collector_number": "245"}]}))["message"]
    assert snapshot(world, restore_dir=False) == before
    # The friend can't touch it either, and a signed-out caller gets nothing.
    assert person(world, world["friend"].id).post(
        f"{API}/printings", json={"pins": [good]}).status_code == 403


def test_api_a_system_actor_overrides_for_its_principal_only(world):  # noqa: F811
    lot = _import_sol(world)
    body = {"pins": [{"lot_id": lot, "set": "fdc", "collector_number": "286"}]}
    before = snapshot(world, skip=("service_credentials",))
    dry = system(world).post(f"{API}/printings?dry_run=1", json=body)
    assert (dry.status_code, dry.json()["dry_run"]) == (200, True)
    assert snapshot(world, skip=("service_credentials",)) == before
    assert system(world, act_for=world["friend"].id).post(f"{API}/printings", json=body).status_code == 403
    done = system(world).post(f"{API}/printings", json=body)  # not risky: no confirm needed
    assert done.status_code == 200, done.text
    assert rows(world, "SELECT actor_id, principal_id FROM audit_log ORDER BY id DESC LIMIT 1") == [
        (world["claude"].id, 1)]


def test_api_looks_up_a_printing_that_is_not_cached(world, monkeypatch):  # noqa: F811
    lot = _import_sol(world)
    lea = {"id": "lea-sol", "name": "Sol Ring", "set": "lea", "collector_number": "270",
           "finishes": ["nonfoil"]}
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        idents = json.loads(request.content)["identifiers"]
        assert idents == [{"set": "lea", "collector_number": "270"}]
        return httpx.Response(200, json={"data": [lea], "not_found": []})

    install_transport(monkeypatch, httpx.MockTransport(handler))
    resp = person(world).post(f"{API}/printings", json={
        "pins": [{"lot_id": lot, "set": "LEA", "collector_number": "270"}]})
    assert resp.status_code == 200, resp.text
    assert calls == ["/cards/collection"]
    assert rows(world, "SELECT scryfall_id, set_code FROM lots WHERE id = ?", lot) == [("lea-sol", "lea")]


def test_api_reads_say_which_printing_is_shown(world):  # noqa: F811
    client, keen = person(world), world["keen"]
    default = {"scryfall_id": _id("Sol Ring", "286"), "set": "fdc", "collector_number": "286"}

    def sol(deck):
        return next(c for c in deck["cards"] if c["name"] == "Sol Ring")

    card = sol(client.get(f"{API}/decks/{keen}").json())
    # needs_printing keeps its old value (a non-basic with no printing chosen); the new field says what shows.
    assert (card["scryfall_id"], card["set"], card["needs_printing"]) == (None, None, True)
    assert card["default_printing"] == default
    island = next(c for c in client.get(f"{API}/decks/{keen}").json()["cards"] if c["name"] == "Island")
    assert (island["needs_printing"], island["default_printing"]) == (False, None)  # nothing cached for it

    lots = {lot["lot_id"]: lot for lot in client.get(f"{API}/collection").json()["lots"]}
    assert lots[card["lot_id"]]["default_printing"] == default

    client.post(f"{API}/printings", json={
        "pins": [{"lot_id": card["lot_id"], "set": "fdc", "collector_number": "2", "finish": "foil"}]})
    card = sol(client.get(f"{API}/decks/{keen}").json())
    assert (card["set"], card["collector_number"], card["finish"]) == ("fdc", "2", "foil")
    assert (card["needs_printing"], card["default_printing"]) == (False, None)

    plan = client.get(f"{API}/decks/{keen}/assembly").json()
    assert all("default_printing" in line for line in plan["lines"])


def test_openapi_describes_the_override_and_the_softer_meaning(world):  # noqa: F811
    spec = person(world).get(f"{API}/openapi.json").json()
    route = spec["paths"][f"{API}/printings"]["post"]
    assert "default" in route["description"]
    assert "dry_run" in route["description"]
    assert "nothing needs doing" in spec["paths"][f"{API}/decks/{{deck_id}}"]["get"]["description"]
    assert f"{API}/purchases/{{purchase_id}}/printings" in spec["paths"]  # still there
