"""How a deck's cards have played over all its finished games on the site: how
often each was seen, cast, or stuck in hand, next to the rest of its slot.

    python3 scripts/efficiency.py DECK_ID                 # the whole report
    python3 scripts/efficiency.py DECK_ID --slot ramp     # one slot, every card of it
    python3 scripts/efficiency.py DECK_ID --card "Name"   # one card, everything counted
    python3 scripts/efficiency.py DECK_ID --since-version N   # only games with that list or a later one
    python3 scripts/efficiency.py DECK_ID --no-replays    # skip the downloads: older games then say no more
                                                          # than what was cast and what it did
    python3 scripts/efficiency.py DECK_ID ... --json      # the same, as JSON

A singleton turns up in about one game in five, so most cards have been seen a
handful of times: read the slot lines first and single cards last. A flag
means "look at the replays" (replay.py), never "cut". Games against bots and
with people are separate reports. Games that were ended or abandoned have no
result and don't count.

Slots are the deck's tags (tags.py), or check_list.py's guess when it has none.
Newer games record hands, draws and mana themselves. For an older one the first
run downloads the replay; what it says about your hand is kept in
.scryfall_cache/efficiency/, and draws, tokens, drains and mana stay unknown.
The report says how many games of each kind it has. It only reads.
"""
import argparse
import json
import os
import re
import sys

import _api
import check_list
import replay
from _common import emit_json, key, parse_list

from mtgtracker import efficiency as counting
from mtgtracker import scryfall

CACHE_FORMAT = 1  # raise it when hand_facts or what replay.py says of a hand changes
TITLES = {"vs_bots": "against bots", "with_humans": "with other people",
          "unknown": "against opponents an old game doesn't say were bots or people"}
FLAGS = {"stuck": "stuck in hand", "too_early": "in the opening hand, not cast in time",
         "seldom_cast": "cast when seen"}


# --- what the replays add -------------------------------------------------------

def hand_facts(r: dict, people: int) -> dict:
    """A game's `hand` facts (mtgtracker/efficiency.py) from replay.report(), one entry per card name, and
    how many people sat at the table."""
    stays = [{"key": key(s["card"]), "land": s["land"], "mana_value": s["mana_value"],
              "lands_needed": s["lands_needed"], "opening": s["opening_hand"],
              "seen_turn": s["drawn_your_turn"], "playable": s["your_turns_playable"],
              "playable_since": s["playable_since_your_turn"],
              "left": s["left"], "left_turn": s["left_your_turn"]} for s in r["hand"]]
    cards = counting.hand_cards(stays, {key(name) for name in r["cards_in_play"]})
    return {"people": people, "lands_in_hand": r["lands_in_hand"], "cards": cards}


def _cached(game: dict) -> dict:
    """The game's hand facts, from the cache or its replay. In a subdirectory: cached_cards() reads every
    CACHE_DIR/*.json as cards."""
    if not re.fullmatch(r"[0-9a-f]{16}", game["id"]):
        raise ValueError("not a match id")
    seat = "own" if game["seat"] is None else game["seat"]
    path = scryfall.CACHE_DIR / "efficiency" / f"{game['id']}-{seat}-v{CACHE_FORMAT}.json"
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        pass
    asked = "" if game["seat"] is None else f"?seat={game['seat']}"
    lines = replay.read(_api.download(f"/games/{game['id']}/replay{asked}"))
    people = sum(s.get("kind") == "human" for s in lines[0].get("seats") or [])
    facts = hand_facts(replay.report(lines), people)
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_suffix(f".{os.getpid()}.part")
    part.write_text(json.dumps(facts), encoding="utf-8")
    os.replace(part, path)
    return facts


def needs_replay(game: dict) -> bool:
    """Whether the site couldn't say what was in hand: an older game, or a card it has no data on."""
    hand = game["hand"]
    return hand is None or any(c["in_hand"] and c["land"] is None for c in hand["cards"].values())


