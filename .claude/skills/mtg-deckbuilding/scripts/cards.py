"""The exact oracle text of cards, from Scryfall (the local cache first).

    python3 scripts/cards.py NAME... | -
    python3 scripts/cards.py --set SET --number N     # one printing (use this for double-faced cards)

Prints each card's cost, type, both faces' rules text, power/toughness or
loyalty, color identity, Commander legality and Game Changer status. Read
this instead of trusting memory: cards get errata, and similar names differ.
"""
import argparse
import sys

from _common import read_names

from mtgtracker import scryfall


def _face_lines(face: dict) -> list[str]:
    head = f"{face['name']}  {face.get('mana_cost') or ''}".rstrip()
    lines = [head, f"  {face.get('type_line', '')}"]
    for text_line in (face.get("oracle_text") or "").splitlines():
        lines.append(f"  {text_line}")
    if face.get("power") is not None:
        lines.append(f"  {face['power']}/{face['toughness']}")
    if face.get("loyalty") is not None:
        lines.append(f"  Loyalty {face['loyalty']}")
    return lines


def describe(card: dict) -> str:
    faces = card.get("card_faces") if card.get("card_faces") and not card.get("oracle_text") else [card]
    lines = []
    for i, face in enumerate(faces):
        if i:
            lines.append("  //")
        lines += _face_lines(face)
    identity = "".join(card.get("color_identity") or []) or "colorless"
    legal = (card.get("legalities") or {}).get("commander", "unknown")
    extra = ", Game Changer" if card.get("game_changer") else ""
    lines.append(f"  identity {identity}; commander: {legal}{extra}")
    return "\n".join(lines)


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("names", nargs="*")
    ap.add_argument("--set", dest="set_code")
    ap.add_argument("--number")
    args = ap.parse_args(argv)
    if args.set_code or args.number:
        if not (args.set_code and args.number):
            ap.error("--set and --number go together")
        idents = [{"set": args.set_code.lower(), "collector_number": args.number}]
        wanted = [f"{args.set_code} {args.number}"]
    else:
        if not args.names:
            ap.error("give card names (or - to read them from stdin)")
        wanted = [name for _, name in read_names(args.names)]
        idents = [{"name": name} for name in wanted]
    missing = []
    for name, card in zip(wanted, scryfall.fetch_collection(idents), strict=True):
        if card is None:
            missing.append(name)
        else:
            print(describe(card) + "\n")
    if missing:
        sys.exit("not found on Scryfall: " + ", ".join(missing))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except scryfall.RateLimited as exc:
        sys.exit(f"cards: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
