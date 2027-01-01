"""Saving what the scanner saw: onto a pile that keeps its order, or into a deck.

The cards come in the order they were scanned. A scanned card is first looked
for among the owner's loose copies (in no deck), so scanning cards that are
already recorded doesn't record them twice; the rest are new lots under one
`collection_imports` row, like any other import, so undo and /values work on
them. That row's sha256 is of the session's own id: a retry of a save whose
answer got lost is refused, never saved twice.

Reading is separate from the camera: nothing here knows about pictures.
"""

from __future__ import annotations

import hashlib
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime

from mtgtracker import deckmods, scryfall
from mtgtracker.services import CodedError, NotFoundError, ServiceError, modify, translate_errors

MAX_CARDS = 2_000  # in one session
MAX_PILE_NAME = 80
FORMAT = "scan"


class AlreadySaved(CodedError):
    code = "already_saved"
    status = 409


@dataclass(frozen=True)
class Scanned:
    """One scanned card. No printing (None) means the scanner couldn't tell
    which; `like` is then any printing of the card, to know the card by. A name
    isn't enough: Scryfall's answer to "Treasure" is "Dinosaur // Treasure"."""

    name: str
    scryfall_id: str | None = None
    finish: str = "nonfoil"
    like: str | None = None


@dataclass(frozen=True)
class _Card:
    name: str
    scryfall_id: str | None
    set_code: str | None
    number: str | None
    finish: str


def _resolve(cards: list[Scanned]) -> list[_Card]:
    """The scanned cards as Scryfall spells them. Refuses the whole session if
    one isn't a card, isn't a printing of the card named, or has no such finish."""
    with translate_errors():
        found = scryfall.fetch_collection([
            {"id": c.scryfall_id or c.like} if c.scryfall_id or c.like else {"name": c.name} for c in cards])
    out = []
    for card, match in zip(cards, found, strict=True):
        if match is None or not scryfall.name_keys(match["name"]) & scryfall.name_keys(card.name):
            raise ServiceError(f"Scryfall doesn't know this printing of {card.name}"
                               if card.scryfall_id or card.like
                               else f"Scryfall has no card called {card.name}")
        if not card.scryfall_id:
            out.append(_Card(match["name"], None, None, None, card.finish))
            continue
        if card.finish not in match["finishes"]:
            raise ServiceError(f"{match['name']} ({match['set'].upper()} #{match['collector_number']})"
                               f" doesn't come in {card.finish}")
        out.append(_Card(match["name"], match["id"], match["set"], match["collector_number"], card.finish))
    return out


def _loose(conn: sqlite3.Connection, owner_id: int, *, piled: bool) -> list[sqlite3.Row]:
    """The owner's copies on no deck's list and in no change list; with
    `piled`, also those in a pile (after the others)."""
    return conn.execute(
        "SELECT * FROM lots WHERE owner_id = ?"
        " AND NOT EXISTS (SELECT 1 FROM dispositions WHERE lot_id = lots.id)"
        " AND NOT EXISTS (SELECT 1 FROM deck_cards WHERE lot_id = lots.id)"
        " AND NOT EXISTS (SELECT 1 FROM deck_changes WHERE add_lot_id = lots.id AND applied_version IS NULL)"
        f" {'' if piled else 'AND pile_id IS NULL'} ORDER BY pile_id IS NOT NULL, id", (owner_id,)
    ).fetchall()


class _Copies:
    """Recorded copies, each taken at most once."""

    def __init__(self, lots: list[sqlite3.Row]):
        self.by_name: dict[str, list[sqlite3.Row]] = {}
        for lot in lots:
            self.by_name.setdefault(_front(lot["card_name"]), []).append(lot)

    def take(self, card: _Card, *, any_printing: bool = False) -> sqlite3.Row | None:
        """The copy that best fits a scanned card, if one does."""
        lots = self.by_name.get(_front(card.name), [])
        fits = [(fit, i) for i, lot in enumerate(lots) if (fit := _fit(card, lot, any_printing)) is not None]
        return lots.pop(min(fits)[1]) if fits else None


def _front(name: str) -> str:
    return scryfall._normalize(name.split("//")[0])


