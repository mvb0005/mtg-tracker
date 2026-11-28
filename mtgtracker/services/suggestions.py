"""Deck suggestions: add a batch, accept one onto the Modify page, vote,
dismiss or reopen. The caller has already run require_own_deck."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager

from mtgtracker import suggestions
from mtgtracker.services import CodedError, NotFoundError, ServiceError, translate_errors


class CardsNotFound(CodedError):
    code = "cards_not_found"


@contextmanager
def _errors() -> Iterator[None]:
    with translate_errors():
        try:
            yield
        except suggestions.CardsNotFound as exc:
            raise CardsNotFound(str(exc), names=exc.names) from exc
        except suggestions.SuggestionError as exc:
            if str(exc).startswith("no such suggestion"):
                raise NotFoundError(str(exc)) from exc
            raise ServiceError(str(exc)) from exc


def create(
    conn: sqlite3.Connection, deck_id: int, items: list[dict], *, suggested_by: int | None,
    commit: bool = True,
) -> dict:
    with _errors():
        result = suggestions.create(conn, deck_id, items, suggested_by=suggested_by, commit=commit)
    n = len(result["created"])
    notice = f"Suggested {n} card{'s' if n != 1 else ''}."
    if result["skipped"]:
        notice += f" Skipped {len(result['skipped'])}."
    return {**result, "notice": notice}


def accept(conn: sqlite3.Connection, deck_id: int, suggestion_id: int, *, commit: bool = True) -> str:
    with _errors():
        name = suggestions.get(conn, deck_id, suggestion_id)["card_name"]
        suggestions.accept(conn, deck_id, suggestion_id, commit=commit)
    return f"Queued {name} on the Modify page; apply it there to make the next version."


def dismiss(conn: sqlite3.Connection, deck_id: int, suggestion_id: int, *, commit: bool = True) -> str:
    with _errors():
        name = suggestions.get(conn, deck_id, suggestion_id)["card_name"]
        suggestions.dismiss(conn, deck_id, suggestion_id, commit=commit)
    return f"Dismissed {name}."


def reopen(conn: sqlite3.Connection, deck_id: int, suggestion_id: int, *, commit: bool = True) -> str:
    with _errors():
        name = suggestions.get(conn, deck_id, suggestion_id)["card_name"]
        suggestions.reopen(conn, deck_id, suggestion_id, commit=commit)
    return f"{name} is open again, with no vote."


def set_replaces(
    conn: sqlite3.Connection, deck_id: int, suggestion_id: int, replaces: str | None, *, commit: bool = True,
) -> str:
    with _errors():
        s = suggestions.set_replaces(conn, deck_id, suggestion_id, replaces, commit=commit)
    if s["cut_card_name"]:
        return f"{s['card_name']} now replaces {s['cut_card_name']}."
    return f"{s['card_name']} is now an addition, replacing nothing."


def vote(
    conn: sqlite3.Connection, deck_id: int, suggestion_id: int, verdict: str, note: str | None = None,
    *, commit: bool = True,
) -> str:
    with _errors():
        name = suggestions.vote(conn, deck_id, suggestion_id, verdict, note, commit=commit)["card_name"]
    return f"Liked {name}." if verdict == "up" else f"Passed on {name}."


MAX_BULK = 200


def bulk(conn: sqlite3.Connection, deck_id: int, ids: list[int], action: str, *, commit: bool = True) -> str:
    """Queue (accept) or dismiss several open suggestions at once, in one
    transaction. One that can't (say, no copy of its cut card is left to
    replace) is skipped and named while the rest go through: accept and
    dismiss check everything before they write, so a refusal leaves nothing
    half-done (no savepoints, which would commit on release outside a
    transaction)."""
    if action not in ("accept", "dismiss"):
        raise ServiceError("Choose queue or dismiss.")
    ids = list(dict.fromkeys(ids))
    if not ids:
        raise ServiceError("Select at least one suggestion.")
    if len(ids) > MAX_BULK:
        raise ServiceError(f"At most {MAX_BULK} at a time.")
    act = suggestions.accept if action == "accept" else suggestions.dismiss
    done, failed = 0, []
    for sid in ids:
        try:
            with _errors():
                act(conn, deck_id, sid, commit=False)
            done += 1
        except ServiceError as exc:
            failed.append(str(exc))
    if commit:
        conn.commit()
    verb = "Queued" if action == "accept" else "Dismissed"
    notice = f"{verb} {done} suggestion{'s' if done != 1 else ''}."
    if action == "accept" and done:
        notice += " Apply them on the Modify page to make the next version."
    if failed:
        notice += f" Skipped {len(failed)}: " + "; ".join(failed[:5]) + ("…" if len(failed) > 5 else "")
    return notice
