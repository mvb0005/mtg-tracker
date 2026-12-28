"""Deck exports: decklist, shopping list, per-friend borrow lists, proxy print sheets."""

from __future__ import annotations

import sqlite3
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse

from mtgtracker import deckmods
from mtgtracker.services import NotFoundError, ServiceError
from mtgtracker.services import exports as export_service
from mtgtracker.services import printings as printing_service
from mtgtracker.web import proxies, queries
from mtgtracker.web.deps import get_conn, me, render, require_own_deck

router = APIRouter()


def export_detail(request: Request, conn: sqlite3.Connection, deck_id: int) -> dict:
    detail = queries.get_deck(conn, deck_id, viewer_id=me(request).id)
    if detail is None:
        raise HTTPException(status_code=404, detail="No such deck")
    return detail


@router.get("/decks/{deck_id}/export", response_class=HTMLResponse)
def deck_export_page(deck_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """The deck as text to copy or download: decklist, shopping list, and
    what to borrow from each friend. Read-only, so friends can use it too."""
    detail = export_detail(request, conn, deck_id)
    return render(
        request, "deck_export.html", deck=detail["deck"], identity=detail["identity"],
        exports=queries.deck_exports(detail), value=detail["value"],
    )


@router.get("/decks/{deck_id}/export/{kind}.txt", response_class=PlainTextResponse)
def deck_export_text(
    deck_id: int, kind: str, request: Request, conn: sqlite3.Connection = Depends(get_conn)
):
    detail = export_detail(request, conn, deck_id)
    try:
        text, filename = export_service.export_text(detail, kind)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return PlainTextResponse(text, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/decks/{deck_id}/proxies", response_class=HTMLResponse)
def deck_proxies(
    deck_id: int, request: Request, cards: str = "", since: str = "", style: str = "", basics: str = "",
    tokens: str = "", skip: list[str] = Query([]), notice: str = "", error: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Print sheets of the deck's cards at true size, for playtesting on
    paper. Read-only, so friends can use it too. Unknown options fall back to
    the defaults, like the deck page's filters."""
    detail = export_detail(request, conn, deck_id)
    earlier = {str(row["version"]): row["id"] for row in conn.execute(
        "SELECT id, version FROM deck_versions WHERE deck_id = ? AND version < ? ORDER BY version DESC",
        (deck_id, detail["deck"]["version"]),
    )}
    cards = cards if cards in proxies.CARDS and (cards != "changed" or earlier) else "all"
    since = since if since in earlier else next(iter(earlier), "")
    before = deckmods.version_names(conn, earlier[since]) if cards == "changed" else None
    listed = proxies.choose(detail, cards, basics=basics == "1", before=before)
    printed = proxies.slots([g for g in listed if g["card_name"] not in skip], tokens=tokens == "1")
    return render(
        request, "deck_proxies.html", deck=detail["deck"], identity=detail["identity"],
        cards=cards, since=since, versions=list(earlier), style=style if style in proxies.STYLES else "image",
        basics=basics == "1", tokens=tokens == "1", skip=skip, names=proxies.names(listed),
        printed=len(printed), sheets=proxies.sheets(printed),
        can_edit=detail["deck"]["owner_id"] == me(request).id, notice=notice, error=error,
        no_token_text=len(queries.missing_tokens(detail["groups"])) if tokens == "1" else 0,
        no_text=sorted({g["card_name"] for g in listed if not g["art"].faces}),
        no_image=sorted({s["name"] for s in printed if not s["image"]}),
    )


PROXY_OPTIONS = ("cards", "since", "style", "basics", "tokens", "skip")


@router.post("/decks/{deck_id}/proxies/tokens")
async def deck_proxy_tokens(deck_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Look up the deck's tokens on Scryfall, then back to the sheets with the
    form's choices. Owner only, like looking up a set for a card."""
    require_own_deck(conn, deck_id, me(request))
    form = await request.form()
    query = [(k, v) for k, v in form.multi_items() if k in PROXY_OPTIONS and isinstance(v, str)]
    missing = queries.missing_tokens(export_detail(request, conn, deck_id)["groups"])
    try:
        # Off the event loop: Scryfall can take seconds.
        query.append(("notice", await run_in_threadpool(printing_service.fetch_tokens, missing)))
    except ServiceError as exc:
        query.append(("error", str(exc)))
    return RedirectResponse(f"/decks/{deck_id}/proxies?{urlencode(query)}", status_code=303)
