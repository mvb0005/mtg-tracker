"""Display info (image, type) for cards, from the local Scryfall cache only.

A lot whose printing was chosen (scryfall_id set) gets that exact printing.
Every other lot shows its card's *default printing* (`default_printing`),
flagged `exact=False`: of the cached printings of that name, one that comes
in the lot's finish and isn't a promo, the newest first -- so a nonfoil Sol
Ring with no printing chosen shows the regular printing, not the foil-only
starter promo. Nothing is stored for a default: the lot's scryfall_id stays
NULL, which is how a choice is told from a default. A name whose only cached
printing is digital (MTGO) falls back to it for display; cards with no cached
printing at all get no image.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from mtgtracker import scryfall

BASIC_LAND_NAMES = ("Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes")

# Display sections, in deck-list order. A card lands in the first section
# whose type appears in its (front face) type line, so "Artifact Creature"
# is a Creature and "Artifact Land" is a Land.
CATEGORIES = (
    ("Creature", "Creatures"),
    ("Planeswalker", "Planeswalkers"),
    ("Battle", "Battles"),
    ("Instant", "Instants"),
    ("Sorcery", "Sorceries"),
    ("Land", "Lands"),
    ("Artifact", "Artifacts"),
    ("Enchantment", "Enchantments"),
)
OTHER = "Other"
SECTION_ORDER = [label for _, label in CATEGORIES] + [OTHER]


@dataclass(frozen=True)
class CardInfo:
    image: str | None
    type_line: str | None
    exact: bool  # True if this is the lot's own chosen printing, False for the default printing
    cmc: float | None = None  # mana value; the same for every printing of a card
    # For the hover panel: one entry per face (name, mana_cost, type_line,
    # oracle_text, stats), plus printing details.
    faces: tuple[dict, ...] = ()
    rarity: str | None = None
    set_name: str | None = None
    artist: str | None = None
    # Card colors (Scryfall "colors", front face for double-faced cards):
    # e.g. ("R",), () for colorless; None when not cached.
    colors: tuple[str, ...] | None = None
    # Color identity (Scryfall "color_identity"): mana symbols anywhere on
    # the card, used for a deck's commander colors. None when not cached.
    color_identity: tuple[str, ...] | None = None
    # The back face's image, for double-faced cards (transform, modal,
    # reversible) -- whose faces each have their own image. None for
    # single-faced cards, and for split/adventure/flip cards, which print
    # both halves on the front.
    back_image: str | None = None
    # The printing shown (the chosen one, or the default): None when nothing is cached.
    scryfall_id: str | None = None
    set_code: str | None = None
    collector_number: str | None = None

    @property
    def printing(self) -> str | None:
        """ "FDC #286", the printing shown."""
        if self.set_code and self.collector_number:
            return f"{self.set_code.upper()} #{self.collector_number}"
        return None

    def category(self, card_name: str) -> str:
        if self.type_line:
            front = self.type_line.split("//")[0]
            for type_word, label in CATEGORIES:
                if type_word in front:
                    return label
        if card_name in BASIC_LAND_NAMES:
            return "Lands"
        return OTHER

    def type_labels(self, card_name: str) -> set[str]:
        """Every card type on the (front face) type line, e.g. an Artifact
        Creature is {"Creatures", "Artifacts"}. `category` picks just one of
        these for display sections; filters use them all."""
        if self.type_line:
            front = self.type_line.split("//")[0].split("—")[0]
            labels = {label for type_word, label in CATEGORIES if type_word in front}
            if labels:
                return labels
        return {self.category(card_name)}


def image_url(card: dict) -> str | None:
    uris = card.get("image_uris") or ((card.get("card_faces") or [{}])[0].get("image_uris")) or {}
    return uris.get("normal") or uris.get("small")


def back_image_url(card: dict) -> str | None:
    faces = card.get("card_faces") or []
    if len(faces) < 2 or card.get("image_uris"):
        return None
    uris = faces[1].get("image_uris") or {}
    return uris.get("normal") or uris.get("small")


def _stats(face: dict) -> str | None:
    if face.get("power") is not None:
        return f"{face['power']}/{face['toughness']}"
    if face.get("loyalty") is not None:
        return f"Loyalty {face['loyalty']}"
    if face.get("defense") is not None:
        return f"Defense {face['defense']}"
    return None


def _info(card: dict, *, exact: bool) -> CardInfo:
    faces = card.get("card_faces") or [card]
    return CardInfo(
        image=image_url(card),
        back_image=back_image_url(card),
        type_line=card.get("type_line"),
        exact=exact,
        cmc=card.get("cmc"),
        faces=tuple(
            {
                "name": face.get("name"),
                "mana_cost": face.get("mana_cost") or "",
                "type_line": face.get("type_line"),
                "oracle_text": face.get("oracle_text") or "",
                "stats": _stats(face),
            }
            for face in faces
        ),
        rarity=card.get("rarity"),
        set_name=card.get("set_name"),
        artist=card.get("artist") or (faces[0].get("artist") if faces else None),
        colors=_colors(card),
        color_identity=tuple(card["color_identity"]) if card.get("color_identity") is not None else None,
        scryfall_id=card.get("id"),
        set_code=card.get("set"),
        collector_number=card.get("collector_number"),
    )


def _colors(card: dict) -> tuple[str, ...] | None:
    colors = card.get("colors")
    if colors is None and card.get("card_faces"):
        colors = card["card_faces"][0].get("colors")
    return tuple(colors) if colors is not None else None


def names(card: dict) -> set[str]:
    """Normalized names a card answers to: the full name and each face."""
    result = {scryfall._normalize(card["name"])}
    for face in card.get("card_faces") or []:
        result.add(scryfall._normalize(face["name"]))
    return result


class _Index:
    def __init__(self, cards: list[dict]):
        self.cards = cards
        self.by_id: dict[str, dict] = {}
        self.by_name: dict[str, list[dict]] = {}
        # Digital-only printings (MTGO) are a last resort for display: a name
        # resolved through the collection endpoint caches Scryfall's default
        # printing, which for some cards (Breath of Life, Spawning Pit) is one.
        self.digital_by_name: dict[str, list[dict]] = {}
        for card in cards:
            if card.get("digital"):
                for name in names(card):
                    self.digital_by_name.setdefault(name, []).append(card)
                continue
            self.by_id[card["id"]] = card
            for name in names(card):
                self.by_name.setdefault(name, []).append(card)


_index: _Index | None = None


def index() -> _Index:
    """Index over scryfall.cached_cards(), rebuilt when the cache changes."""
    global _index
    cards = scryfall.cached_cards()
    if _index is None or _index.cards is not cards:
        _index = _Index(cards)
    return _index


def _named(cards: list[dict], key: str) -> list[dict]:
    """The cards whose whole name is `key` when there are any, else those with a face of that name: Swords to
    Plowshares is not the back of Emeritus of Truce // Swords to Plowshares."""
    exact = [c for c in cards if scryfall._normalize(c["name"]) == key]
    return exact or cards


