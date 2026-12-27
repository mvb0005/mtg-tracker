"""How a deck's cards have played, from per-game facts: counts, rates with 95% intervals, and a few flags.
Never one score per card, and never a verdict from win rates.

Pure and stdlib-only: the site builds the facts from its stored games (play/efficiency.py) and calls
`report`; the deckbuilding skill ships this file, adds what the replays know (`hand`) and calls it again.

One game's facts:
    group             "vs_bots", "with_humans" or "unknown" (an old game that doesn't say)
    source            "events", or "log" for a game from before card events: no casts, no impact
    won               True, False, or None for a draw
    own_turns, lands_played (total by the end of each own turn), mulligans: None when the log is no help
    listed            the keys of the cards in the deck that game
    cards             key -> played, first_turn (own turn), and from events casts, impact, stays
    hand              None without a replay, else what `replay.py` saw: {lands_in_hand (at the end of each own
                      turn), cards: {key: {in_hand, in_play, opening, lands_needed, seen_turn,
                      playable, unresolved, delay}}}

The unit is one card in one game. None means "not recorded", never zero.
"""

from __future__ import annotations

from statistics import median

GROUPS = ("vs_bots", "with_humans", "unknown")
UNTAGGED = "untagged"

ENOUGH, USABLE = 5, 15  # sightings: fewer than 5 is no rate at all, 5 to 14 a hint
STUCK_TURNS = 3  # own turns that ended with a card in hand and the lands to cast it
GRACE = 2  # own turns after its mana value for a card in the opening hand to be cast in time
PRIOR = 8  # how many sightings the rest of the slot is worth in `shrunk`
FLAG_SIGHTINGS = 8  # a flag's own sightings...
FLAG_REST = 15  # ...and the rest of its slot's, or one odd card would flag all the others
HELD = ("targeted disruption", "mass disruption", "protection", "graveyard hate")  # often held on purpose
IMPACT = ("damage_players", "damage_permanents", "kills", "own_creatures_lost", "life")


# --- the statistics ---------------------------------------------------------------

def wilson(k: int, n: int) -> tuple[float, float]:
    """The 95% Wilson interval of k out of n, as fractions."""
    if not n:
        return 0.0, 1.0
    z = 1.959964
    p, scale = k / n, 1 + z * z / n
    middle = (p + z * z / (2 * n)) / scale
    half = z * ((p * (1 - p) + z * z / (4 * n)) / n) ** 0.5 / scale
    return max(0.0, middle - half), min(1.0, middle + half)


def share(k: int, n: int) -> dict:
    """k of n, with its interval in percent once there are enough of them to say anything."""
    return {"k": k, "n": n, "ci95": [round(100 * x) for x in wilson(k, n)] if n >= ENOUGH else None}


def shrunk(k: int, n: int, rest_k: int, rest_n: int) -> float | None:
    """The card's rate pulled toward the rest of its slot's, which counts as PRIOR sightings."""
    if n < ENOUGH or not rest_n:
        return None
    return round((k + PRIOR * rest_k / rest_n) / (n + PRIOR), 2)


def gap(k1: int, n1: int, k2: int, n2: int) -> list[int] | None:
    """The 95% interval of rate 1 minus rate 2, in points (Newcombe's, from the two Wilson intervals)."""
    if min(n1, n2) < ENOUGH:
        return None
    p1, p2 = k1 / n1, k2 / n2
    (lo1, hi1), (lo2, hi2) = wilson(k1, n1), wilson(k2, n2)
    low = p1 - p2 - ((p1 - lo1) ** 2 + (hi2 - p2) ** 2) ** 0.5
    high = p1 - p2 + ((hi1 - p1) ** 2 + (p2 - lo2) ** 2) ** 0.5
    return [round(100 * low), round(100 * high)]


def confidence(n: int) -> str:
    """What n sightings that could have ended in a cast are worth."""
    return "not enough data" if n < ENOUGH else "hint" if n < USABLE else "usable"


def _median(values) -> float | None:
    values = [v for v in values if v is not None]
    if not values:
        return None
    m = median(values)
    return int(m) if m == int(m) else m


# --- the report -------------------------------------------------------------------

def report(games: list[dict], info: dict[str, dict], commander: str | None) -> dict:
    """{group: its report, or None when it has no games}. `info` is key -> {name, mana_value, land, tags,
    on_list}; `commander` a key. Games against bots and with people are never added together."""
    out = {}
    for group in GROUPS:
        mine = [g for g in games if g["group"] == group]
        out[group] = _group(mine, info, commander) if mine else None
    return out


