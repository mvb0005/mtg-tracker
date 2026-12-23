"""A lot's money over JSON: its cost basis and the price its owner last saw
for it. The site never looks a price up: the caller sends the number, the day
it was seen (`as_of`) and where (`source`). None of these touch a deck."""

from __future__ import annotations

import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from mtgtracker import values
from mtgtracker.services import NotFoundError
from mtgtracker.services import collection as collection_service
from mtgtracker.services import purchases as purchase_service
from mtgtracker.services import values as service
from mtgtracker.web.api.v1.common import write
from mtgtracker.web.deps import get_conn, me, require_own_deck, require_own_lot

router = APIRouter()

Cents = Annotated[StrictInt, Field(ge=0, le=service.MAX_CENTS)] | None
AS_OF = "the day the price was seen, YYYY-MM-DD; defaults to today"
SOURCE = f"where the price was seen; defaults to {values.DEFAULT_SOURCE}"


def _lots_json(conn: sqlite3.Connection, lot_ids: list[int]) -> list[dict]:
    out = []
    for lot_id in lot_ids:
        row = conn.execute("SELECT * FROM lots WHERE id = ?", (lot_id,)).fetchone()
        out.append({"lot_id": lot_id, "name": row["card_name"], **values.lot_value(row).json()})
    return out


class LotIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cost_cents: Cents = Field(None, description="the cost basis; null clears it")
    price_cents: Cents = Field(
        None, description="the price seen for this printing and finish; null clears it")
    price_as_of: str | None = Field(None, description=AS_OF)
    price_source: str | None = Field(None, description=SOURCE)

    @model_validator(mode="after")
    def _something(self):
        if not self.model_fields_set & {"cost_cents", "price_cents"}:
            raise ValueError("give cost_cents, price_cents or both (null clears one)")
        if self.price_cents is None and (self.price_as_of or self.price_source):
            raise ValueError("price_as_of and price_source go with a price_cents")
        return self


@router.patch("/lots/{lot_id}")
def edit_lot(lot_id: int, body: LotIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Change one of the principal's lots: `cost_cents` (what it cost) and/or
    `price_cents` with `price_as_of` and `price_source` (what it sells for).
    A field left out stays as it is; null clears it. 403 for someone else's
    card, 404 for an unknown one, 409 `lot_disposed` for one that was sold."""
    require_own_lot(conn, lot_id, me(request))
    costs = [(lot_id, body.cost_cents)] if "cost_cents" in body.model_fields_set else []
    prices = ([{"lot_id": lot_id, "price_cents": body.price_cents}]
              if "price_cents" in body.model_fields_set else [])

    def run() -> dict:
        notice = service.set_values(conn, costs=costs, prices=prices, as_of=body.price_as_of,
                                    source=body.price_source, commit=False)
        return {**_lots_json(conn, [lot_id])[0], "notice": notice}

    return write(request, conn, run)


class CostIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lot_id: int
    cost_cents: Cents = Field(description="null clears it")


class CostsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    updates: list[CostIn] = Field(min_length=1, max_length=service.MAX_LOTS)


@router.post("/lots/costs")
def set_costs(body: CostsIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Set the cost basis of many of the principal's lots, all or nothing: one
    bad amount, unknown lot (404), lot named twice (422), sold card (409) or
    card that isn't the principal's (403) refuses the call. `?dry_run=1` previews."""
    ids = [u.lot_id for u in body.updates]
    for lot_id in ids:
        require_own_lot(conn, lot_id, me(request))

    def run() -> dict:
        costs = [(u.lot_id, u.cost_cents) for u in body.updates]
        notice = service.set_values(conn, costs=costs, commit=False)
        return {"updated": len(ids), "lots": _lots_json(conn, ids), "notice": notice}

    return write(request, conn, run)


class PriceIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lot_id: int
    price_cents: Cents = Field(description="null clears it")
    as_of: str | None = Field(None, description="for this card alone; defaults to the request's")
    source: str | None = Field(None, description="for this card alone; defaults to the request's")


class PricesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    updates: list[PriceIn] = Field(min_length=1, max_length=service.MAX_LOTS)
    as_of: str | None = Field(None, description=AS_OF)
    source: str | None = Field(None, description=SOURCE)


@router.post("/lots/prices")
def set_prices(body: PricesIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Record prices you looked up for many of the principal's lots, all or
    nothing, with the day (`as_of`) and place (`source`) they were seen. Each
    price is for that lot's printing and finish, and is cleared if either
    changes later. Same refusals as `POST /lots/costs`; a date in the future
    is 422. `?dry_run=1` previews."""
    ids = [u.lot_id for u in body.updates]
    for lot_id in ids:
        require_own_lot(conn, lot_id, me(request))

    def run() -> dict:
        notice = service.set_values(conn, prices=[u.model_dump() for u in body.updates], as_of=body.as_of,
                                    source=body.source, commit=False)
        return {"updated": len(ids), "lots": _lots_json(conn, ids), "notice": notice}

    return write(request, conn, run)


class FromPricesIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    deck_id: int | None = None
    import_id: int | None = None
    purchase_id: int | None = None
    overwrite: bool = Field(False, description="also replace cost bases already recorded")

    @model_validator(mode="after")
    def _one(self):
        if len([f for f in service.SCOPES if getattr(self, f) is not None]) != 1:
            raise ValueError(f"give exactly one of {', '.join(service.SCOPES)}")
        return self


def require_own_scope(conn: sqlite3.Connection, scope: str, scope_id: int, user) -> None:
    """A deck, import or purchase of this person's: 404 if it doesn't exist
    (or is someone else's purchase, which is private), 403 if it isn't theirs."""
    if scope == "deck_id":
        require_own_deck(conn, scope_id, user)
        return
    get = {"import_id": collection_service.get_import, "purchase_id": purchase_service.get_purchase}[scope]
    try:
        owner_id = get(conn, scope_id)["owner_id"]
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    if owner_id != user.id:
        if scope == "purchase_id":
            raise HTTPException(status_code=404, detail="No such purchase")
        raise HTTPException(status_code=403, detail="That isn't your import")


@router.post("/lots/costs/from-prices")
def costs_from_prices(body: FromPricesIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Make each card's recorded price its cost basis, for the principal's
    cards in one deck, import or purchase. Cards that already have a cost
    basis keep it unless `overwrite`; cards with no recorded price are left
    alone and counted in `without_price`. `?dry_run=1` previews."""
    user = me(request)
    scope = next(f for f in service.SCOPES if getattr(body, f) is not None)
    scope_id = getattr(body, scope)
    require_own_scope(conn, scope, scope_id, user)
    return write(request, conn, lambda: service.costs_from_prices(
        conn, user.id, scope, scope_id, overwrite=body.overwrite, commit=False))
