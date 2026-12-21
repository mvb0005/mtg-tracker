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
DRAW = r"draws? (a|two|three|x|that many|\w+) cards?|draw cards"
WIPE = (r"destroy all|exile all (attacking )?creatures|return all .{0,30}(creatures|nonland)"
        r"|each creature .{0,20}(destroy|exile)")
INTERACT = (r"(destroy|exile|return) (another )?target "
            r"(creature|nonland permanent|permanent|artifact|enchantment|attacking)|counter target")
DEFENSE = r"hexproof|shroud|indestructible|protection from|phase out|can't attack you"
GRAVE = r"exile .{0,30}graveyard|exile all graveyards|exile each opponent's graveyard"
TARGETS = {"lands": "35-38 (33-34 if low curve + 10 ramp)", "ramp": "10+", "card draw": "10+",
           "targeted interaction": "8-10", "board wipes": "2-4", "protection / defense": "2-4",
           "graveyard hate": "1-3", "no max hand size": "1-2 if the deck draws a lot",
           "creatures": "", "flying creatures": ""}
# The tag each functional slot becomes on the site (tags.py --from-check).
# Lands and creatures are card types, which the deck page already groups by.
SLOT_TAGS = {"ramp": "ramp", "card draw": "card advantage", "targeted interaction": "targeted disruption",
             "board wipes": "mass disruption", "protection / defense": "protection",
             "graveyard hate": "graveyard hate", "no max hand size": "no max hand size"}


def text(c):
    faces = [f.get("oracle_text") or "" for f in c.get("card_faces") or []]
    return " ".join([c.get("oracle_text") or "", *faces]).lower()


def front(c):
    return (c.get("card_faces") or [c])[0]


def report(counts: collections.Counter, names: dict, commander: str | None) -> dict:
    """The check as data, with `counts` and `names` keyed by normalized name
    as read_list returns them: {commander, identity, cards, slots: {slot:
    {count, typical, cards}}, curve, nonland, average_mana_value,
    at_4_or_less, pips, basics, problems}."""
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
        curve[min(int(c.get("cmc") or 0), 7)] += q
        for sym in re.findall(r"\{([WUBRG])\}", front(c).get("mana_cost") or ""):
            pips[sym] += q
        if "Creature" in tl:
            slots["creatures"].append(n)
            if "Flying" in (c.get("keywords") or []):
                slots["flying creatures"].append(n)
        if re.search(RAMP, t):
            slots["ramp"].append(n)
        if re.search(DRAW, t):
            slots["card draw"].append(n)
        if re.search(WIPE, t):
            slots["board wipes"].append(n)
        elif re.search(INTERACT, t):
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
                         "cards": [] if slot == "lands" else sorted(set(slots[slot]))}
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
        out.append(f"\n{slot}: {info['count']}{typical}")
        if slot != "lands":
            out.append("  " + ", ".join(info["cards"]))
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
