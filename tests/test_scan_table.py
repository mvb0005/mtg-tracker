"""The scanner's table (mtgtracker/scantable.py) and the script that builds it. No network, no pictures."""

import importlib.util
import json
import sqlite3
from pathlib import Path

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient

from mtgtracker import db, scantable, scryfall
from mtgtracker.web.app import create_app
from tests.conftest import install_transport

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "scan_table.py"
RANDOM = np.random.default_rng(1)


@pytest.fixture
def script():
    spec = importlib.util.spec_from_file_location("scan_table", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def a_print() -> bytes:
    bits = RANDOM.integers(0, 2, 768, np.uint8)
    bits[255::256] = 0
    return np.packbits(bits, bitorder="little").tobytes()


def flipped(print_: bytes, n: int) -> bytes:
    """The same fingerprint with `n` bits wrong, as a photo has."""
    bits = np.unpackbits(np.frombuffer(print_, np.uint8), bitorder="little")
    at = RANDOM.choice(np.delete(np.arange(768), [255, 511, 767]), n, replace=False)
    bits[at] ^= 1
    return np.packbits(bits, bitorder="little").tobytes()


def make(path: Path, faces: list[tuple]) -> Path:
    """A table of (id, card, set, print) rows."""
    conn = sqlite3.connect(path)
    conn.executescript(scantable.SCHEMA)
    conn.executemany(
        "INSERT INTO faces (id, face, oracle_id, name, set_code, collector_number, released, finishes, print)"
        " VALUES (?, 0, ?, upper(?2), ?, '1', '2020-01-01', 'nonfoil,foil', ?)", faces)
    conn.commit()
    conn.close()
    return path


@pytest.fixture
def faces():
    return [(f"id-{n}", f"card-{n // 2}", f"s{n}", a_print()) for n in range(200)]


def test_the_nearest_row_comes_first_whichever_fingerprint_it_is_nearest_to(tmp_path, faces):
    table = scantable.Table(make(tmp_path / "t.db", faces))
    answer = table.lookup(a_print() + flipped(faces[7][3], 90) + flipped(faces[120][3], 40))
    first, second = answer["rows"][:2]
    assert (first["id"], first["distance"], first["asked"]) == ("id-120", 40, 2)
    assert (second["id"], second["distance"], second["asked"]) == ("id-7", 90, 1)
    assert (first["name"], first["set"], first["finishes"]) == ("CARD-60", "s120", ["nonfoil", "foil"])
    assert [r["distance"] for r in answer["rows"]] == sorted(r["distance"] for r in answer["rows"])


def test_distances_agree_with_counting_bits_one_by_one(tmp_path, faces):
    table = scantable.Table(make(tmp_path / "t.db", faces))
    asked = [a_print(), a_print()]
    nearest, which = table.distances(b"".join(asked))
    for i, row in enumerate(faces):
        each = [(int.from_bytes(q, "big") ^ int.from_bytes(row[3], "big")).bit_count() for q in asked]
        assert (nearest[i], which[i]) == (min(each), each.index(min(each)))


def test_nothing_near_is_an_empty_answer(tmp_path, faces):
    table = scantable.Table(make(tmp_path / "t.db", faces))
    assert table.lookup(a_print()) == {"rows": [], "whole": []}
    empty = scantable.Table(make(tmp_path / "empty.db", []))
    assert empty.lookup(a_print()) == {"rows": [], "whole": []}


def test_the_other_printings_of_the_nearest_card_come_too(tmp_path, faces):
    """However far they are: they are what the choice of printing is made against."""
    far = [(f"far-{n}", "card-60", f"far{n}", a_print()) for n in range(5)]
    table = scantable.Table(make(tmp_path / "t.db", faces + far))
    ids = {r["id"] for r in table.lookup(flipped(faces[120][3], 40))["rows"] if r["card"] == "card-60"}
    assert ids == {"id-120", "id-121", *(f[0] for f in far)}


def test_a_card_with_a_printing_not_fingerprinted_yet_is_not_whole(tmp_path, faces):
    faces.append(("unseen", "card-3", "new", None))
    table = scantable.Table(make(tmp_path / "t.db", faces))
    assert "card-3" not in table.lookup(flipped(faces[7][3], 90))["whole"]
    assert "card-4" in table.lookup(flipped(faces[8][3], 90))["whole"]
    assert {p["id"] for p in table.printings("card-3")} == {"id-6", "id-7", "unseen"}  # still there to pick


def test_a_new_file_is_read_again(tmp_path, faces):
    path = make(tmp_path / "t.db", faces[:10])
    assert len(scantable.table(path).rows) == 10
    assert scantable.table(path) is scantable.table(path)
    new = make(tmp_path / "new.db", faces)
    scantable._open.pop(path)[1].conn.close()  # Windows won't replace an open file
    new.replace(path)
    assert len(scantable.table(path).rows) == 200
    assert scantable.table(tmp_path / "none.db") is None


# --- the route -------------------------------------------------------------

@pytest.fixture
def client(db_path, tmp_path, monkeypatch, faces):
    monkeypatch.setenv("MTG_SCAN_TABLE", str(make(tmp_path / "t.db", faces)))
    return TestClient(create_app(db_path))


def test_a_lookup_leaves_nothing_behind(client, db_path, faces):
    def left():
        conn = db.connect(db_path)
        return [conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("audit_log", "changelog")]

    before = left()
    response = client.post("/api/v1/scan/lookup", content=flipped(faces[7][3], 90))
    assert response.json()["rows"][0]["id"] == "id-7"
    assert left() == before
    assert not (db_path.parent / "restore").exists()


def test_only_fingerprints_get_in(client):
    """The largest body it takes is 3,840 bytes, and it has to look like fingerprints. So no picture."""
    def status(body):
        return client.post("/api/v1/scan/lookup", content=body).status_code

    assert status(a_print() * scantable.MOST) == 200
    assert status(a_print() * (scantable.MOST + 1)) == 413
    assert status(b"\xff\xd8\xff" + b"\x55" * 500_000) == 413
    assert status(b"") == 422
    assert status(a_print()[:-1]) == 422
    assert status(b"\xff" * 96) == 422  # a fingerprint's spare bits are 0


def test_another_site_cant_look_anything_up(client):
    response = client.post("/api/v1/scan/lookup", content=a_print(), headers={"Origin": "https://evil.example"})
    assert response.status_code == 403


def test_without_a_table_it_says_so(db_path, monkeypatch):
    monkeypatch.delenv("MTG_SCAN_TABLE", raising=False)
    assert scantable.path_for(db_path) == db_path.parent / "scan" / "prints.db"
    response = TestClient(create_app(db_path)).post("/api/v1/scan/lookup", content=a_print())
    assert (response.status_code, response.json()["error"]["code"]) == (503, "no_table")


# --- building it -----------------------------------------------------------

def card(id, **extra):
    return {"id": id, "oracle_id": "o", "name": "Forest", "set": "aaa", "collector_number": "1",
            "released_at": "2020-01-01", "finishes": ["nonfoil"], "games": ["paper"], "layout": "normal",
            "image_status": "highres_scan", "image_uris": {"normal": f"https://pictures.test/{id}.jpg?1"},
            **extra}


def test_every_side_with_a_picture_gets_a_row(script):
    sides = [{"image_uris": {"normal": "a"}, "oracle_id": "x"}, {"image_uris": {"normal": "b"}}]
    two = card("1", image_uris=None, card_faces=sides)
    assert [(r[1], r[-1]) for r in script.rows(two)] == [(0, "a"), (1, "b")]
    assert next(script.rows({**two, "oracle_id": None}))[2] == "x"  # reversible cards have it on the faces
    assert [r[-1] for r in script.rows(card("1", image_status="placeholder"))] == [None]
    for not_a_card in ({"games": ["mtgo"]}, {"oversized": True}, {"layout": "art_series"}):
        assert list(script.rows(card("1", **not_a_card))) == []


def test_a_new_catalogue_keeps_fingerprints_unless_the_picture_changed(script):
    conn = sqlite3.connect(":memory:")
    assert script.catalogue(conn, [card("1"), card("2"), card("gone")]) == 3
    conn.execute("UPDATE faces SET print = ?", (a_print(),))
    script.catalogue(conn, [card("1", name="Renamed"), card("2", image_uris={"normal": "new"}), card("3")])
    rows = conn.execute("SELECT id, name, print IS NOT NULL FROM faces ORDER BY id").fetchall()
    assert rows == [("1", "Renamed", 1), ("2", "Forest", 0), ("3", "Forest", 0)]


def test_it_goes_on_where_it_stopped(script, monkeypatch, capsys):
    image = pytest.importorskip("PIL.Image")
    import io

    jpeg = io.BytesIO()
    image.effect_noise((488, 680), 80).convert("RGB").save(jpeg, "JPEG")
    asked, answers = [], {"2": 429, "3": 404}

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path[1:-4])
        return httpx.Response(answers.get(asked[-1], 200), content=jpeg.getvalue())

    install_transport(monkeypatch, httpx.MockTransport(handler))
    conn = sqlite3.connect(":memory:")
    released = {"1": "2021-01-01", "3": "2020-06-01", "2": "2020-01-01"}
    script.catalogue(conn, [card(id, released_at=day) for id, day in released.items()])
    with httpx.Client() as client:
        with pytest.raises(scryfall.RateLimited):  # told to slow down: it stops at once
            script.fill(conn, client)
        with pytest.raises(scryfall.RateLimited):  # and asks for nothing more until the wait is over
            script.fill(conn, client)
        assert asked == ["1", "3", "2"]
        assert "NO PICTURE" in capsys.readouterr().out
        answers.clear()
        monkeypatch.setattr(scryfall, "_cooldown_until", 0.0)
        script.fill(conn, client, "set_code = ?", ("aaa",))
    assert asked[3:] == ["3", "2"]
    prints = [p for (p,) in conn.execute("SELECT print FROM faces")]
    assert all(scantable.valid(p) for p in prints)
    assert len(set(prints)) == 1


def test_only_changed_card_data_is_downloaded(script, monkeypatch):
    import gzip

    fetched = []

    def handler(request: httpx.Request) -> httpx.Response:
        fetched.append(request.url.host)
        if request.url.host == "api.scryfall.com":
            return httpx.Response(200, json={"updated_at": "today", "jsonl_download_uri": "https://data.test/x"})
        return httpx.Response(200, content=gzip.compress((json.dumps(card("1")) + "\n").encode()))

    install_transport(monkeypatch, httpx.MockTransport(handler))
    conn = sqlite3.connect(":memory:")
    with httpx.Client() as client:
        script.refresh(conn, client)
        script.refresh(conn, client)
    assert fetched == ["api.scryfall.com", "data.test", "api.scryfall.com"]
    assert conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0] == 1
