"""Your decks on the site, one deck's summary and notes, and its text lists.

    python3 scripts/decks.py                        # your decks: id, name, commander, version, counts
    python3 scripts/decks.py --owner ID             # someone else's decks (what friends can see)
    python3 scripts/decks.py DECK_ID                # one deck: counts, queued changes, and its notes
    python3 scripts/decks.py DECK_ID --export decklist|shopping|borrow-<friend id>
    python3 scripts/decks.py DECK_ID --set-notes FILE|-   # replace the deck's notes (owner only)
    python3 scripts/decks.py ... --json             # any of the above as JSON

Notes are the deck's memory between chats: read them before working on a
deck, and rewrite them (keeping what still holds) when a decision changes.
Config: see _api.py.
"""
import argparse
import sys

import _api
from _common import emit_json


def _counts(c: dict) -> str:
    return f"{c['list']} on list: {c['here']} here, {c['away']} away, {c['wanted']} to get"


def list_decks(owner: int | None, as_json: bool = False) -> None:
    body = _api.get("/decks", **({"owner": owner} if owner is not None else {}))
    if as_json:
        emit_json(body)
        return
    if not body["decks"]:
        print("no decks")
    for d in body["decks"]:
        commander = f"  [{d['commander']}]" if d.get("commander") else ""
        print(f"{d['id']:>4}  {d['name']}{commander}  v{d['version']}  ({_counts(d['counts'])})")


def notes_of(deck_id: int) -> str | None:
    """The deck's notes, or None when they aren't yours to read."""
    try:
        return _api.get(f"/decks/{deck_id}/notes")["notes"]
    except _api.ApiError as exc:
        if exc.status != 403:
            raise
        return None


def summary(deck: dict, notes: str | None) -> dict:
    """One deck without its card rows: what `decks.py ID --json` prints."""
    return {
        "id": deck["id"], "name": deck["name"], "owner_id": deck["owner_id"], "owner": deck.get("owner"),
        "format": deck.get("format"), "commander": deck.get("commander"), "version": deck["version"],
        "identity": deck.get("identity"), "counts": deck["counts"],
        "pending_changes": len(deck.get("pending_changes") or []),
        "tag_counts": tag_counts(deck), "notes": notes, "notes_private": notes is None,
        "value": deck.get("value"),  # cost basis and recorded prices; None on someone else's deck
    }


def tag_counts(deck: dict) -> dict[str, int]:
    """tag -> how many distinct cards on the list carry it."""
    seen: dict[str, set] = {}
    for entry in (*deck.get("cards", ()), *deck.get("wants", ())):
        for tag in entry.get("tags") or ():
            seen.setdefault(tag, set()).add(entry["name"])
    return {tag: len(names) for tag, names in sorted(seen.items())}


def show(deck_id: int, as_json: bool = False) -> None:
    deck = _api.get(f"/decks/{deck_id}")
    if as_json:
        emit_json(summary(deck, notes_of(deck_id)))
        return
    owner = f", {deck['owner']}'s" if deck.get("owner") else ""
    print(f"{deck['name']} (deck {deck_id}{owner}, v{deck['version']}, {deck.get('format') or 'no format'})")
    if deck.get("commander"):
        print(f"Commander: {deck['commander']}")
    print(_counts(deck["counts"]))
    pending = deck.get("pending_changes")
    if pending:
        print(f"{len(pending)} change(s) queued on the Modify page"
              " (apply_list.py waits until they're applied)")
    tags = tag_counts(deck)
    if tags:
        print("Tags: " + ", ".join(f"{tag} {n}" for tag, n in tags.items()))
    notes = notes_of(deck_id)
    if notes is None:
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
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if args.deck_id is None:
        if args.export or args.set_notes:
            ap.error("--export and --set-notes need a DECK_ID")
        list_decks(args.owner, args.json)
    elif args.export:
        body = _api.get(f"/decks/{args.deck_id}/export/{args.export}")
        if args.json:
            emit_json(body)
        else:
            print(body["text"], end="")
    elif args.set_notes:
        if args.set_notes == "-":
            text = sys.stdin.read()
        else:
            with open(args.set_notes) as f:
                text = f.read()
        body = _api.put(f"/decks/{args.deck_id}/notes", {"notes": text})
        if args.json:
            emit_json(body)
        else:
            print(body["notice"])
    else:
        show(args.deck_id, args.json)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"decks: {exc}")
