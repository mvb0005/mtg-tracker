"""Cheapest paper USD printing for each card, the total, and anything over a cap.

    python3 scripts/prices.py [--cap 5] [--json] NAME...
    python3 scripts/decks.py DECK_ID --export shopping | python3 scripts/prices.py --cap 5 -

The first run downloads Scryfall's daily card data (about 80 MB, at most once a
day) into scripts/.scryfall_cache/bulk/, so pricing 100 cards needs no API calls.
"""
import argparse
import sys

from _common import BASICS, cheapest_usd, emit_json, read_names, scryfall_client

from mtgtracker import scryfall


def price(names: list[tuple[int, str]], cap: float | None = None) -> dict:
    """{cards: [{name, qty, usd, over_cap}] (dearest first), count, total_usd,
    unknown: [names with no price]} for (qty, name) pairs."""
    rows, total, unknown = [], 0.0, []
    with scryfall_client() as client:
        for qty, name in names:
            usd = 0.10 if name in BASICS else cheapest_usd(client, name)
            if usd is None:
                unknown.append(name)
                continue
            rows.append((usd, qty, name))
            total += usd * qty
    return {
        "cards": [{"name": name, "qty": qty, "usd": usd, "over_cap": cap is not None and usd > cap}
                  for usd, qty, name in sorted(rows, reverse=True)],
        "count": sum(qty for _, qty, _ in rows), "total_usd": round(total, 2), "cap": cap,
        "unknown": unknown,
    }


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--cap", type=float)
    ap.add_argument("--json", action="store_true", help="the prices as JSON")
    ap.add_argument("names", nargs="+", help="card names, or - to read them from stdin")
    args = ap.parse_args(argv)
    data = price(read_names(args.names), args.cap)
    if args.json:
        emit_json(data)
        return
    for card in data["cards"]:
        flag = "  OVER CAP" if card["over_cap"] else ""
        print(f"{card['qty']:>2} {card['name']:40} ${card['usd']:7.2f}{flag}")
    print(f"\n{data['count']} cards, about ${data['total_usd']:.2f} at the cheapest printings")
    if data["unknown"]:
        print("no price found (rate-limited or misspelled?):", ", ".join(data["unknown"]))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except scryfall.RateLimited as exc:
        sys.exit(f"prices: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
