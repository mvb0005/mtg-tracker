"""/values: what your cards cost and the prices you recorded for them, one
row per card, edited as one form. For the whole collection or for one deck,
import or purchase (`in=deck-2`, `import-3`, `purchase-1`)."""

from __future__ import annotations

import sqlite3
from datetime import date

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse

from mtgtracker import values
from mtgtracker.services import ServiceError
from mtgtracker.services import values as service
from mtgtracker.web import queries
from mtgtracker.web.api.v1.lots import require_own_scope
from mtgtracker.web.deps import form_int, get_conn, me, redirect, render, require_own_lot

router = APIRouter()

SHOW = {"all": "All", "no-cost": "No cost basis", "no-price": "No price", "old": "Old price"}
PAGE = 150  # cards a page: two inputs and their old values each, under the form parser's 1000 fields


def _scope(conn: sqlite3.Connection, within: str, user) -> tuple[str, int] | None:
    """ "deck-2" -> ("deck_id", 2), checked to be this person's; None for ""."""
    if not within:
        return None
    kind, _, number = within.partition("-")
    scope, scope_id = f"{kind}_id", form_int(number)
    if scope not in service.SCOPES or scope_id is None:
        raise HTTPException(status_code=404, detail="No such group of cards")
    require_own_scope(conn, scope, scope_id, user)
    return scope, scope_id


def _page(
    request: Request, conn: sqlite3.Connection, *, within: str, q: str, show: str, page: int,
    notice: str = "", error: str = "", posted: dict[str, str] | None = None, status_code: int = 200,
) -> HTMLResponse:
    user = me(request)
    scope = _scope(conn, within, user)
    show = show if show in SHOW else "all"
    lots = queries.value_lots(conn, user.id, scope, q)
    wanted = {"no-cost": lambda v: v.cost_cents is None, "no-price": lambda v: v.price_cents is None,
              "old": lambda v: v.old}.get(show, lambda v: True)
    shown = [lot for lot in lots if wanted(lot["value"])]
    pages = max(1, -(-len(shown) // PAGE))
    page = min(max(page, 1), pages)
    return render(
        request, "values.html", status_code=status_code, can_edit=True,
        lots=shown[(page - 1) * PAGE:page * PAGE], shown_count=len(shown), page=page, pages=pages,
        total=values.total(lot["value"] for lot in lots), scopes=queries.value_scopes(conn, user.id),
        within=within, q=q, show=show, show_options=SHOW, posted=posted or {},
        today=date.today().isoformat(), default_source=values.DEFAULT_SOURCE,
        deck_id=scope[1] if scope and scope[0] == "deck_id" else None, notice=notice, error=error,
    )


@router.get("/values", response_class=HTMLResponse)
def values_page(
    request: Request, within: str = Query("", alias="in"), q: str = "", show: str = "all", page: int = 1,
    notice: str = "", error: str = "", conn: sqlite3.Connection = Depends(get_conn),
):
    return _page(request, conn, within=within, q=q, show=show, page=page, notice=notice, error=error)


async def posted_form(request: Request) -> dict[str, str]:
    """Only the parsing is async; the handlers stay sync so their database
    work runs in the threadpool, off the event loop."""
    return {key: str(value) for key, value in (await request.form()).multi_items()}


@router.post("/values")
def values_save(
    request: Request, form: dict = Depends(posted_form), conn: sqlite3.Connection = Depends(get_conn)
):
    """Save the amounts that were changed on the page (each is sent with what
    it was, so a row someone else updated meanwhile isn't put back)."""
    user = me(request)
    where = {"within": form.get("in", ""), "q": form.get("q", ""), "show": form.get("show", "all"),
             "page": form_int(form.get("page")) or 1}
    _scope(conn, where["within"], user)
    ids = sorted({form_int(key.split("|", 1)[1]) or 0 for key in form if key.startswith(("cost|", "price|"))})
    for lot_id in ids:
        require_own_lot(conn, lot_id, user)
    stored = values.of_owner(conn, user.id)
    try:
        costs, prices = [], []
        for lot_id in ids:
            for name, what in (("cost", "a cost basis"), ("price", "a price")):
                if f"{name}|{lot_id}" not in form:
                    continue
                new = service.parse_amount(form[f"{name}|{lot_id}"], what)
                changed = new != service.parse_amount(form.get(f"{name}_was|{lot_id}", ""), what)
                if name == "cost" and changed:
                    costs.append((lot_id, new))
                elif name == "price" and changed:
                    prices.append({"lot_id": lot_id, "price_cents": new})
                elif name == "price" and form.get("redate") and stored[lot_id].price_cents is not None:
                    # Only the day is new: the amount and source stay what is recorded now.
                    prices.append({"lot_id": lot_id, "price_cents": stored[lot_id].price_cents,
                                   "source": stored[lot_id].price_source})
        notice = service.set_values(conn, costs=costs, prices=prices, as_of=form.get("as_of"),
                                    source=form.get("source")) if costs or prices else "Nothing changed."
    except ServiceError as exc:  # keep what was typed
        conn.rollback()
        return _page(request, conn, **where, error=str(exc), posted=form, status_code=400)
    return redirect("/values", **{"in": where["within"], "q": where["q"],
                                  "show": where["show"] if where["show"] != "all" else "",
                                  "page": str(where["page"]) if where["page"] > 1 else "", "notice": notice})


@router.post("/values/from-prices")
def values_from_prices(
    request: Request, form: dict = Depends(posted_form), conn: sqlite3.Connection = Depends(get_conn)
):
    """The recorded price becomes the cost basis, for one deck, import or purchase."""
    within = form.get("in", "")
    scope = _scope(conn, within, me(request))
    if scope is None:
        return redirect("/values", error="Pick a deck, an import or a purchase first.")
    result = service.costs_from_prices(conn, me(request).id, *scope, overwrite=bool(form.get("overwrite")))
    return redirect("/values", **{"in": within, "notice": result["notice"]})
