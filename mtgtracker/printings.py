"""Which printing each owned card (lot) is.

A printing is optional. A lot whose `scryfall_id` is NULL has none chosen and
is shown everywhere as its card's default printing (cardinfo.default_printing,
worked out from the local Scryfall cache whenever it is read; nothing is
stored). A lot with a `scryfall_id` has a chosen printing: an import or a
purchase that named one, or the owner's pick here. That column is the whole
difference between "chosen" and "default", so going back to the default is
setting it to NULL again (`reset`).

- Candidates come only from the local Scryfall cache (every set already
  fetched into scryfall.CACHE_DIR). Looking up another set is an explicit
  user action that goes through the cached scryfall.fetch_set_cards().
- Lots are handled in groups: same card name, product, recorded finish,
  current deck and current printing. A group of 34 Islands can then be split
  across several arts without mixing up a borrowed copy that sits in another
  deck. A group is addressed by any of its lots.
- assign() validates everything before writing: the printing's name must
  match and the finish must be one that printing actually comes in. It works
  on any group, so it also changes a printing chosen earlier. Picking a
  printing can change a lot's finish (e.g. a foil-only promo), since the
  seeded "nonfoil" was a default, not an observation. Cost allocation is by
  count, so it is unaffected.
- set_lots() is the same override one lot at a time, by set + collector
  number (found on Scryfall when it isn't cached): the JSON API's form.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from mtgtracker import cardinfo, scryfall, values
from mtgtracker.cardinfo import BASIC_LAND_NAMES

FINISHES = ("nonfoil", "foil", "etched")  # lots.finish CHECK constraint


class PrintingError(ValueError):
    """An assignment that doesn't fit the group or the printing."""


@dataclass
class Group:
    lot_ids: list[int]
    card_name: str
    finish: str
    product_id: int | None
    product_name: str | None
    deck_id: int | None
    deck_name: str | None
    # The printing chosen for these copies; all None when they show the default.
    scryfall_id: str | None = None
    set_code: str | None = None
    collector_number: str | None = None

    @property
    def qty(self) -> int:
        return len(self.lot_ids)

    @property
    def is_basic(self) -> bool:
        return self.card_name in BASIC_LAND_NAMES

    @property
    def chosen(self) -> bool:
        return self.scryfall_id is not None

    @property
    def shown(self) -> cardinfo.CardInfo:
        """The printing these copies are shown as: the chosen one, else the default."""
        return cardinfo.lookup(self.scryfall_id, self.card_name, self.finish)


# Every lot with its current (equipped) deck, if any.
_LOTS_CTE = """
WITH owned AS (
    SELECT lots.id, lots.card_name, lots.finish, lots.product_id, lots.owner_id,
           lots.scryfall_id, lots.set_code, lots.collector_number,
           current.deck_id AS deck_id
    FROM lots
    LEFT JOIN deck_cards AS current ON current.lot_id = lots.id AND current.equipped = 1
)
"""

SHOW = ("all", "chosen", "default")


def groups(conn: sqlite3.Connection, owner_id: int, *, q: str = "", show: str = "all") -> list[dict]:
    """One row per group of the owner's lots, non-basics first, by name.
    `lot_id` is the group's lowest lot id, used to address the group. `q`
    narrows by card name; `show` is "chosen" (a printing was picked),
    "default" (none was) or "all". Each row has `chosen` and `shown`, the
    CardInfo of the printing it is displayed as."""
    like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = conn.execute(
        _LOTS_CTE
        + f"""
        SELECT MIN(o.id) AS lot_id, o.card_name, o.finish, COUNT(*) AS qty,
               o.card_name IN ({", ".join("?" for _ in BASIC_LAND_NAMES)}) AS is_basic,
               o.scryfall_id, o.set_code, o.collector_number,
               products.display_name AS product_name,
               o.deck_id, decks.name AS deck_name
        FROM owned AS o
        LEFT JOIN products ON products.id = o.product_id
        LEFT JOIN decks ON decks.id = o.deck_id
        WHERE o.owner_id = ? AND o.card_name LIKE ? ESCAPE '\\'
          AND (? = 'all' OR (? = 'chosen') = (o.scryfall_id IS NOT NULL))
        GROUP BY o.card_name, o.finish, o.product_id, o.deck_id, o.scryfall_id
        ORDER BY is_basic, o.card_name COLLATE NOCASE, decks.name, o.scryfall_id
        """,
        (*BASIC_LAND_NAMES, owner_id, like, show, show),
    ).fetchall()
    return [
        {**dict(row), "chosen": row["scryfall_id"] is not None,
         "shown": cardinfo.lookup(row["scryfall_id"], row["card_name"], row["finish"])}
        for row in rows
    ]


