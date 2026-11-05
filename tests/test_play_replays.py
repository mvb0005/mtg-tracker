"""A game's one replay (forge-gui-web docs/REPLAYS.md D-R6, D-R7): kept as uploaded, served as one
perspective."""

import gzip
import json

import pytest

from mtgtracker import db
from mtgtracker.play import games, replays
from tests.test_play import _upload, forge  # noqa: F401  (a fixture)

MATCH = "0123456789abcdef"
HIDDEN = {"id": 10, "zone": "hand", "hidden": True, "name": ""}
LINES = [
    {
        "replay": 2,
        "matchId": MATCH,
        "version": 2,
        "caps": [],
        "format": "commander",
        "startedAt": "x",
        "seats": [
            {"index": 0, "kind": "human", "name": "Ann", "deck": "A"},
            {"index": 1, "kind": "ai", "name": "Bot", "deck": "B"},
        ],
    },
    {
        "ms": 1,
        "m": {
            "t": "state",
            "seq": 1,
            "full": True,
            "game": {"turn": 1, "localPlayerIds": []},
            "players": [{"id": 7, "name": "Ann"}, {"id": 8, "name": "Bot"}],
            "cards": [
                {"id": 10, "zone": "hand", "hidden": False, "name": "Forest", "as": {"1": HIDDEN}},
                {"id": 11, "zone": "battlefield", "hidden": False, "name": "Island"},
            ],
        },
    },
    {"ms": 2, "s": 0, "m": {"t": "prompt", "message": "Your move"}},
    {"ms": 3, "board": {"turn": 1, "seq": 1, "players": ["Ann", "Bot"], "state": "turn=1"}},
    {"ms": 4, "m": {"t": "gameOver", "winner": "Ann"}},
    {"ms": 4, "s": 0, "m": {"t": "gameOver", "winner": "Ann"}},
    {
        "ms": 5,
        "snapshot": True,
        "result": {"status": "finished"},
        "m": {
            "t": "state",
            "seq": 2,
            "full": True,
            "game": {"turn": 1, "localPlayerIds": []},
            "cards": [{"id": 10, "zone": "hand", "name": "Forest", "as": {"1": HIDDEN}}],
        },
    },
]
FILE = gzip.compress("".join(json.dumps(x) + "\n" for x in LINES).encode())


def test_a_seat_sees_its_own_versions_and_messages():
    ann = replays.project(LINES, 0)
    assert (ann[0]["replay"], ann[0]["seat"], ann[0]["who"], ann[0]["perspectives"]) == (1, 0, "Ann", True)
    assert ann[1]["m"]["game"]["localPlayerIds"] == [7]
    assert ann[1]["m"]["cards"][0] == {"id": 10, "zone": "hand", "hidden": False, "name": "Forest"}
    assert [x["m"]["t"] for x in ann[1:-1]] == ["state", "prompt", "gameOver"]
    bot = replays.project(LINES, 1)
    assert bot[1]["m"]["game"]["localPlayerIds"] == [8]
    assert bot[1]["m"]["cards"][0] == HIDDEN
    assert bot[-1]["m"]["cards"][0] == HIDDEN
    assert [x["m"]["t"] for x in bot[1:-1]] == ["state", "gameOver"]


def test_everyone_sees_every_card_and_no_seats_messages_and_boards_never_leave():
    every = replays.project(LINES, None)
    assert (every[0]["seat"], every[0]["who"]) == (-1, "Everyone")
    assert every[1]["m"]["game"]["localPlayerIds"] == []
    assert all("as" not in c for c in every[1]["m"]["cards"])
    assert [x["m"]["t"] for x in every[1:-1]] == ["state", "gameOver"]
    assert all("board" not in x for p in (0, 1, None) for x in replays.project(LINES, p))
    assert replays.boards(LINES)[0]["players"] == ["Ann", "Bot"]
    assert every[0]["boards"] == [1]


@pytest.mark.usefixtures("forge")
def test_the_one_replay_is_kept_and_served_per_perspective(client, db_path):
    conn = db.connect(db_path)
    games.record_start(
        conn,
        match_id=MATCH,
        host_id=1,
        format="commander",
        deck_id=None,
        deck_name="A",
        opponents=[{"name": "Bot", "deck": "B"}],
        ticket=None,
    )
    conn.close()
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    assert (db_path.parent / "replays" / f"{MATCH}.jsonl.gz").read_bytes() == FILE
    page = client.get("/play")
    assert f'href="/play/table/{MATCH}/replay/"' in page.text
    every = replays.read(client.get(f"/play/games/{MATCH}/replay").content)
    assert every[0]["who"] == "Everyone"
    bot = replays.read(client.get(f"/play/games/{MATCH}/replay/1").content)
    assert bot[1]["m"]["cards"][0] == HIDDEN
    assert client.get(f"/play/games/{MATCH}/replay/5").status_code == 404
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE, secret="wrong").status_code == 401


@pytest.mark.usefixtures("forge")
def test_play_from_here_starts_a_game_on_a_saved_board(client, db_path, forge):  # noqa: F811
    conn = db.connect(db_path)
    games.record_start(
        conn,
        match_id=MATCH,
        host_id=1,
        format="commander",
        deck_id=None,
        deck_name="A",
        opponents=[{"name": "Bot", "deck": "B"}],
        ticket=None,
    )
    conn.close()
    assert _upload(client, f"/play/replays/{MATCH}", body=FILE).status_code == 204
    assert client.post(f"/play/games/{MATCH}/replay/play", json={"turn": 2, "seat": 0}).status_code == 404
    res = client.post(f"/play/games/{MATCH}/replay/play", json={"turn": 1, "seat": 1})
    assert res.status_code == 200, res.text
    assert res.json()["url"] == "/play/table/m1/?ticket=" + "t11" * 4
    spec = forge.specs[-1]
    assert spec["stateText"] == "turn=1"
    assert [s["kind"] for s in spec["seats"]] == ["ai", "human"]
    assert spec["seats"][0]["name"] == "Ann"
    assert spec["seats"][1]["person"] == "1"
    assert spec["replayUrl"] == "http://tracker.test/play/replays"
    conn = db.connect(db_path)
    sql = "SELECT deck_name, opponents, host_id FROM play_games WHERE match_id = 'm1'"
    row = conn.execute(sql).fetchone()
    conn.close()
    assert (row["deck_name"], row["host_id"]) == ("B, from turn 1", 1)
    assert json.loads(row["opponents"]) == [{"name": "Ann", "deck": "A"}]
    # everyone's view: the first human seat
    forge.match = None
    client.post(f"/play/games/{MATCH}/replay/play", json={"turn": 1, "seat": -1})
    assert [s["kind"] for s in forge.specs[-1]["seats"]] == ["human", "ai"]
