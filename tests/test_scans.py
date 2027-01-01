"""Saving a scanning session (services/scans.py, POST /api/v1/scan/sessions) and piles (migration 0023)."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, decks, recover
from mtgtracker.services import ServiceError, collection, scans
from mtgtracker.services.scans import Scanned
from mtgtracker.web.app import create_app

PILES = 23  # the migration
CARDS = {c["name"]: c for c in json.loads(
    (Path(__file__).parent / "fixtures" / "scryfall_fdc.json").read_text(encoding="utf-8"))}


@pytest.fixture
def conn(db_path, cache_dir):
    conn = db.connect(db_path)
    yield conn
    conn.close()


@pytest.fixture
def names():
    return [n for n, c in CARDS.items() if "nonfoil" in c["finishes"] and "etched" not in c["finishes"]][:5]


def lots(conn, *names):
    """The scanned lots of these cards: the seeded decks have copies too."""
    marks = ",".join("?" * len(names))
    return conn.execute(f"SELECT * FROM lots WHERE card_name IN ({marks})"
                        " AND collection_import_id IS NOT NULL ORDER BY id", names).fetchall()


def pile_names(conn, pile_id):
    return [lot["card_name"] for lot in scans.pile_cards(conn, pile_id)]


def save(conn, names_or_cards, session="session-1", all_new=True, **where):
    cards = [Scanned(c) if isinstance(c, str) else c for c in names_or_cards]
    return scans.save(conn, 1, session=session, cards=cards, all_new=all_new,
                      **(where or {"pile_name": "Box"}))


# --- the migration ---------------------------------------------------------

def test_migration_0023_on_a_populated_db(tmp_path):
    conn = db.connect(tmp_path / "v22.db")
    db.migrate(conn, target_version=PILES - 1)
    insert = "INSERT INTO lots (owner_id, card_name, acquired_date) VALUES (1, ?, '2026-01-01')"
    conn.execute(insert, ("Sol Ring",))
    conn.execute(insert, ("Island",))
    conn.commit()
    before = [tuple(r) for r in conn.execute("SELECT * FROM lots ORDER BY id")]

    assert db.migrate(conn, target_version=PILES) == PILES
    after = [tuple(r) for r in conn.execute("SELECT * FROM lots ORDER BY id")]
    assert after == [(*r, None, None) for r in before]
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    # What the previous release does still works: its inserts name their columns, and deletes are plain.
    conn.execute(insert, ("Forest",))
    deck = decks.create_deck(conn, "New", "2026-12-22")
    decks.add_to_deck(conn, deck, 1, equipped=True)
    conn.execute("DELETE FROM lots WHERE card_name = 'Forest'")
    logged = conn.execute(
        "SELECT before_json FROM changelog WHERE tbl = 'lots' ORDER BY seq DESC").fetchone()[0]
    assert json.loads(logged)["pile_position"] is None
    conn.close()


# --- piles -----------------------------------------------------------------

def test_the_last_card_scanned_is_on_top(conn, names):
    a, b, c = names[:3]
    result = save(conn, [a, b, b, c])
    assert pile_names(conn, result["pile_id"]) == [c, b, b, a]
    assert (result["new"], result["matched"]) == (4, 0)
    assert result["notice"] == "4 cards on the pile Box: 4 new to your collection, 0 you already had."


def test_scanning_onto_a_pile_goes_on_top_and_moves_nothing(conn, names):
    a, b, c = names[:3]
    pile = save(conn, [a, b])["pile_id"]
    before = {lot["id"]: lot["pile_position"] for lot in scans.pile_cards(conn, pile)}
    more = save(conn, [c, a], "session-2", pile_id=pile)
    assert (more["pile_id"], more["pile_name"], more["pile_cards"]) == (pile, "Box", 4)
    assert pile_names(conn, pile) == [a, c, b, a]
    after = {lot["id"]: lot["pile_position"] for lot in scans.pile_cards(conn, pile)}
    assert before.items() <= after.items()


def test_the_picks_for_a_deck_come_in_one_pass_down_the_pile(conn, names):
    """What "assemble from bulk" will ask, though it isn't built yet."""
    a, b, c, d = names[:4]
    pile = save(conn, [a, b, c, d, b])["pile_id"]
    deck = decks.create_deck(conn, "New", "2026-12-22")
    conn.executemany("INSERT INTO deck_wants (deck_id, card_name, created_at) VALUES (?, ?, '')",
                     [(deck, a), (deck, b), (deck, d)])
    picks = conn.execute(
        "SELECT card_name, MAX(pile_position) AS place FROM lots WHERE pile_id = ?"
        " AND card_name IN (SELECT card_name FROM deck_wants WHERE deck_id = ?)"
        " GROUP BY card_name ORDER BY place DESC", (pile, deck)).fetchall()
    assert [row["card_name"] for row in picks] == [b, d, a]


