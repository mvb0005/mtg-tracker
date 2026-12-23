"""Price the cards you own, by each copy's own printing and finish, and record it.

    python3 scripts/value.py DECK_ID                 # look: writes nothing
    python3 scripts/value.py DECK_ID --record        # record them on the site
    python3 scripts/value.py --collection --record
    python3 scripts/value.py DECK_ID --from FILE --source "Card Kingdom" --as-of 2026-12-22 --record

Without --from, prices are TCGplayer's market prices from Scryfall's daily file
(about 80 MB, downloaded at most once a day and shared with prices.py). A copy
with no printing chosen takes the cheapest paper printing in its finish, marked
"cheapest". A finish with no price stays without one.

--from reads a list the user pasted (- for stdin), one card a line:
    name[, set/number][, finish], price of one copy
A line must fit one printing and finish among the copies. If any line doesn't,
nothing is recorded unless --skip-unmatched is given.

One read of the site, whatever the number of cards; --record adds one dry run
and one bulk write. A price recorded from another source is kept unless
--replace-other-sources; an unchanged one is skipped unless --redate.
"""
import argparse
import contextlib
import re
import sqlite3
import sys
from datetime import date

import _api
import httpx
from _common import (
    FINISH_PRICES,
    cheapest_printing,
    emit_json,
    key,
    printing_cents,
    printings_db,
    read_text,
    scryfall_client,
)

from mtgtracker import scryfall
from mtgtracker.money import format_cents, parse_cents

SCRYFALL_SOURCE = "TCGplayer"
MAX_LOTS = 5000  # what one POST /lots/prices takes
_PRICE = re.compile(r"(?P<rest>.*?)\s*,\s*\$?(?P<price>(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?|\.\d{1,2})")
_PRINTING = re.compile(r"(?P<set>[a-z0-9]{2,6})/(?P<number>\S+)", re.IGNORECASE)


def owned_lots(deck_id: int | None) -> list[dict]:
    """The caller's own copies on a deck's list, or all they still have: one API call."""
    if deck_id is None:
        lots = [lot for lot in _api.get("/collection")["lots"] if not lot["disposed"]]
    else:
        lots = _api.get(f"/decks/{deck_id}")["cards"]
    return [lot for lot in lots if "price_cents" in lot]  # money is only on your own cards


def from_scryfall(lots: list[dict]) -> tuple[dict[int, dict], str | None]:
    """({lot id: {cents, basis, priced_as}}, when Scryfall made the file)."""
    found = {}
    with scryfall_client() as client, contextlib.closing(printings_db(client)) as db:
        for lot in lots:
            if lot["scryfall_id"]:
                cents = printing_cents(db, lot["scryfall_id"], lot["finish"])
                if cents is not None:
                    found[lot["lot_id"]] = {"cents": cents, "basis": "printing", "priced_as": None}
            elif row := cheapest_printing(db, lot["name"], lot["finish"]):
                found[lot["lot_id"]] = {
                    "cents": row["cents"], "basis": "cheapest",
                    "priced_as": {"set": row["set_code"], "collector_number": row["number"]}}
        return found, db.execute("SELECT updated_at FROM meta").fetchone()[0]


def parse_line(line: str) -> dict | None:
    """One pasted line, read from the right because card names have commas."""
    match = _PRICE.fullmatch(line.strip())
    if not match:
        return None
    parts = [p.strip() for p in match["rest"].split(",")]
    finish = set_code = number = None
    if len(parts) > 1 and parts[-1].lower() in FINISH_PRICES:
        finish = parts.pop().lower()
    if len(parts) > 1 and (printing := _PRINTING.fullmatch(parts[-1])):
        set_code, number = printing["set"].lower(), printing["number"].lower()
        parts.pop()
    # Everything before those is the name, exactly as written.
    name = re.match(r"\s*,\s*".join(re.escape(p) for p in parts), match["rest"])[0]
    if not key(name):
        return None
    return {"name": name, "set": set_code, "number": number, "finish": finish,
            "cents": parse_cents(match["price"].replace(",", ""))}


def _printing(lot: dict) -> str:
    if not lot["set"]:
        return "no printing chosen"
    return f"{lot['set'].upper()} #{lot['collector_number']}"


