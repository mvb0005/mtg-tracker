"""Your decks on the site, one deck's summary and notes, and its text lists.

    python3 scripts/decks.py                        # your decks: id, name, commander, version, counts
    python3 scripts/decks.py --owner ID             # someone else's decks (what friends can see)
    python3 scripts/decks.py DECK_ID                # one deck: counts, queued changes, and its notes
    python3 scripts/decks.py DECK_ID --export decklist|shopping|borrow-<friend id>
    python3 scripts/decks.py DECK_ID --set-notes FILE|-   # replace the deck's notes (owner only)

Notes are the deck's memory between chats: read them before working on a
deck, and rewrite them (keeping what still holds) when a decision changes.
Config: see _api.py.
"""
import argparse
import sys

import _api


def _counts(c: dict) -> str:
    return f"{c['list']} on list: {c['here']} here, {c['away']} away, {c['wanted']} to get"


def list_decks(owner: int | None) -> None:
    body = _api.get("/decks", **({"owner": owner} if owner is not None else {}))
    if not body["decks"]:
        print("no decks")
    for d in body["decks"]:
        commander = f"  [{d['commander']}]" if d.get("commander") else ""
        print(f"{d['id']:>4}  {d['name']}{commander}  v{d['version']}  ({_counts(d['counts'])})")


def show(deck_id: int) -> None:
    deck = _api.get(f"/decks/{deck_id}")
    owner = f", {deck['owner']}'s" if deck.get("owner") else ""
    print(f"{deck['name']} (deck {deck_id}{owner}, v{deck['version']}, {deck.get('format') or 'no format'})")
    if deck.get("commander"):
        print(f"Commander: {deck['commander']}")
    print(_counts(deck["counts"]))
    pending = deck.get("pending_changes")
    if pending:
        print(f"{len(pending)} change(s) queued on the Modify page"
              " (apply_list.py waits until they're applied)")
    try:
        notes = _api.get(f"/decks/{deck_id}/notes")["notes"]
    except _api.ApiError as exc:
        if exc.status != 403:
            raise
        print("\n(notes are private to the deck's owner)")
        return
    empty = "(none yet: ask about budget, play style and borrowing, then write them)"
    print("\nNOTES\n" + (notes.strip() or empty))


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("deck_id", nargs="?", type=int)
    ap.add_argument("--owner", type=int, help="list this person's decks instead of yours")
    ap.add_argument("--export", metavar="KIND", help="decklist, shopping or borrow-<friend id>")
    ap.add_argument("--set-notes", metavar="FILE",
                    help="replace the notes with this file's text (- for stdin)")
    args = ap.parse_args(argv)
    if args.deck_id is None:
        if args.export or args.set_notes:
            ap.error("--export and --set-notes need a DECK_ID")
        list_decks(args.owner)
    elif args.export:
        print(_api.get(f"/decks/{args.deck_id}/export/{args.export}")["text"], end="")
    elif args.set_notes:
        if args.set_notes == "-":
            text = sys.stdin.read()
        else:
            with open(args.set_notes) as f:
                text = f.read()
        print(_api.put(f"/decks/{args.deck_id}/notes", {"notes": text})["notice"])
    else:
        show(args.deck_id)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"decks: {exc}")
