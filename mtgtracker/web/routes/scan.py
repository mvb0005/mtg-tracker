"""The card scanner's page, and the piles it makes. The camera, the picture and
the fingerprint are all on the phone; what it sends is in web/api/v1/scan.py.
Without a table (mtgtracker/scantable.py) the page says so and nothing links
to it."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse

from mtgtracker import cardinfo, scantable
from mtgtracker.services import NotFoundError, scans
from mtgtracker.web.deps import form_int, get_conn, me, redirect, render

router = APIRouter()

# A script here can connect to no other host, send no form, and load images only from this site and Scryfall
# (the cards' own pictures), so it has nowhere else to put a picture.
CSP = ("connect-src 'self'; form-action 'none';"
       " img-src 'self' https://cards.scryfall.io https://svgs.scryfall.io")


def available(request: Request) -> bool:
    return scantable.path_for(request.app.state.db_path).is_file()


@router.get("/scan", response_class=HTMLResponse)
def scan_page(
    request: Request, deck: str = "", pile: str = "", notice: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    user = me(request)
    decks = conn.execute("SELECT id, name FROM decks WHERE owner_id = ? ORDER BY name COLLATE NOCASE",
                         (user.id,)).fetchall()
    response = render(
        request, "scan.html", decks=decks, piles=scans.piles(conn, user.id), notice=notice,
        to_deck=form_int(deck), to_pile=form_int(pile))
    response.headers["Content-Security-Policy"] = CSP
    return response


@router.get("/dev/scan")
def old_address():
    return redirect("/scan")


@router.get("/piles/{pile_id}", response_class=HTMLResponse)
def pile_page(pile_id: int, request: Request, notice: str = "", conn: sqlite3.Connection = Depends(get_conn)):
    try:
        pile = scans.get_pile(conn, pile_id, me(request).id)
    except NotFoundError as exc:
        return render(request, "pile.html", status_code=404, pile=None, cards=[], error=str(exc))
    cards = [{**dict(lot), "art": cardinfo.lookup(lot["scryfall_id"], lot["card_name"], lot["finish"])}
             for lot in scans.pile_cards(conn, pile_id)]
    return render(request, "pile.html", pile=pile, cards=cards, notice=notice)


@router.post("/piles/{pile_id}/break-up")
def break_up_pile(pile_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    try:
        return redirect("/scan", notice=scans.break_up(conn, pile_id, me(request).id))
    except NotFoundError as exc:
        return render(request, "pile.html", status_code=404, pile=None, cards=[], error=str(exc))
