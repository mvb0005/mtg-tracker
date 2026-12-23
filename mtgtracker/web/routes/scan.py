"""Prototype: a card scanner that runs in the browser (camera, fingerprint and
search are all on the phone). Off unless MTG_SCAN_PROTOTYPE is set, not linked
from anywhere, and it writes nothing.

MTG_SCAN_PROTOTYPE=1 uses the small gallery in static/; a folder uses the
gallery scripts/scan_gallery.py wrote there.

There is deliberately no route that accepts a picture. The page only GETs its
gallery, and its CSP keeps scripts from connecting to any other host."""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse

from mtgtracker.web.deps import me, render

router = APIRouter()

GALLERY = {"gallery.bin": "application/octet-stream", "gallery.json": "application/json"}
CSP = "connect-src 'self'; form-action 'none'"


def enabled() -> bool:
    return bool(os.environ.get("MTG_SCAN_PROTOTYPE"))


def gallery_dir() -> Path | None:
    """The folder with a gallery of its own, or None for the sample."""
    folder = Path(os.environ.get("MTG_SCAN_PROTOTYPE", ""))
    return folder if (folder / "gallery.json").is_file() else None


@router.get("/dev/scan", response_class=HTMLResponse)
def scan_page(request: Request):
    me(request)
    response = render(request, "scan.html", own_gallery=gallery_dir() is not None)
    response.headers["Content-Security-Policy"] = CSP
    return response


@router.get("/dev/scan/{name}")
def scan_gallery(name: str, request: Request):
    me(request)
    folder = gallery_dir()
    if folder is None or name not in GALLERY or not (folder / name).is_file():
        raise HTTPException(status_code=404, detail="No such file")
    headers = {"Cache-Control": "private, no-cache"}
    return FileResponse(folder / name, media_type=GALLERY[name], headers=headers)