def _group(games: list[dict], info: dict[str, dict], commander: str | None) -> dict:
    keys = sorted({k for g in games for k in g["listed"]} - {commander},
                  key=lambda k: info[k]["name"].casefold())
    tallies = {k: _tally(k, games, info[k]) for k in keys}
    slots, rest = _slots(tallies, info)
    return {
        "games": {
            "counted": len(games), "won": sum(g["won"] is True for g in games),
            "lost": sum(g["won"] is False for g in games), "drawn": sum(g["won"] is None for g in games),
            "log_only": sum(g["source"] == "log" for g in games),
            "with_replay": sum(g["hand"] is not None for g in games),
            "own_turns_median": _median(g["own_turns"] for g in games),
        },
        "mana": _mana(games),
        "commander": _commander(commander, games, info) if commander else None,
        "slots": slots,
        "cards": [_row(tallies[k], info[k], rest) for k in keys],
    }


def _mana(games: list[dict]) -> dict:
    """Lands for the whole deck. `lands_played` leaves out lands a spell put into play."""
    by_four = [g["lands_played"][3] for g in games if g["lands_played"] and len(g["lands_played"]) >= 4]
    in_hand = [g["hand"]["lands_in_hand"] for g in games if g["hand"] is not None]
    by_six = [lands[5] for lands in in_hand if len(lands) >= 6]
    known = [g["mulligans"] for g in games if g["mulligans"] is not None]
    return {
        "lands_played_by_turn_4": round(sum(by_four) / len(by_four), 1) if by_four else None,
        "screwed": share(sum(n <= 2 for n in by_four), len(by_four)),
        "flooded": share(sum(n >= 4 for n in by_six), len(by_six)) if in_hand else None,
        "mulligans": sum(known) if known else None,
    }


def _play(key: str, games: list[dict]) -> dict:
    """What the games' events and logs say of one card."""
    evented = [g for g in games if g["source"] == "events"]
    rows = [g["cards"][key] for g in evented if key in g["cards"]]
    stays = [s for row in rows for s in row["stays"]]
    left: dict[str, int] = {}
    for s in stays:
        left[s["left"]] = left.get(s["left"], 0) + 1
    played = [g["cards"][key] for g in games if key in g["cards"] and g["cards"][key]["played"]]
    turns = [row["first_turn"] for row in played if row["first_turn"] is not None]
    return {
        "played_games": len(played), "casts": sum(row["casts"] for row in rows) if evented else None,
        "first_played_own_turn_median": _median(turns), "turns": turns,
        "turns_in_play_median": _median(s["turns"] for s in stays), "left": left if evented else None,
        "impact": {"games": len(evented), **{what: sum(row[what] for row in rows) for what in IMPACT},
                   "cards_drawn": None} if evented else None,
    }


def _commander(key: str, games: list[dict], info: dict[str, dict]) -> dict:
    games = [g for g in games if key in g["listed"]]
    play = _play(key, games)
    evented = sum(g["source"] == "events" for g in games)
    return {
        "name": info[key]["name"], "cast_games": share(play["played_games"], len(games)),
        "first_cast_own_turn_median": play["first_played_own_turn_median"],
        "casts_per_game": round(play["casts"] / evented, 1) if evented else None,
        "turns_in_play_median": play["turns_in_play_median"], "left": play["left"], "impact": play["impact"],
    }


def _tally(key: str, games: list[dict], info: dict) -> dict:
    """The counts behind one card's row. Every rate takes both its numbers from the games with a replay: only
    they say whether the card was ever seen."""
    games = [g for g in games if key in g["listed"]]
    watched = [g for g in games if g["hand"] is not None]
    t = {"listed": len(games), "replays": len(watched), "play": _play(key, games),
         "seen": 0, "cast": [0, 0], "put_into_play": 0, "stuck": [0, 0], "too_early": [0, 0],
         "late": 0, "delays": [],
         "win_seen": [0, 0], "win_not": [0, 0]}
    for g in watched:
        hand, row = g["hand"]["cards"].get(key), g["cards"].get(key)
        played = bool(row and row["played"])
        seen = hand is not None or played
        if g["won"] is not None:
            side = t["win_seen" if seen else "win_not"]
            side[0] += g["won"]
            side[1] += 1
        if not seen:
            continue
        t["seen"] += 1
        if played or hand["in_hand"]:
            t["cast"][0] += played
            t["cast"][1] += 1
        t["put_into_play"] += not played and hand["in_play"]
        if hand is None or not hand["in_hand"]:
            continue
        t["late"] += hand["seen_turn"] > 6
        if info["land"]:
            continue
        if hand["delay"] is not None:
            t["delays"].append(hand["delay"])
        if hand["playable"] is not None and not hand["unresolved"]:
            t["stuck"][0] += hand["playable"] >= STUCK_TURNS
            t["stuck"][1] += 1
        by = (hand["lands_needed"] or 0) + GRACE
        when = row["first_turn"] if played else None
        if hand["opening"] and (g["own_turns"] or 0) >= by and not (played and when is None):
            t["too_early"][0] += not played or when > by
            t["too_early"][1] += 1
    return t