@pytest.mark.parametrize("how", ["add", "equip later", "dispose"])
def test_a_card_that_goes_elsewhere_leaves_the_pile(conn, names, how):
    a, b, c = names[:3]
    pile = save(conn, [a, b, c])["pile_id"]
    lot = lots(conn, b)[0]["id"]
    if how == "add":
        decks.add_to_deck(conn, 1, lot, equipped=True)
    elif how == "equip later":
        decks.add_to_deck(conn, 1, lot)
        assert pile_names(conn, pile) == [c, b, a]  # on a list, but still in the pile
        conn.execute("UPDATE deck_cards SET equipped = 1 WHERE lot_id = ?", (lot,))
    else:
        conn.execute("INSERT INTO dispositions (lot_id, disposed_at, disposition_type)"
                     " VALUES (?, '2026-12-22', 'sold')", (lot,))
    conn.commit()
    assert pile_names(conn, pile) == [c, a]
    assert tuple(conn.execute("SELECT pile_id, pile_position FROM lots WHERE id = ?", (lot,)).fetchone()) == (
        None, None)


def test_a_place_in_a_pile_is_whole_and_only_one_cards(conn, names):
    pile = save(conn, names[:2])["pile_id"]
    one, two = (lot["id"] for lot in scans.pile_cards(conn, pile))
    for sql, params in (
        ("UPDATE lots SET pile_position = NULL WHERE id = ?", (one,)),
        ("UPDATE lots SET pile_position = (SELECT pile_position FROM lots WHERE id = ?)"
         " WHERE id = ?", (two, one)),
    ):
        with pytest.raises(db.sqlite3.IntegrityError):
            conn.execute(sql, params)


def test_forgetting_a_pile_keeps_its_cards(conn, names):
    pile = save(conn, names[:3])["pile_id"]
    assert "3 cards are still in your collection" in scans.break_up(conn, pile, 1)
    assert len(lots(conn, *names[:3])) == 3
    assert scans.piles(conn, 1) == []


# --- what a scanned card becomes -------------------------------------------

def test_the_printing_is_kept_only_when_the_scanner_was_sure(conn, names):
    card = CARDS[names[0]]
    save(conn, [Scanned(names[0], card["id"]), names[1]])
    sure, unsure = lots(conn, names[0])[0], lots(conn, names[1])[0]
    assert (sure["scryfall_id"], sure["set_code"], sure["collector_number"]) == (
        card["id"], "fdc", card["collector_number"])
    assert (unsure["scryfall_id"], unsure["set_code"], unsure["collector_number"]) == (None, None, None)


def test_an_unsure_printing_still_says_which_card_it_is(conn, names):
    save(conn, [Scanned(names[0], like=CARDS[names[0]]["id"])])
    assert lots(conn, names[0])[0]["scryfall_id"] is None
    with pytest.raises(ServiceError, match="doesn't know this printing"):
        save(conn, [Scanned(names[1], like=CARDS[names[0]]["id"])], "session-2")


def test_loose_copies_are_used_before_new_cards(conn, names):
    a, b = names[:2]
    save(conn, [a], pile_name="Old")
    scans.break_up(conn, 1, 1)
    old = lots(conn, a)[0]["id"]
    result = save(conn, [a, a, b], "session-2", all_new=False)
    assert (result["matched"], result["new"]) == (1, 2)
    assert [lot["id"] for lot in scans.pile_cards(conn, result["pile_id"])][-1] == old
    again = save(conn, [a], "session-3", all_new=False)  # both are in a pile now
    assert (again["matched"], again["new"]) == (0, 1)