def counts(conn: sqlite3.Connection, owner_id: int) -> dict[str, int]:
    """How many of the owner's lots have a chosen printing, and how many show the default."""
    row = conn.execute(
        "SELECT COUNT(scryfall_id) AS chosen, COUNT(*) AS total FROM lots WHERE owner_id = ?", (owner_id,)
    ).fetchone()
    return {"all": row["total"], "chosen": row["chosen"], "default": row["total"] - row["chosen"]}


def group_for_lot(conn: sqlite3.Connection, lot_id: int) -> Group | None:
    """The group containing lot_id (its owner's copies of the same card with
    the same finish, product, deck and printing), or None if there is no such lot."""
    rows = conn.execute(
        _LOTS_CTE
        + """
        SELECT o.id, o.card_name, o.finish, o.product_id, o.deck_id,
               o.scryfall_id, o.set_code, o.collector_number,
               products.display_name AS product_name, decks.name AS deck_name
        FROM owned AS o
        JOIN owned AS anchor ON anchor.id = ?
        LEFT JOIN products ON products.id = o.product_id
        LEFT JOIN decks ON decks.id = o.deck_id
        WHERE o.card_name = anchor.card_name
          AND o.owner_id = anchor.owner_id
          AND o.finish = anchor.finish
          AND o.product_id IS anchor.product_id
          AND o.deck_id IS anchor.deck_id
          AND o.scryfall_id IS anchor.scryfall_id
        ORDER BY o.id
        """,
        (lot_id,),
    ).fetchall()
    if not rows:
        return None
    first = rows[0]
    return Group(
        lot_ids=[row["id"] for row in rows],
        card_name=first["card_name"],
        finish=first["finish"],
        product_id=first["product_id"],
        product_name=first["product_name"],
        deck_id=first["deck_id"],
        deck_name=first["deck_name"],
        scryfall_id=first["scryfall_id"],
        set_code=first["set_code"],
        collector_number=first["collector_number"],
    )


def _collector_sort_key(number: str) -> tuple[int, str]:
    digits = "".join(ch for ch in number if ch.isdigit())
    return (int(digits) if digits else 0, number)


def cached_set_codes() -> list[str]:
    return sorted(p.stem for p in scryfall.CACHE_DIR.glob("*.json"))


def find_printings(card_name: str) -> list[dict]:
    """Every paper printing of card_name across all cached sets, as trimmed
    dicts safe to render (missing Scryfall fields become None/empty)."""
    found: dict[str, dict] = {}
    for card in cardinfo.printings_named(card_name):
        found[card["id"]] = {
            "id": card["id"],
            "name": card["name"],
            "set": card["set"],
            "set_name": card.get("set_name"),
            "collector_number": card["collector_number"],
            "finishes": [f for f in card.get("finishes", []) if f in FINISHES],
            "promo_types": card.get("promo_types") or [],
            "artist": card.get("artist"),
            "rarity": card.get("rarity"),
            "released_at": card.get("released_at"),
            "full_art": bool(card.get("full_art")),
            "image": cardinfo.image_url(card),
        }
    return sorted(
        found.values(), key=lambda c: (c["set"], _collector_sort_key(c["collector_number"]))
    )


