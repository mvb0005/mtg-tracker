"""/printings: the printing each of your cards is shown as, and choosing another."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse

from mtgtracker import cardinfo, printings
from mtgtracker.services import NotFoundError, ServiceError
from mtgtracker.services import printings as printing_service
from mtgtracker.web.deps import get_conn, me, redirect, render, require_own_lot

router = APIRouter()


@router.get("/printings", response_class=HTMLResponse)
def printings_list(
    request: Request, notice: str = "", q: str = "", show: str = "all",
    conn: sqlite3.Connection = Depends(get_conn),
):
    show = show if show in printings.SHOW else "all"
    owner = me(request).id
    return render(
        request, "printings.html",
        groups=printings.groups(conn, owner, q=q, show=show),
        counts=printings.counts(conn, owner),
        q=q.strip(), show=show,
        cached_sets=printings.cached_set_codes(),
        notice=notice,
    )


def resolve_page(
    request: Request, conn: sqlite3.Connection, lot_id: int,
    *, notice: str = "", error: str = "", status_code: int = 200,
) -> HTMLResponse:
    require_own_lot(conn, lot_id, me(request))
    group = printings.group_for_lot(conn, lot_id)
    if group is None:
        raise HTTPException(status_code=404, detail="No card with that id")
    return render(
        request, "printing_resolve.html", status_code=status_code,
        group=group,
        shown=group.shown,
        default=cardinfo.default_printing(group.card_name, group.finish),
        others=[g for g in printings.groups(conn, me(request).id, q=group.card_name)
                if g["card_name"] == group.card_name and g["lot_id"] not in group.lot_ids],
        candidates=printings.find_printings(group.card_name),
        cached_sets=printings.cached_set_codes(),
        notice=notice,
        error=error,
    )


@router.get("/printings/{lot_id}", response_class=HTMLResponse)
def printing_resolve(
    lot_id: int, request: Request, notice: str = "", error: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    return resolve_page(request, conn, lot_id, notice=notice, error=error)


@router.post("/printings/{lot_id}")
async def printing_assign(
    lot_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)
):
    require_own_lot(conn, lot_id, me(request))
    form = await request.form()
    choice = form.get("choice")
    quantities = [(key, str(value)) for key, value in form.multi_items()]
    try:
        pinned = printing_service.assign(conn, lot_id, str(choice) if choice else None, quantities)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ServiceError as exc:
        return resolve_page(request, conn, lot_id, error=str(exc), status_code=400)
    if pinned.next_lot_id is not None:
        return redirect(f"/printings/{pinned.next_lot_id}", notice=pinned.notice)
    return redirect("/printings", notice=pinned.notice)


@router.post("/printings/{lot_id}/default")
def printing_default(lot_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Back to the default printing for every copy in the lot's group."""
    require_own_lot(conn, lot_id, me(request))
    try:
        notice = printing_service.reset(conn, lot_id)
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ServiceError as exc:
        return redirect(f"/printings/{lot_id}", error=str(exc))
    return redirect(f"/printings/{lot_id}", notice=notice)


@router.post("/printings/{lot_id}/fetch-set")
async def printing_fetch_set(lot_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    require_own_lot(conn, lot_id, me(request))
    form = await request.form()
    try:
        notice = printing_service.fetch_set(str(form.get("set_code", "")))
    except ServiceError as exc:
        return redirect(f"/printings/{lot_id}", error=str(exc))
    return redirect(f"/printings/{lot_id}", notice=notice)
