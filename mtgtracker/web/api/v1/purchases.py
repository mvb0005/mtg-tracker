"""Purchases over JSON: record singles bought somewhere, list them, undo one.
A purchase only adds cards to the principal's collection; it never touches a
deck (`wanted_by` merely says which decks want the new cards)."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from mtgtracker import purchases, values
from mtgtracker.confirm import risky
from mtgtracker.printings import default_json
from mtgtracker.services import purchases as service
from mtgtracker.web import deps
from mtgtracker.web.api.v1.common import Fields, write
from mtgtracker.web.deps import get_conn, me

router = APIRouter()


class PurchaseIn(BaseModel):
    vendor: str
    date: str | None = Field(None, description="YYYY-MM-DD; defaults to today")
    tax_cents: int
    shipping_cents: int
    total_cents: int
    cart: str = Field(description="the cart text: a store CSV, a checkout paste, or a plain list")


def _plan_json(plan: purchases.PurchasePlan, summary: purchases.PurchaseSummary) -> dict:
    return {
        "transaction_id": summary.transaction_id, "vendor": plan.vendor, "date": plan.date,
        "format": plan.format, "lines": summary.lines, "copies": summary.copies,
        "subtotal_cents": plan.subtotal_cents, "tax_cents": plan.tax_cents,
        "shipping_cents": plan.shipping_cents, "total_cents": summary.total_cents,
        "unpinned": summary.unpinned, "wanted_by": summary.wanted_by, "line_detail": summary.detail,
    }


def _owned(conn: sqlite3.Connection, request: Request, purchase_id: int) -> sqlite3.Row:
    """The principal's purchase; someone else's is simply not found."""
    try:
        row = service.get_purchase(conn, purchase_id)
    except service.NotFoundError:
        raise HTTPException(status_code=404, detail="No such purchase") from None
    if row["owner_id"] != me(request).id:
        raise HTTPException(status_code=404, detail="No such purchase")
    return row


@router.post("/purchases", status_code=201)
def add_purchase(body: PurchaseIn, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Record a purchase for the principal. Every card is resolved and the
    money reconciled before anything is written (422 `rejected` with the
    exact difference, 422 `cards_not_found` with `names`). A line whose
    printing the cart doesn't settle is still recorded, with no printing
    chosen: its `needs_printing_because` says why and `unpinned` counts such
    copies, which show their card's default printing (nothing needs doing).
    `?dry_run=1` returns the same preview and writes nothing."""
    owner = me(request)

    def run() -> dict:
        plan, summary = service.record_purchase(
            conn, owner, body.cart, vendor=body.vendor, date=body.date, tax_cents=body.tax_cents,
            shipping_cents=body.shipping_cents, total_cents=body.total_cents, commit=False,
        )
        return {**_plan_json(plan, summary), "notice": summary.message(dry_run=deps.is_dry_run(request))}

    return write(request, conn, run, status=201)


@router.get("/purchases")
def list_purchases(request: Request, source: str | None = None, conn: sqlite3.Connection = Depends(get_conn)):
    """The principal's purchases, newest first (`?source=manual` for the ones recorded by hand)."""
    rows = conn.execute(
        """
        SELECT transactions.*,
               (SELECT COUNT(*) FROM lots WHERE lots.transaction_id = transactions.id) AS copies
        FROM transactions WHERE owner_id = ? AND (? IS NULL OR source = ?)
        ORDER BY created_at DESC, id DESC
        """,
        (me(request).id, source, source),
    ).fetchall()
    return {"purchases": [
        {"id": r["id"], "vendor": r["vendor"], "date": r["created_at"][:10], "source": r["source"],
         "copies": r["copies"], "subtotal_cents": r["subtotal_cents"], "tax_cents": r["tax_cents"],
         "shipping_cents": r["shipping_cents"], "total_cents": r["total_cents"]} for r in rows
    ]}


