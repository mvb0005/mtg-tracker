"""Prototype: a card scanner that runs in the browser (camera, model and search
are all on the phone). Off unless MTG_SCAN_ASSETS names the folder that
scripts/scan_assets.py filled; not linked from anywhere, and it writes nothing.

There is deliberately no route that accepts a picture. The page only GETs its
assets, and its CSP keeps scripts from connecting to any other host."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from mtgtracker.web.deps import me, render

router = APIRouter()

# The only files served, with their types (Windows' registry can get .mjs wrong).
ASSETS = {
    "ort.wasm.min.mjs": "text/javascript",
    "ort-wasm-simd-threaded.mjs": "text/javascript",
    "ort-wasm-simd-threaded.wasm": "application/wasm",
    "embed.onnx": "application/octet-stream",
    "gallery.bin": "application/octet-stream",
    "gallery.json": "application/json",
}
CSP = "connect-src 'self'; form-action 'none'"


def assets_dir() -> Path | None:
    folder = os.environ.get("MTG_SCAN_ASSETS", "")
    return Path(folder) if folder else None


@router.get("/dev/scan", response_class=HTMLResponse)
def scan_page(request: Request):
    me(request)
    folder = assets_dir()
    missing = [n for n in ASSETS if not n.startswith("gallery.") and not (folder / n).is_file()]
    response = render(
        request, "scan.html", missing=missing, own_gallery=(folder / "gallery.json").is_file()
    )
    response.headers["Content-Security-Policy"] = CSP
    return response


@router.get("/dev/scan/assets/{name}")
def scan_asset(name: str, request: Request):
    me(request)
    path = assets_dir() / name
    if name not in ASSETS or not path.is_file():
        raise HTTPException(status_code=404, detail="No such file")
    return FileResponse(path, media_type=ASSETS[name], headers={"Cache-Control": "private, no-cache"})
