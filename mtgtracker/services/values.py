"""Recording what cards cost and what they sell for, one lot or many at once.
The caller has checked that every lot is the principal's. Everything is
validated before anything is written, and one bad entry refuses them all."""

from __future__ import annotations

import re
import sqlite3
from datetime import date, timedelta

from mtgtracker import values
from mtgtracker.money import parse_cents
from mtgtracker.services import CodedError, NotFoundError, ServiceError

MAX_CENTS = 100_000_000  # $1,000,000: anything above is a typo
MAX_LOTS = 5000  # per request
MAX_SOURCE = 60
_AMOUNT = re.compile(r"\d+(\.\d{1,2})?|\.\d{1,2}")


class LotDisposedError(CodedError):
    """A sold or traded card's numbers are part of a booked gain."""

    code = "lot_disposed"
    status = 409


def cards(n: int) -> str:
    return f"{n} card{'s' if n != 1 else ''}"


def parse_amount(text: str, what: str) -> int | None:
    """A typed dollar amount ("$1,234.50") in cents; None for blank."""
    text = text.strip().removeprefix("$").replace(",", "")
    if not text:
        return None
    if not _AMOUNT.fullmatch(text):
        raise ServiceError(f"{what} should be an amount like 12.99")
    return parse_cents(text)


def _check_cents(cents: int | None, what: str) -> None:
    if cents is not None and not 0 <= cents <= MAX_CENTS:
        raise ServiceError(f"{what} must be between 0 and {MAX_CENTS} cents")


def clean_as_of(as_of: str | None) -> str:
    """YYYY-MM-DD, today by default. Tomorrow is allowed, since the server's
    day may be behind the person's; later than that isn't a price seen yet."""
    if not as_of:
        return date.today().isoformat()
    try:
        day = date.fromisoformat(as_of)
    except ValueError:
        raise ServiceError(f"the date {as_of!r} isn't YYYY-MM-DD") from None
    if day > date.today() + timedelta(days=1):
        raise ServiceError(f"the price date {day.isoformat()} is in the future")
    return day.isoformat()


def clean_source(source: str | None) -> str:
    source = " ".join((source or "").split()) or values.DEFAULT_SOURCE
    if len(source) > MAX_SOURCE or not source.isprintable():
        raise ServiceError(f"the price source must be plain text of at most {MAX_SOURCE} characters")
    return source


def _editable(conn: sqlite3.Connection, lot_ids: list[int]) -> None:
    if not lot_ids:
        raise ServiceError("nothing to change: name at least one card")
    if len(lot_ids) > MAX_LOTS:
        raise ServiceError(f"at most {MAX_LOTS} cards at a time")
    if len(set(lot_ids)) != len(lot_ids):
        twice = next(i for i in lot_ids if lot_ids.count(i) > 1)
        raise ServiceError(f"lot {twice} is named more than once")
    for lot_id in lot_ids:
        row = conn.execute(
            "SELECT card_name, EXISTS (SELECT 1 FROM dispositions WHERE lot_id = lots.id) AS disposed"
            " FROM lots WHERE id = ?", (lot_id,)).fetchone()
        if row is None:
            raise NotFoundError(f"no card with lot id {lot_id}")
        if row["disposed"]:
            raise LotDisposedError(
                f"{row['card_name']} (lot {lot_id}) was sold or traded; its cost is part of that record")


def _set_cost(conn: sqlite3.Connection, lot_id: int, cents: int | None) -> None:
    conn.execute(
        "UPDATE lots SET allocated_cost_cents = ? WHERE id = ? AND allocated_cost_cents IS NOT ?",
        (cents, lot_id, cents))


def set_values(
    conn: sqlite3.Connection, *, costs: dict[int, int | None] | list[tuple[int, int | None]] = (),
    prices: list[dict] = (), as_of: str | None = None, source: str | None = None, commit: bool = True,
) -> str:
    """Set cost bases (lot id -> cents, None clears) and recorded prices
    ({lot_id, price_cents (None clears), as_of?, source?}; `as_of` and
    `source` are the defaults for all of them). Returns the notice."""
    costs = list(costs.items()) if isinstance(costs, dict) else list(costs)
    cost_ids, price_ids = [i for i, _ in costs], [p["lot_id"] for p in prices]
    for ids in (cost_ids, price_ids):
        if ids or not (cost_ids or price_ids):
            _editable(conn, ids)
    for _, cents in costs:
        _check_cents(cents, "a cost basis")
    rows = []
    for p in prices:
        cents = p["price_cents"]
        _check_cents(cents, "a price")
        # Checked for a cleared price too, so a bad date is never quietly accepted.
        day, where = clean_as_of(p.get("as_of") or as_of), clean_source(p.get("source") or source)
        rows.append((cents, *((day, where) if cents is not None else (None, None)), p["lot_id"]))
    for lot_id, cents in costs:
        _set_cost(conn, lot_id, cents)
    for cents, day, where, lot_id in rows:
        conn.execute(
            "UPDATE lots SET price_cents = ?, price_as_of = ?, price_source = ? WHERE id = ?"
            " AND (price_cents IS NOT ? OR price_as_of IS NOT ? OR price_source IS NOT ?)",
            (cents, day, where, lot_id, cents, day, where))
    if commit:
        conn.commit()
    parts = []
    for what, amounts in (("the cost basis", [c for _, c in costs]), ("the price", [r[0] for r in rows])):
        cleared = amounts.count(None)
        if len(amounts) - cleared:
            parts.append(f"Set {what} of {cards(len(amounts) - cleared)}.")
        if cleared:
            parts.append(f"Cleared {what} of {cards(cleared)}.")
    return " ".join(parts)


# --- groups of lots: a deck's list, an import, a purchase ----------------------------

SCOPES = {
    "deck_id": "lots.id IN (SELECT lot_id FROM deck_cards WHERE deck_id = ?)",
    "import_id": "lots.collection_import_id = ?",
    "purchase_id": "lots.transaction_id = ?",
}


def costs_from_prices(
    conn: sqlite3.Connection, owner_id: int, scope: str, scope_id: int, *, overwrite: bool = False,
    commit: bool = True,
) -> dict:
    """Make each card's recorded price its cost basis, for the owner's cards
    in one deck, import or purchase. Cards that already have a cost basis
    keep it unless `overwrite`; cards with no recorded price are left alone."""
    rows = conn.execute(
        f"SELECT id, allocated_cost_cents, price_cents FROM lots"
        f" WHERE owner_id = ? AND {SCOPES[scope]} AND {values.IN_HAND} ORDER BY id", (owner_id, scope_id),
    ).fetchall()
    unpriced = [r for r in rows if r["price_cents"] is None]
    priced = [r for r in rows if r["price_cents"] is not None]
    kept = [] if overwrite else [r for r in priced if r["allocated_cost_cents"] is not None]
    chosen = [r for r in priced if overwrite or r["allocated_cost_cents"] is None]
    for r in chosen:
        _set_cost(conn, r["id"], r["price_cents"])
    if commit:
        conn.commit()
    notice = f"Set the cost basis of {cards(len(chosen))} from the recorded price."
    if kept:
        notice += f" {cards(len(kept))} kept the cost basis already there."
    if unpriced:
        notice += f" {cards(len(unpriced))} without a recorded price left alone."
    return {"set": len(chosen), "kept": len(kept), "without_price": len(unpriced),
            "lot_ids": [r["id"] for r in chosen], "notice": notice}