@router.get("/purchases/{purchase_id}")
def get_purchase(purchase_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """One purchase: its lines, and each line's lots with their cost. A lot's
    `needs_printing` only says that no printing was chosen for it (nothing
    needs doing): it is shown as `default_printing`, which is null when a
    printing is chosen or none is cached."""
    txn = _owned(conn, request, purchase_id)
    lines = []
    for p in conn.execute("SELECT * FROM products WHERE transaction_id = ? ORDER BY id", (purchase_id,)):
        lots = conn.execute(
            """
            SELECT lots.id, lots.card_name, lots.scryfall_id, lots.set_code, lots.collector_number,
                   lots.finish, lots.allocated_cost_cents, lots.notes,
                   lots.price_cents, lots.price_as_of, lots.price_source,
                   EXISTS (SELECT 1 FROM deck_cards WHERE deck_cards.lot_id = lots.id) AS on_a_deck_list
            FROM lots WHERE product_id = ? ORDER BY lots.id
            """,
            (p["id"],),
        ).fetchall()
        lines.append({
            "product_id": p["id"], "text": p["title"], "card": p["display_name"], "qty": p["qty"],
            "unit_cents": p["unit_price_cents"], "subtotal_cents": p["line_subtotal_cents"],
            "tax_shipping_cents": p["tax_allocated_cents"], "cost_basis_cents": p["cost_basis_cents"],
            "lots": [
                {"lot_id": lot["id"], "card": lot["card_name"], "scryfall_id": lot["scryfall_id"],
                 "set_code": lot["set_code"], "collector_number": lot["collector_number"],
                 "finish": lot["finish"], **values.lot_value(lot).json(),
                 "needs_printing": lot["scryfall_id"] is None,
                 "default_printing": default_json(lot["scryfall_id"], lot["card_name"], lot["finish"]),
                 "notes": lot["notes"],
                 "on_a_deck_list": bool(lot["on_a_deck_list"])}
                for lot in lots
            ],
        })
    return {
        "id": txn["id"], "vendor": txn["vendor"], "date": txn["created_at"][:10], "source": txn["source"],
        "subtotal_cents": txn["subtotal_cents"], "tax_cents": txn["tax_cents"],
        "shipping_cents": txn["shipping_cents"], "total_cents": txn["total_cents"], "lines": lines,
    }


class PinIn(BaseModel):
    lot_id: int
    set: str = Field(description="the Scryfall set code, e.g. fdc")
    collector_number: str
    finish: str | None = Field(None, description="defaults to the lot's own")


class PrintingsIn(BaseModel):
    cart: str | None = Field(
        None, description="the cart again, with sets: pins each line's copies that have no printing chosen")
    pins: list[PinIn] = Field(default_factory=list, description="exact printings for single lots")
    replace: bool = Field(False, description="let `pins` change lots that already have a printing")


@router.post("/purchases/{purchase_id}/printings")
def pin_printings(
    purchase_id: int, body: PrintingsIn, request: Request, conn: sqlite3.Connection = Depends(get_conn),
):
    """Pin the printings of a recorded purchase's cards that have none
    (optional: a card with none shows its default printing; `POST /printings`
    does the same for any lot and can also go back to the default).
    `pins` set single lots exactly (all are checked first; one that doesn't
    check out refuses the call, 422). `cart` is the store's list again with
    sets: each line pins that card's unpinned copies when its set holds
    exactly one printing of it (a set that isn't cached is searched for the
    card), and `lines` says why any line stayed unpinned. Lots that already
    have a printing are left alone, unless `replace` is true: then `pins`
    (never `cart`) may correct them. `?dry_run=1` previews."""
    _owned(conn, request, purchase_id)

    def run() -> dict:
        result = service.pin_printings(
            conn, purchase_id, cart=body.cart, pins=[p.model_dump() for p in body.pins],
            replace=body.replace, commit=False)
        verb = "Would pin" if deps.is_dry_run(request) else "Pinned"
        notice = (f"{verb} {result['pinned']} card{'s' if result['pinned'] != 1 else ''}; "
                  f"{result['unpinned']} show{'s' if result['unpinned'] == 1 else ''} the default printing.")
        return {"purchase_id": purchase_id, **result, "notice": notice}

    return write(request, conn, run)


@router.delete("/purchases/{purchase_id}")
@risky
def delete_purchase(
    purchase_id: int, request: Request, confirm: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
):
    """Undo a purchase recorded by hand (RISKY): deletes its lots, lines and
    record. 409 purchase_in_use (with `blockers`) if any lot is on a deck
    list, disposed, in a version snapshot or in a change. A system actor
    first gets the preview and a token (409 confirm_required); repeat with
    ?confirm=TOKEN. ?dry_run=1 returns the preview for anyone, changing nothing."""
    _owned(conn, request, purchase_id)  # 404 unless it is the principal's
    notice = deps.run_risky(
        request, conn, lambda c: service.delete_purchase(c, purchase_id, commit=False), Fields(confirm)
    )
    return JSONResponse({"notice": notice, "preview": request.state.audit_preview})