def test_a_copy_of_another_printing_or_in_a_deck_is_not_the_card(conn, names):
    a = names[0]
    save(conn, [Scanned(a)])
    conn.execute("UPDATE lots SET scryfall_id = 'other' WHERE card_name = ?", (a,))
    scans.break_up(conn, 1, 1)
    result = save(conn, [Scanned(a, CARDS[a]["id"])], "session-2", all_new=False)
    assert result["matched"] == 0
    in_a_deck = conn.execute(
        "SELECT card_name FROM lots JOIN deck_cards ON lot_id = lots.id LIMIT 1").fetchone()[0]
    assert save(conn, [in_a_deck], "session-3", all_new=False)["matched"] == 0


def test_a_card_marked_foil_is_never_a_nonfoil_copy(conn, names):
    a = names[0]
    save(conn, [a])
    scans.break_up(conn, 1, 1)
    assert save(conn, [Scanned(a, None, "foil")], "session-2", all_new=False)["matched"] == 0
    scans.break_up(conn, 1, 1)  # ids are reused: the newest pile is 1 again
    assert save(conn, [a, a], "session-3", all_new=False)["matched"] == 2  # not marked: it may be the foil


@pytest.mark.parametrize(("card", "says"), [
    (lambda n: Scanned(n[1], CARDS[n[0]]["id"]), "doesn't know this printing"),
    (lambda n: Scanned(n[0], CARDS[n[0]]["id"], "etched"), "doesn't come in etched"),
])
def test_a_wrong_card_refuses_the_whole_session(conn, names, card, says):
    before = conn.execute("SELECT COUNT(*) FROM lots").fetchone()[0]
    with pytest.raises(ServiceError, match=says):
        save(conn, [names[2], card(names)])
    assert conn.execute("SELECT COUNT(*) FROM lots").fetchone()[0] == before
    assert conn.execute("SELECT COUNT(*) FROM collection_imports").fetchone()[0] == 0


def test_a_retry_adds_nothing(conn, names):
    save(conn, names[:2])
    with pytest.raises(scans.AlreadySaved):
        save(conn, names[:2])
    assert len(lots(conn, *names[:2])) == 2
    save(conn, names[:2], "session-2")  # the same cards on purpose
    assert len(lots(conn, *names[:2])) == 4


def test_a_scan_is_an_import_and_can_be_undone(conn, names):
    result = save(conn, names[:3])
    row = conn.execute("SELECT * FROM collection_imports").fetchone()
    assert (row["format"], row["card_count"], row["id"]) == ("scan", 3, result["import_id"])
    collection.delete_import(conn, result["import_id"])
    assert lots(conn, *names[:3]) == []
    assert pile_names(conn, result["pile_id"]) == []


# --- into a deck -----------------------------------------------------------

def deck_state(conn, deck):
    on = conn.execute("SELECT card_name, equipped FROM deck_cards JOIN lots ON lots.id = lot_id"
                      " WHERE deck_id = ? ORDER BY card_name", (deck,)).fetchall()
    wants = conn.execute("SELECT card_name FROM deck_wants WHERE deck_id = ?", (deck,)).fetchall()
    return [tuple(row) for row in on], [row[0] for row in wants]


def test_scanning_into_a_deck(conn, names):
    """A card on the list stays, a wanted one is filled, the rest are added, as one version."""
    a, b, c = sorted(names[:3])
    deck = decks.create_deck(conn, "New", "2026-12-22")
    save(conn, [a], deck_id=deck)
    conn.execute("INSERT INTO deck_wants (deck_id, card_name, created_at) VALUES (?, ?, '')", (deck, b))
    conn.commit()
    result = save(conn, [a, b, c], "session-2", all_new=False, deck_id=deck)
    assert deck_state(conn, deck) == ([(a, 1), (b, 1), (c, 1)], [])
    assert (result["already_in_deck"], result["new"], result["version"]) == (1, 2, 2)
    assert "1 was on its list already" in result["notice"]
    assert conn.execute("SELECT note FROM deck_versions ORDER BY id DESC").fetchone()[0] == "Scanned 2 cards"
    same = save(conn, [a, b, c], "session-3", all_new=False, deck_id=deck)
    assert (same["version"], same["already_in_deck"]) == (None, 3)  # nothing changed: no new version


