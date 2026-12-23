"""One report on a deck, for the start of any work on it: version and counts,
the notes, the commander's exact text, the fundamentals check, the tags, and
what is still to buy.

    python3 scripts/analyze.py DECK_ID [--json]

It only reads: the site (the deck, its notes, its decklist and shopping
exports) and Scryfall (card text, from the local cache first). It is the
same as running decks.py DECK_ID, cards.py COMMANDER, the decklist export
through check_list.py, and the shopping export, one after the other.
Prices are left out (the first prices.py run downloads about 80 MB): pipe
the shopping list into prices.py when you need them.
"""
import argparse
import sys

import _api
import cards
import check_list
import decks
from _common import emit_json, parse_list, read_names

from mtgtracker import scryfall
from mtgtracker.money import format_cents


def analyze(deck_id: int) -> dict:
    """{deck (decks.summary), commander_text, check (check_list.report),
    shopping: [{qty, name}], shopping_text}."""
    deck = _api.get(f"/decks/{deck_id}")
    info = decks.summary(deck, decks.notes_of(deck_id))
    commander_text = None
    if deck.get("commander"):
        card = scryfall.fetch_collection([{"name": deck["commander"]}])[0]
        commander_text = cards.describe(card) if card else None
    counts, names, commander = parse_list(_api.get(f"/decks/{deck_id}/export/decklist")["text"])
    shopping_text = _api.get(f"/decks/{deck_id}/export/shopping")["text"]
    return {
        "deck": info, "commander_text": commander_text,
        "check": check_list.report(counts, names, commander or deck.get("commander")),
        "shopping": [{"qty": qty, "name": name} for qty, name in read_names(shopping_text.splitlines())],
        "shopping_text": shopping_text,
    }


def value_line(v: dict) -> str:
    """The owner's cost basis and the prices they recorded, over their cards on the list."""
    text = f"Cost basis {format_cents(v['cost_cents'])} on {v['with_cost']} of {v['copies']} owned cards"
    if not v["with_price"]:
        return text + "; no prices recorded"
    days = sorted({v["price_as_of_oldest"], v["price_as_of_newest"]})
    text += (f"; recorded price {format_cents(v['price_cents'])} on {v['with_price']}"
             f" ({', '.join(v['price_sources'])}, as of {' to '.join(days)}")
    text += f", {v['old_prices']} old)" if v["old_prices"] else ")"
    if v["gain_copies"]:
        text += f"; gain/loss {format_cents(v['gain_cents'])} on the {v['gain_copies']} with both"
    return text


def render(data: dict) -> str:
    deck, counts = data["deck"], data["deck"]["counts"]
    owner = f", {deck['owner']}'s" if deck.get("owner") else ""
    kind = deck.get("format") or "no format"
    out = [f"{deck['name']} (deck {deck['id']}{owner}, v{deck['version']}, {kind})",
           f"{counts['list']} on list: {counts['here']} here, {counts['away']} away,"
           f" {counts['wanted']} to get"]
    if deck["pending_changes"]:
        out.append(f"{deck['pending_changes']} change(s) queued on the Modify page"
                   " (apply_list.py waits until they're applied)")
    if deck["tag_counts"]:
        out.append("Tags: " + ", ".join(f"{tag} {n}" for tag, n in deck["tag_counts"].items()))
    else:
        out.append("Tags: none yet (tags.py DECK_ID --from-check --plan shows a first pass)")
    if deck.get("value"):
        out.append(value_line(deck["value"]))
    if deck["notes_private"]:
        notes = "(notes are private to the deck's owner)"
    else:
        notes = (deck["notes"].strip()
                 or "(none yet: ask about budget, play style and borrowing, then write them)")
    out += ["", "NOTES", notes, "", "COMMANDER",
            data["commander_text"] or "(no commander set, or Scryfall doesn't know it)",
            "", "CHECK", check_list.render(data["check"]), "", "STILL TO BUY"]
    if data["shopping"]:
        out.append(data["shopping_text"].rstrip("\n"))
        out.append(f"({sum(item['qty'] for item in data['shopping'])} cards; price them with prices.py)")
    else:
        out.append("(nothing: every card is owned or a friend has it)")
    return "\n".join(out)


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("deck_id", type=int)
    ap.add_argument("--json", action="store_true", help="the report as JSON")
    args = ap.parse_args(argv)
    data = analyze(args.deck_id)
    if args.json:
        emit_json(data)
    else:
        print(render(data))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"analyze: {exc}")
    except scryfall.RateLimited as exc:
        sys.exit(f"analyze: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
