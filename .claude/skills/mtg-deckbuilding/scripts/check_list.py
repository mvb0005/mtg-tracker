"""Check a Commander decklist: count, singleton, color identity, legality,
approximate slot counts (heuristic, from oracle text), curve, and pips.

    python3 scripts/check_list.py LIST [--commander NAME] [--json]
    python3 scripts/decks.py DECK_ID --export decklist | python3 scripts/check_list.py -

LIST is a decklist file, or - to read the list from stdin.
"""
import argparse
import collections
import re
import sys

from _common import BASICS, emit_json, read_list

from mtgtracker import scryfall

# Heuristic slot detectors over lowercased oracle text.
RAMP = (r"add \{|add one mana|add .{0,20}mana|treasure token"
        r"|search your library for .{0,60}(land|plains|island|swamp|mountain|forest)"
        r"|put a land card from your hand onto the battlefield")
# Treasures an opponent gets, with their reminder text: cut before looking for RAMP.
THEIR_TREASURE = (r"(controller|owner|opponents?|that player|attacking player) (may )?creates? "
                  r"[^.(]*treasure tokens?[^.(]*\.?( \([^)]*\))?")
DRAW = r"draws? (a|two|three|x|that many|\w+) cards?|draw cards"
WIPE = (r"destroy all|exile all (attacking )?creatures|return all .{0,30}(creatures|nonland)"
        r"|each creature .{0,20}(destroy|exile)"
        # 3+ or a variable amount of damage to each (nonflying) creature, or to each player and each creature
        r"|(\b([3-9]|\d\d|x( plus \d)?|that much) damage|deals damage) to each ((opponent|player) and each )?"
        r"((?!of |opponent|player|planeswalker)[\w'-]+ ){0,3}creature\b"
        r"(?! (you control|blocking|it blocked))"
        # all creatures get -3/-3 or more, -X/-X or -1/-1 for each something, or everyone's but yours
        r"|(?<!target )creatures"
        r"( your opponents control| you don't control| (target|that|defending) (player|opponent) controls)?"
        r" get -[\dx]+/-([3-9x]|\d\d|\d (until end of turn )?for each)"
        r"|put all creatures ")
INTERACT = (r"(destroy|exile|return) (another )?target "
            r"(creature|nonland permanent|permanent|artifact|enchantment|attacking)(?! cards?\b)"
            r"|counter target"
            # into the library: shuffled in, or put on the top or bottom
            r"|(owner of [^.]{0,20}target [^.]{0,60}|target (?![^.]*\bcards?\b)[^.]{0,40}('s|\. its) owner)"
            r" (shuffles|puts) it (into|on)"
            r"|put target ((?!\bcards?\b|you control)[^.]){0,60} its owner's library")
DEFENSE = (r"hexproof|shroud|indestructible|protection from|can't attack you"
           r"|(?<!opponent controls )phases? out")
# "from your graveyard" is a cost (delve, escape, embalm), not hate.
GRAVE = r"exile .{0,30}(?<!your )graveyard|exile all graveyards|exile each opponent's graveyard"
TARGETS = {"lands": "35-38 (33-34 if low curve + 10 ramp)", "ramp": "10+", "card draw": "10+",
           "targeted interaction": "8-10", "board wipes": "2-4", "protection / defense": "2-4",
           "graveyard hate": "1-3", "no max hand size": "1-2 if the deck draws a lot",
           "creatures": "", "flying creatures": ""}
# The tag each functional slot becomes on the site (tags.py --from-check).
# Lands and creatures are card types, which the deck page already groups by.
SLOT_TAGS = {"ramp": "ramp", "card draw": "card advantage", "targeted interaction": "targeted disruption",
             "board wipes": "mass disruption", "protection / defense": "protection",
             "graveyard hate": "graveyard hate", "no max hand size": "no max hand size"}


def spell_land(c):
    """A spell you can play as a land instead (Kazuul's Fury // Kazuul's Cliffs)."""
    faces = [f.get("type_line") or "" for f in c.get("card_faces") or []]
    return c.get("layout") == "modal_dfc" and "Land" not in faces[0] and "Land" in faces[1]


def text(c):
    """Lowercased rules text of both faces. A spell-land's land face is left
    out: its mana ability doesn't make the spell ramp."""
    faces = [f.get("oracle_text") or "" for f in c.get("card_faces") or []]
    if spell_land(c):
        faces = faces[:1]
    return " ".join([c.get("oracle_text") or "", *faces]).lower()


def front(c):
    return (c.get("card_faces") or [c])[0]