def _fit(card: _Card, lot: sqlite3.Row, any_printing: bool) -> int | None:
    """How well a copy of the same card fits a scanned one, lower is better; None if it can't be it. The
    scanner can't see foil, so a card not marked foil may still be a foil copy, but one marked foil can't be
    nonfoil."""
    other_finish = card.finish != lot["finish"]
    other_printing = bool(card.scryfall_id and lot["scryfall_id"] and card.scryfall_id != lot["scryfall_id"])
    if not any_printing and (other_printing or (other_finish and card.finish != "nonfoil")):
        return None
    return 4 * other_printing + 2 * other_finish + (card.scryfall_id != lot["scryfall_id"])


def _pile(conn: sqlite3.Connection, owner_id: int, pile_id: int | None, name: str | None) -> tuple[int, str]:
    if pile_id is not None:
        pile = get_pile(conn, pile_id, owner_id)
        return pile["id"], pile["name"]
    name = " ".join((name or "").split())
    if not name:
        raise ServiceError("Name the pile")
    if len(name) > MAX_PILE_NAME:
        raise ServiceError(f"A pile's name is at most {MAX_PILE_NAME} characters")
    cur = conn.execute("INSERT INTO piles (owner_id, name, created_at) VALUES (?, ?, ?)",
                       (owner_id, name, datetime.now(UTC).isoformat()))
    return cur.lastrowid, name


def save(
    conn: sqlite3.Connection, owner_id: int, *, session: str, cards: list[Scanned],
    deck_id: int | None = None, pile_id: int | None = None, pile_name: str | None = None,
    all_new: bool = False, imported_by: int | None = None, commit: bool = True,
) -> dict:
    """Save a session, all or nothing. `cards` is in scan order. It goes to one
    place: the deck, or the pile (`pile_id`, or a new one called `pile_name`),
    where the last card ends up on top. `all_new` skips looking for copies the
    owner already has. The caller checks that the deck is the owner's."""
    if not cards:
        raise ServiceError("Nothing was scanned")
    if len(cards) > MAX_CARDS:
        raise ServiceError(f"At most {MAX_CARDS:,} cards at a time")
    if sum(x is not None for x in (deck_id, pile_id, pile_name)) != 1:
        raise ServiceError("Pick one place: a deck, a pile or a new pile")
    sha256 = hashlib.sha256(f"scan:{session}".encode()).hexdigest()
    if conn.execute("SELECT 1 FROM collection_imports WHERE owner_id = ? AND sha256 = ?",
                    (owner_id, sha256)).fetchone():
        raise AlreadySaved("These cards were already saved")
    resolved = _resolve(cards)
    try:
        result = _save(conn, owner_id, resolved, sha256, deck_id, pile_id, pile_name, all_new,
                       imported_by or owner_id)
        if commit:
            conn.commit()
    except Exception:
        if commit:
            conn.rollback()
        raise
    return result


def _save(conn, owner_id, cards, sha256, deck_id, pile_id, pile_name, all_new, imported_by) -> dict:
    listed = _Copies([])
    if deck_id is not None:
        if pending := deckmods.pending_changes(conn, deck_id):
            raise modify.PendingChanges(
                f"The deck has {len(pending)} change(s) waiting on its Modify page;"
                " apply or remove them first",
                pending=len(pending))
        listed = _Copies(conn.execute(
            "SELECT lots.* FROM deck_cards JOIN lots ON lots.id = deck_cards.lot_id"
            " WHERE deck_cards.deck_id = ? ORDER BY lots.id", (deck_id,)).fetchall())
    loose = _Copies([] if all_new else _loose(conn, owner_id, piled=deck_id is not None))
    now = datetime.now(UTC)
    import_id = conn.execute(
        "INSERT INTO collection_imports (owner_id, sha256, original_filename, format, card_count,"
        " imported_by, imported_at) VALUES (?, ?, ?, ?, 0, ?, ?)",
        (owner_id, sha256, "the scanner", FORMAT, imported_by, now.isoformat()),
    ).lastrowid
    already, matched, lots = 0, 0, []  # `lots`: the copy of each card that has to go somewhere, in scan order
    for card in cards:
        # On the list is on the list, whatever the printing: a second copy is seldom what a scan means.
        if listed.take(card, any_printing=True):
            already += 1
            continue
        if lot := loose.take(card):
            matched += 1
            lots.append(lot["id"])
            continue
        lots.append(conn.execute(
            "INSERT INTO lots (owner_id, scryfall_id, card_name, set_code, collector_number, finish,"
            " acquired_date, collection_import_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (owner_id, card.scryfall_id, card.name, card.set_code, card.number, card.finish,
             now.date().isoformat(), import_id)).lastrowid)
    added = len(lots) - matched
    conn.execute("UPDATE collection_imports SET card_count = ? WHERE id = ?", (added, import_id))
    result = {"cards": len(cards), "new": added, "matched": matched, "already_in_deck": already,
              "import_id": import_id, "deck_id": deck_id, "version": None,
              "pile_id": None, "pile_name": None, "pile_cards": None}
    counts = f"{added} new to your collection, {matched} you already had"
    if deck_id is not None:
        if lots:
            result["version"] = _into_deck(conn, deck_id, lots)
        deck = conn.execute("SELECT name FROM decks WHERE id = ?", (deck_id,)).fetchone()["name"]
        result["notice"] = f"{_cards(len(lots))} added to {deck}: {counts}."
        if already:
            result["notice"] += f" {already} {'was' if already == 1 else 'were'} on its list already."
    else:
        result["pile_id"], name = _pile(conn, owner_id, pile_id, pile_name)
        top = conn.execute("SELECT COALESCE(MAX(pile_position), 0) FROM lots WHERE pile_id = ?",
                           (result["pile_id"],)).fetchone()[0]
        conn.executemany("UPDATE lots SET pile_id = ?, pile_position = ? WHERE id = ?",
                         [(result["pile_id"], top + i, lot) for i, lot in enumerate(lots, 1)])
        result["pile_name"] = name
        result["pile_cards"] = conn.execute("SELECT COUNT(*) FROM lots WHERE pile_id = ?",
                                            (result["pile_id"],)).fetchone()[0]
        result["notice"] = f"{_cards(len(lots))} on the pile {name}: {counts}."
    return result


