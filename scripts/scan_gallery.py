"""Build a gallery for the scanner prototype: one 768-bit fingerprint per card
face, in OUT/gallery.bin and OUT/gallery.json, for whole sets or for a list of
cards.

    python -m venv SCRATCH && SCRATCH/bin/pip install -e . numpy pillow
    SCRATCH/bin/python scripts/scan_gallery.py OUT fdc fdn dsk
    SCRATCH/bin/python scripts/scan_gallery.py OUT --cards cards.json
    MTG_SCAN_PROTOTYPE=OUT mtg serve        # then open /dev/scan

cards.json is {"ids": [Scryfall card id, ...], "names": [card name, ...]}: every
face of each id, and for a bare name (a card whose printing isn't known) one
paper printing per illustration, at most --per-name of them. It is private, so
the cards behind the ids are cached in OUT, not in .scryfall_cache. The searches
for names are not cached: leave a few minutes between builds, or Scryfall says 429.

It downloads one picture per face from cards.scryfall.io, at most 10 a second,
and keeps only the fingerprint; OUT/pictures caches them, so adding a set later
is quick. The fingerprint is the one web/static/scan-core.js describes, and the
two must change together.
"""

from __future__ import annotations

import argparse
import datetime
import io
import json
import time
from functools import cache
from pathlib import Path

import httpx

from mtgtracker import scryfall

# numpy and Pillow are not in the tracker's venv, so they are imported where they are used.

USER_AGENT = "card-scanner-gallery/0.1"
GRID, LOW = 64, 16
CELL = (5, 7)  # pixels of a 320x448 card in each of the 64x64 cells
PER_NAME = 500  # a basic land has about 400 illustrations, and one left out is one the scanner cannot name


@cache
def cosine():
    import numpy as np

    return np.array(
        [[np.sqrt((2 if u else 1) / GRID) * np.cos((2 * x + 1) * u * np.pi / (2 * GRID)) for x in range(GRID)]
         for u in range(LOW)], np.float32)


def fingerprint(image):
    """24 little-endian 32-bit words: 256 bits each for red, green and blue."""
    import numpy as np
    from PIL import Image

    size = (GRID * CELL[0], GRID * CELL[1])
    pixels = np.asarray(image.convert("RGB").resize(size, Image.Resampling.BOX), np.float32)
    cells = pixels.reshape(GRID, CELL[1], GRID, CELL[0], 3).mean((1, 3))
    words = []
    for colour in range(3):
        low = (cosine() @ cells[..., colour] @ cosine().T).ravel()[1:]
        bits = np.append(low > np.median(low), False)
        words.append(np.packbits(bits, bitorder="little").view("<u4"))
    return np.concatenate(words)


def faces(card: dict):
    """(face number, name, picture) for each face with a picture of its own."""
    if card.get("image_uris"):
        yield 0, card["name"], card["image_uris"]["normal"]
        return
    for n, face in enumerate(card.get("card_faces") or []):
        if face.get("image_uris"):
            yield n, face["name"], face["image_uris"]["normal"]


def picture(client: httpx.Client, path: Path, url: str) -> bytes:
    if not path.exists():
        time.sleep(0.1)
        path.write_bytes(client.get(url).raise_for_status().content)
    return path.read_bytes()


def has_picture(card: dict) -> bool:
    return card["image_status"] not in ("missing", "placeholder")


def oracle_id(card: dict) -> str:
    return card.get("oracle_id") or card["card_faces"][0]["oracle_id"]


def artwork(card: dict) -> str:
    """What the front shows. Some cards have no illustration id: those count as their own."""
    front = (card.get("card_faces") or [{}])[0]
    return card.get("illustration_id") or front.get("illustration_id") or card["id"]


def set_cards(codes: list[str]) -> list[dict]:
    return [card for code in codes for card in scryfall.fetch_set_cards(code)
            if "paper" in card["games"] and has_picture(card)]


