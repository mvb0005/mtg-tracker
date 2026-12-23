"""Build a gallery for the scanner prototype: one 768-bit fingerprint per card
face of the sets given, in OUT/gallery.bin and OUT/gallery.json.

    python -m venv SCRATCH && SCRATCH/bin/pip install -e . numpy pillow
    SCRATCH/bin/python scripts/scan_gallery.py OUT fdc fdn dsk
    MTG_SCAN_PROTOTYPE=OUT mtg serve        # then open /dev/scan

It downloads one picture per face from cards.scryfall.io, at most 10 a second,
and keeps only the fingerprint; OUT/pictures caches them, so adding a set later
is quick. The fingerprint is the one web/static/scan-core.js describes, and the
two must change together.
"""

from __future__ import annotations

import argparse
import io
import json
import time
from pathlib import Path

import httpx
import numpy as np
from PIL import Image

from mtgtracker import scryfall

USER_AGENT = "card-scanner-gallery/0.1"
GRID, LOW = 64, 16
CELL = (5, 7)  # pixels of a 320x448 card in each of the 64x64 cells
COSINE = np.array(
    [[np.sqrt((2 if u else 1) / GRID) * np.cos((2 * x + 1) * u * np.pi / (2 * GRID)) for x in range(GRID)]
     for u in range(LOW)], np.float32)


def fingerprint(image: Image.Image) -> np.ndarray:
    """24 little-endian 32-bit words: 256 bits each for red, green and blue."""
    size = (GRID * CELL[0], GRID * CELL[1])
    pixels = np.asarray(image.convert("RGB").resize(size, Image.Resampling.BOX), np.float32)
    cells = pixels.reshape(GRID, CELL[1], GRID, CELL[0], 3).mean((1, 3))
    words = []
    for colour in range(3):
        low = (COSINE @ cells[..., colour] @ COSINE.T).ravel()[1:]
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


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("sets", nargs="+", metavar="SET", help="Scryfall set codes")
    args = parser.parse_args()
    pictures = args.out / "pictures"
    pictures.mkdir(parents=True, exist_ok=True)
    rows, prints = [], []
    with httpx.Client(timeout=60, headers={"User-Agent": USER_AGENT}) as client:
        for code in args.sets:
            for card in scryfall.fetch_set_cards(code):
                if "paper" not in card["games"] or card["image_status"] in ("missing", "placeholder"):
                    continue
                for n, name, url in faces(card):
                    data = picture(client, pictures / f"{card['id']}_{n}.jpg", url)
                    prints.append(fingerprint(Image.open(io.BytesIO(data))))
                    oracle = card.get("oracle_id") or card["card_faces"][0]["oracle_id"]
                    rows.append([card["id"], n, name, card["set"], card["collector_number"], oracle])
    (args.out / "gallery.bin").write_bytes(np.stack(prints).astype("<u4").tobytes())
    (args.out / "gallery.json").write_text(
        json.dumps({"sets": args.sets, "cards": rows}, ensure_ascii=False, separators=(",", ":")),
        encoding="utf-8")
    print(f"{len(rows)} pictures from {', '.join(args.sets)} in {args.out}")


if __name__ == "__main__":
    main()
