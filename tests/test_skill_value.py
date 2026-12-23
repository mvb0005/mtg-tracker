# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""The skill's value.py: prices for owned cards by printing and finish, from
Scryfall's daily file or a pasted list, recorded with one bulk call."""

import gzip
import io
import json
import sys
from datetime import date
from pathlib import Path

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import _common  # noqa: E402
import value  # noqa: E402

from tests.conftest import _REAL_HTTPX_CLIENT  # noqa: E402
from tests.test_api import CLIENT_ID, rows, snapshot, system, two_users, world  # noqa: E402, F401
from tests.test_values import run  # noqa: E402

RING_A, RING_B = "aaaaaaaa-0000-0000-0000-000000000001", "aaaaaaaa-0000-0000-0000-000000000002"


def printing(card_id, name, number, usd=None, foil=None, etched=None, **more):
    return {"id": card_id, "name": name, "set": "tst", "collector_number": number, "games": ["paper"],
            "layout": "normal", "prices": {"usd": usd, "usd_foil": foil, "usd_etched": etched}, **more}


BULK = [
    printing(RING_A, "Sol Ring", "1", "1.50", "9.00", "20.00"),
    printing(RING_B, "Sol Ring", "2", "1.10", None),
    printing("aaaaaaaa-0000-0000-0000-000000000003", "Sol Ring", "3", "0.01", "0.02", games=["mtgo"]),
    printing("aaaaaaaa-0000-0000-0000-000000000004", "Counterspell", "4", "0.75", "3.25"),
    printing("aaaaaaaa-0000-0000-0000-000000000005", "Counterspell", "5", "0.80", "2.10"),
    printing("aaaaaaaa-0000-0000-0000-000000000006", "Other // Counterspell", "6", "0.05", "0.05", "0.05",
             card_faces=[{"name": "Other"}, {"name": "Counterspell"}]),
]


@pytest.fixture
def bulk(monkeypatch, cache_dir):
    """Scryfall's bulk endpoints only: anything else fails the test."""
    body, seen = gzip.compress("\n".join(json.dumps(c) for c in BULK).encode()), []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/bulk-data/default-cards":
            return httpx.Response(200, json={"jsonl_download_uri": "https://data.scryfall.io/d.jsonl.gz",
                                             "updated_at": "2026-12-22T09:00:00+00:00"})
        assert request.url.host == "data.scryfall.io", request.url
        return httpx.Response(200, content=body)

    monkeypatch.setattr(_common, "_prices", None)
    monkeypatch.setattr(value, "scryfall_client",
                        lambda: _REAL_HTTPX_CLIENT(transport=httpx.MockTransport(handler)))
    return seen


@pytest.fixture
def calls(world, monkeypatch):
    """The script talks to the test site; every API call it makes is noted."""
    _api.set_client(system(world), _api.Config("http://testserver", "", "", "1", CLIENT_ID))
    made, real = [], _api.request

    def request(method, path, **kw):
        made.append((method, path, bool((kw.get("params") or {}).get("dry_run")), kw.get("json")))
        return real(method, path, **kw)

    monkeypatch.setattr(_api, "request", request)
    yield made
    _api.set_client(None, None)


def lot(world, name):
    return rows(world, "SELECT lots.id FROM lots JOIN deck_cards ON lot_id = lots.id"
                " WHERE deck_id = ? AND card_name = ? ORDER BY lots.id", world["keen"], name)[0][0]


def pin(world, name, card_id, number, finish="nonfoil"):
    lot_id = lot(world, name)
    run(world, "UPDATE lots SET scryfall_id = ?, set_code = 'tst', collector_number = ?, finish = ?"
        " WHERE id = ?", card_id, number, finish, lot_id)
    return lot_id


def unpin(world, name, finish="nonfoil"):
    lot_id = lot(world, name)
    run(world, "UPDATE lots SET scryfall_id = NULL, set_code = NULL, collector_number = NULL, finish = ?"
        " WHERE id = ?", finish, lot_id)
    return lot_id


def recorded(world, lot_id):
    return rows(world, "SELECT price_cents, price_as_of, price_source FROM lots WHERE id = ?", lot_id)[0]


