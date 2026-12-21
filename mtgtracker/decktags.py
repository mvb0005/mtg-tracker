"""Card tags, per deck (migration 0021): free-form labels for what a card
does in one deck ("ramp", "card advantage"), set by the owner or their agent.

A tag belongs to a card *name* on a deck's list (`card_key`, the normalized
front face), so every copy of the card shares it and it survives the card
going from wanted to owned, a swap of copies, and assembly. Tags are
annotations like notes: setting them records no deck version and they are in
no snapshot. Rows for a card that has left the list stay (they come back if
the card does) but are never shown: every reader goes through the list.

Nothing here tags a card by itself. The site only stores what it is given.
"""

from __future__ import annotations

import re
import sqlite3

from mtgtracker import scryfall

MAX_TAG_CHARS = 32
MAX_TAGS_PER_CARD = 8
MAX_CARDS_PER_REQUEST = 500
# The deck page's name for cards with no tag: its section, and its filter value.
UNTAGGED = "untagged"


class TagError(ValueError):
    """Tags that can't be saved; the message is safe to show."""


def card_key(card_name: str) -> str:
    """How a card's tags are keyed: its normalized front-face name, so
    "Delver of Secrets" and "Delver of Secrets // Insectile Aberration" are
    one card."""
    return scryfall._normalize(card_name.split("//")[0])


def clean_tag(raw: str) -> str:
    """Lowercase, trimmed, inner whitespace collapsed. Empty means "no tag"."""
    return re.sub(r"\s+", " ", raw).strip().casefold()


def clean_tags(raw: list[str], *, card: str = "") -> list[str]:
    """The tags as stored: cleaned, empties and repeats dropped, sorted.
    Raises TagError for one that is too long or reserved, or too many."""
    where = f" for {card}" if card else ""
    tags: list[str] = []
    for item in raw:
        tag = clean_tag(item)
        if not tag or tag in tags:
            continue
        if len(tag) > MAX_TAG_CHARS:
            raise TagError(f'Tag "{tag[:MAX_TAG_CHARS]}..."{where} is over {MAX_TAG_CHARS} characters')
        if any(ord(ch) < 32 for ch in tag):
            raise TagError(f"A tag{where} has a control character in it")
        if tag == UNTAGGED:
            raise TagError(f'"{UNTAGGED}" is what cards without a tag are called; pick another tag')
        tags.append(tag)
    if len(tags) > MAX_TAGS_PER_CARD:
        raise TagError(f"{len(tags)} tags{where}: a card takes at most {MAX_TAGS_PER_CARD}")
    return sorted(tags)


def for_deck(conn: sqlite3.Connection, deck_id: int) -> dict[str, list[str]]:
    """card_key -> its tags (sorted), for every tagged card of the deck."""
    tags: dict[str, list[str]] = {}
    for row in conn.execute(
        "SELECT card_key, tag FROM deck_card_tags WHERE deck_id = ? ORDER BY card_key, tag", (deck_id,)
    ):
        tags.setdefault(row[0], []).append(row[1])
    return tags


def list_names(conn: sqlite3.Connection, deck_id: int) -> dict[str, str]:
    """card_key -> the name as the deck's list spells it (owned copies and
    wanted cards alike)."""
    names: dict[str, str] = {}
    for row in conn.execute(
        "SELECT lots.card_name FROM deck_cards JOIN lots ON lots.id = deck_cards.lot_id"
        " WHERE deck_cards.deck_id = ?"
        " UNION SELECT card_name FROM deck_wants WHERE deck_id = ?",
        (deck_id, deck_id),
    ):
        names.setdefault(card_key(row[0]), row[0])
    return names


def set_tags(
    conn: sqlite3.Connection, deck_id: int, cards: list[tuple[str, list[str]]], *, commit: bool = True
) -> list[dict]:
    """Replace the tags of each named card on the deck's list ([] clears
    them); cards not named keep theirs. All or nothing: every name must be
    on the list and every tag list valid before anything is written. Records
    no deck version. Returns [{name, tags}] in the list's spelling."""
    if len(cards) > MAX_CARDS_PER_REQUEST:
        raise TagError(f"At most {MAX_CARDS_PER_REQUEST} cards in one request")
    on_list = list_names(conn, deck_id)
    wanted: dict[str, list[str]] = {}
    missing = []
    for name, raw in cards:
        key = card_key(name)
        if key not in on_list:
            missing.append(name)
            continue
        if key in wanted:
            raise TagError(f"{on_list[key]} is named twice")
        wanted[key] = clean_tags(raw, card=on_list[key])
    if missing:
        raise TagError("Not on this deck's list: " + ", ".join(missing))
    current = for_deck(conn, deck_id)
    try:
        for key, tags in wanted.items():
            have = current.get(key, [])
            # Plain DELETE and INSERT, one row each, so the write log sees every change.
            for tag in have:
                if tag not in tags:
                    conn.execute(
                        "DELETE FROM deck_card_tags WHERE deck_id = ? AND card_key = ? AND tag = ?",
                        (deck_id, key, tag),
                    )
            for tag in tags:
                if tag not in have:
                    conn.execute(
                        "INSERT INTO deck_card_tags (deck_id, card_key, tag) VALUES (?, ?, ?)",
                        (deck_id, key, tag),
                    )
    except BaseException:
        if commit:
            conn.rollback()
        raise
    if commit:
        conn.commit()
    return [{"name": on_list[key], "tags": tags} for key, tags in wanted.items()]


def counts(conn: sqlite3.Connection, deck_id: int) -> dict[str, int]:
    """tag -> how many distinct cards on the list carry it (and "untagged")."""
    tags = for_deck(conn, deck_id)
    result: dict[str, int] = {}
    untagged = 0
    for key in list_names(conn, deck_id):
        if not tags.get(key):
            untagged += 1
        for tag in tags.get(key, ()):
            result[tag] = result.get(tag, 0) + 1
    return {**dict(sorted(result.items())), UNTAGGED: untagged}
