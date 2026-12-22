"""Fill the scanner prototype's assets folder: the model, ONNX Runtime Web, and
(with --set) a gallery of card fingerprints. Nothing it downloads belongs in git.

    python -m venv SCRATCH && SCRATCH/bin/pip install -e . numpy pillow onnxruntime
    SCRATCH/bin/python scripts/scan_assets.py OUT                      # model + runtime (sample gallery)
    SCRATCH/bin/python scripts/scan_assets.py OUT --set fdc --set fdn  # and your own gallery
    MTG_SCAN_ASSETS=OUT mtg serve                                      # then open /dev/scan

The first form needs nothing beyond httpx. A gallery downloads one picture per
card face from cards.scryfall.io, at most 10 a second, and keeps only its
256-number fingerprint. OUT/pictures caches them, so adding a set is quick.
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import tarfile
import time
from pathlib import Path

import httpx

from mtgtracker import scryfall

MODEL = (
    "https://huggingface.co/dhvazquez/mtg_card_identification_embeddings/resolve/"
    "653d88d94b2beb31a7894561e7c6b26f589a3861/20260521-044732/onnx/mtg_embed_fp32.onnx",
    "fa092cdc8a25b0f3b80ee0ec0580fc9b4e0dc03bb49f9b7ffa43b83b88672ed2",
)
RUNTIME = (
    "https://registry.npmjs.org/onnxruntime-web/-/onnxruntime-web-1.31.1.tgz",
    "bdccdb9fbb9ab537247c0c734e9b1d2b1b338b4f2a09faa58f0dc1cfa27c312c",
)
RUNTIME_FILES = ("ort.wasm.min.mjs", "ort-wasm-simd-threaded.mjs", "ort-wasm-simd-threaded.wasm")
SIZE = (320, 448)
SCALE = 400  # unit vectors times this, rounded, fit an int8
MEAN, STD = (0.485, 0.456, 0.406), (0.229, 0.224, 0.225)


def download(client: httpx.Client, url: str, sha256: str) -> bytes:
    data = client.get(url, follow_redirects=True).raise_for_status().content
    if hashlib.sha256(data).hexdigest() != sha256:
        raise SystemExit(f"{url}: not the file this was written for (sha256 differs)")
    return data


def faces(card: dict):
    """(face number, name, picture) for each face with a picture of its own."""
    if card.get("image_uris"):
        yield 0, card["name"], card["image_uris"]["normal"]
        return
    for n, face in enumerate(card.get("card_faces") or []):
        if face.get("image_uris"):
            yield n, face["name"], face["image_uris"]["normal"]


def picture(client: httpx.Client, folder: Path, card_id: str, face: int, url: str) -> bytes:
    path = folder / f"{card_id}_{face}.jpg"
    if not path.exists():
        time.sleep(0.1)
        path.write_bytes(client.get(url).raise_for_status().content)
    return path.read_bytes()


def build_gallery(client: httpx.Client, out: Path, sets: list[str]) -> int:
    import numpy as np
    import onnxruntime
    from PIL import Image

    session = onnxruntime.InferenceSession(str(out / "embed.onnx"))
    name = session.get_inputs()[0].name
    folder = out / "pictures"
    folder.mkdir(exist_ok=True)
    rows, vectors = [], []
    for code in sets:
        for card in scryfall.fetch_set_cards(code):
            if "paper" not in card["games"] or card["image_status"] in ("missing", "placeholder"):
                continue
            for n, face_name, url in faces(card):
                image = Image.open(io.BytesIO(picture(client, folder, card["id"], n, url))).convert("RGB")
                pixels = np.asarray(image.resize(SIZE, Image.Resampling.BOX), np.float32) / 255
                pixels = (pixels - np.float32(MEAN)) / np.float32(STD)
                vector = session.run(None, {name: pixels.transpose(2, 0, 1)[None]})[0][0]
                vectors.append(vector / np.linalg.norm(vector))
                oracle = card.get("oracle_id") or card["card_faces"][0]["oracle_id"]
                rows.append([card["id"], n, face_name, card["set"], card["collector_number"], oracle])
    table = np.clip(np.round(np.stack(vectors) * SCALE), -127, 127).astype(np.int8)
    (out / "gallery.bin").write_bytes(table.tobytes())
    info = {"model": MODEL[1][:12], "sets": sets, "dim": table.shape[1], "scale": SCALE, "cards": rows}
    (out / "gallery.json").write_text(
        json.dumps(info, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
    )
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("out", type=Path)
    parser.add_argument("--set", action="append", default=[], dest="sets", metavar="CODE")
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=120, headers={"User-Agent": scryfall.USER_AGENT}) as client:
        if not (args.out / "embed.onnx").exists():
            (args.out / "embed.onnx").write_bytes(download(client, *MODEL))
        if not all((args.out / n).exists() for n in RUNTIME_FILES):
            with tarfile.open(fileobj=io.BytesIO(download(client, *RUNTIME))) as tar:
                for n in RUNTIME_FILES:
                    (args.out / n).write_bytes(tar.extractfile(f"package/dist/{n}").read())
        print(f"model and runtime in {args.out}")
        if args.sets:
            print(f"gallery: {build_gallery(client, args.out, args.sets)} pictures from {', '.join(args.sets)}")


if __name__ == "__main__":
    main()
