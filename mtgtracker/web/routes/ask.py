"""Ask Claude for changes to your deck (owner only). The request starts a
background run (`deckagent`) that posts suggestions; the Suggestions page
polls its status. /agent/runs is the admin's A/B report."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse

from mtgtracker import deckagent
from mtgtracker.services import ServiceError
from mtgtracker.web.deps import get_conn, me, redirect, render, require_own_deck

router = APIRouter()


@router.post("/decks/{deck_id}/ask")
async def ask(deck_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    user = me(request)
    require_own_deck(conn, deck_id, user)
    text = str((await request.form()).get("request") or "")
    back = f"/decks/{deck_id}/suggestions"
    try:
        run_id = deckagent.start(conn, deck_id, user.id, text)
    except ServiceError as exc:
        return redirect(back, error=str(exc))
    request.state.audit_notice = f"Asked Claude: {text.strip()[:120]}"
    request.app.state.agent_spawn(request.app.state.db_path, run_id)
    return redirect(back, notice="Claude is on it. Suggestions show up here when it's done.")


@router.get("/decks/{deck_id}/ask/{run_id}")
def run_status(deck_id: int, run_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    require_own_deck(conn, deck_id, me(request))
    run = deckagent.get(conn, run_id)
    if run is None or run["deck_id"] != deck_id:
        raise HTTPException(404)
    return JSONResponse({k: run[k] for k in ("id", "status", "suggested", "summary", "error")},
                        headers={"Cache-Control": "no-store"})


@router.get("/agent/runs", response_class=HTMLResponse)
def runs(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    if not me(request).is_admin:
        raise HTTPException(403)
    recent = conn.execute(
        """
        SELECT r.*, decks.name AS deck_name, users.display_name AS person,
               (SELECT COUNT(*) FROM deck_suggestions s WHERE s.agent_run_id = r.id) AS suggested
        FROM agent_runs r JOIN decks ON decks.id = r.deck_id JOIN users ON users.id = r.user_id
        ORDER BY r.id DESC LIMIT 100
        """
    ).fetchall()
    return render(
        request, "agent_runs.html", arms=deckagent.arm_stats(conn), recent=recent,
        month_microusd=deckagent.month_spend_microusd(conn), cap_microusd=deckagent.monthly_cap_microusd(),
        enabled=deckagent.enabled(),
    )
