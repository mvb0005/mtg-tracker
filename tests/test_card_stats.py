"""Card stats: the fold matches the Forge fixture, and a result writes them once, in its own transaction."""

import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, users
from mtgtracker.play import card_stats, games
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import DEV_COOKIE, AuthConfig

FIXTURE = Path(__file__).parent / "fixtures" / "card_stats_fixture.json"  # a copy of Forge's, checked below
FORGE_FIXTURE = Path("forge", "forge-gui-web", "tools", "card-stats-fixture.json")
SECRET = "s3cret-for-tests"


def _fixture():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def _rows(conn):
    return {
        (row["person"], row["card_name"]): {
            key: row[key] for key in card_stats.KEYS if row[key]
        }
        for row in conn.execute("SELECT * FROM card_stats ORDER BY person, card_name")
    }


def _start(conn, match_id="m-stats"):
    games.record_start(
        conn,
        match_id=match_id,
        host_id=1,
        format="commander",
        deck_id=None,
        deck_name="Stats",
        opponents=[],
        ticket="ticket",
    )


def _result(data, match_id="m-stats", **extra):
    return {
        "matchId": match_id,
        "status": "finished",
        "winner": "Owner",
        "seats": data["seats"],
        "events": data["events"],
        **extra,
    }


def test_the_fixture_is_still_forges():
    """The contract is Forge's file (forge.web.CardStats tests against it). Compared with the nearest Forge
    checkout beside this one; where there is none, the copy is all there is to test."""
    nearby = (p / FORGE_FIXTURE for p in Path(__file__).resolve().parents)
    found = next((p for p in nearby if p.exists()), None)
    if found is None:
        pytest.skip("no Forge checkout beside this one")
    assert json.loads(found.read_text(encoding="utf-8")) == _fixture(), f"copy {found} to {FIXTURE.name}"


def test_fold_matches_the_shared_fixture():
    data = _fixture()
    assert card_stats.fold(data["seats"], data["events"]) == data["stats"]


def test_two_seats_for_one_person_are_summed():
    seats = [{"index": 0, "person": "discord:9"}, {"index": 1, "person": "discord:9"}]
    events = [
        {"t": "deck", "seat": 0, "cards": ["Shock"]},
        {"t": "deck", "seat": 1, "cards": ["Shock", "Shock"]},
        {"t": "damage", "turn": 1, "seat": 1, "card": "Shock", "id": 1, "amount": 2,
         "target": {"kind": "player", "seat": 0}},
    ]
    assert card_stats.fold(seats, events) == {"discord:9": {"Shock": {"damage": 2, "games": 2}}}


def test_a_result_folds_once_and_can_be_rebuilt(db_path):
    data = _fixture()
    conn = db.connect(db_path)
    db.migrate(conn)
    _start(conn)
    assert games.record_result(conn, _result(data), commit=False)
    conn.rollback()
    assert conn.execute("SELECT status FROM play_games").fetchone()[0] == "playing"
    assert _rows(conn) == {}

    assert games.record_result(conn, _result(data)) is True
    assert games.record_result(conn, _result(data, winner="Nobody")) is False
    stored = json.loads(conn.execute("SELECT events FROM play_games").fetchone()[0])
    assert card_stats.fold(stored["seats"], stored["events"]) == data["stats"]
    assert _rows(conn) == {
        (person, name): stats
        for person, cards in data["stats"].items()
        for name, stats in cards.items()
    }
    conn.execute("UPDATE card_stats SET damage = 0")
    conn.commit()
    assert card_stats.rebuild(conn, commit=False) == card_stats.Rebuild(1, 0, 0)
    conn.rollback()
    assert conn.execute("SELECT damage FROM card_stats WHERE card_name = 'Lightning Bolt'").fetchone()[0] == 0
    assert card_stats.rebuild(conn) == card_stats.Rebuild(1, 0, 0)
    assert _rows(conn)["1", "Lightning Bolt"]["damage"] == 5
    conn.execute(
        "UPDATE play_games SET log = ? WHERE events IS NOT NULL",
        (json.dumps(["Turn: Turn 1 (Owner)", "Add To Stack: Owner cast Black Lotus"]),),
    )
    conn.commit()
    assert card_stats.rebuild(conn) == card_stats.Rebuild(1, 0, 0)
    assert "Black Lotus" not in {name for (_who, name) in _rows(conn)}
    assert "events" not in games.get(conn, 1)
    conn.close()


def test_a_result_without_events_changes_no_stats(db_path):
    conn = db.connect(db_path)
    db.migrate(conn)
    _start(conn)
    assert games.record_result(conn, {"matchId": "m-stats", "status": "ended", "summary": "Ended"})
    row = conn.execute("SELECT status, events FROM play_games").fetchone()
    assert (row["status"], row["events"]) == ("ended", None)
    assert _rows(conn) == {}
    conn.close()