def printings(name: str) -> list[dict]:
    """Every paper printing with exactly this name, newest first."""
    cards: list[dict] = []
    url = "https://api.scryfall.com/cards/search"
    params: dict | None = {
        "q": f'!"{name}" game:paper', "unique": "prints", "order": "released", "dir": "desc"}
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(timeout=30) as client:
        while url:
            query = {"params": params} if params else {}  # next_page has the query in it
            response = scryfall._send(client, "GET", url, headers=headers, **query)
            if response.status_code == 404:  # how Scryfall says "no cards"
                break
            data = response.raise_for_status().json()
            cards += data["data"]
            url, params = data.get("next_page"), None
    return cards


def distinct_art(cards: list[dict], known: list[dict], limit: int) -> tuple[list[dict], int]:
    """At most `limit` of `cards`, one per illustration that `known` doesn't have, and how many
    there were. Printings from a set in `known` come first: they are the likeliest to be the card."""
    seen = {artwork(card) for card in known}
    sets = {card["set"] for card in known}
    picked = []
    for card in sorted(cards, key=lambda c: c["set"] not in sets):  # stable: newest first within each half
        if has_picture(card) and artwork(card) not in seen:
            seen.add(artwork(card))
            picked.append(card)
    return picked[:limit], len(picked)


def listed_cards(wanted: dict, per_name: int) -> list[dict]:
    """The cards of a --cards file. Says what it left out: nothing is dropped quietly."""
    ids = list(dict.fromkeys(wanted.get("ids", [])))
    found = scryfall.fetch_collection([{"id": i} for i in ids])
    cards = []
    for i, card in zip(ids, found, strict=True):
        if card is None:
            print(f"NOT FOUND: {i}")
        elif not has_picture(card):
            print(f"NO PICTURE: {i}")
        else:
            cards.append(card)
    print(f"{len(cards)} of {len(ids)} ids have a picture")
    known = list(cards)
    for name in wanted.get("names", []):
        prints = printings(name)
        picked, total = distinct_art(prints, known, per_name)
        print(f"{name}: {len(picked)} of {total} further illustrations" if prints else f"NOT FOUND: {name}")
        cards += picked
    return cards


def build(out: Path, cards: list[dict], sets: list[str], name: str | None) -> None:
    import numpy as np
    from PIL import Image

    pictures = out / "pictures"
    pictures.mkdir(parents=True, exist_ok=True)
    rows, prints = [], []
    with httpx.Client(timeout=60, headers={"User-Agent": USER_AGENT}) as client:
        for card in cards:
            for n, face, url in faces(card):
                data = picture(client, pictures / f"{card['id']}_{n}.jpg", url)
                prints.append(fingerprint(Image.open(io.BytesIO(data))))
                rows.append([card["id"], n, face, card["set"], card["collector_number"], oracle_id(card)])
    info = {"name": name, "built": datetime.date.today().isoformat(), "sets": sets, "cards": rows}
    (out / "gallery.bin").write_bytes(np.stack(prints).astype("<u4").tobytes())
    (out / "gallery.json").write_text(
        json.dumps(info, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(rows)} pictures of {len({row[5] for row in rows})} cards in {out}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("sets", nargs="*", metavar="SET", help="Scryfall set codes")
    parser.add_argument("--cards", type=Path, metavar="FILE", help="a list of cards instead of sets")
    parser.add_argument("--per-name", type=int, default=PER_NAME, metavar="N",
                        help="most illustrations for a bare name (default %(default)s)")
    args = parser.parse_args()
    if bool(args.sets) == bool(args.cards):
        parser.error("give either sets or --cards FILE")
    if args.cards:
        scryfall.CACHE_DIR = args.out / "scryfall"
        scryfall.USER_AGENT = USER_AGENT
        cards = listed_cards(json.loads(args.cards.read_text(encoding="utf-8")), args.per_name)
        build(args.out, cards, [], "your collection")
    else:
        build(args.out, set_cards(args.sets), args.sets, None)


if __name__ == "__main__":
    main()