def _cards(n: int) -> str:
    return f"{n} card{'' if n == 1 else 's'}"


def _into_deck(conn: sqlite3.Connection, deck_id: int, lots: list[int]) -> int:
    """One new version with these copies in the deck, each in the place of a
    wanted card of its name if the list has one."""
    filled: set[int] = set()
    wants = [(row["id"], scryfall.name_keys(row["card_name"])) for row in conn.execute(
        "SELECT id, card_name FROM deck_wants WHERE deck_id = ? ORDER BY id", (deck_id,))]
    with translate_errors():
        for lot_id in lots:
            name = conn.execute("SELECT card_name FROM lots WHERE id = ?", (lot_id,)).fetchone()["card_name"]
            want = next((i for i, keys in wants if i not in filled and keys & scryfall.name_keys(name)), None)
            if want is None:
                deckmods.add_owned(conn, deck_id, lot_id, commit=False)
            else:
                filled.add(want)
                deckmods.add_swap(conn, deck_id, lot_id, want, commit=False)
        return deckmods.apply_changes(conn, deck_id, f"Scanned {_cards(len(lots))}", commit=False)


# --- piles ----------------------------------------------------------------

def get_pile(conn: sqlite3.Connection, pile_id: int, owner_id: int) -> sqlite3.Row:
    pile = conn.execute("SELECT * FROM piles WHERE id = ? AND owner_id = ?", (pile_id, owner_id)).fetchone()
    if pile is None:
        raise NotFoundError("No such pile")
    return pile


def piles(conn: sqlite3.Connection, owner_id: int) -> list[sqlite3.Row]:
    """The owner's piles, newest first, with how many cards are in each."""
    return conn.execute(
        "SELECT piles.*, COUNT(lots.id) AS cards FROM piles LEFT JOIN lots ON lots.pile_id = piles.id"
        " WHERE piles.owner_id = ? GROUP BY piles.id ORDER BY piles.id DESC", (owner_id,)
    ).fetchall()


def pile_cards(conn: sqlite3.Connection, pile_id: int) -> list[sqlite3.Row]:
    """The pile from the top down."""
    return conn.execute(
        "SELECT * FROM lots WHERE pile_id = ? ORDER BY pile_position DESC", (pile_id,)
    ).fetchall()


def break_up(conn: sqlite3.Connection, pile_id: int, owner_id: int, *, commit: bool = True) -> str:
    """Forget the pile and its order. The cards stay in the collection."""
    pile = get_pile(conn, pile_id, owner_id)
    n = conn.execute("UPDATE lots SET pile_id = NULL, pile_position = NULL WHERE pile_id = ?",
                     (pile_id,)).rowcount
    conn.execute("DELETE FROM piles WHERE id = ?", (pile_id,))
    if commit:
        conn.commit()
    return f"Forgot the order of {pile['name']}. Its {_cards(n)} are still in your collection."
