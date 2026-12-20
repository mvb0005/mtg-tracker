"""Printings over JSON: choose a printing for any of the principal's cards,
or put them back on the default. A printing is optional: a card with none
chosen is shown as its card's default printing and nothing needs doing."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel, ConfigDict, Field

from mtgtracker.services import printings as service
from mtgtracker.web.api.v1.common import write
from mtgtracker.web.deps import get_conn, me, require_own_lot

router = APIRouter()


class PinIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lot_id: int
    set: str = Field(description="the Scryfall set code, e.g. fdc")
    collector_number: str
    finish: str | None = Field(None, description="nonfoil, foil or etched; defaults to the lot's own")


class OverrideIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pins: list[PinIn] = Field(
        default_factory=list,
        description="the printing to show each lot as, replacing whatever it had")
    defaults: list[int] = Field(
        default_factory=list, description="lot ids that go back to their card's default printing")


@router.post("/printings")
def override_printings(body: OverrideIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Override the printing of the principal's own lots, wherever they came
    from (a purchase, a collection import, a precon). `pins` give a lot a
    printing by set + collector number, whether or not it had one (looked up
    on Scryfall when it isn't cached); `defaults` clear a lot's printing so it
    shows its card's default again (its finish stays). Send either or both;
    a lot may appear once. Everything is checked before anything is written:
    a printing that isn't that card or doesn't come in the finish, or a lot
    named twice, refuses the whole call (422 `rejected`); a lot that isn't
    the principal's is 403, an unknown one 404. Lot ids are in `GET
    /collection`, `GET /decks/{id}` and `GET /purchases/{id}`. `?dry_run=1`
    previews."""
    owner = me(request)
    for lot_id in [pin.lot_id for pin in body.pins] + body.defaults:
        require_own_lot(conn, lot_id, owner)

    def run() -> dict:
        return service.override(
            conn, owner.id, pins=[p.model_dump() for p in body.pins], defaults=body.defaults, commit=False)

    return write(request, conn, run)