def record_price(world, lot_id, cents, day, source):
    run(world, "UPDATE lots SET price_cents = ?, price_as_of = ?, price_source = ? WHERE id = ?",
        cents, day, source, lot_id)


def report(capsys, *args):
    value.main([*args, "--json"])
    data = json.loads(capsys.readouterr().out)
    return data, {r["lot_id"]: r for r in data["lots"]}


# --- Scryfall's daily file ---------------------------------------------------------------------

@pytest.mark.parametrize(("finish", "cents"), [("nonfoil", 150), ("foil", 900), ("etched", 2000)])
def test_a_lot_is_priced_by_its_own_printing_and_finish(world, bulk, calls, capsys, finish, cents):
    ring = pin(world, "Sol Ring", RING_A, "1", finish)
    before = snapshot(world, skip=("service_credentials",))
    _, lots = report(capsys, str(world["keen"]))
    row = lots[ring]
    assert (row["new_cents"], row["basis"], row["action"]) == (cents, "printing", "record")
    assert snapshot(world, skip=("service_credentials",)) == before  # printing is the default
    assert [c[:2] for c in calls] == [("GET", f"/decks/{world['keen']}")]
    assert bulk == ["/bulk-data/default-cards", "/d.jsonl.gz"]


def test_a_missing_finish_is_no_price_never_another_finishes(world, bulk, calls, capsys):
    ring = pin(world, "Sol Ring", RING_B, "2", "foil")
    _, lots = report(capsys, str(world["keen"]))
    assert (lots[ring]["new_cents"], lots[ring]["action"]) == (None, "no_price")
    value.main([str(world["keen"])])
    assert "NO PRICE" in capsys.readouterr().out


@pytest.mark.parametrize(("finish", "cents", "number"), [("nonfoil", 75, "4"), ("foil", 210, "5"),
                                                         ("etched", None, None)])
def test_no_printing_chosen_takes_the_cheapest_paper_one_in_that_finish(
    world, bulk, calls, capsys, finish, cents, number
):
    """...and says so. A double-faced card sharing a face's name doesn't count."""
    spell = unpin(world, "Counterspell", finish)
    _, lots = report(capsys, str(world["keen"]))
    row = lots[spell]
    assert row["new_cents"] == cents
    assert row["basis"] == ("cheapest" if cents else None)
    assert (row["priced_as"] or {}).get("collector_number") == number
    if cents:
        value.main([str(world["keen"])])
        assert f"cheapest: TST #{number}" in capsys.readouterr().out


def test_record_is_one_dry_run_and_one_bulk_call(world, bulk, calls, capsys):
    ring, spell = pin(world, "Sol Ring", RING_A, "1"), unpin(world, "Counterspell")
    value.main([str(world["keen"]), "--record", "--as-of", "2026-12-20"])
    posts = [c for c in calls if c[0] == "POST"]
    assert [(path, dry) for _, path, dry, _ in posts] == [("/lots/prices", True), ("/lots/prices", False)]
    body = posts[1][3]
    assert (body["source"], body["as_of"]) == ("TCGplayer", "2026-12-20")
    assert {u["lot_id"]: u["price_cents"] for u in body["updates"]} == {ring: 150, spell: 75}
    assert len(calls) == 3
    assert recorded(world, ring) == (150, "2026-12-20", "TCGplayer")
    assert "Set the price of 2 cards." in capsys.readouterr().out


def test_the_date_defaults_to_this_machines_day(world, bulk, calls, capsys):
    ring = pin(world, "Sol Ring", RING_A, "1")
    value.main([str(world["keen"]), "--record"])
    assert recorded(world, ring)[1] == date.today().isoformat()


def test_another_sources_price_is_kept_unless_asked(world, bulk, calls, capsys):
    ring = pin(world, "Sol Ring", RING_A, "1")
    record_price(world, ring, 199, "2026-12-01", "Card Kingdom")
    _, lots = report(capsys, str(world["keen"]), "--record")
    assert lots[ring]["action"] == "other_source"
    assert lots[ring]["price_source"] == "Card Kingdom"
    assert recorded(world, ring) == (199, "2026-12-01", "Card Kingdom")
    value.main([str(world["keen"]), "--record", "--replace-other-sources", "--as-of", "2026-12-20"])
    assert recorded(world, ring) == (150, "2026-12-20", "TCGplayer")