def _fits(line: dict, lots: list[dict]) -> tuple[list[dict], str | None]:
    """(the copies a line prices, None), or ([], why it can't be told)."""
    if not lots:
        return [], "no such card among these copies"
    if line["finish"]:
        same = [lot for lot in lots if lot["finish"] == line["finish"]]
        if not same:
            return [], f"no {line['finish']} copy here, only {', '.join(sorted({x['finish'] for x in lots}))}"
        lots = same
    elif {lot["finish"] for lot in lots} != {"nonfoil"}:
        return [], f"say the finish: the copies are {', '.join(sorted({x['finish'] for x in lots}))}"
    kinds = sorted({_printing(lot) for lot in lots})
    if line["set"]:
        lots = [lot for lot in lots if ((lot["set"] or "").lower(), (lot["collector_number"] or "").lower())
                == (line["set"], line["number"])]
        return (lots, None) if lots else ([], f"not that printing: the copies are {', '.join(kinds)}")
    if len(kinds) > 1:
        return [], f"say the set/number: the copies are {', '.join(kinds)}"
    return lots, None


def from_list(lots: list[dict], text: str) -> tuple[dict[int, dict], list[dict]]:
    """({lot id: {cents, basis, priced_as}}, [{line, reason}] that match nothing for certain)."""
    by_name: dict[str, list[dict]] = {}
    for lot in lots:
        by_name.setdefault(key(lot["name"]), []).append(lot)
    claims: dict[int, list[tuple[str, int]]] = {}  # every line that prices a lot
    unmatched = []
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw or raw.startswith(("#", "//")):
            continue
        line = parse_line(raw)
        if line is None:
            unmatched.append(
                {"line": raw, "reason": "couldn't read it as name[, set/number][, finish], price"})
            continue
        fits, reason = _fits(line, by_name.get(key(line["name"]), []))
        if reason:
            unmatched.append({"line": raw, "reason": reason})
        for lot in fits:
            claims.setdefault(lot["lot_id"], []).append((raw, line["cents"]))
    found, clashing = {}, {}
    for lot_id, lines in claims.items():
        if len({cents for _, cents in lines}) > 1:
            clashing.update(dict.fromkeys(raw for raw, _ in lines))
        else:
            found[lot_id] = {"cents": lines[0][1], "basis": "list", "priced_as": None}
    unmatched += [{"line": raw, "reason": "several lines give the same copy different prices"}
                  for raw in clashing]
    return found, unmatched


def plan(lots: list[dict], found: dict[int, dict], source: str, as_of: str, *,
         replace_other_sources: bool = False, redate: bool = False) -> list[dict]:
    """One row per lot, with what --record would do: `record`, or why not
    (`no_price`, `other_source`, `unchanged`)."""
    out = []
    for lot in lots:
        new = found.get(lot["lot_id"])
        same_source = (lot["price_source"] or "").casefold() == source.casefold()
        if new is None:
            action = "no_price"
        elif lot["price_cents"] is not None and not same_source and not replace_other_sources:
            action = "other_source"
        elif (same_source and lot["price_cents"] == new["cents"]
              and not (redate and lot["price_as_of"] != as_of)):
            action = "unchanged"
        else:
            action = "record"
        out.append({
            **{k: lot[k] for k in ("lot_id", "name", "scryfall_id", "set", "collector_number", "finish",
                                   "cost_cents", "price_cents", "price_as_of", "price_source")},
            "new_cents": new and new["cents"], "basis": new and new["basis"],
            "priced_as": new and new["priced_as"], "action": action})
    return out


def record(rows: list[dict], source: str, as_of: str) -> str:
    """Post the `record` rows: a dry run of everything, then for real."""
    updates = [{"lot_id": r["lot_id"], "price_cents": r["new_cents"]}
               for r in rows if r["action"] == "record"]
    if not updates:
        return "Nothing to record."
    bodies = [{"source": source, "as_of": as_of, "updates": updates[i:i + MAX_LOTS]}
              for i in range(0, len(updates), MAX_LOTS)]
    for body in bodies:
        _api.post("/lots/prices", body, params={"dry_run": 1})
    return " ".join(_api.post("/lots/prices", body)["notice"] for body in bodies)


NOTES = {"record": "", "no_price": "NO PRICE",
         "other_source": "kept: other source", "unchanged": "unchanged"}