def printings_named(card_name: str) -> list[dict]:
    """Every cached paper printing of card_name (raw Scryfall dicts)."""
    key = scryfall._normalize(card_name)
    return _named(index().by_name.get(key, []), key)


def _number_key(number: str) -> tuple[int, str]:
    digits = "".join(ch for ch in number if ch.isdigit())
    return (int(digits) if digits else 0, number)


def default_printing(card_name: str, finish: str = "nonfoil") -> dict | None:
    """The printing a card is shown as when none was chosen for a copy (the
    raw Scryfall dict), or None when no printing of it is cached. Local cache
    only, so it costs a page load nothing. In order: comes in `finish`, isn't
    a promo, has an image, newest release, then set code and collector
    number. The answer can change when more sets are cached; it is never
    written to a lot."""
    idx = index()
    key = scryfall._normalize(card_name)
    candidates = _named(idx.by_name.get(key) or idx.digital_by_name.get(key, []), key)
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda c: (
            finish not in c.get("finishes", []),
            bool(c.get("promo_types")),
            image_url(c) is None,
            -_released(c),
            c["set"],
            _number_key(c["collector_number"]),
        ),
    )


def _released(card: dict) -> int:
    """released_at as a number (20241115), 0 when missing."""
    digits = "".join(ch for ch in card.get("released_at") or "" if ch.isdigit())
    return int(digits) if digits else 0


def lookup(scryfall_id: str | None, card_name: str, finish: str = "nonfoil") -> CardInfo:
    if scryfall_id and (card := index().by_id.get(scryfall_id)):
        return _info(card, exact=True)
    best = default_printing(card_name, finish)
    if best is None:
        if card_name in BASIC_LAND_NAMES:
            # A basic land's facts are known even with no printing cached.
            return CardInfo(None, f"Basic Land — {card_name}", exact=False, cmc=0.0,
                            colors=(), color_identity=())
        return CardInfo(None, None, exact=False)
    return _info(best, exact=False)


