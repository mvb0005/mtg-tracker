"""Proxy print sheets: which of a deck's cards to print, and as what.

Works on a queries.get_deck() result, so the ownership rules, printings and
faces are the deck page's own. Nothing here reads money or the network.
"""

from __future__ import annotations

from collections import Counter

from mtgtracker import assembly
from mtgtracker.printings import BASIC_LAND_NAMES
from mtgtracker.web import queries

PER_SHEET = 9  # 3 x 3 cards of 63 x 88 mm fit both Letter and A4
CARDS = ("all", "missing", "changed")
STYLES = ("image", "text")


def is_basic(group: dict) -> bool:
    """A basic land, snow-covered ones included."""
    return group["card_name"] in BASIC_LAND_NAMES or (group["art"].type_line or "").startswith("Basic ")


def _front(card_name: str) -> str:
    return card_name.split(" // ")[0]


def choose(
    detail: dict, cards: str = "all", *, basics: bool = False, before: Counter | None = None
) -> list[dict]:
    """The deck's display groups to print, each with `qty` cut down to the
    copies wanted:
    - "all": the whole list;
    - "missing": cards the deck's owner doesn't own, from the assembly plan:
      its shopping list plus what friends could lend. A want that a free copy
      covers is owned, so it isn't here;
    - "changed": copies on the list now that weren't in `before`
      (deckmods.version_names of an earlier version)."""
    groups = [g for g in detail["groups"] if basics or not is_basic(g)]
    if cards == "missing":
        plan = detail["assembly"]
        left = Counter(
            (line.card_name, line.scryfall_id)
            for line in plan.of(assembly.BORROW) + plan.of(assembly.ACQUIRE)
        )
        return _take([g for g in groups if g["wanted"]], left, lambda g: (g["card_name"], g["scryfall_id"]))
    if cards == "changed":
        now: Counter = Counter()
        for g in groups:
            now[_front(g["card_name"])] += g["qty"]
        then: Counter = Counter()
        for name, n in (before or Counter()).items():
            then[_front(name)] += n
        # Cards not owned yet go first: they are the ones a change usually added.
        wanted_first = sorted(groups, key=lambda g: not g["wanted"])
        return _take(wanted_first, now - then, lambda g: _front(g["card_name"]))
    return groups


def _take(groups: list[dict], left: Counter, key) -> list[dict]:
    taken = []
    for g in groups:
        n = min(g["qty"], left[key(g)])
        if n:
            left[key(g)] -= n
            taken.append({**g, "qty": n})
    return taken


def names(groups: list[dict]) -> list[tuple[str, int]]:
    """(card name, copies) in list order, for the leave-out checkboxes."""
    return list(sum((Counter({g["card_name"]: g["qty"]}) for g in groups), Counter()).items())


def slots(groups: list[dict], *, tokens: bool = False) -> list[dict]:
    """One {name, image, faces} per printed card, every copy in turn, then
    one of each token if asked. `image` is None when the cache has none, and
    the page prints the text instead."""
    result = []
    for g in groups:
        art = g["art"]
        faces = art.faces or (_bare_face(g["card_name"], art.type_line),)
        result += _sides(g["card_name"], art.image, art.back_image, faces) * g["qty"]
    if tokens:
        for t in queries.deck_tokens(groups):
            facts = t["facts"]
            if facts:
                result += _sides(t["name"], t["image"], facts["art"].back_image, facts["faces"])
            else:
                result += _sides(t["name"], t["image"], None, (_bare_face(t["name"], t["type_line"]),))
    return result


def _bare_face(name: str, type_line: str | None) -> dict:
    return {"name": name, "mana_cost": "", "type_line": type_line, "oracle_text": "", "stats": None}


def _sides(name: str, image: str | None, back_image: str | None, faces: tuple[dict, ...]) -> list[dict]:
    """A double-faced card takes two slots, front then back; a split or
    adventure card has both halves on its front, so one with both texts."""
    if back_image:
        return [{"name": faces[0]["name"], "image": image, "faces": faces[:1]},
                {"name": faces[1]["name"], "image": back_image, "faces": faces[1:2]}]
    return [{"name": name, "image": image, "faces": faces}]


def sheets(printed: list[dict]) -> list[list[dict]]:
    return [printed[i:i + PER_SHEET] for i in range(0, len(printed), PER_SHEET)]