@pytest.mark.parametrize("status", ["ended", "abandoned", "something new"])
def test_a_game_that_was_not_played_out_adds_no_totals_but_keeps_its_events(db_path, status):
    data = _fixture()
    conn = db.connect(db_path)
    db.migrate(conn)
    _start(conn, "m-before")
    assert games.record_result(conn, _result(data, "m-before"))
    before = _rows(conn)
    _start(conn)
    assert games.record_result(conn, _result(data, status=status))
    row = conn.execute("SELECT status, events FROM play_games WHERE match_id = 'm-stats'").fetchone()
    assert row["status"] in ("ended", "abandoned")
    assert json.loads(row["events"])["events"] == data["events"]
    assert _rows(conn) == before != {}
    conn.close()


def _panel_records(html: str, name: str) -> list:
    found = []
    for raw in re.findall(r"data-card='([^']*)'", html):
        data = json.loads(raw)
        if data.get("name") == name:
            found.append(data.get("record"))
    return found


def test_leaders_and_a_card_carries_only_its_own_record(db_path):
    conn = db.connect(db_path)
    db.migrate(conn)
    conn.execute(
        "INSERT INTO card_stats (person, card_name, damage, kills, games) VALUES"
        " ('1', 'Lathliss, Dragon Queen', 12, 2, 3),"
        " ('1', 'Lightning Bolt', 4, 0, 1),"
        " ('1', 'Black Lotus', 40, 0, 1),"
        " ('9', 'Lathliss, Dragon Queen', 99, 9, 9),"
        " ('deck:Rebellion Rising', 'Sol Ring', 77, 0, 1)"
    )
    deck_id = conn.execute("SELECT id FROM decks WHERE name = 'Reign of Dragons'").fetchone()[0]
    friend = users.create(conn, "Alex", "alex-stats@example.com")
    conn.commit()
    conn.close()
    client = TestClient(create_app(db_path))
    page = client.get("/play/stats")
    assert page.status_code == 200
    text = page.text
    assert text.index("Black Lotus") < text.index("Lathliss, Dragon Queen")
    assert "Lightning Bolt" in text
    # Someone else's record. Not just any "99": the stylesheet's content hash can contain one.
    assert '<td class="num">99</td>' not in text
    assert "Rebellion Rising" in text
    assert text.index("Black Lotus") < text.index("Rebellion Rising")
    own = {"damage": 12, "kills": 2, "games": 3}
    deck = client.get(f"/decks/{deck_id}")
    assert deck.status_code == 200
    shown = _panel_records(deck.text, "Lathliss, Dragon Queen")
    assert shown
    assert all(record == own for record in shown)
    assert "Black Lotus" not in deck.text
    cards = client.get("/cards")
    assert own in _panel_records(cards.text, "Lathliss, Dragon Queen")
    other = TestClient(create_app(db_path, auth=AuthConfig(mode="dev")))
    other.cookies.set(DEV_COOKIE, str(friend.id))
    theirs = other.get(f"/decks/{deck_id}")
    assert theirs.status_code == 200
    hidden = _panel_records(theirs.text, "Lathliss, Dragon Queen")
    assert hidden
    assert all(record is None for record in hidden)
    friend_stats = other.get("/play/stats").text
    assert "Black Lotus" not in friend_stats
    assert "Rebellion Rising" in friend_stats
    assert '<td class="num">99</td>' not in friend_stats
    friend_cards = other.get("/people/1/cards")
    assert friend_cards.status_code == 200
    assert all(record is None for record in _panel_records(friend_cards.text, "Lathliss, Dragon Queen"))


def test_the_results_post_folds_the_events(db_path, monkeypatch):
    monkeypatch.setenv("FORGE_CONTROL_SECRET", SECRET)
    data = _fixture()
    conn = db.connect(db_path)
    db.migrate(conn)
    _start(conn, "m1")
    conn.close()
    client = TestClient(create_app(db_path))
    res = client.post(
        "/play/results",
        json=_result(data, "m1"),
        headers={"Authorization": f"Bearer {SECRET}"},
    )
    assert res.status_code == 204
    conn = db.connect(db_path)
    assert _rows(conn)["1", "Lightning Bolt"] == data["stats"]["1"]["Lightning Bolt"]
    again = client.post(
        "/play/results",
        json=_result(data, "m1"),
        headers={"Authorization": f"Bearer {SECRET}"},
    )
    assert again.status_code == 204
    assert _rows(conn)["1", "Lightning Bolt"]["kills"] == 1
    conn.close()