def add_replays(games: list[dict]) -> list[str]:
    """Fill the `hand` of each game that needs it from its replay, and say who an old game was against. The
    ids of the games whose replay couldn't be read."""
    failed = []
    for game in games:
        if not game["replay"] or not needs_replay(game):
            continue
        try:
            facts = _cached(game)
        except (_api.ApiError, SystemExit, ValueError, KeyError, TypeError, IndexError) as exc:
            if isinstance(exc, _api.ApiError) and exc.status in (0, 401, 403, 429):
                raise  # the site or the token, not this replay
            failed.append(game["id"])
            continue
        game["hand"] = {k: facts[k] for k in ("lands_in_hand", "cards")}
        if game["group"] == "unknown" and facts["people"]:
            game["group"] = "with_humans" if facts["people"] > 1 else "vs_bots"
    return failed


def fill_info(games: list[dict], card_info: dict[str, dict]) -> None:
    """Mana value and whether it's a land, from the replays, for a card the site has no data on."""
    for game in games:
        for name, seen in (game["hand"] or {"cards": {}})["cards"].items():
            card = card_info.get(name)
            if card and card["land"] is None and seen["land"] is not None:
                card |= {"land": seen["land"], "mana_value": 0 if seen["land"] else seen["mana_value"]}


def guess_slots(deck_id: int, card_info: dict[str, dict]) -> bool:
    """Give an untagged deck's cards check_list.py's slots. False when Scryfall can't be asked."""
    text = _api.get(f"/decks/{deck_id}/export/decklist")["text"]
    counts, names, commander = parse_list(text)
    for name, card in card_info.items():  # cards that were cut played in the slot too
        if name not in names:
            counts[name], names[name] = 1, card["name"]
    try:
        found = check_list.slot_tags(check_list.report(counts, names, commander))
    except scryfall.httpx.HTTPError as exc:
        print(f"efficiency: no slots, Scryfall didn't answer ({type(exc).__name__})", file=sys.stderr)
        return False
    for name, tags in found.items():
        if key(name) in card_info:
            card_info[key(name)]["tags"] = tags
    return True


def gather(deck_id: int, *, since_version: int | None = None, replays: bool = True) -> dict:
    """The site's answer with the replays counted in: what `--json` prints."""
    since = {} if since_version is None else {"since_version": since_version}
    body = _api.get(f"/decks/{deck_id}/efficiency", games=1, **since)
    info, games, commander = body.pop("card_info"), body.pop("game_facts"), body.pop("commander_key")
    body["replays_unreadable"] = add_replays(games) if replays else []
    fill_info(games, info)
    if games and body["slot_source"] is None and guess_slots(deck_id, info):
        body["slot_source"] = "check_list"
    return body | counting.report(games, info, commander)


def only(body: dict, slot: str | None, card: str | None) -> dict:
    """The report with one slot's cards, or one card."""
    for group in counting.GROUPS:
        if not body[group]:
            continue
        rows, slots = body[group]["cards"], body[group]["slots"]
        if slot:
            slots = [s for s in slots if s["tag"] == slot]
            rows = [c for c in rows if not c["land"] and slot in (c["tags"] or [counting.UNTAGGED])]
        if card:
            rows = [c for c in rows if key(c["name"]) == key(card)]
            slots = [s for s in slots if any(s["tag"] in c["tags"] for c in rows)]
        body[group] = {**body[group], "cards": rows, "slots": slots}
    return body


# --- the text -----------------------------------------------------------------

def _of(rate: dict | None) -> str:
    if rate is None:
        return "not recorded"
    interval = f" ({rate['ci95'][0]}-{rate['ci95'][1]}%)" if rate["ci95"] else ""
    return f"{rate['k']} of {rate['n']}{interval}"


def _left(left: dict[str, int]) -> str:
    return ", ".join(f"{how.replace('_', ' ')} {n}" for how, n in sorted(left.items()))


