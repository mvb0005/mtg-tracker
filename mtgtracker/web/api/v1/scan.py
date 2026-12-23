"""The card scanner's server side: which cards a phone's fingerprints may be, and
saving what was scanned. The phone never sends a picture and there is nothing
here that would take one: a lookup is at most 40 fingerprints of 96 bytes, and
a save is names and printings."""

from __future__ import annotations

import sqlite3
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from mtgtracker import scantable
from mtgtracker.services import scans
from mtgtracker.web.api.v1.common import ApiError, write
from mtgtracker.web.deps import actor, get_conn, me, require_own_deck

router = APIRouter()


def table(request: Request) -> scantable.Table:
    found = scantable.table(scantable.path_for(request.app.state.db_path))
    if found is None:
        raise ApiError(503, "no_table", "This server has no table of cards to scan against")
    return found


async def fingerprints(request: Request) -> bytes:
    """The body, given up on as soon as it is too long to be fingerprints. Only
    the reading is async, so the search runs in the threadpool."""
    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > scantable.MOST * scantable.PRINT:
            raise ApiError(413, "too_large", f"At most {scantable.MOST} fingerprints at a time")
    if not scantable.valid(body):
        raise ApiError(422, "invalid_request", f"Send whole fingerprints, {scantable.PRINT} bytes each")
    return body


@router.post("/scan/lookup")
def lookup(request: Request, prints: bytes = Depends(fingerprints)):
    """The printings nearest to any of these fingerprints (96 bytes each, one
    after the other), nearest first, with their own fingerprints. It writes
    nothing, so it leaves no audit row."""
    me(request)
    request.state.no_audit = True
    return JSONResponse(table(request).lookup(prints))


@router.get("/scan/printings/{card}")
def printings(card: str, request: Request):
    """Every paper printing of a card (its oracle id), newest first."""
    return {"printings": table(request).printings(card)}


class CardIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: Annotated[str, Field(min_length=1, max_length=300)]
    scryfall_id: Annotated[str, Field(max_length=36)] | None = Field(
        None, description="the printing; null when the scanner couldn't tell")
    finish: Literal["nonfoil", "foil", "etched"] = "nonfoil"
    like: Annotated[str, Field(max_length=36)] | None = Field(
        None, description="with no scryfall_id: any printing of the card, to tell it from others of"
        " that name. It isn't recorded as the printing")


class SessionIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    session: Annotated[str, Field(min_length=8, max_length=64)] = Field(
        description="the session's own id: saving it twice is refused with 409 `already_saved`")
    cards: Annotated[list[CardIn], Field(min_length=1, max_length=scans.MAX_CARDS)] = Field(
        description="in the order they were scanned: the last one is on top of the pile")
    deck_id: int | None = None
    pile_id: int | None = Field(None, description="scanned on top of this pile")
    pile_name: Annotated[str, Field(max_length=scans.MAX_PILE_NAME)] | None = Field(
        None, description="a new pile")
    all_new: bool = Field(False, description="don't look for these among the loose cards you already have")


@router.post("/scan/sessions", status_code=201)
def save_session(body: SessionIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Save scanned cards to one place: a deck of yours (one new version) or a
    pile, which keeps their order. Loose copies you already have are used first."""
    if body.deck_id is not None:
        require_own_deck(conn, body.deck_id, me(request))
    cards = [scans.Scanned(**card.model_dump()) for card in body.cards]
    return write(request, conn, lambda: scans.save(
        conn, me(request).id, session=body.session, cards=cards,
        deck_id=body.deck_id, pile_id=body.pile_id, pile_name=body.pile_name, all_new=body.all_new,
        imported_by=actor(request).id, commit=False), status=201)


@router.get("/scan/piles/{pile_id}")
def pile(pile_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """One of your piles, from the top down."""
    found = scans.get_pile(conn, pile_id, me(request).id)
    return {"id": found["id"], "name": found["name"], "created_at": found["created_at"], "cards": [
        {"lot_id": lot["id"], "name": lot["card_name"], "scryfall_id": lot["scryfall_id"],
         "position": lot["pile_position"]} for lot in scans.pile_cards(conn, pile_id)]}