def report(counts: collections.Counter, names: dict, commander: str | None) -> dict:
    """The check as data, with `counts` and `names` keyed by normalized name
    as read_list returns them: {commander, identity, cards, slots: {slot:
    {count, typical, cards}}, curve, nonland, average_mana_value,
    at_4_or_less, pips, basics, problems}. The lands slot also has
    `spell_lands`, the spells with a land on the back: not in its count, and
    in the slots and the curve as the spells they are."""
    keys = list(counts)
    cards = dict(zip(keys, scryfall.fetch_collection([{"name": names[k]} for k in keys]), strict=True))
    problems = [f"not found on Scryfall: {names[k]}" for k, c in cards.items() if c is None]
    total = sum(counts.values())
    if total != 100:
        problems.append(f"{total} cards, not 100")

    ckey = scryfall._normalize(commander.split(" // ")[0]) if commander else None
    cmd = cards.get(ckey) if ckey else None
    identity = set(cmd["color_identity"]) if cmd else None
    if not cmd:
        problems.append("no commander given or found (use a Commander section or --commander)")
    slots = collections.defaultdict(list)
    spell_lands = []
    curve, pips = collections.Counter(), collections.Counter()
    for k, c in cards.items():
        if c is None:
            continue
        q, n, t, tl = counts[k], c["name"], text(c), front(c).get("type_line", "")
        legal = (c.get("legalities") or {}).get("commander")
        if legal is not None and legal != "legal":
            problems.append(f"not Commander-legal: {n} ({legal})")
        if identity is not None and not set(c["color_identity"]) <= identity:
            problems.append(f"outside the commander's colors: {n} ({''.join(c['color_identity'])})")
        if q > 1 and n not in BASICS and "any number of cards named" not in t:
            problems.append(f"singleton: {q}x {n}")
        if "Land" in tl:
            slots["lands"] += [n] * q
            continue
        if spell_land(c):
            spell_lands.append(n)
        curve[min(int(c.get("cmc") or 0), 7)] += q
        for sym in re.findall(r"\{([WUBRG])\}", front(c).get("mana_cost") or ""):
            pips[sym] += q
        if "Creature" in tl:
            slots["creatures"].append(n)
            if "Flying" in (c.get("keywords") or []):
                slots["flying creatures"].append(n)
        if re.search(RAMP, re.sub(THEIR_TREASURE, "", t)):
            slots["ramp"].append(n)
        if re.search(DRAW, t):
            slots["card draw"].append(n)
        if re.search(WIPE, t):
            slots["board wipes"].append(n)
        if re.search(INTERACT, t):
            slots["targeted interaction"].append(n)
        if re.search(DEFENSE, t):
            slots["protection / defense"].append(n)
        if re.search(GRAVE, t):
            slots["graveyard hate"].append(n)
        if "no maximum hand size" in t:
            slots["no max hand size"].append(n)
    for c in cards.values():
        if c and "no maximum hand size" in text(c) and "Land" in front(c).get("type_line", ""):
            slots["no max hand size"].append(c["name"])

    nonland = sum(curve.values())
    return {
        "commander": cmd["name"] if cmd else None,
        "identity": "".join(sorted(identity)) if identity is not None else None,
        "cards": total,
        "slots": {slot: {"count": len(slots[slot]), "typical": goal,
                         "cards": [] if slot == "lands" else sorted(set(slots[slot])),
                         **({"spell_lands": sorted(spell_lands)} if slot == "lands" else {})}
                  for slot, goal in TARGETS.items()},
        "curve": {str(mv): q for mv, q in sorted(curve.items())},
        "nonland": nonland,
        "average_mana_value": round(sum(mv * q for mv, q in curve.items()) / nonland, 2) if nonland else 0,
        "at_4_or_less": sum(q for mv, q in curve.items() if mv <= 4),
        "pips": dict(pips),
        "basics": {b: counts[scryfall._normalize(b)] for b in sorted(BASICS)
                   if counts.get(scryfall._normalize(b))},
        "problems": problems,
    }


def render(data: dict) -> str:
    """report() as the text the scripts print."""
    out = []
    shown_identity = data["identity"] if data["commander"] else "?"
    out.append(f"commander: {data['commander'] or '?'}  identity: {shown_identity}  cards: {data['cards']}")
    for slot, info in data["slots"].items():
        typical = f"   (typical {info['typical']})" if info["typical"] else ""
        extra = info.get("spell_lands") or []
        plus = f" + {len(extra)} spell-land{'s' if len(extra) > 1 else ''}" if extra else ""
        out.append(f"\n{slot}: {info['count']}{plus}{typical}")
        if slot != "lands" or extra:
            out.append("  " + ", ".join(extra or info["cards"]))
    curve = {int(mv): q for mv, q in data["curve"].items()}
    out.append(f"\ncurve (7 = 7+): {curve}  average mana value {data['average_mana_value']:.2f}"
               f"  at 4 or less: {data['at_4_or_less']}/{data['nonland']}")
    out.append(f"colored pips: {data['pips']}  basics: {data['basics']}")
    problems = data["problems"]
    out.append("\n  ".join(["\nPROBLEMS:" if problems else "\nno rule problems", *problems]))
    out.append("\n(slot counts are heuristic from oracle text -- confirm borderline cards by hand)")
    return "\n".join(out)


def check(counts: collections.Counter, names: dict, commander: str | None) -> str:
    """The text report for a list (see report() for the data)."""
    return render(report(counts, names, commander))


def slot_tags(data: dict) -> dict[str, list[str]]:
    """card name -> the tags its slots stand for (SLOT_TAGS), from report()."""
    tags: dict[str, list[str]] = {}
    for slot, tag in SLOT_TAGS.items():
        for name in data["slots"][slot]["cards"]:
            tags.setdefault(name, []).append(tag)
    return {name: sorted(set(found)) for name, found in sorted(tags.items())}


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("list", help="a decklist file, or - for stdin")
    ap.add_argument("--commander")
    ap.add_argument("--json", action="store_true", help="the report as JSON")
    args = ap.parse_args(argv)
    counts, names, commander = read_list(args.list)
    data = report(counts, names, args.commander or commander)
    if args.json:
        emit_json(data)
    else:
        print(render(data))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except scryfall.RateLimited as exc:
        sys.exit(f"check_list: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