def _flag(card: dict, flag: dict) -> str:
    held = "; often held on purpose" if flag["maybe_held"] else ""
    return (f"  {card['name']}: {FLAGS[flag['flag']]} {flag['k']} of {flag['n']}, the rest of {flag['tag']}"
            f" {flag['rest']['k']} of {flag['rest']['n']}{held}")


def _closest(cards: list[dict]) -> str | None:
    """The card on the list most often stuck next to its slot: where to look first, no more than that."""
    found = [(rest["shrunk"] - rest["k"] / rest["n"], c, rest) for c in cards if c["on_list"] and c["stuck"]
             for rest in c["stuck"]["rest_of_slot"] if rest["shrunk"] is not None]
    above, card, rest = max(found, key=lambda f: f[0], default=(0, None, None))
    if above <= 0:
        return None
    return (f"  closest: {card['name']}: stuck {card['stuck']['k']} of {card['stuck']['n']}, the rest of"
            f" {rest['tag']} {rest['k']} of {rest['n']}")


def _line(c: dict) -> str:
    if c["seen"] is None:
        said = f"listed {c['listed']}, played in {c['played_games']}"
    else:
        said = f"seen {c['seen']}, cast {c['cast']['k']}"
        if c["put_into_play"]:
            said += f", put into play {c['put_into_play']}"
        if c["stuck"] and c["stuck"]["k"]:
            said += f", stuck {c['stuck']['k']} of {c['stuck']['n']}"
    turn = c["first_played_own_turn_median"]
    return (f"  {c['name']}{'' if c['on_list'] else ' (cut)'}: {said}"
            + (f", own turn {turn}" if turn is not None else "")
            + (f"   [{c['confidence']}]" if c["seen"] is not None else ""))


def _card(c: dict) -> list[str]:
    """Everything counted for one card."""
    out = [f"{c['name']}" + (f" (mana value {c['mana_value']:g})" if c["mana_value"] is not None else "")
           + f": {', '.join(c['tags']) or 'no tags'}{'' if c['on_list'] else '; no longer on the list'}",
           f"  in the deck for {c['listed']} games (what was in hand is known for {c['hand_known']}),"
           f" played in {c['played_games']}"]
    if c["seen"] is not None:
        out.append(f"  seen in {c['seen']}; cast in {_of(c['cast'])} where it could be [{c['confidence']}]")
        if c["put_into_play"]:
            out.append(f"  put into play by something else in {c['put_into_play']}")
    late = f"in the opening hand, uncast {counting.GRACE} own turns after it could be"
    for name, label in (("stuck", f"stuck {counting.STUCK_TURNS}+ own turns with the lands for it"),
                        ("too_early", late)):
        if c[name] and c[name]["n"]:
            out.append(f"  {label}: {_of(c[name])}")
            out += [f"    the rest of {r['tag']}: {r['k']} of {r['n']}" for r in c[name]["rest_of_slot"]]
    if c["delay_own_turns_median"] is not None:
        out.append(f"  cast {c['delay_own_turns_median']} own turn(s) after it could be, in the median")
    if c["impact"]:
        done = {k: v for k, v in c["impact"].items() if v and k not in ("games", "cards_drawn")}
        done = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in done.items())
        out.append(f"  {c['casts']} casts in {c['impact']['games']} games with events; recorded:"
                   f" {done or 'nothing (static effects are not recorded)'}")
    out += _recorded(c["recorded"])
    if c["left"]:
        out.append(f"  left play: {_left(c['left'])}; own turns in play, median {c['turns_in_play_median']}")
    if c["win"]:
        seen, unseen = c["win"]["seen"], c["win"]["not_seen"]
        out.append(f"  won {seen['k']} of {seen['n']} when seen, {unseen['k']} of {unseen['n']} when not"
                   " (mostly luck at this size: not a reason to cut or keep it)")
    return out + [f"  LOOK AT THE REPLAYS:{_flag(c, f)[1:]}" for f in c["flags"]]