def test_a_text_log_counts_only_what_a_line_can_name():
    """Casts, damage and a same-turn graveyard kill. Not life, not an exile, not a shared name,
    not your own creature, and not a kill whose damage was on an earlier turn."""
    lines = [
        "Turn: Turn 1 (Owner)",
        "Add To Stack: Owner cast Lightning Bolt",
        "Add To Stack: Owner cast Swords to Plowshares targeting Elvish Mystic (30)",
        "Add To Stack: Owner cast Llanowar Elves",
        "Add To Stack: Owner cast Sacred Cat",
        "Turn: Turn 2 (Neyali)",
        "Add To Stack: Neyali cast Shock",
        "Add To Stack: Neyali cast Grizzly Bears",
        "Add To Stack: Neyali cast Llanowar Elves",
        "Add To Stack: Neyali cast Elvish Mystic",
        "Damage: Lightning Bolt (10) deals 3 damage to Grizzly Bears (20).",
        "Zone Change: Grizzly Bears (20) was put into Graveyard from Battlefield.",
        "Damage: Lightning Bolt (10) deals 3 damage to Sacred Cat (40).",
        "Zone Change: Sacred Cat (40) was put into Graveyard from Battlefield.",
        "Damage: Shock (11) deals 2 combat damage to Owner.",
        "Damage: Shock (12) deals 1 (Deathtouch) damage to Elvish Mystic (30).",
        "Damage: Shock (16) deals 1 damage (Deathtouch) to Elvish Mystic (31).",
        "Zone Change: Elvish Mystic (30) was put into Exile from Battlefield.",
        "Damage: Llanowar Elves (13) deals 1 damage to Grizzly Bears (21).",
        "Zone Change: Grizzly Bears (21) was put into Graveyard from Battlefield.",
        "Damage: Shock (15) deals 2 damage to Sacred Cat (41).",
        "Turn: Turn 3 (Owner)",
        "Zone Change: Sacred Cat (41) was put into Graveyard from Battlefield.",
        "Life: Life: Owner 40 > 43",
    ]
    assert card_stats.parse_text_log(lines) == {
        "Owner": {
            "Lightning Bolt": {"damage": 6, "casts": 1, "kills": 1},
            "Swords to Plowshares": {"casts": 1},
            "Llanowar Elves": {"casts": 1},
            "Sacred Cat": {"casts": 1},
        },
        "Neyali": {
            "Shock": {"damage": 6, "casts": 1},
            "Grizzly Bears": {"casts": 1},
            "Llanowar Elves": {"casts": 1},
            "Elvish Mystic": {"casts": 1},
        },
    }


def test_an_old_game_credits_the_host_and_a_bot_deck_not_a_friend(db_path):
    conn = db.connect(db_path)
    db.migrate(conn)
    friend = users.create(conn, "Alex", "alex-log@example.com")
    games.record_start(
        conn, match_id="m-log", host_id=1, format="commander", deck_id=None, deck_name="Stats",
        opponents=[
            {"name": "Neyali", "deck": "Rebellion Rising"},
            {"name": "Alex", "deck": "Cool Deck"},
        ],
        ticket="ticket",
    )
    lines = [
        "Turn: Turn 1 (Owner)",
        "Add To Stack: Owner cast Lightning Bolt",
        "Turn: Turn 2 (Neyali)",
        "Add To Stack: Neyali cast Grizzly Bears",
        "Damage: Lightning Bolt (1) deals 3 damage to Grizzly Bears (2).",
        "Zone Change: Grizzly Bears (2) was put into Graveyard from Battlefield.",
        "Turn: Turn 3 (Alex)",
        "Add To Stack: Alex cast Sol Ring",
    ]
    assert games.record_result(conn, {"matchId": "m-log", "status": "finished", "log": lines})
    assert card_stats.rebuild(conn) == card_stats.Rebuild(0, 1, 0)
    rows = _rows(conn)
    assert rows["1", "Lightning Bolt"] == {"damage": 3, "kills": 1, "casts": 1}
    assert rows["deck:Rebellion Rising", "Grizzly Bears"] == {"casts": 1}
    assert rows[str(friend.id), "Sol Ring"] == {"casts": 1}
    assert "deck:Cool Deck" not in {person for person, _name in rows}
    games.record_start(
        conn, match_id="m-live", host_id=1, format="commander", deck_id=None, deck_name="Stats",
        opponents=[{"name": "Neyali", "deck": "Rebellion Rising"}], ticket="ticket",
    )
    conn.execute(
        "UPDATE play_games SET log = ? WHERE match_id = 'm-live'",
        (json.dumps(["Turn: Turn 1 (Owner)", "Add To Stack: Owner cast Black Lotus"]),),
    )
    conn.commit()
    assert card_stats.rebuild(conn) == card_stats.Rebuild(0, 1, 0)
    assert "Black Lotus" not in {name for _who, name in _rows(conn)}
    conn.close()


def test_an_old_log_names_the_commander_and_the_host_by_an_old_name(db_path):
    conn = db.connect(db_path)
    db.migrate(conn)
    friend = users.create(conn, "Alex", "alex-old@example.com")
    opponents = [
        {"name": "Neyali (go-wide aggro)", "deck": None},
        {"name": "Awex", "deck": "Nine Lives"},
    ]
    people = card_stats._log_people(conn, 1, opponents, ["mtg", "Neyali", "Awex"])
    assert people["mtg"] == "1"
    assert people["Neyali"] == "deck:Rebellion Rising"
    assert "Awex" not in people
    people = card_stats._log_people(
        conn, 1, [{"name": "Zombies Unleashed", "deck": None}], ["mtg", "AI 1"]
    )
    assert people == {"mtg": "1"}
    people = card_stats._log_people(
        conn, 1, [{"name": "Alex", "deck": "Peace Offering"}], ["Matt", "Alex"]
    )
    assert people["Alex"] == str(friend.id)
    assert people["Matt"] == "1"
    conn.close()
