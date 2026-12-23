"""Build the scanner's table (mtgtracker/scantable.py): a row for every paper
printing in Scryfall's daily Default Cards file, then a fingerprint of every
face's picture.

    python -m venv SCRATCH && SCRATCH/bin/pip install -e . pillow
    SCRATCH/bin/python scripts/scan_table.py OUT/prints.db              # everything: hours
    SCRATCH/bin/python scripts/scan_table.py OUT/prints.db --sets fdc dsk
    SCRATCH/bin/python scripts/scan_table.py OUT/prints.db --ids ids.json
    MTG_SCAN_TABLE=OUT/prints.db mtg serve                              # then open /scan

It can be stopped and started again: it only fetches pictures that have no
fingerprint yet, or that Scryfall replaced. Run it again for new sets. --sets and
--ids (a JSON list of Scryfall ids) limit which pictures are fetched; every
printing is in the table either way, so the scanner knows which ones it can't
tell apart yet.

Pictures come from cards.scryfall.io, one at a time and at most 10 a second. Only
the fingerprint is kept, unless --pictures names a folder to keep them in (and to
look in first). The fingerprint is the one web/static/scan-core.js describes, and
the two must change together.
"""

from __future__ import annotations

import argparse
import contextlib
import gzip
import io
import json
import sqlite3
import tempfile
import time
from collections.abc import Iterable, Iterator
from functools import cache
from pathlib import Path

import httpx

from mtgtracker import scryfall
from mtgtracker.scantable import SCHEMA

# numpy and Pillow are imported where they are used: Pillow is not in the tracker's venv.

USER_AGENT = "card-scanner-table/0.1"
BULK = "https://api.scryfall.com/bulk-data/default-cards"
APART = 0.1  # seconds between pictures
GRID, LOW = 64, 16
CELL = (5, 7)  # pixels of a 320x448 card in each of the 64x64 cells
# Not cards you'd scan: oversized, or with no rules side.
SKIPPED = {"art_series", "front_card", "planar", "scheme", "vanguard"}


@cache
def cosine():
    import numpy as np

    return np.array(
        [[np.sqrt((2 if u else 1) / GRID) * np.cos((2 * x + 1) * u * np.pi / (2 * GRID)) for x in range(GRID)]
         for u in range(LOW)], np.float32)


def fingerprint(image) -> bytes:
    """24 little-endian 32-bit words: 256 bits each for red, green and blue."""
    import numpy as np
    from PIL import Image

    size = (GRID * CELL[0], GRID * CELL[1])
    pixels = np.asarray(image.convert("RGB").resize(size, Image.Resampling.BOX), np.float32)
    cells = pixels.reshape(GRID, CELL[1], GRID, CELL[0], 3).mean((1, 3))
    bits = []
    for colour in range(3):
        low = (cosine() @ cells[..., colour] @ cosine().T).ravel()[1:]
        bits.append(np.packbits(np.append(low > np.median(low), False), bitorder="little"))
    return b"".join(b.tobytes() for b in bits)


def rows(card: dict) -> Iterator[tuple]:
    """A row for each face with a picture of its own. A card Scryfall has no real picture of still gets one,
    so that its other printings are not taken for the only ones."""
    if "paper" not in card.get("games", ()) or card.get("oversized") or card.get("layout") in SKIPPED:
        return
    sides = [card] if card.get("image_uris") else card.get("card_faces") or []
    faces = [side for side in sides if side.get("image_uris")]
    real = card["image_status"] not in ("missing", "placeholder")
    oracle = card.get("oracle_id") or card["card_faces"][0]["oracle_id"]
    for n, face in enumerate(faces or [{}]):
        picture = face["image_uris"]["normal"] if real and face else None
        yield (card["id"], n, oracle, card["name"], card["set"], card["collector_number"],
               card["released_at"], ",".join(card["finishes"]), picture)


def catalogue(conn: sqlite3.Connection, cards: Iterable[dict]) -> int:
    """Make the table's rows match `cards`, keeping the fingerprints of pictures that haven't changed."""
    conn.executescript(SCHEMA)
    conn.execute("CREATE TEMP TABLE seen (id TEXT, face INTEGER, PRIMARY KEY (id, face))")
    for card in cards:
        for row in rows(card):
            conn.execute(
                "INSERT INTO faces (id, face, oracle_id, name, set_code, collector_number, released,"
                " finishes, picture) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (id, face) DO UPDATE SET"
                " print = CASE WHEN picture IS excluded.picture THEN print END,"
                " oracle_id = excluded.oracle_id, name = excluded.name, set_code = excluded.set_code,"
                " collector_number = excluded.collector_number, released = excluded.released,"
                " finishes = excluded.finishes, picture = excluded.picture", row)
            conn.execute("INSERT INTO seen VALUES (?, ?)", row[:2])
    conn.execute("DELETE FROM faces WHERE NOT EXISTS"
                 " (SELECT 1 FROM seen WHERE seen.id = faces.id AND seen.face = faces.face)")
    conn.execute("DROP TABLE seen")
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM faces").fetchone()[0]


