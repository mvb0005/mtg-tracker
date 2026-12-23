"""What a lot cost and what its owner last saw it sell for.

Cost basis is lots.allocated_cost_cents. The recorded price is
lots.price_cents with its day (price_as_of) and where it was seen
(price_source); people and their agents write it (services/values.py), and
nothing here or anywhere on the site fetches one. NULL means "not recorded"
for both, which is not the same as 0 (a gift has a cost basis of $0.00).

Totals are always built from single lots, never from summed columns: the
gain covers only the copies that have both numbers, so it isn't "total price
minus total cost" unless every copy has both."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, timedelta

DEFAULT_SOURCE = "Card Kingdom"
IN_HAND = "NOT EXISTS (SELECT 1 FROM dispositions WHERE dispositions.lot_id = lots.id)"
OLD_AFTER_DAYS = 30  # a price recorded longer ago than this is marked old


@dataclass(frozen=True)
class LotValue:
    cost_cents: int | None = None
    price_cents: int | None = None
    price_as_of: str | None = None
    price_source: str | None = None

    @property
    def gain_cents(self) -> int | None:
        if self.cost_cents is None or self.price_cents is None:
            return None
        return self.price_cents - self.cost_cents

    @property
    def old(self) -> bool:
        return is_old(self.price_as_of)

    def json(self) -> dict:
        return {"cost_cents": self.cost_cents, "price_cents": self.price_cents,
                "price_as_of": self.price_as_of, "price_source": self.price_source,
                "price_old": self.old, "gain_cents": self.gain_cents}


def is_old(as_of: str | None, today: date | None = None) -> bool:
    if as_of is None:
        return False
    return date.fromisoformat(as_of) < (today or date.today()) - timedelta(days=OLD_AFTER_DAYS)


@dataclass(frozen=True)
class Total:
    """Several lots together. The sums are None when no lot has that number."""

    copies: int
    with_cost: int
    cost_cents: int | None
    with_price: int
    price_cents: int | None
    with_both: int
    gain_cents: int | None
    oldest: str | None  # the days of the oldest and newest price counted
    newest: str | None
    old: int  # how many of the prices are old
    sources: tuple[str, ...]

    @property
    def as_of(self) -> str | None:
        """ "2026-12-01", or "2026-11-02 to 2026-12-01" when they differ."""
        if self.oldest is None or self.oldest == self.newest:
            return self.oldest
        return f"{self.oldest} to {self.newest}"

    @property
    def source(self) -> str | None:
        return ", ".join(self.sources) or None

    def json(self) -> dict:
        return {
            "copies": self.copies, "cost_cents": self.cost_cents, "with_cost": self.with_cost,
            "without_cost": self.copies - self.with_cost, "price_cents": self.price_cents,
            "with_price": self.with_price, "without_price": self.copies - self.with_price,
            "gain_cents": self.gain_cents, "gain_copies": self.with_both,
            "price_as_of_oldest": self.oldest, "price_as_of_newest": self.newest,
            "old_prices": self.old, "price_sources": list(self.sources),
        }


def _sum(values: list[int]) -> int | None:
    return sum(values) if values else None


def total(lots: Iterable[LotValue]) -> Total:
    lots = list(lots)
    costs = [v.cost_cents for v in lots if v.cost_cents is not None]
    priced = [v for v in lots if v.price_cents is not None]
    gains = [v.gain_cents for v in lots if v.gain_cents is not None]
    days = [v.price_as_of for v in priced]
    return Total(
        copies=len(lots), with_cost=len(costs), cost_cents=_sum(costs),
        with_price=len(priced), price_cents=_sum([v.price_cents for v in priced]),
        with_both=len(gains), gain_cents=_sum(gains),
        oldest=min(days, default=None), newest=max(days, default=None),
        old=sum(v.old for v in priced), sources=tuple(sorted({v.price_source for v in priced})),
    )


def merge(parts: list[Total]) -> Total:
    """Totals of separate groups of lots as one."""
    def add(name: str) -> int | None:
        return _sum([getattr(p, name) for p in parts if getattr(p, name) is not None])

    return Total(
        copies=sum(p.copies for p in parts), with_cost=sum(p.with_cost for p in parts),
        cost_cents=add("cost_cents"), with_price=sum(p.with_price for p in parts),
        price_cents=add("price_cents"), with_both=sum(p.with_both for p in parts),
        gain_cents=add("gain_cents"),
        oldest=min((p.oldest for p in parts if p.oldest), default=None),
        newest=max((p.newest for p in parts if p.newest), default=None),
        old=sum(p.old for p in parts), sources=tuple(sorted({s for p in parts for s in p.sources})),
    )


def lot_value(row: sqlite3.Row) -> LotValue:
    return LotValue(row["allocated_cost_cents"], row["price_cents"], row["price_as_of"], row["price_source"])


def of_owner(
    conn: sqlite3.Connection, owner_id: int | None, *, in_hand: bool = False
) -> dict[int, LotValue]:
    """lot id -> its numbers, for every lot this person owns and no one
    else's. Money is private, so pages ask for the viewer's: a lot that isn't
    theirs is simply not in it. `in_hand` leaves out sold and traded ones."""
    return {
        row["id"]: lot_value(row) for row in conn.execute(
            "SELECT id, allocated_cost_cents, price_cents, price_as_of, price_source"
            " FROM lots WHERE owner_id = ?"
            + (f" AND {IN_HAND}" if in_hand else ""), (owner_id,))
    }


def forget_price_of_another_printing(
    conn: sqlite3.Connection, lot_id: int, scryfall_id: str | None, finish: str | None = None,
) -> None:
    """Call before giving a lot another printing or finish (None keeps the
    finish): the recorded price was for the old one, so it goes."""
    conn.execute(
        "UPDATE lots SET price_cents = NULL, price_as_of = NULL, price_source = NULL"
        " WHERE id = ? AND price_cents IS NOT NULL"
        " AND (scryfall_id IS NOT ? OR finish IS NOT COALESCE(?, finish))",
        (lot_id, scryfall_id, finish),
    )
