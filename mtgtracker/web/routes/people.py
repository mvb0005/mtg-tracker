"""People (friends) and collection imports."""

from __future__ import annotations

import base64
import sqlite3

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from mtgtracker import audit, skillpack, users
from mtgtracker.confirm import risky
from mtgtracker.services import NotFoundError, ServiceError
from mtgtracker.services import agents as agents_service
from mtgtracker.services import people as people_service
from mtgtracker.web import deps, queries
from mtgtracker.web.deps import (
    get_conn,
    load_person,
    may_act_for,
    may_add_people,
    may_manage_system,
    me,
    redirect,
    render,
    require_person,
)
from mtgtracker.web.routes.pages import collection_page

router = APIRouter()


@router.get("/people", response_class=HTMLResponse)
def people(
    request: Request, notice: str = "", error: str = "", conn: sqlite3.Connection = Depends(get_conn)
):
    rows = []
    for person in users.list_users(conn):
        rows.append({
            "user": person,
            "decks": len(queries.list_decks(conn, person.id)),
            "cards": queries.count_cards(conn, person.id),
        })
    system = []
    if may_manage_system(request):
        credentials = users.list_credentials(conn)
        system = [
            {"user": u, "credentials": [c for c in credentials if c.user_id == u.id],
             "agent_of_name": (users.get(conn, u.agent_of).display_name if u.agent_of else None)}
            for u in users.list_users(conn, "system")
        ]
    return render(request, "people.html", people=rows, notice=notice, error=error,
                  can_add_people=may_add_people(request), can_manage_system=may_manage_system(request),
                  system_users=system)


@router.get("/profile", response_class=HTMLResponse)
def profile(
    request: Request, notice: str = "", error: str = "", conn: sqlite3.Connection = Depends(get_conn)
):
    """The signed-in person's own profile: edit the display name; the rest is
    read-only. Also their own agent's credentials and the skill download."""
    person = users.get(conn, me(request).id)
    return render(request, "profile.html", person=person, notice=notice, error=error,
                  site=_public_base(request),
                  team_domain=(request.app.state.auth.team_domain
                               if request.app.state.auth.mode == "cloudflare" else None),
                  agents_shown=request.app.state.auth.mode != "single",
                  agents_ready=request.app.state.agent_issuer is not None,
                  agents_editable=deps.actor(request).kind == "person",
                  agent_credentials=agents_service.list_for(conn, person),
                  max_agent_credentials=agents_service.MAX_ACTIVE)


def _public_base(request: Request) -> str:
    """The site's address as the person's browser sees it (behind the tunnel
    the app itself is plain HTTP, but the public site is HTTPS)."""
    if request.app.state.auth.mode == "cloudflare":
        return f"https://{request.headers.get('host', '')}"
    return str(request.base_url).rstrip("/")


def _agent_env(request: Request, person: users.User, created: agents_service.Created) -> str:
    issued, dev = created.issued, request.app.state.agent_issuer.kind == "dev"
    lines = [
        f"# mtgtracker token for {person.display_name} (user {person.id}): {created.credential.label}",
        "# Send CF_ACCESS_CLIENT_ID and CF_ACCESS_CLIENT_SECRET as the CF-Access-Client-Id and",
        "# CF-Access-Client-Secret headers to get past Cloudflare's sign-in; the site then treats the",
        "# request as you, and only you. Keep it private: anyone holding it can act for you.",
        "# Revoke it on your profile page if it leaks. The deckbuilding skill reads this file as",
        "# ~/.claude/skills/mtg-deckbuilding/.env.",
        f"MTG_BASE_URL={_public_base(request)}",
    ]
    if dev:
        lines.append(f"MTG_DEV_SERVICE={issued.client_id}")
    else:
        lines += [f"CF_ACCESS_CLIENT_ID={issued.client_id}",
                  f"CF_ACCESS_CLIENT_SECRET={issued.client_secret}"]
    lines.append(f"MTG_ACT_FOR={person.id}")
    return "\n".join(lines) + "\n"