RATES = ("cast", "stuck", "too_early")


def _slots(tallies: dict[str, dict], info: dict[str, dict]) -> tuple[list[dict], dict]:
    """The deck's slots (its tags; lands are the mana section's), and {tag: {rate: [k, n]}} over each."""
    members: dict[str, list[str]] = {}
    for key in tallies:
        if not info[key]["land"]:
            for tag in info[key]["tags"] or [UNTAGGED]:
                members.setdefault(tag, []).append(key)
    rows, totals = [], {}
    for tag in sorted(members, key=lambda t: (t == UNTAGGED, t)):
        mine = [tallies[k] for k in members[tag]]
        totals[tag] = {rate: [sum(t[rate][i] for t in mine) for i in (0, 1)] for rate in RATES}
        watched = any(t["replays"] for t in mine)
        rows.append({
            "tag": tag, "cards": len(mine), "listed": sum(t["listed"] for t in mine),
            "sightings": sum(t["seen"] for t in mine) if watched else None,
            **{rate: share(*totals[tag][rate]) if watched else None for rate in RATES},
            "first_played_own_turn_median": _median(turn for t in mine for turn in t["play"]["turns"]),
            "seen_after_turn_6": sum(t["late"] for t in mine) if watched else None,
        })
    return rows, totals


def _row(t: dict, info: dict, totals: dict) -> dict:
    row = {**{k: info[k] for k in ("name", "mana_value", "land", "tags", "on_list")},
           "listed": t["listed"], "replays": t["replays"],
           **{k: v for k, v in t["play"].items() if k != "turns"},
           "seen": None, "confidence": confidence(t["cast"][1]), "put_into_play": None,
           "cast": None, "stuck": None, "too_early": None,
           "delay_own_turns_median": None, "seen_after_turn_6": None, "win": None, "flags": []}
    if not t["replays"]:
        return row
    seen, unseen = t["win_seen"], t["win_not"]
    row |= {
        "seen": t["seen"], "put_into_play": t["put_into_play"], "cast": share(*t["cast"]),
        "seen_after_turn_6": t["late"],
        "win": {"seen": {"k": seen[0], "n": seen[1]}, "not_seen": {"k": unseen[0], "n": unseen[1]},
                "gap_ci95": gap(*seen, *unseen), "note": "display only"},
    }
    if info["land"]:
        return row
    row["delay_own_turns_median"] = _median(t["delays"])
    for rate in ("stuck", "too_early"):
        k, n = t[rate]
        row[rate] = {**share(k, n), "rest_of_slot": []}
        for tag in info["tags"]:
            rest_k, rest_n = totals[tag][rate][0] - k, totals[tag][rate][1] - n
            row[rate]["rest_of_slot"].append(
                {"tag": tag, "k": rest_k, "n": rest_n, "shrunk": shrunk(k, n, rest_k, rest_n)})
    if info["on_list"]:
        row["flags"] = _flags(t, info["tags"], totals)
    return row


def _flags(t: dict, tags: list[str], totals: dict) -> list[dict]:
    """Where a card is clearly worse than the rest of a slot of its own: a reason to look at the replays, not
    to cut. An untagged card has no slot to be compared with."""
    out = []
    for tag in tags:
        for flag, rate in (("stuck", "stuck"), ("too_early", "too_early"), ("seldom_cast", "cast")):
            k, n = t[rate]
            rest_k, rest_n = totals[tag][rate][0] - k, totals[tag][rate][1] - n
            if n < FLAG_SIGHTINGS or rest_n < FLAG_REST or (flag == "seldom_cast" and tag in HELD):
                continue
            low, high = wilson(k, n)
            worse = high < rest_k / rest_n if flag == "seldom_cast" else low > rest_k / rest_n
            if worse:
                out.append({"flag": flag, "tag": tag, "k": k, "n": n, "rest": {"k": rest_k, "n": rest_n},
                            "maybe_held": tag in HELD})
    return out