def bulk_cards(path: Path) -> Iterator[dict]:
    with gzip.open(path, "rt", encoding="utf-8") as lines:
        for line in lines:
            line = line.strip().rstrip(",")
            if line.startswith("{"):
                yield json.loads(line)


def refresh(conn: sqlite3.Connection, client: httpx.Client) -> None:
    """The catalogue of today's Default Cards file, unless the table already has it."""
    conn.executescript(SCHEMA)
    answer = scryfall._send(client, "GET", BULK, headers={"Accept": "application/json"})
    info = answer.raise_for_status().json()
    have = conn.execute("SELECT value FROM meta WHERE key = 'cards_updated'").fetchone()
    if have and have[0] == info["updated_at"]:
        return
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cards.jsonl.gz"
        with client.stream("GET", info["jsonl_download_uri"]) as response, path.open("wb") as out:
            response.raise_for_status()
            for chunk in response.iter_bytes():
                out.write(chunk)
        catalogue(conn, bulk_cards(path))
    conn.execute("INSERT OR REPLACE INTO meta VALUES ('cards_updated', ?)", (info["updated_at"],))
    conn.commit()


def picture(client: httpx.Client, url: str, kept: Path | None) -> bytes:
    if kept and kept.exists():
        return kept.read_bytes()
    time.sleep(max(0.0, picture.next - time.monotonic()))
    picture.next = time.monotonic() + APART
    data = client.get(url).raise_for_status().content
    if kept:
        kept.write_bytes(data)
    return data


picture.next = 0.0


def fill(conn: sqlite3.Connection, client: httpx.Client, where: str = "1", params: tuple = (),
         pictures: Path | None = None) -> None:
    """Fingerprint every picture that has none, newest cards first."""
    from PIL import Image

    todo = conn.execute(f"SELECT n, id, face, picture FROM faces WHERE print IS NULL AND picture IS NOT NULL"
                        f" AND {where} ORDER BY released DESC, n", params).fetchall()
    print(f"{len(todo)} pictures to fingerprint")
    started = time.monotonic()
    for done, (n, card, face, url) in enumerate(todo, 1):
        try:
            data = picture(client, url, pictures / f"{card}_{face}.jpg" if pictures else None)
            print_ = fingerprint(Image.open(io.BytesIO(data)))
            conn.execute("UPDATE faces SET print = ? WHERE n = ?", (print_, n))
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:  # asked to slow down, or broken: stop, and run it again later
                raise
            print(f"NO PICTURE: {url}")
        if done % 100 == 0 or done == len(todo):
            conn.commit()
        if done % 1000 == 0:
            left = (time.monotonic() - started) / done * (len(todo) - done)
            print(f"{done} of {len(todo)}, about {left / 60:.0f} minutes left", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path, help="the table's file")
    parser.add_argument("--sets", nargs="+", metavar="SET", help="only fetch pictures of these sets")
    parser.add_argument("--ids", type=Path, metavar="FILE", help="only fetch pictures of these Scryfall ids")
    parser.add_argument("--pictures", type=Path, metavar="DIR", help="keep the pictures here")
    args = parser.parse_args()
    only = [*(args.sets or []), *(json.loads(args.ids.read_text(encoding="utf-8")) if args.ids else [])]
    where = "(set_code IN (SELECT value FROM json_each(?)) OR id IN (SELECT value FROM json_each(?)))"
    args.out.parent.mkdir(parents=True, exist_ok=True)
    if args.pictures:
        args.pictures.mkdir(parents=True, exist_ok=True)
    with (contextlib.closing(sqlite3.connect(args.out)) as conn,
          httpx.Client(timeout=300, headers={"User-Agent": USER_AGENT}) as client):
        refresh(conn, client)
        fill(conn, client, *((where, (json.dumps(only),) * 2) if only else ()), pictures=args.pictures)
        total, have, cards = conn.execute(
            "SELECT COUNT(*), COUNT(print), COUNT(DISTINCT oracle_id) FROM faces").fetchone()
        print(f"{args.out}: {have} of {total} faces fingerprinted, {cards} cards")


if __name__ == "__main__":
    main()