def test_unchanged_prices_are_skipped_unless_redated(world, bulk, calls, capsys):
    ring, spell = pin(world, "Sol Ring", RING_A, "1"), unpin(world, "Counterspell")
    record_price(world, ring, 150, "2026-12-01", "TCGplayer")
    record_price(world, spell, 75, "2026-12-01", "TCGplayer")
    data, lots = report(capsys, str(world["keen"]), "--record")
    assert (lots[ring]["action"], data["recorded"]) == ("unchanged", 0)
    assert not [c for c in calls if c[0] == "POST"]  # nothing to say, nothing sent
    value.main([str(world["keen"]), "--record", "--redate", "--as-of", "2026-12-20"])
    assert recorded(world, ring) == (150, "2026-12-20", "TCGplayer")


def test_the_collection_is_one_read_without_sold_cards(world, bulk, calls, capsys):
    ring, spell = pin(world, "Sol Ring", RING_A, "1"), lot(world, "Counterspell")
    run(world, "INSERT INTO dispositions (lot_id, disposition_type, disposed_at)"
        " VALUES (?, 'sold', '2026-12-01')", spell)
    _, lots = report(capsys, "--collection")
    assert ring in lots
    assert spell not in lots
    assert [c[:2] for c in calls] == [("GET", "/collection")]


def test_a_friends_deck_has_nothing_to_price(world, bulk, calls):
    with pytest.raises(SystemExit, match="none of the cards"):
        value.main([str(world["friend_deck"])])


def test_the_daily_file_is_shared_with_prices_and_downloaded_once(world, bulk, calls, capsys, cache_dir):
    with value.scryfall_client() as client:
        assert _common.cheapest_usd(client, "Sol Ring") == 1.10
    report(capsys, str(world["keen"]))
    report(capsys, str(world["keen"]))
    assert bulk == ["/bulk-data/default-cards", "/d.jsonl.gz"]
    assert sorted(p.name for p in (cache_dir / "bulk").iterdir()) == ["prices.json", "printings.db"]


def test_prices_by_name_survive_a_broken_printings_file(world, bulk, calls, monkeypatch, capsys, cache_dir):
    """The site's own agent needs only the name table."""
    monkeypatch.setattr(_common, "_PRINTINGS_SCHEMA", "CREATE TABLE meta (updated_at TEXT);")
    with value.scryfall_client() as client:
        assert _common.cheapest_usd(client, "Sol Ring") == 1.10
    assert bulk == ["/bulk-data/default-cards", "/d.jsonl.gz"]  # no search
    assert [p.name for p in (cache_dir / "bulk").iterdir()] == ["prices.json"]
    with pytest.raises(SystemExit, match="couldn't get Scryfall's daily prices"):
        value.main([str(world["keen"]), "--record"])


def test_a_failed_download_records_nothing(world, calls, monkeypatch, cache_dir):
    monkeypatch.setattr(value, "scryfall_client", lambda: _REAL_HTTPX_CLIENT(
        transport=httpx.MockTransport(lambda request: httpx.Response(500))))
    with pytest.raises(SystemExit, match="couldn't get Scryfall's daily prices"):
        value.main([str(world["keen"]), "--record"])
    assert not [c for c in calls if c[0] == "POST"]


# --- a pasted list ------------------------------------------------------------------------------

@pytest.mark.parametrize(("line", "expected"), [
    ("Sol Ring, 1.49", ("Sol Ring", None, None, None, 149)),
    ("Sai, Master Thopterist, $2", ("Sai, Master Thopterist", None, None, None, 200)),
    ("Sai, Master Thopterist, M19/69, foil, $1,234.50",
     ("Sai, Master Thopterist", "m19", "69", "foil", 123450)),
    ("Borrowing 100,000 Arrows, etched, .5", ("Borrowing 100,000 Arrows", None, None, "etched", 50)),
])
def test_a_pasted_line_is_read_from_the_right(line, expected):
    got = value.parse_line(line)
    assert (got["name"], got["set"], got["number"], got["finish"], got["cents"]) == expected