@router.post("/profile/agents", response_class=HTMLResponse, dependencies=[Depends(require_person)])
def agent_credential_create(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Mint a token (a credential of the person's own agent) and show it once."""
    if request.app.state.auth.mode == "single":
        raise HTTPException(status_code=403, detail="Agents need sign-in (not single mode)")
    person = users.get(conn, me(request).id)
    try:
        created = agents_service.create_credential(conn, request.app.state.agent_issuer, person)
    except ServiceError as exc:
        return redirect("/profile", error=str(exc))
    request.state.audit_notice = created.notice
    env_text = _agent_env(request, person, created)
    # The skill with this token inside, as a link in the page itself: built now, never stored or re-served.
    bundle = base64.b64encode(skillpack.build(env_text)).decode()
    response = render(request, "agent_credential.html", person=person, credential=created.credential,
                      env_text=env_text, expires_at=created.issued.expires_at, site=_public_base(request),
                      bundle_href=f"data:application/zip;base64,{bundle}", bundle_name=skillpack.FILENAME)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/profile/agents/{credential_id}/revoke", dependencies=[Depends(require_person)])
def agent_credential_revoke(
    credential_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)
):
    try:
        notice = agents_service.revoke_credential(
            conn, request.app.state.agent_issuer, me(request), credential_id
        )
    except NotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ServiceError as exc:
        return redirect("/profile", error=str(exc))
    request.state.audit_notice = notice
    return redirect("/profile", notice=notice)


@router.get("/profile/skill.zip")
def skill_download():
    """The deckbuilding skill, packaged to run outside this repo (no secrets in it)."""
    return Response(
        skillpack.build(), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{skillpack.FILENAME}"'},
    )


@router.post("/profile")
async def profile_save(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    form = await request.form()
    try:
        notice, summary = people_service.rename_person(
            conn, me(request), str(form.get("display_name", "")), commit=False
        )
        if "username" in form:
            person = users.get(conn, me(request).id)
            username = str(form.get("username", ""))
            _, handle = people_service.change_username(conn, person, username, commit=False)
            if handle != "Saved (no change)":
                summary = handle if summary == "Saved (no change)" else f"{summary}; {handle}"
        conn.commit()
    except ServiceError as exc:
        conn.rollback()
        return redirect("/profile", error=str(exc))
    request.state.audit_notice = summary
    return redirect("/profile", notice=notice)


def _editable_person(request: Request, conn: sqlite3.Connection, person_id: int) -> users.User:
    """Admin editing: like adding people, a signed-in admin person in dev or
    cloudflare mode (never a system actor); the target is a person."""
    if not may_manage_system(request):
        raise HTTPException(status_code=403, detail="Only a signed-in admin can edit people")
    person = users.get(conn, person_id)
    if person is None:
        raise HTTPException(status_code=404, detail="No such person")
    if person.kind != "person":
        raise HTTPException(status_code=403, detail="System users can't be edited here")
    return person


@router.get("/people/{person_id}/edit", response_class=HTMLResponse, dependencies=[Depends(require_person)])
def person_edit(
    person_id: int, request: Request, notice: str = "", error: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    person = _editable_person(request, conn, person_id)
    return render(request, "person_edit.html", person=person, is_self=person.id == me(request).id,
                  notice=notice, error=error)


@router.post("/people/{person_id}/edit", dependencies=[Depends(require_person)])
async def person_edit_save(person_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    person = _editable_person(request, conn, person_id)
    form = await request.form()
    back = f"/people/{person.id}/edit"
    try:
        notice, summary = people_service.edit_person(
            conn, deps.actor(request), person.id, str(form.get("display_name", "")),
            str(form.get("email", "")), confirm_email=bool(form.get("confirm_email")),
        )
    except ServiceError as exc:
        return redirect(back, error=str(exc))
    request.state.audit_notice = summary
    return redirect(back, notice=notice)


@router.post("/people")
@risky
async def people_add(request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    if not may_add_people(request):
        raise HTTPException(status_code=403, detail="Only a signed-in admin can add people")
    form = await request.form()
    name, email = str(form.get("display_name", "")), str(form.get("email", ""))
    try:
        notice = deps.run_risky(
            request, conn, lambda c: people_service.add_person_previewed(c, name, email, commit=False), form
        )
    except ServiceError as exc:
        return redirect("/people", error=str(exc))
    return redirect("/people", notice=notice)


def _require_system_admin(request: Request) -> None:
    if not may_manage_system(request):
        raise HTTPException(status_code=403, detail="Only a signed-in admin can manage system users")


def _system_admin(request: Request, conn: sqlite3.Connection, action) -> object:
    """Human-only (require_person is on each route), admin-only: run a
    service call and redirect back to /people with its notice or error."""
    _require_system_admin(request)
    try:
        return redirect("/people", notice=action())
    except ServiceError as exc:
        return redirect("/people", error=str(exc))


@router.post("/system-users/{user_id}/credentials", dependencies=[Depends(require_person)])
async def system_credential_add(
    user_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)
):
    _require_system_admin(request)
    form = await request.form()
    return _system_admin(request, conn, lambda: people_service.add_credential(
        conn, user_id, str(form.get("cf_client_id", "")), str(form.get("label", ""))))


@router.post("/system-users/credentials/{credential_id}/revoke", dependencies=[Depends(require_person)])
def system_credential_revoke(
    credential_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)
):
    return _system_admin(request, conn, lambda: people_service.revoke_credential(
        conn, credential_id, request.app.state.agent_issuer))


@router.post("/system-users/{user_id}/disable", dependencies=[Depends(require_person)])
def system_user_disable(user_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    return _system_admin(request, conn, lambda: people_service.set_system_disabled(conn, user_id, True))


@router.post("/system-users/{user_id}/enable", dependencies=[Depends(require_person)])
def system_user_enable(user_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    return _system_admin(request, conn, lambda: people_service.set_system_disabled(conn, user_id, False))


@router.get("/people/{person_id}", response_class=HTMLResponse)
def person_page(
    person_id: int, request: Request, notice: str = "", error: str = "",
    conn: sqlite3.Connection = Depends(get_conn),
):
    person = load_person(conn, person_id)
    can_import = may_act_for(request, person)
    # Activity is private like money: that person, or an admin.
    activity = audit.recent(conn, person.id) if person.id == me(request).id or me(request).is_admin else []
    imports = conn.execute(
        "SELECT original_filename, format, card_count, imported_at FROM collection_imports"
        " WHERE owner_id = ? ORDER BY id DESC", (person.id,),
    ).fetchall() if can_import else []
    return render(
        request, "person.html", person=person, decks=queries.list_decks(conn, person.id),
        card_count=queries.count_cards(conn, person.id), can_import=can_import, imports=imports,
        notice=notice, error=error, activity=activity,
        can_edit_person=may_manage_system(request) and deps.actor(request).kind == "person",
    )


@router.post("/people/{person_id}/import")
async def person_import(person_id: int, request: Request, conn: sqlite3.Connection = Depends(get_conn)):
    """Import a collection CSV into this person's collection: your own,
    or (as an admin) for someone who hasn't signed in yet."""
    person = load_person(conn, person_id)
    if not may_act_for(request, person):
        raise HTTPException(status_code=403, detail="You can't import into that collection")
    back = f"/people/{person.id}"
    limit = people_service.MAX_UPLOAD_BYTES
    # Refuse an oversized body before the form parser spools it.
    if int(request.headers.get("content-length") or 0) > limit + 64 * 1024:
        return redirect(back, error=people_service.TOO_BIG)
    form = await request.form()
    upload = form.get("file")
    if upload is None or isinstance(upload, str) or not upload.filename:
        return redirect(back, error="Choose a CSV file to import")
    data = await upload.read(limit + 1)
    try:
        notice = people_service.import_collection(conn, person, deps.actor(request), data, upload.filename)
    except ServiceError as exc:
        return redirect(back, error=str(exc))
    return redirect(back, notice=notice)


@router.get("/people/{person_id}/cards", response_class=HTMLResponse)
def person_cards(
    person_id: int, request: Request, q: str = "", view: str = "",
    sort: str = "", color: list[str] = Query([]), color_mode: str = "", type: list[str] = Query([]),
    mv: list[str] = Query([]), deck: list[str] = Query([]),
    conn: sqlite3.Connection = Depends(get_conn),
):
    person = load_person(conn, person_id)
    return collection_page(request, conn, person, q=q, view=view, sort=sort, color=color,
                           color_mode=color_mode, type=type, mv=mv, deck=deck,
                           action=f"/people/{person.id}/cards")
