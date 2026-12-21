"""The deckbuilding skill over the API, so a downloaded copy can keep itself
current with the token it already has (`scripts/update.py`). Read-only, for
anyone signed in: the skill holds no one's data. Never a token: the `.env`
stays where the person put it."""

from __future__ import annotations

from fastapi import APIRouter
from fastapi.responses import Response

from mtgtracker import skillpack

router = APIRouter()


@router.get("/skill")
def skill_manifest():
    """What the current skill is: `version` (changes whenever any file
    does), and every file with its sha256 and size, as paths inside the
    skill folder. `earlier` lists the sha256 of every version each file has
    had, so a copy can tell an old file from one its person edited. Compare
    with a local copy, then fetch `download`. Read-only: nothing is ever
    uploaded here."""
    return {"name": skillpack.NAME, "version": skillpack.version(), "files": skillpack.manifest(),
            "earlier": skillpack.earlier(),
            "filename": skillpack.FILENAME, "download": "/api/v1/skill.zip"}


@router.get("/skill.zip", response_class=Response,
            responses={200: {"content": {"application/zip": {}}}})
def skill_zip():
    """The skill as a zip (one top folder, `mtg-deckbuilding/`), without any
    token. `X-Skill-Version` is the manifest's `version`."""
    return Response(
        skillpack.build(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{skillpack.FILENAME}"',
                 "X-Skill-Version": skillpack.version(), "Cache-Control": "no-store"},
    )
