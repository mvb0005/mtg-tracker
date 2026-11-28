"""Ask Claude for changes to your deck (owner only). The request starts a
background job (`deckagent`) in which every A/B arm posts suggestions; the
Suggestions page polls its status and compares the arms. /agent/runs is the
admin's A/B report."""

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
        request_id = deckagent.start(conn, deck_id, user.id, text)
    except ServiceError as exc:
        return redirect(back, error=str(exc))
    request.state.audit_notice = f"Asked Claude: {text.strip()[:120]}"
    request.app.state.agent_spawn(request.app.state.db_path, request_id)
    return redirect(back, notice="Claude is on it. Suggestions show up here when it's done.")


@router.post("/decks/{deck_id}/ask/{request_id}/more")
def ask_more(deck_id: int, request_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    user = me(request)
    require_own_deck(conn, deck_id, user)
    back = f"/decks/{deck_id}/suggestions"
    try:
        new_id = deckagent.more(conn, deck_id, user.id, request_id)
    except ServiceError as exc:
        return redirect(back, error=str(exc))
    request.state.audit_notice = "Asked Claude for more suggestions"
    request.app.state.agent_spawn(request.app.state.db_path, new_id)
    return redirect(back, notice="Claude is looking for more cards.")


@router.get("/decks/{deck_id}/ask/{request_id}")
def request_status(deck_id: int, request_id: int, request: Request,
                   conn: sqlite3.Connection = Depends(get_conn)):
    require_own_deck(conn, deck_id, me(request))
    req = deckagent.get(conn, request_id)
    if req is None or req["deck_id"] != deck_id:
        raise HTTPException(404)
    return JSONResponse({
        "id": req["id"], "status": req["status"], "suggested": req["suggested"],
        "elapsed": req["elapsed"],
        "runs": [{**{k: r[k] for k in ("id", "arm", "status", "proposed", "error", "fallback_for", "steps")},
                  "model": r["model"].removeprefix("claude-")} for r in req["runs"]],
    }, headers={"Cache-Control": "no-store"})


@router.get("/agent/runs", response_class=HTMLResponse)
def runs(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    if not me(request).is_admin:
        raise HTTPException(403)
    recent = conn.execute(
        """
        SELECT r.*, q.request, q.deck_id, decks.name AS deck_name, users.display_name AS person,
               (SELECT COUNT(*) FROM agent_proposals p WHERE p.run_id = r.id) AS proposed
        FROM agent_runs r JOIN agent_requests q ON q.id = r.request_id
        JOIN decks ON decks.id = q.deck_id JOIN users ON users.id = q.user_id
        ORDER BY r.id DESC LIMIT 150
        """
    ).fetchall()
    return render(
        request, "agent_runs.html", arms=deckagent.arm_stats(conn), recent=recent,
        month_microusd=deckagent.month_spend_microusd(conn), cap_microusd=deckagent.monthly_cap_microusd(),
        enabled=deckagent.enabled(),
    )
