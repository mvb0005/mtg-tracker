"""Tag a deck's cards by what they do in it (ramp, card advantage, ...), so the
deck page can group and filter by tag.

    python3 scripts/tags.py DECK_ID                       # the deck's tags and their cards
    python3 scripts/tags.py DECK_ID FILE.json [--plan]    # set tags from a file (- for stdin)
    python3 scripts/tags.py DECK_ID --from-check [--plan] # tag by check_list.py's slots
    python3 scripts/tags.py DECK_ID ... --json            # the same, as JSON

FILE.json is {"cards": [{"name": "Sol Ring", "tags": ["ramp"]}, ...]} or the
short form {"Sol Ring": ["ramp"], ...}. A card's tags are REPLACED by the ones
given ([] clears them); cards not named keep theirs. Tags are lowercase, at
most 32 characters, at most 8 per card, and belong to the card in this deck.

--from-check sets the tags check_list.py's heuristic slots stand for: ramp,
card advantage, targeted disruption, mass disruption, protection, graveyard
hate, no max hand size. It only changes those tags: a card's other tags stay,
and a card that left a slot loses that slot's tag. The slots are read from
rules text, so look at the plan and fix borderline cards with a file.

Every run shows the site's dry run first; --plan stops there. Setting tags
records no deck version and works while the Modify page has a queue.
"""
import argparse
import json
import sys

import _api
import check_list
from _common import emit_json, key, parse_list, read_text

from mtgtracker import scryfall


def current_tags(deck: dict) -> dict[str, list[str]]:
    """card name -> tags, for every card on the list (owned or wanted)."""
    tags: dict[str, list[str]] = {}
    for entry in (*deck["cards"], *deck["wants"]):
        tags.setdefault(entry["name"], entry.get("tags") or [])
    return tags


def by_tag(tags: dict[str, list[str]]) -> dict[str, list[str]]:
    """tag -> its cards, plus "untagged" last."""
    out: dict[str, list[str]] = {}
    for name, card_tags in sorted(tags.items()):
        for tag in card_tags:
            out.setdefault(tag, []).append(name)
    out = dict(sorted(out.items()))
    out["untagged"] = sorted(name for name, card_tags in tags.items() if not card_tags)
    return out


def load(path: str) -> list[dict]:
    data = json.loads(read_text(path))
    if isinstance(data, dict) and isinstance(data.get("cards"), list):
        return [{"name": c["name"], "tags": list(c["tags"])} for c in data["cards"]]
    if isinstance(data, dict):
        return [{"name": name, "tags": list(tags)} for name, tags in data.items()]
    raise SystemExit('tags: expected {"cards": [{"name", "tags"}]} or {"Card name": ["tag"]}')


def from_check(deck_id: int, deck: dict) -> list[dict]:
    """The changes that make each card's slot tags match check_list's slots,
    leaving its other tags alone. Only cards whose tags would change."""
    text = _api.get(f"/decks/{deck_id}/export/decklist")["text"]
    counts, names, commander = parse_list(text)
    found = check_list.slot_tags(check_list.report(counts, names, commander))
    wanted = {key(name): tags for name, tags in found.items()}
    slot_tags = set(check_list.SLOT_TAGS.values())
    changes = []
    for name, have in sorted(current_tags(deck).items()):
        keep = [tag for tag in have if tag not in slot_tags]
        new = sorted({*keep, *wanted.get(key(name), [])})
        if new != sorted(have):
            changes.append({"name": name, "tags": new})
    return changes


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("deck_id", type=int)
    ap.add_argument("file", nargs="?", help="tags to set, as JSON (- for stdin)")
    ap.add_argument("--from-check", action="store_true", help="tag by check_list.py's slots")
    ap.add_argument("--plan", action="store_true", help="stop after the dry run")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if args.file and args.from_check:
        ap.error("give a FILE or --from-check, not both")
    deck = _api.get(f"/decks/{args.deck_id}")
    if not args.file and not args.from_check:
        if args.plan:
            ap.error("--plan goes with a FILE or --from-check")
        tags = by_tag(current_tags(deck))
        if args.json:
            emit_json({"deck_id": args.deck_id, "tags": tags})
            return
        for tag, names in tags.items():
            print(f"{tag} ({len(names)}): {', '.join(names)}")
        return

    cards = from_check(args.deck_id, deck) if args.from_check else load(args.file)
    if not cards:
        if args.json:
            emit_json({"deck_id": args.deck_id, "updated": [], "notice": "Nothing to change."})
        else:
            print("nothing to change: the tags already match")
        return
    path, body = f"/decks/{args.deck_id}/tags", {"cards": cards}
    dry = _api.post(path, body, params={"dry_run": 1})
    if args.json and args.plan:
        emit_json(dry)
        return
    if not args.json:
        for card in dry["updated"]:
            print(f"  {card['name']}: {', '.join(card['tags']) or '(no tags)'}")
        print(f"dry run: {dry['notice']}")
    if args.plan:
        return
    done = _api.post(path, body)
    if args.json:
        emit_json(done)
        return
    print(f"applied: {done['notice']}")
    print("now: " + ", ".join(f"{tag} {n}" for tag, n in done["tag_counts"].items()))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"tags: {exc}")
    except scryfall.RateLimited as exc:
        sys.exit(f"tags: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