def _recorded(r: dict | None) -> list[str]:
    """What only the newer games say about a card, with how many of them there are."""
    if r is None:
        return []
    said = {"cards drawn": r["cards_drawn"], "cards put into your hand": r["cards_fetched"],
            "tokens made": r["tokens"], "life drained": r["drained"],
            "mana it made that was spent on spells": r["mana_made"], "spells countered": r["counters"]}
    out = [f"  in the {r['games']} game(s) that record it: "
           + (", ".join(f"{what} {n}" for what, n in said.items() if n) or "no cards drawn, tokens or drain")]
    if r["priced_casts"]:
        out.append(f"  mana paid {r['mana_paid']} over {r['priced_casts']} casts, {r['mana_printed']} by the"
                   " printed cost")
    if r["countered"] or r["fizzled"]:
        out.append(f"  of {r['casts']} casts, {r['countered']} countered, {r['fizzled']} left without a"
                   " target")
    if r["removed"]:
        worth = f", mana value {r['removed_mana_value']:g} in all" if r["removed_priced"] else ""
        out.append(f"  took opposing permanents off the battlefield: {_left(r['removed'])}{worth}")
    if r["aimed"]:
        unclear = f" ({r['unclear']} more died with no cause recorded)" if r["unclear"] else ""
        out.append(f"  aimed at an opponent's card {r['aimed']} times; it removed or countered one"
                   f" {r['answered']} times{unclear}")
    return out


def _commander(c: dict) -> str:
    turn, casts = c["first_cast_own_turn_median"], c["casts_per_game"]
    return (f"\nCOMMANDER {c['name']}: cast in {_of(c['cast_games'])} games"
            + (f", first on own turn {turn}" if turn is not None else "")
            + (f", {casts} casts a game" if casts is not None else "")
            + (f"; left play: {_left(c['left'])}" if c["left"] else ""))


