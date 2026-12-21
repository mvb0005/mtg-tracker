"""Search Scryfall for cards (paced to its rate limits), one line per card.

    python3 scripts/search.py 'id<=wu legal:commander game:paper o:"until your next turn"'
    python3 scripts/search.py QUERY [--limit 60] [--order edhrec|usd|cmc|name] [--max-usd 5] [--full] [--json]

QUERY is Scryfall syntax (https://scryfall.com/docs/syntax). Each line shows
name, cost, type, one printing's USD price and the rules text, cut short unless
--full. --order edhrec (the default) puts popular cards first. Check a card's
cheapest printing with prices.py and its exact text with cards.py.
"""
import argparse
import sys

from _common import emit_json, scryfall_client

from mtgtracker import scryfall

SEARCH = "https://api.scryfall.com/cards/search"


def _text(card: dict) -> str:
    if card.get("oracle_text") is not None:
        return card["oracle_text"]
    return " // ".join(face.get("oracle_text", "") for face in card.get("card_faces") or [])


def _cost(card: dict) -> str:
    if card.get("mana_cost"):
        return card["mana_cost"]
    return " // ".join(face.get("mana_cost", "") for face in card.get("card_faces") or [])


def search(client, query: str, order: str, limit: int) -> tuple[list[dict], int]:
    """Up to `limit` cards and Scryfall's total, following pages (each paced)."""
    cards, total = [], 0
    url, params = SEARCH, {"q": query, "order": order}
    while url and len(cards) < limit:
        resp = scryfall._send(client, "GET", url, params=params)
        if resp.status_code == 404:  # no cards match
            break
        if resp.status_code == 400:
            detail = resp.json().get("details", "bad query")
            raise SystemExit(f"search: Scryfall didn't understand the query: {detail}")
        resp.raise_for_status()
        body = resp.json()
        total = body.get("total_cards", 0)
        cards += body.get("data", [])
        url, params = (body.get("next_page") if body.get("has_more") else None), None
    return cards[:limit], total


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("query")
    ap.add_argument("--limit", type=int, default=60)
    ap.add_argument("--order", default="edhrec")
    ap.add_argument("--max-usd", type=float, help="leave out cards whose listed price is higher")
    ap.add_argument("--full", action="store_true", help="the whole rules text")
    ap.add_argument("--json", action="store_true", help="the cards as JSON, with the whole rules text")
    args = ap.parse_args(argv)
    query = args.query + (f" usd<={args.max_usd:g}" if args.max_usd is not None else "")
    with scryfall_client() as client:
        cards, total = search(client, query, args.order, args.limit)
    if args.json:
        emit_json({"query": query, "total": max(total, len(cards)), "cards": [
            {"name": card["name"], "mana_cost": _cost(card), "type_line": card.get("type_line", ""),
             "mana_value": card.get("cmc"), "color_identity": card.get("color_identity") or [],
             "usd": (card.get("prices") or {}).get("usd"), "oracle_text": _text(card)}
            for card in cards]})
        return
    for card in cards:
        usd = (card.get("prices") or {}).get("usd")
        text = " / ".join(_text(card).splitlines())
        if not args.full and len(text) > 220:
            text = text[:217] + "..."
        price = f"${usd}" if usd else "no price"
        print(f"- {card['name']} [{_cost(card)}] {card.get('type_line', '')} | {price} | {text}")
    shown = f"{len(cards)} of {total}" if total > len(cards) else str(len(cards))
    print(f"\n{shown} cards")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except scryfall.RateLimited as exc:
        sys.exit(f"search: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