def assign(
    conn: sqlite3.Connection, lot_id: int, assignments: list[tuple[str, str, int]],
    *, commit: bool = True,
) -> int:
    """Set the printing of lots in lot_id's group, whether or not they had one.

    assignments is [(scryfall_id, finish, qty), ...]; qty lots are taken from
    the group in ascending lot id order. The total may be less than the group
    size (the rest stay as they were) but not more. All-or-nothing: any invalid
    entry raises PrintingError before anything is written. Returns the number
    of lots assigned.
    """
    group = group_for_lot(conn, lot_id)
    if group is None:
        raise PrintingError(f"lot {lot_id} doesn't exist")

    assignments = [(sid, finish, qty) for sid, finish, qty in assignments if qty]
    if any(qty < 0 for _, _, qty in assignments):
        raise PrintingError("quantities can't be negative")
    total = sum(qty for _, _, qty in assignments)
    if total == 0:
        raise PrintingError("nothing selected")
    if total > group.qty:
        raise PrintingError(f"assigned {total} cards but only {group.qty} "
                            f"{'is' if group.qty == 1 else 'are'} here")

    candidates = {card["id"]: card for card in find_printings(group.card_name)}
    for scryfall_id, finish, _ in assignments:
        card = candidates.get(scryfall_id)
        if card is None:
            raise PrintingError(f"{scryfall_id} isn't a known printing of {group.card_name}")
        if finish not in card["finishes"]:
            raise PrintingError(
                f"{card['set'].upper()} #{card['collector_number']} doesn't come in {finish}"
            )

    lot_ids = iter(group.lot_ids)
    for scryfall_id, finish, qty in assignments:
        card = candidates[scryfall_id]
        _write(conn, [next(lot_ids) for _ in range(qty)], card, finish)
    if commit:
        conn.commit()
    return total


def _write(conn: sqlite3.Connection, lot_ids: list[int], card: dict, finish: str) -> None:
    """Give these lots this printing (a Scryfall dict) and remember the card."""
    for lot_id in lot_ids:
        values.forget_price_of_another_printing(conn, lot_id, card["id"], finish)
        conn.execute(
            "UPDATE lots SET scryfall_id = ?, set_code = ?, collector_number = ?, finish = ? WHERE id = ?",
            (card["id"], card["set"], card["collector_number"], finish, lot_id),
        )
    conn.execute(
        """
        INSERT INTO scryfall_cards (
            scryfall_id, name, set_code, collector_number, finishes, last_synced_at
        ) VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (scryfall_id) DO UPDATE SET
            name = excluded.name, set_code = excluded.set_code,
            collector_number = excluded.collector_number,
            finishes = excluded.finishes, last_synced_at = excluded.last_synced_at
        """,
        (card["id"], card["name"], card["set"], card["collector_number"],
         json.dumps([f for f in card.get("finishes", []) if f in FINISHES]),
         datetime.now(UTC).isoformat()),
    )


def _clear(conn: sqlite3.Connection, lot_ids: list[int]) -> None:
    for lot_id in lot_ids:
        values.forget_price_of_another_printing(conn, lot_id, None)
        conn.execute(
            "UPDATE lots SET scryfall_id = NULL, set_code = NULL, collector_number = NULL WHERE id = ?",
            (lot_id,),
        )


def reset(conn: sqlite3.Connection, lot_id: int, qty: int | None = None, *, commit: bool = True) -> int:
    """Back to the default printing: forget the printing chosen for `qty` lots
    of lot_id's group (all of them when None), lowest lot id first. The finish
    stays. Raises PrintingError if the group has no chosen printing. Returns
    the number of lots changed."""
    group = group_for_lot(conn, lot_id)
    if group is None:
        raise PrintingError(f"lot {lot_id} doesn't exist")
    if not group.chosen:
        raise PrintingError(f"{group.card_name} already shows its default printing")
    qty = group.qty if qty is None else qty
    if not 0 < qty <= group.qty:
        raise PrintingError(f"there {'is' if group.qty == 1 else 'are'} {group.qty} here")
    _clear(conn, group.lot_ids[:qty])
    if commit:
        conn.commit()
    return qty


def collector_numbers(hint: str) -> list[str]:
    """The collector number as printed, and without the zero padding stores
    use ("0064" is Scryfall's "64")."""
    stripped = hint.lstrip("0") or "0"
    return [stripped] if stripped == hint else [stripped, hint]