def _group(title: str, g: dict, slot: str | None, card: str | None) -> list[str]:
    games, mana, nonland = g["games"], g["mana"], [c for c in g["cards"] if not c["land"]]
    head = (f"\n{games['counted']} FINISHED GAMES {title}: won {games['won']}, lost {games['lost']}"
            + (f", drew {games['drawn']}" if games["drawn"] else ""))
    if card:
        if g["commander"] and key(card) == key(g["commander"]["name"]):
            return [head, _commander(g["commander"]), *_recorded(g["commander"]["recorded"])]
        lines = [line for c in g["cards"] for line in _card(c)]
        return [head, *(lines or ["not in the deck in these games"])]
    out = [head]
    if games["own_turns_median"] is not None:
        out[0] += f". About {games['own_turns_median']} of your own turns a game"
    if games["full_events"]:
        out.append(f"{games['full_events']} of them record hands, draws and mana; {games['old_events']} are"
                   " from before that.")
    if games["log_only"]:
        out.append(f"{games['log_only']} of them are from before card events: no damage or kills.")
    if games["hand_known"]:
        chances = sum(c["hand_known"] for c in nonland)
        if chances and not slot:
            seen = sum(c["seen"] or 0 for c in nonland)
            out.append(f"What was in hand is known for {games['hand_known']} ({games['with_replay']} from the"
                       f" replay). A card was seen in {seen / chances:.0%} of the"
                       " games it was in the deck, so most lines below are anecdotes.")
    else:
        out.append("No replay was read and no game records hands, so nothing below says how often a card"
                   " was seen.")
    if not slot:
        if g["commander"]:
            out.append(_commander(g["commander"]))
        if mana["lands_played_by_turn_4"] is not None:
            out.append(f"MANA {mana['lands_played_by_turn_4']} lands played by own turn 4; 2 or fewer in"
                       f" {_of(mana['screwed'])}"
                       + (f"; 4+ lands in hand at the end of own turn 6 in {_of(mana['flooded'])}"
                          if mana["flooded"] and mana["flooded"]["n"] else ""))
        if spells := mana["spells"]:
            out.append(f"  {spells['mana_spent']} mana spent on spells over {spells['own_turns']} own turns"
                       f" with {spells['lands_in_play']} lands in play, counted once a turn;"
                       f" {spells['lands_no_spell_used']} of those lands paid for no spell (abilities aren't"
                       " recorded)")
        if games["hand_known"]:
            flagged = [_flag(c, f) for c in nonland for f in c["flags"]]
            out.append("\nLOOK AT THESE (a reason to open the replays, not a verdict)")
            out += flagged or [f"  none clearly worse than its slot in {counting.FLAG_SIGHTINGS}+ sightings"]
            if not flagged and (closest := _closest(nonland)):
                out.append(closest)
    for s in g["slots"]:
        rows = [c for c in nonland if s["tag"] in (c["tags"] or [counting.UNTAGGED])]
        turn = s["first_played_own_turn_median"]
        when = f", median own turn {turn}" if turn is not None else ""
        if s["sightings"] is None:
            out.append(f"\n{s['tag'].upper()}  {s['cards']} cards{when}")
        else:
            out.append(f"\n{s['tag'].upper()}  {s['sightings']} sightings: cast {_of(s['cast'])}{when},"
                       f" stuck {_of(s['stuck'])}; {s['seen_after_turn_6']} drawn after own turn 6")
        shown = [c for c in rows if slot or (c["seen"] or 0) >= counting.ENOUGH]
        out += [_line(c) for c in sorted(shown, key=lambda c: (-(c["seen"] or 0), c["name"]))]
    if games["hand_known"] and not slot:
        few = [c for c in nonland if (c["seen"] or 0) < counting.ENOUGH]
        never = [c["name"] for c in few if c["seen"] == 0 and c["on_list"]]
        out.append(f"\nNOT ENOUGH DATA (under {counting.ENOUGH} sightings): {len(few)} cards;"
                   " --slot TAG lists them")
        if never:
            out.append(f"  Never seen, which says nothing about the card: {', '.join(never)}")
    return out


def render(body: dict, slot: str | None = None, card: str | None = None) -> str:
    deck = body["deck"]
    since = f", games since v{body['since_version']}" if body["since_version"] is not None else ""
    out = [f"{deck['name']} (deck {deck['id']}, v{deck['version']}{since})"]
    if left_out := {k: n for k, n in body["excluded"].items() if n}:
        out.append("Not counted: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in left_out.items()))
    if body["replays_unreadable"]:
        out.append(f"{len(body['replays_unreadable'])} replay(s) couldn't be read")
    if body["slot_source"] == "check_list":
        out.append("The deck has no tags: slots are check_list.py's guess from the rules text.")
    groups = [g for g in counting.GROUPS if body[g]]
    if not groups:
        out.append("No finished game to count yet.")
    for g in groups:
        out += _group(TITLES[g], body[g], slot, card)
    return "\n".join(out)


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("deck_id", type=int)
    ap.add_argument("--slot", metavar="TAG", help='every card of one slot ("untagged" for the rest)')
    ap.add_argument("--card", metavar="NAME", help="everything counted for one card")
    ap.add_argument("--since-version", type=int, metavar="N", help="only games with that list or a later one")
    ap.add_argument("--no-replays", action="store_true", help="only what the site counts itself")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if args.slot and args.card:
        ap.error("give --slot or --card, not both")
    slot = args.slot.strip().casefold() if args.slot else None
    body = only(gather(args.deck_id, since_version=args.since_version, replays=not args.no_replays),
                slot, args.card)
    if args.json:
        emit_json(body)
    else:
        print(render(body, slot, args.card))


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"efficiency: {exc}")