@pytest.mark.parametrize("line", ["Sol Ring", "Sol Ring 1.49", "Sol Ring, 1.499", ", 1.00", "Sol Ring, free"])
def test_an_unreadable_line_is_none(line):
    assert value.parse_line(line) is None


def paste(monkeypatch, text):
    monkeypatch.setattr(sys, "stdin", io.StringIO(text))


CK = ("--from", "-", "--source", "Card Kingdom", "--as-of", "2026-12-20")


def test_a_pasted_list_is_recorded_in_one_call_without_scryfall(world, bulk, calls, monkeypatch, capsys):
    ring, spell = pin(world, "Sol Ring", RING_A, "1", "foil"), unpin(world, "Counterspell")
    paste(monkeypatch, "# my cart\nSol Ring, TST/1, foil, $9.99\n\nCounterspell, 1.29\nIsland, 0.10\n")
    value.main([str(world["keen"]), *CK, "--record"])
    assert recorded(world, ring) == (999, "2026-12-20", "Card Kingdom")
    assert recorded(world, spell) == (129, "2026-12-20", "Card Kingdom")
    posts = [c for c in calls if c[0] == "POST"]
    assert [dry for _, _, dry, _ in posts] == [True, False]
    islands = rows(world, "SELECT COUNT(*) FROM lots JOIN deck_cards ON lot_id = lots.id"
                   " WHERE deck_id = ? AND card_name = 'Island'", world["keen"])[0][0]
    assert len(posts[1][3]["updates"]) == 2 + islands  # every identical copy
    assert bulk == []


@pytest.mark.parametrize(("bad", "why"), [
    ("Black Lotus, 9.00", "no such card"),
    ("Sol Ring, 1.00", "foil"),  # only a foil is owned, and the line doesn't say foil
    ("Sol Ring, tst/9, foil, 1.00", "TST #1"),
    ("Counterspell, tst/4, 1.00", "no printing chosen"),
    ("Counterspell, 1.29\nCounterspell, 1.39", "different prices"),
    ("what is this", "couldn't read"),
])
def test_one_bad_line_records_nothing_unless_skipped(world, bulk, calls, monkeypatch, capsys, bad, why):
    ring, spell = pin(world, "Sol Ring", RING_A, "1", "foil"), unpin(world, "Counterspell")
    text = f"Island, 0.10\n{bad}\n"
    paste(monkeypatch, text)
    with pytest.raises(SystemExit, match="nothing recorded"):
        value.main([str(world["keen"]), *CK, "--record"])
    out = capsys.readouterr().out
    assert why in out
    assert not [c for c in calls if c[0] == "POST"]

    paste(monkeypatch, text)
    value.main([str(world["keen"]), *CK, "--record", "--skip-unmatched"])
    assert recorded(world, lot(world, "Island"))[0] == 10
    assert recorded(world, ring)[0] is None
    assert recorded(world, spell)[0] is None


def test_a_line_that_fits_several_finishes_is_ambiguous(world, bulk, calls, monkeypatch, capsys):
    islands = [r[0] for r in rows(world, "SELECT lots.id FROM lots JOIN deck_cards ON lot_id = lots.id"
                                  " WHERE deck_id = ? AND card_name = 'Island'", world["keen"])]
    run(world, "UPDATE lots SET finish = 'foil' WHERE id = ?", islands[0])
    paste(monkeypatch, "Island, 0.10")
    data, _ = report(capsys, str(world["keen"]), *CK)
    assert "foil" in data["unmatched"][0]["reason"]
    paste(monkeypatch, "Island, foil, 0.90\nIsland, nonfoil, 0.10")
    data, lots = report(capsys, str(world["keen"]), *CK)
    assert data["unmatched"] == []
    assert (lots[islands[0]]["new_cents"], lots[islands[1]]["new_cents"]) == (90, 10)


def test_a_pasted_list_needs_its_source_and_day(world, calls, monkeypatch, capsys):
    for args in (["--from", "-"], ["--from", "-", "--source", "Card Kingdom"],
                 ["--source", "Card Kingdom"]):  # Scryfall's prices are never called anything else
        with pytest.raises(SystemExit):
            value.main([str(world["keen"]), *args])