def test_a_card_from_a_pile_goes_into_the_deck_and_out_of_the_pile(conn, names):
    a, b = names[:2]
    pile = save(conn, [a, b])["pile_id"]
    deck = decks.create_deck(conn, "New", "2026-12-22")
    assert save(conn, [a], "session-2", all_new=False, deck_id=deck)["matched"] == 1
    assert pile_names(conn, pile) == [b]


def test_changes_waiting_on_the_deck_are_left_alone(conn, names):
    deck = decks.create_deck(conn, "New", "2026-12-22")
    conn.execute("INSERT INTO deck_changes (deck_id, add_card_name, created_at) VALUES (?, 'X', '')", (deck,))
    conn.commit()
    with pytest.raises(ServiceError, match="waiting on its Modify page"):
        save(conn, names[:1], deck_id=deck)
    assert lots(conn, names[0]) == []


# --- over HTTP, and the safety net -------------------------------------------

@pytest.fixture
def client(db_path, cache_dir):
    return TestClient(create_app(db_path))


def body(names, **over):
    return {"session": "session-1", "cards": [{"name": n} for n in names], "pile_name": "Box", **over}


def test_save_over_http(client, conn, names):
    dry = client.post("/api/v1/scan/sessions?dry_run=1", json=body(names[:2]))
    assert (dry.status_code, dry.json()["dry_run"], dry.json()["new"]) == (201, True, 2)
    assert scans.piles(conn, 1) == []
    real = client.post("/api/v1/scan/sessions", json=body(names[:2]))
    assert real.status_code == 201
    pile = real.json()["pile_id"]
    assert [c["name"] for c in client.get(f"/api/v1/scan/piles/{pile}").json()["cards"]] == names[1::-1]
    summary = conn.execute("SELECT summary_json FROM audit_log ORDER BY id DESC").fetchone()[0]
    assert "on the pile Box" in summary
    again = client.post("/api/v1/scan/sessions", json=body(names[:2]))
    assert (again.status_code, again.json()["error"]["code"]) == (409, "already_saved")

    page = client.get(f"/piles/{pile}")
    assert page.text.index(names[1]) < page.text.index(names[0])
    assert "Pick printing" in page.text
    assert f'<option value="pile-{pile}"' not in client.get("/scan").text  # no table here, so no form
    gone = client.post(f"/piles/{pile}/break-up", follow_redirects=False)
    assert (gone.status_code, client.get(f"/piles/{pile}").status_code) == (303, 404)


@pytest.mark.parametrize("wrong", [
    {"cards": []}, {"cards": [{"name": "X", "picture": "data:"}]}, {"pile_name": None},
    {"deck_id": 1}, {"pile_name": "  "}, {"session": "x"},
])
def test_requests_that_are_refused(client, names, wrong):
    assert client.post("/api/v1/scan/sessions", json=body(names[:1], **wrong)).status_code == 422


def test_other_peoples_decks_and_piles_are_out_of_reach(client, conn, names):
    conn.execute("INSERT INTO users (id, display_name, created_at) VALUES (50, 'Friend', '')")
    conn.execute("INSERT INTO piles (id, owner_id, name, created_at) VALUES (9, 50, 'Theirs', '2026-12-22')")
    conn.commit()
    deck = decks.create_deck(conn, "Theirs", "2026-12-22", owner_id=50)

    def status(**where):
        return client.post("/api/v1/scan/sessions", json=body(names[:1], pile_name=None, **where)).status_code

    assert status(deck_id=deck) == 403
    assert status(pile_id=9) == 404
    assert client.get("/piles/9").status_code == 404
    assert client.get("/api/v1/scan/piles/9").status_code == 404
    assert client.post("/piles/9/break-up").status_code == 404


def test_undoing_an_equip_puts_the_card_back_in_its_pile(conn, names):
    """The trigger's change is in the write log like any other."""
    pile = save(conn, names[:2])["pile_id"]
    lot = lots(conn, names[0])[0]["id"]
    db.set_batch(conn, 77)
    decks.add_to_deck(conn, 1, lot, equipped=True)
    db.set_batch(conn, None)
    assert pile_names(conn, pile) == [names[1]]
    recover.undo_batch(conn, 77)
    assert pile_names(conn, pile) == [names[1], names[0]]