_SYMBOL_RE = re.compile(r"\{([^}]+)\}")
_COLORS = "WUBRG"


def color_weight(mana_cost: str) -> tuple[int, int]:
    """(distinct colors, colored symbols) in a mana cost. Generic, X and {C}
    count as colorless; a hybrid symbol like {W/U} counts toward both colors.

    >>> color_weight("{1}{U}{R}"), color_weight("{1}{R}{R}"), color_weight("{3}")
    ((2, 2), (1, 2), (0, 0))
    """
    symbols = _SYMBOL_RE.findall(mana_cost or "")
    colored = [sym for sym in symbols if any(c in sym for c in _COLORS)]
    distinct = {c for sym in colored for c in sym if c in _COLORS}
    return len(distinct), len(colored)


WUBRG = "WUBRG"


def deck_identity(rows: list[dict], commander: str | None = None) -> tuple[str, ...]:
    """A deck's colors in WUBRG order, from display rows (each with
    `card_name`, `category`, `art`): the commander's color identity when it
    is known, else every color on the deck's non-land cards. () = colorless
    (or nothing cached)."""
    if commander:
        for row in rows:
            if row["card_name"] == commander and row["art"].color_identity is not None:
                return tuple(c for c in WUBRG if c in row["art"].color_identity)
    found: set[str] = set()
    for row in rows:
        if row["category"] != "Lands":
            found |= set(row["art"].color_identity or row["art"].colors or ())
    return tuple(c for c in WUBRG if c in found)


def mana_value_order(card_name: str, info: CardInfo, *, descending: bool = True) -> tuple:
    """Sort key: highest mana value first (lowest with descending=False);
    among equal mana values, colored mana outranks colorless either way --
    more distinct colors first, then more colored symbols
    ({1}{U}{R} > {1}{R}{R} > {3}); then by name. Uses the front face's cost.
    Cards whose mana value isn't cached sort after everything else."""
    colors, colored = color_weight(info.faces[0]["mana_cost"] if info.faces else "")
    value = info.cmc or 0
    return (info.cmc is None, -value if descending else value, -colors, -colored, card_name.casefold())


def token_image(token_id: str) -> str:
    """Scryfall's CDN path for a card id (tokens aren't cached, but their
    images live at a path derived from the id alone)."""
    return f"https://cards.scryfall.io/normal/front/{token_id[0]}/{token_id[1]}/{token_id}.jpg"


_COLOR_WORDS = {"W": "White", "U": "Blue", "B": "Black", "R": "Red", "G": "Green"}


def token_facts(token_id: str) -> dict | None:
    """What a looked-up token is: its CardInfo as `art`, and `faces` like
    CardInfo's plus each one's `color` in words (a token has no mana cost to
    show it). None until it is looked up (scryfall.fetch_tokens)."""
    card = scryfall.cached_token(token_id)
    if card is None:
        return None
    art = _info(card, exact=True)
    faces = []
    for face, raw in zip(art.faces, card.get("card_faces") or [card], strict=True):
        colors = raw.get("colors", card.get("colors")) or []
        words = " and ".join(_COLOR_WORDS[c] for c in WUBRG if c in colors)
        if not words and "Creature" in (face["type_line"] or ""):
            words = "Colorless"
        faces.append({**face, "color": words})
    return {"oracle_id": card.get("oracle_id"), "art": art, "faces": tuple(faces)}


def tokens_for(scryfall_id: str | None, card_name: str) -> list[dict]:
    """Tokens (and emblems) a card makes, from Scryfall's `all_parts` links
    on every cached printing of it, the card's own printing first: each
    {id, name, type_line}. Printings link different printings of one token, so
    each (name, type line) comes from the first printing that has it; two ids
    for it there are two tokens (a 1/1 and a 4/4 of one name)."""
    idx = index()
    own = idx.by_id.get(scryfall_id) if scryfall_id else None
    found: dict[tuple[str, str], dict[str, dict]] = {}
    for card in ([own] if own else []) + printings_named(card_name):
        here: dict[tuple[str, str], dict[str, dict]] = {}
        for part in card.get("all_parts") or []:
            if part.get("component") != "token" or part["id"] == card["id"]:
                continue
            type_line = part.get("type_line") or ""
            here.setdefault((part["name"], type_line), {})[part["id"]] = {
                "id": part["id"], "name": part["name"], "type_line": type_line,
            }
        for key, parts in here.items():
            found.setdefault(key, parts)
    return [part for parts in found.values() for part in parts.values()]
