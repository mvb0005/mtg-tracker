"""A person's own API tokens ("Your tokens" on /profile; mtgtracker/cloudflare.py
mints them). Underneath, each is a service credential of the person's agent.

A person creates a token on /profile: the app makes a Cloudflare
service token, registers its Client ID for the person's agent (a system user
with agent_of = them, so it can act for them only) and shows the secret
once. It is never stored. Revoking stops it here at once (the app is the
allowlist), then deletes the token at Cloudflare.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from mtgtracker import users
from mtgtracker.cloudflare import Issued, Issuer, IssuerError
from mtgtracker.services import NotFoundError, ServiceError, UpstreamError

log = logging.getLogger(__name__)

MAX_ACTIVE = 3


@dataclass(frozen=True)
class Created:
    credential: users.Credential
    issued: Issued  # carries the secret: show it once, never store or log it
    notice: str


def _agent(conn: sqlite3.Connection, person: users.User) -> users.User | None:
    row = conn.execute(
        "SELECT id FROM users WHERE kind = 'system' AND agent_of = ? ORDER BY id LIMIT 1", (person.id,)
    ).fetchone()
    return users.get(conn, row["id"]) if row else None


def list_for(conn: sqlite3.Connection, person: users.User) -> list[users.Credential]:
    """The person's agent credentials, newest first, revoked ones included."""
    agent = _agent(conn, person)
    return list(reversed(users.list_credentials(conn, agent.id))) if agent else []


def create_credential(conn: sqlite3.Connection, issuer: Issuer | None, person: users.User) -> Created:
    """Mint a credential for person's agent. Commits (the Cloudflare token
    exists once this returns, so the row must too); if the database write
    fails, the token is deleted again."""
    if issuer is None:
        raise ServiceError("Tokens aren't set up on this site")
    if person.kind != "person":
        raise ServiceError("Only a person can have tokens")
    existing = list_for(conn, person)
    active = [c for c in existing if c.revoked_at is None]
    if len(active) >= MAX_ACTIVE:
        raise ServiceError(f"You already have {MAX_ACTIVE} active tokens; revoke one first")
    number = len(existing) + 1
    try:
        issued = issuer.create(f"mtgtracker agent: user {person.id} #{number}")
    except IssuerError as exc:
        raise UpstreamError(str(exc)) from exc
    label = f"Token #{number} ({datetime.now(UTC).date().isoformat()})"
    try:
        agent = users.agent_for(conn, person, commit=False)
        credential = users.add_credential(
            conn, agent.id, issued.client_id, label, cf_token_id=issued.token_id, commit=False
        )
        conn.commit()
    except Exception:
        conn.rollback()
        try:
            issuer.delete(issued.token_id)
        except IssuerError:
            log.exception("couldn't delete Cloudflare token %s after a failed save", issued.token_id)
        raise
    return Created(credential=credential, issued=issued, notice=f"Created {label}.")


def revoke_token(issuer: Issuer | None, credential: users.Credential) -> str:
    """Delete a minted credential's Cloudflare token (after it was revoked
    here). Returns "" or a sentence saying it couldn't be deleted."""
    if credential.cf_token_id is None or issuer is None:
        return ""
    try:
        issuer.delete(credential.cf_token_id)
    except IssuerError as exc:
        log.warning("credential %s revoked, but its Cloudflare token wasn't deleted: %s", credential.id, exc)
        return f" It no longer works here, but deleting it at Cloudflare failed ({exc})."
    return ""


def revoke_credential(
    conn: sqlite3.Connection, issuer: Issuer | None, person: users.User, credential_id: int
) -> str:
    """Revoke one of person's own agent credentials (anyone else's is not found)."""
    agent = _agent(conn, person)
    credential = users.get_credential(conn, credential_id)
    if agent is None or credential is None or credential.user_id != agent.id:
        raise NotFoundError("No such token")
    if credential.revoked_at is not None:
        return f"{credential.label} was already revoked."
    users.revoke_credential(conn, credential_id)  # commits: dead here before Cloudflare is asked
    return f"Revoked {credential.label}." + revoke_token(issuer, credential)
