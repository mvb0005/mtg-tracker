"""Card stats: the fold matches the Forge fixture, and a result writes them once, in its own transaction."""

import json
from pathlib import Path

from fastapi.testclient import TestClient

from mtgtracker import db
from mtgtracker.play import card_stats, games
from mtgtracker.web.app import create_app

FIXTURE = (
    Path(__file__).resolve().parents[2] / "forge" / "forge-gui-web" / "tools" / "card-stats-fixture.json"
)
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
    assert card_stats.rebuild(conn, commit=False) == 1
    conn.rollback()
    assert conn.execute("SELECT damage FROM card_stats WHERE card_name = 'Lightning Bolt'").fetchone()[0] == 0
    assert card_stats.rebuild(conn) == 1
    assert _rows(conn)["1", "Lightning Bolt"]["damage"] == 5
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