def check_pins(lots: dict[int, sqlite3.Row], pins: list[dict]) -> list[tuple[sqlite3.Row, dict, str]]:
    """(lot, printing, finish) for each pin {lot_id, set, collector_number,
    finish (optional: the lot's own)}, all checked before the caller writes
    any: the printing exists under the lot's card name and comes in the
    finish. `lots` is id -> row (id, card_name, finish) of the lots the caller
    allows; every pin's lot_id must be in it, once. One collection lookup for
    them all (cache first), then one more for the misses as a store padded
    them. PrintingError names the first pin that fails."""
    wanted = [(pin, lots[pin["lot_id"]], pin["set"].strip().lower(), pin["collector_number"].strip())
              for pin in pins]
    found_by: list[dict | None] = scryfall.fetch_collection(
        [{"set": code, "collector_number": collector_numbers(n)[0]} for _, _, code, n in wanted]
    ) if wanted else []
    retry = [i for i, (_, _, _, n) in enumerate(wanted)
             if found_by[i] is None and len(collector_numbers(n)) > 1]
    if retry:
        hits = scryfall.fetch_collection(
            [{"set": wanted[i][2], "collector_number": collector_numbers(wanted[i][3])[1]} for i in retry])
        for i, hit in zip(retry, hits, strict=True):
            found_by[i] = hit
    checked = []
    for (pin, lot, code, number), found in zip(wanted, found_by, strict=True):
        if found is None or not scryfall._names(found) & scryfall.name_keys(lot["card_name"]):
            raise PrintingError(f"{code.upper()} #{number} isn't {lot['card_name']}")
        finish = pin.get("finish") or lot["finish"]
        if finish not in FINISHES or (found.get("finishes") and finish not in found["finishes"]):
            raise PrintingError(f"{code.upper()} #{number} doesn't come in {finish}")
        checked.append((lot, found, finish))
    return checked


def set_lots(
    conn: sqlite3.Connection, owner_id: int, *, pins: list[dict], defaults: list[int],
    commit: bool = True,
) -> dict:
    """Override single lots of one owner, whatever they came from (a purchase,
    an import, a precon): `pins` are {lot_id, set, collector_number, finish
    (optional)} and replace whatever printing the lot had; `defaults` are lot
    ids that go back to the default printing. Everything is checked before
    anything is written, and PrintingError names the first problem: a lot that
    isn't this owner's, a lot named twice, a printing that isn't that card or
    doesn't come in the finish. Returns {"pins": [...], "defaults": [...]},
    one entry per lot with the printing it now shows."""
    ids = [pin["lot_id"] for pin in pins] + list(defaults)
    if not ids:
        raise PrintingError("nothing to change: send pins, defaults, or both")
    if len(set(ids)) != len(ids):
        twice = next(i for i in ids if ids.count(i) > 1)
        raise PrintingError(f"lot {twice} is named more than once")
    marks = ",".join("?" * len(ids))
    lots = {row["id"]: row for row in conn.execute(
        f"SELECT id, card_name, finish, scryfall_id FROM lots WHERE owner_id = ? AND id IN ({marks})",
        (owner_id, *ids),
    )}
    for lot_id in ids:
        if lot_id not in lots:
            raise PrintingError(f"lot {lot_id} isn't a card of yours")
    checked = check_pins(lots, pins)
    for lot, card, finish in checked:
        _write(conn, [lot["id"]], card, finish)
    _clear(conn, list(defaults))
    if commit:
        conn.commit()
    back = []
    for lot_id in defaults:
        lot = lots[lot_id]
        shown = cardinfo.default_printing(lot["card_name"], lot["finish"])
        back.append({
            "lot_id": lot_id, "card": lot["card_name"], "finish": lot["finish"],
            "was_chosen": lot["scryfall_id"] is not None,
            "default_printing": printing_json(shown),
        })
    return {
        "pins": [{"lot_id": lot["id"], "card": lot["card_name"], "scryfall_id": card["id"],
                  "set_code": card["set"], "collector_number": card["collector_number"], "finish": finish}
                 for lot, card, finish in checked],
        "defaults": back,
    }


def printing_json(card: dict | None) -> dict | None:
    """A Scryfall card as {scryfall_id, set, collector_number}, or None."""
    if card is None:
        return None
    return {"scryfall_id": card["id"], "set": card["set"], "collector_number": card["collector_number"]}


def default_json(scryfall_id: str | None, card_name: str, finish: str) -> dict | None:
    """What the JSON API reports as a lot's `default_printing`: the printing it
    is shown as when none is chosen, None when one is chosen or none is cached."""
    return None if scryfall_id else printing_json(cardinfo.default_printing(card_name, finish))