def render(data: dict) -> str:
    """A line per kind of copy: identical ones share it."""
    groups: dict[tuple, list[dict]] = {}
    for r in data["lots"]:
        priced_as = r["priced_as"] and _printing(r["priced_as"])
        kind = (r["name"], _printing(r), r["finish"], r["cost_cents"], r["price_cents"], r["price_as_of"],
                r["price_source"], r["new_cents"], priced_as, r["action"])
        groups.setdefault(kind, []).append(r)
    out = [f"{'lot':>9} {'card':32} {'printing':18} {'finish':7} {'cost':>9} {'new':>9}  recorded now"]
    for kind, rows in groups.items():
        name, printing, finish, cost, old, day, where, new, priced_as, action = kind
        lot = f"{rows[0]['lot_id']}" + (f" x{len(rows)}" if len(rows) > 1 else "")
        was = f"{format_cents(old)} {where} {day}" if old is not None else "-"
        notes = [n for n in (priced_as and f"cheapest: {priced_as}", NOTES[action]) if n]
        out.append(f"{lot:>9} {name[:32]:32} {printing[:18]:18} {finish:7}"
                   f" {'-' if cost is None else format_cents(cost):>9}"
                   f" {'-' if new is None else format_cents(new):>9}  {was}"
                   + (f"  [{'; '.join(notes)}]" if notes else ""))
    count = {a: sum(r["action"] == a for r in data["lots"]) for a in NOTES}
    total = sum(r["new_cents"] or 0 for r in data["lots"])
    out.append(f"\n{len(data['lots'])} cards, {format_cents(total)} at {data['source']} prices as of"
               f" {data['as_of']}: {count['record']} to record, {count['unchanged']} unchanged,"
               f" {count['other_source']} kept from another source, {count['no_price']} with no price")
    if data["prices_updated_at"]:
        out.append(f"Scryfall's file is from {data['prices_updated_at']}")
    for item in data["unmatched"]:
        out.append(f"NOT MATCHED: {item['line']}  ({item['reason']})")
    return "\n".join(out)


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = ap.add_mutually_exclusive_group(required=True)
    what.add_argument("deck_id", type=int, nargs="?")
    what.add_argument("--collection", action="store_true", help="every card you own")
    ap.add_argument("--from", dest="file", metavar="FILE", help="prices from a pasted list (- for stdin)")
    ap.add_argument("--source", help="where a --from list's prices were seen, e.g. \"Card Kingdom\"")
    ap.add_argument("--as-of", type=lambda s: date.fromisoformat(s).isoformat(), metavar="YYYY-MM-DD",
                    help="the day the prices were seen (default today; --from needs it)")
    ap.add_argument("--record", action="store_true", help="save them on the site; without it, only look")
    ap.add_argument("--skip-unmatched", action="store_true", help="record the rest of a --from list anyway")
    ap.add_argument("--replace-other-sources", action="store_true",
                    help="also replace prices recorded from another source")
    ap.add_argument("--redate", action="store_true", help="also record unchanged prices, with the new day")
    ap.add_argument("--json", action="store_true", help="the rows as JSON")
    args = ap.parse_args(argv)
    if args.file and not (args.source and args.as_of):
        ap.error("--from needs --source and --as-of: say where and when the prices were seen")
    if args.source and not args.file:
        ap.error(f"--source goes with --from; Scryfall's prices are always recorded as {SCRYFALL_SOURCE}")

    source, as_of = args.source or SCRYFALL_SOURCE, args.as_of or date.today().isoformat()
    text = read_text(args.file) if args.file else None
    lots = owned_lots(args.deck_id)
    if not lots:
        sys.exit("value: none of the cards here are yours, so there is nothing to price")
    unmatched, updated_at = [], None
    if args.file:
        found, unmatched = from_list(lots, text)
        lots = [lot for lot in lots if lot["lot_id"] in found]  # a list is about the cards it names
    else:
        try:
            found, updated_at = from_scryfall(lots)
        except scryfall.RateLimited:
            raise
        except (httpx.HTTPError, OSError, ValueError, sqlite3.Error) as exc:
            sys.exit(f"value: couldn't get Scryfall's daily prices ({type(exc).__name__}); nothing recorded")
    rows = plan(lots, found, source, as_of, replace_other_sources=args.replace_other_sources,
                redate=args.redate)
    blocked = args.record and unmatched and not args.skip_unmatched
    data = {"source": source, "as_of": as_of, "prices_updated_at": updated_at, "lots": rows,
            "unmatched": unmatched, "recorded": 0}
    notice = None
    if args.record and not blocked:
        notice = record(rows, source, as_of)
        data["recorded"] = sum(r["action"] == "record" for r in rows)
    if args.json:
        emit_json(data)
    else:
        print(render(data))
        if notice:
            print(notice)
        elif not args.record:
            print("Nothing recorded: add --record to save these.")
    if blocked:
        sys.exit("value: nothing recorded: fix the unmatched lines, or leave them out with --skip-unmatched")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"value: {exc}")
    except scryfall.RateLimited as exc:
        sys.exit(f"value: Scryfall asked us to slow down; try again in {exc.retry_after} seconds")
