# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""Cost basis and recorded prices: the migration, the arithmetic, the API
(who may write, validation, all or nothing), and every page that shows them.
Nothing here may reach the network (`cache_dir` fails any request)."""

import html
import json
import re
import sqlite3
from datetime import date, timedelta

import pytest

from mtgtracker import db, printings, values
from mtgtracker.services import ServiceError
from mtgtracker.services import values as service
from mtgtracker.values import LotValue
from tests.test_api import (
    API,
    error,
    person,
    rows,
    snapshot,
    system,
    two_users,  # noqa: F401
    world,  # noqa: F401
)

TODAY = date.today().isoformat()
OLD = (date.today() - timedelta(days=values.OLD_AFTER_DAYS + 1)).isoformat()


def lots_on(world, deck_id):
    sql = "SELECT lot_id FROM deck_cards WHERE deck_id = ? ORDER BY lot_id"
    return [r[0] for r in rows(world, sql, deck_id)]


def money(world, lot_id):
    return rows(world, "SELECT allocated_cost_cents, price_cents, price_as_of, price_source FROM lots"
                " WHERE id = ?", lot_id)[0]


def run(world, sql, *args):
    conn = db.connect(world["db_path"])
    conn.execute(sql, args)
    conn.commit()
    conn.close()


def text_of(resp):
    assert resp.status_code == 200, resp.text
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", resp.text)))


# --- the migration ----------------------------------------------------------------

def test_migration_0022_on_a_populated_db(tmp_path):
    path = tmp_path / "v21.db"
    conn = db.connect(path)
    db.migrate(conn, target_version=21)
    insert = ("INSERT INTO lots (owner_id, card_name, acquired_date, allocated_cost_cents)"
              " VALUES (1, ?, '2026-01-01', ?)")
    conn.execute(insert, ("Sol Ring", 125))
    conn.execute(insert, ("Island", None))
    conn.commit()
    before = [tuple(r) for r in conn.execute("SELECT * FROM lots ORDER BY id")]

    assert db.migrate(conn) == len(db._migration_files())
    after = [tuple(r) for r in conn.execute("SELECT * FROM lots ORDER BY id")]
    assert after == [(*r, None, None, None) for r in before]
    # What the previous release does still works: its inserts name their columns, and deletes are plain.
    conn.execute(insert, ("Forest", 5))
    conn.execute("DELETE FROM lots WHERE card_name = 'Forest'")
    # The write log covers the new columns.
    conn.execute("UPDATE lots SET price_cents = 9,"
                 " price_as_of = '2026-12-01', price_source = 'x' WHERE id = 1")
    logged = conn.execute(
        "SELECT after_json FROM changelog WHERE tbl = 'lots' ORDER BY seq DESC").fetchone()[0]
    assert json.loads(logged)["price_as_of"] == "2026-12-01"
    for bad in ("price_cents = -1", "price_as_of = NULL", "price_source = NULL", "price_cents = NULL"):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"UPDATE lots SET {bad} WHERE id = 1")
    conn.close()


# --- arithmetic ---------------------------------------------------------------------

def test_the_gain_covers_only_copies_with_both_numbers():
    t = values.total([
        LotValue(100, 250, "2026-12-01", "Card Kingdom"),
        LotValue(300, 120, "2026-11-05", "TCGplayer"),
        LotValue(5000, None),  # no price: not a $50 loss
        LotValue(None, 9000, "2026-12-03", "Card Kingdom"),  # no basis: not a $90 gain
        LotValue(None, None),
        LotValue(0, 40, "2026-12-02", "Card Kingdom"),  # a gift has a basis of zero
    ])
    assert (t.copies, t.with_cost, t.with_price, t.with_both) == (6, 4, 4, 3)
    assert (t.cost_cents, t.price_cents, t.gain_cents) == (5400, 9410, 150 - 180 + 40)
    assert t.as_of == "2026-11-05 to 2026-12-03"
    assert t.source == "Card Kingdom, TCGplayer"


def test_nothing_recorded_is_none_not_zero():
    t = values.total([LotValue(), LotValue()])
    assert (t.cost_cents, t.price_cents, t.gain_cents, t.as_of, t.source) == (None,) * 5
    assert values.total([]).copies == 0


def test_merging_totals_is_totalling_the_lots():
    a = [LotValue(100, 250, "2026-12-01", "A"), LotValue(5, None)]
    b = [LotValue(None, 7, OLD, "B"), LotValue(None, None)]
    assert values.merge([values.total(a), values.total(b)]) == values.total(a + b)


def test_when_a_price_is_old():
    today = date(2026, 12, 31)
    assert not values.is_old("2026-12-01", today)  # exactly 30 days
    assert values.is_old("2026-11-30", today)
    assert not values.is_old(None, today)


@pytest.mark.parametrize(("typed", "cents"), [
    ("12.99", 1299), ("$1,234.5", 123450), (" 3 ", 300), (".50", 50), ("0", 0), ("", None), ("  ", None)])
def test_typed_amounts(typed, cents):
    assert service.parse_amount(typed, "a price") == cents


@pytest.mark.parametrize("typed", ["-1", "1.234", "abc", "NaN", "1e3", "Infinity", "1.2.3"])
def test_bad_typed_amounts(typed):
    with pytest.raises(ServiceError):
        service.parse_amount(typed, "a price")


# --- PATCH /lots/{id} ------------------------------------------------------------------

def test_patch_a_lot(world):
    client, lot = person(world), world["my_lot"]
    resp = client.patch(f"{API}/lots/{lot}", json={"cost_cents": 1299})
    assert resp.status_code == 200, resp.text
    assert resp.json()["cost_cents"] == 1299
    assert resp.json()["price_cents"] is None
    resp = client.patch(f"{API}/lots/{lot}", json={"price_cents": 1000, "price_as_of": "2026-12-01"})
    assert resp.json()["gain_cents"] == -299
    assert money(world, lot) == (1299, 1000, "2026-12-01", "Card Kingdom")  # the cost stays
    client.patch(f"{API}/lots/{lot}", json={"price_cents": None})
    assert money(world, lot) == (1299, None, None, None)
    client.patch(f"{API}/lots/{lot}", json={
        "cost_cents": None, "price_cents": 5, "price_source": "TCGplayer"})
    assert money(world, lot) == (None, 5, TODAY, "TCGplayer")


@pytest.mark.parametrize("body", [
    {}, {"cost_cents": -1}, {"cost_cents": 1.5}, {"cost_cents": "100"}, {"cost_cents": True},
    {"cost_cents": 10**9}, {"cost": 100}, {"price_as_of": "2026-01-01"}, {"price_cents": -5},
    {"price_cents": None, "price_as_of": "2026-01-01"}, {"price_cents": 5, "price_as_of": "12/01/2026"},
    {"price_cents": 5, "price_as_of": (date.today() + timedelta(days=2)).isoformat()},
    {"price_cents": 5, "price_source": "x" * 61}, {"price_cents": 5, "price_source": "a\u0000b"},
])
def test_patch_refuses_bad_input(world, body):
    before = snapshot(world)
    resp = person(world).patch(f"{API}/lots/{world['my_lot']}", json=body)
    assert resp.status_code == 422, resp.text
    assert error(resp)["message"]
    assert snapshot(world) == before


def _writes(world, lot):
    return [("PATCH", f"/lots/{lot}", {"cost_cents": 1}),
            ("POST", "/lots/costs", {"updates": [{"lot_id": world["my_lot"], "cost_cents": 1},
                                                 {"lot_id": lot, "cost_cents": 1}]}),
            ("POST", "/lots/prices", {"updates": [{"lot_id": world["my_lot"], "price_cents": 1},
                                                  {"lot_id": lot, "price_cents": 1}]})]


def test_only_the_owner_may_write(world):
    """Someone else's card is 403 and an unknown one 404, for each endpoint,
    and the caller's own card in the same request isn't written either."""
    before = snapshot(world)
    for lot, status in ((world["friend_lots"][0], 403), (999999, 404)):
        for method, path, body in _writes(world, lot):
            resp = person(world).request(method, API + path, json=body)
            assert resp.status_code == status, (path, resp.text)
    assert snapshot(world) == before
    cross = person(world).patch(f"{API}/lots/{world['my_lot']}", json={"cost_cents": 1},
                                headers={"Origin": "https://evil.example"})
    assert cross.status_code == 403
    assert snapshot(world) == before


def test_a_system_actor_writes_for_its_principal_only(world):
    mine, theirs = world["my_lot"], world["friend_lots"][0]
    assert system(world, act_for=1).patch(f"{API}/lots/{mine}", json={"cost_cents": 7}).status_code == 200
    assert system(world, act_for=1).patch(f"{API}/lots/{theirs}", json={"cost_cents": 7}).status_code == 403
    friend = world["friend"].id
    resp = system(world, act_for=friend).patch(f"{API}/lots/{theirs}", json={"cost_cents": 7})
    assert resp.status_code == 200
    audit = rows(world, "SELECT actor_id, principal_id, action FROM audit_log ORDER BY id DESC LIMIT 1")
    assert audit == [(world["claude"].id, friend, "edit_lot")]


def test_a_sold_card_keeps_its_numbers(world):
    lot = world["my_lot"]
    run(world, "INSERT INTO dispositions (lot_id, disposition_type, disposed_at)"
        " VALUES (?, 'sold', '2026-12-01')", lot)
    before = snapshot(world, restore_dir=False)
    for method, path, body in _writes(world, lot):
        if path != f"/lots/{lot}":
            body = {"updates": body["updates"][1:]}
        resp = person(world).request(method, API + path, json=body)
        assert (resp.status_code, error(resp)["code"]) == (409, "lot_disposed"), resp.text
    assert snapshot(world, restore_dir=False) == before


# --- the bulk calls -------------------------------------------------------------------------

def test_bulk_costs(world):
    a, b, c = lots_on(world, world["keen"])[:3]
    c_before = money(world, c)
    resp = person(world).post(f"{API}/lots/costs", json={"updates": [
        {"lot_id": a, "cost_cents": 0}, {"lot_id": b, "cost_cents": None}]})
    assert resp.status_code == 200, resp.text
    assert resp.json()["updated"] == 2
    assert resp.json()["notice"] == "Set the cost basis of 1 card. Cleared the cost basis of 1 card."
    assert (money(world, a)[0], money(world, b)[0], money(world, c)) == (0, None, c_before)


def test_bulk_prices_share_a_day_and_source_unless_a_row_has_its_own(world):
    a, b, c = lots_on(world, world["keen"])[:3]
    resp = person(world).post(f"{API}/lots/prices", json={
        "as_of": "2026-12-01", "source": " Mox  Boarding House ", "updates": [
            {"lot_id": a, "price_cents": 100},
            {"lot_id": b, "price_cents": 200, "as_of": "2026-11-15", "source": "TCGplayer"},
            {"lot_id": c, "price_cents": None}]})
    assert resp.status_code == 200, resp.text
    assert money(world, a)[1:] == (100, "2026-12-01", "Mox Boarding House")
    assert money(world, b)[1:] == (200, "2026-11-15", "TCGplayer")
    assert money(world, c)[1:] == (None, None, None)
    resp = person(world).post(f"{API}/lots/prices", json={"updates": [{"lot_id": a, "price_cents": 1}]})
    assert money(world, a)[1:] == (1, TODAY, "Card Kingdom")


def test_bulk_is_all_or_nothing(world):
    a, b = lots_on(world, world["keen"])[:2]
    before = snapshot(world)
    for path, key in (("costs", "cost_cents"), ("prices", "price_cents")):
        for second in ({"lot_id": a, key: 5}, {"lot_id": b, key: -5}, {"lot_id": b}, {"lot_id": b, key: 1.5}):
            resp = person(world).post(f"{API}/lots/{path}", json={"updates": [{"lot_id": a, key: 5}, second]})
            assert resp.status_code == 422, resp.text
        assert person(world).post(f"{API}/lots/{path}", json={"updates": []}).status_code == 422
    resp = person(world).post(f"{API}/lots/prices", json={"updates": [
        {"lot_id": a, "price_cents": 5}, {"lot_id": b, "price_cents": 5, "as_of": "2999-01-01"}]})
    assert resp.status_code == 422
    assert snapshot(world) == before


def test_dry_runs_leave_no_trace(world):
    a = world["my_lot"]
    before = snapshot(world)
    for path, body in (("costs", {"updates": [{"lot_id": a, "cost_cents": 5}]}),
                       ("prices", {"updates": [{"lot_id": a, "price_cents": 5}]}),
                       ("costs/from-prices", {"deck_id": world["keen"]})):
        resp = person(world).post(f"{API}/lots/{path}?dry_run=1", json=body)
        assert resp.status_code == 200, resp.text
        assert resp.json()["dry_run"] is True
    assert person(world).patch(f"{API}/lots/{a}?dry_run=1", json={"cost_cents": 5}).json()["cost_cents"] == 5
    assert snapshot(world) == before


# --- the price becomes the cost basis --------------------------------------------------------

def _three(world):
    """a: price and cost; b: price, no cost; c: neither."""
    a, b, c = lots_on(world, world["keen"])[:3]
    run(world, "UPDATE lots SET allocated_cost_cents = NULL WHERE id IN (?, ?)", b, c)
    run(world, "UPDATE lots SET allocated_cost_cents = 111 WHERE id = ?", a)
    person(world).post(f"{API}/lots/prices", json={"updates": [
        {"lot_id": a, "price_cents": 500}, {"lot_id": b, "price_cents": 600}]})
    return a, b, c


def test_costs_from_prices_fills_gaps_and_overwrites_only_when_asked(world):
    a, b, c = _three(world)
    resp = person(world).post(f"{API}/lots/costs/from-prices", json={"deck_id": world["keen"]})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["set"], resp.json()["kept"], resp.json()["lot_ids"]) == (1, 1, [b])
    assert [money(world, i)[0] for i in (a, b, c)] == [111, 600, None]
    resp = person(world).post(f"{API}/lots/costs/from-prices",
                              json={"deck_id": world["keen"], "overwrite": True})
    assert (resp.json()["set"], resp.json()["kept"]) == (2, 0)
    assert [money(world, i)[0] for i in (a, b, c)] == [500, 600, None]


def test_costs_from_prices_for_an_import_and_a_purchase(world):
    client = person(world)
    run(world, "INSERT INTO collection_imports (id, owner_id, sha256, format, card_count,"
        " imported_by, imported_at) VALUES (5, 1, 'x', 'names', 1, 1, '2026-12-01')")
    run(world, "INSERT INTO lots (id, owner_id, card_name, acquired_date, collection_import_id, price_cents,"
        " price_as_of, price_source) VALUES"
        " (9001, 1, 'Opt', '2026-12-01', 5, 35, '2026-12-01', 'Card Kingdom')")
    assert client.post(f"{API}/lots/costs/from-prices", json={"import_id": 5}).json()["lot_ids"] == [9001]
    txn = rows(world, "SELECT transaction_id FROM lots WHERE id = ?", world["my_lot"])[0][0]
    client.patch(f"{API}/lots/{world['my_lot']}", json={"price_cents": 77})
    resp = client.post(f"{API}/lots/costs/from-prices", json={"purchase_id": txn, "overwrite": True})
    assert resp.json()["lot_ids"] == [world["my_lot"]]


def test_costs_from_prices_scopes_and_permissions(world):
    client, friend = person(world), person(world, world["friend"].id)
    txn = rows(world, "SELECT id FROM transactions LIMIT 1")[0][0]
    url = f"{API}/lots/costs/from-prices"
    assert client.post(url, json={}).status_code == 422
    assert client.post(url, json={"deck_id": 1, "import_id": 1}).status_code == 422
    assert client.post(url, json={"deck_id": world["friend_deck"]}).status_code == 403
    assert client.post(url, json={"deck_id": 9999}).status_code == 404
    assert client.post(url, json={"import_id": 9999}).status_code == 404
    assert friend.post(url, json={"purchase_id": txn}).status_code == 404  # purchases are private


# --- a price is for one printing and finish ----------------------------------------------------

def test_another_printing_or_finish_clears_the_price_but_not_the_cost(world, cache_dir):
    conn = db.connect(world["db_path"])
    lot, name = conn.execute(
        "SELECT id, card_name FROM lots WHERE scryfall_id IS NOT NULL AND owner_id = 1 LIMIT 1").fetchone()
    cost = conn.execute("SELECT allocated_cost_cents FROM lots WHERE id = ?", (lot,)).fetchone()[0]
    card = conn.execute("SELECT * FROM lots WHERE id = ?", (lot,)).fetchone()
    price = "UPDATE lots SET price_cents = 5, price_as_of = '2026-12-01', price_source = 'x' WHERE id = ?"
    price_of = lambda: conn.execute("SELECT price_cents FROM lots WHERE id = ?", (lot,)).fetchone()[0]  # noqa: E731
    pin = {"lot_id": lot, "set": card["set_code"], "collector_number": card["collector_number"]}

    conn.execute(price, (lot,))
    printings.set_lots(conn, 1, pins=[pin], defaults=[])
    assert price_of() == 5, name  # the same printing again
    printings.set_lots(conn, 1, pins=[], defaults=[lot])
    assert price_of() is None
    conn.execute(price, (lot,))
    printings.set_lots(conn, 1, pins=[], defaults=[lot])
    assert price_of() == 5  # it already had none
    printings.set_lots(conn, 1, pins=[pin], defaults=[])
    assert price_of() is None
    conn.execute(price, (lot,))
    values.forget_price_of_another_printing(conn, lot, card["scryfall_id"], "etched")
    assert price_of() is None
    assert conn.execute("SELECT allocated_cost_cents FROM lots WHERE id = ?", (lot,)).fetchone()[0] == cost
    conn.close()


# --- reads over the API ------------------------------------------------------------------------------

MONEY = ("cost_cents", "price_cents", "price_as_of", "price_source", "price_old", "gain_cents")


def test_deck_and_collection_json_carry_the_numbers_for_their_owner(world):
    a, b, _c = _three(world)
    client = person(world)
    client.patch(f"{API}/lots/{b}", json={"price_cents": 600, "price_as_of": OLD})
    deck = client.get(f"{API}/decks/{world['keen']}").json()
    card = next(x for x in deck["cards"] if x["lot_id"] == a)
    assert [card[k] for k in MONEY] == [111, 500, TODAY, "Card Kingdom", False, 389]
    v, n = deck["value"], len(deck["cards"])
    assert (v["copies"], v["with_cost"], v["without_cost"], v["with_price"], v["without_price"]) == (
        n, n - 2, 2, 2, n - 2)
    assert (v["price_cents"], v["gain_cents"], v["gain_copies"], v["old_prices"]) == (1100, 389, 1, 1)
    assert (v["price_as_of_oldest"], v["price_as_of_newest"]) == (OLD, TODAY)
    coll = client.get(f"{API}/collection").json()
    assert next(x for x in coll["lots"] if x["lot_id"] == b)["price_old"] is True
    assert coll["value"]["price_cents"] == 1100


def test_a_friend_never_sees_money(world):
    _three(world)
    friend = person(world, world["friend"].id)
    keen = world["keen"]
    for body in (friend.get(f"{API}/decks/{keen}").json(), friend.get(f"{API}/collection?owner=1").json()):
        assert "value" not in body
        for lot in body.get("cards") or body["lots"]:
            assert not set(lot) & set(MONEY)
    deck = f"/decks/{keen}"
    for path in (deck, f"{deck}?view=list", f"{deck}/versions/1", f"{deck}/export",
                 "/people/1/cards", "/people/1/cards?view=list"):
        page = friend.get(path)
        assert page.status_code == 200, path
        assert "$" not in text_of(page), path
        for payload in re.findall(r"data-card='([^']*)'", page.text):
            card = json.loads(html.unescape(payload))
            assert (card["value"], card["value_url"], card["cost"]) == (None, None, "—"), path
    for path in (f"/values?in=deck-{keen}", "/values?in=deck-999", "/values?in=nonsense"):
        assert friend.get(path).status_code in (403, 404)


# --- pages --------------------------------------------------------------------------------------------

def test_deck_page_shows_totals_rows_and_an_old_marker(world):
    a, b, _c = _three(world)
    client, keen = person(world), world["keen"]
    n = len(lots_on(world, keen))
    page = text_of(client.get(f"/decks/{keen}?view=list"))
    assert "Price $11.00" in page
    assert "Gain / loss +$3.89" in page
    assert f"Cost basis on {n - 2} of {n} owned cards, 2 without." in page
    assert f"Recorded price on 2, {n - 2} without: Card Kingdom, as of {TODAY}." in page
    assert "Gain covers the 1 with both." in page
    assert "cost none · no price" in page
    assert "days old" not in page
    client.patch(f"{API}/lots/{b}", json={"price_cents": 600, "price_as_of": OLD})
    page = text_of(client.get(f"/decks/{keen}?view=list"))
    assert "1 over 30 days old" in page
    assert f"as of {OLD} to {TODAY}" in page
    name = rows(world, "SELECT card_name FROM lots WHERE id = ?", a)[0][0]
    raw = client.get(f"/decks/{keen}").text
    cards = [json.loads(html.unescape(p)) for p in re.findall(r"data-card='([^']*)'", raw)]
    mine = next(c for c in cards if c["name"] == name)
    assert mine["value"]["gain"] == "+$3.89"
    assert mine["value"]["as_of"] == TODAY


def test_deck_page_with_no_prices_says_so(world):
    page = text_of(person(world).get(f"/decks/{world['keen']}"))
    assert "Price —" in page
    assert "No price recorded yet." in page


def test_cards_page_merges_copies(world):
    lots = [r[0] for r in rows(world, "SELECT id FROM lots WHERE card_name = 'Sol Ring' AND owner_id = 1")]
    assert len(lots) == 2
    client = person(world)
    client.post(f"{API}/lots/costs", json={"updates": [{"lot_id": i, "cost_cents": 100} for i in lots]})
    client.patch(f"{API}/lots/{lots[0]}", json={"price_cents": 150})
    page = text_of(client.get("/cards?view=list&q=Sol Ring"))
    assert f"cost $2.00 · price $1.50 on 1 of 2 ({TODAY}) · +$0.50 on 1 of 2" in page


def _form(page):
    fields = {}
    for tag in re.findall(r"<input[^>]*>", page.text.split('class="value-form"')[1].split("</form>")[0]):
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', tag))
        if attrs.get("type") != "checkbox":
            fields[html.unescape(attrs["name"])] = html.unescape(attrs["value"])
    return fields


def test_values_page_saves_only_what_changed(world):
    a, b, c = _three(world)
    client, within = person(world), f"deck-{world['keen']}"
    form = _form(client.get(f"/values?in={within}"))
    assert form[f"cost|{a}"] == "1.11"
    assert form[f"price|{c}"] == ""
    run(world, "UPDATE lots SET allocated_cost_cents = 222 WHERE id = ?", a)  # changed elsewhere meanwhile
    form.update({f"cost|{b}": "$3", f"price|{c}": "4.50", "as_of": "2026-12-01", "source": "Mox"})
    resp = client.post("/values", data=form, follow_redirects=False)
    assert resp.status_code == 303, resp.text
    assert money(world, a) == (222, 500, TODAY, "Card Kingdom")
    assert money(world, b) == (300, 600, TODAY, "Card Kingdom")
    assert money(world, c) == (None, 450, "2026-12-01", "Mox")
    form = {**_form(client.get(f"/values?in={within}")), "redate": "1", "as_of": "2026-12-02"}
    run(world, "UPDATE lots SET price_cents = 777 WHERE id = ?", b)  # changed elsewhere meanwhile
    run(world, "UPDATE lots SET price_cents = NULL, price_as_of = NULL, price_source = NULL WHERE id = ?", a)
    client.post("/values", data=form)
    # A new day only: each keeps its own amount and source, and a price cleared meanwhile stays cleared.
    assert money(world, a) == (222, None, None, None)
    assert money(world, b)[1:] == (777, "2026-12-02", "Card Kingdom")
    assert money(world, c)[1:] == (450, "2026-12-02", "Mox")
    form = _form(client.get(f"/values?in={within}"))
    assert "Nothing changed." in text_of(client.post("/values", data=form))


def test_values_page_keeps_what_was_typed_when_one_amount_is_wrong(world):
    a, b, _c = _three(world)
    client = person(world)
    form = _form(client.get(f"/values?in=deck-{world['keen']}"))
    form.update({f"cost|{a}": "9.99", f"cost|{b}": "lots"})
    before = snapshot(world)
    resp = client.post("/values", data=form)
    assert resp.status_code == 400
    assert "a cost basis should be an amount like 12.99" in resp.text
    assert 'value="9.99"' in resp.text
    assert 'value="lots"' in resp.text
    assert snapshot(world) == before


def test_values_page_guards_every_posted_card(world):
    theirs = world["friend_lots"][0]
    before = snapshot(world)
    for name in ("cost", "price"):
        resp = person(world).post("/values", data={f"{name}|{theirs}": "1", f"{name}|{world['my_lot']}": "1"})
        assert resp.status_code == 403
    resp = person(world).post("/values/from-prices", data={"in": f"deck-{world['friend_deck']}"})
    assert resp.status_code == 403
    assert snapshot(world) == before


def test_values_page_filters_pages_and_sets_costs_from_prices(world):
    _a, b, c = _three(world)
    client, within = person(world), f"deck-{world['keen']}"
    ids = lambda q: {int(i) for i in re.findall(r'name="cost\|(\d+)"', client.get(f"/values?{q}").text)}  # noqa: E731
    assert ids(f"in={within}&show=no-cost") == {b, c}
    assert c in ids(f"in={within}&show=no-price")
    assert b not in ids(f"in={within}&show=no-price")
    assert ids(f"in={within}&show=old") == set()
    everything = {r[0] for r in rows(world, "SELECT id FROM lots WHERE owner_id = 1")}
    assert len(ids("")) == 150
    assert ids("") | ids("page=2") == everything
    page = text_of(client.post("/values/from-prices", data={"in": within}))
    assert "Set the cost basis of 1 card from the recorded price." in page
    assert money(world, b)[0] == 600


def test_transaction_page_says_when_edited_costs_no_longer_add_up(world):
    run(world, "UPDATE transactions SET source = 'manual'")
    txn = rows(world, "SELECT transaction_id FROM lots WHERE id = ?", world["my_lot"])[0][0]
    client = person(world)
    assert "no longer add up" not in text_of(client.get(f"/transactions/{txn}"))
    client.patch(f"{API}/lots/{world['my_lot']}", json={"cost_cents": 99999})
    assert "no longer add up" in text_of(client.get(f"/transactions/{txn}"))
