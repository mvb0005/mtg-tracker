"""How a deck has played: the facts one game gives, the statistics over them, and who may read them."""

import json
from pathlib import Path

import pytest

from mtgtracker import db, decks, efficiency
from mtgtracker.play import card_stats, games
from mtgtracker.play import efficiency as reader
from tests.test_api import API, error, person, snapshot, system, two_users, world  # noqa: F401
from tests.test_card_stats import _fixture

DECK = ["Captain", "Wurm", "Wipe", "Idle", "Tower", "Delver"]
OLD_ANSWER = Path(__file__).parent / "fixtures" / "efficiency_old_game.json"
LATER = "2999-01-01T00:00:0{}+00:00"  # after the deck's versions


# --- the statistics -------------------------------------------------------------------

@pytest.mark.parametrize(("k", "n", "interval"), [
    (4, 5, [38, 96]), (10, 20, [30, 70]), (25, 50, [37, 63]), (5, 7, [36, 92]), (3, 20, [5, 36]),
    (0, 5, [0, 43]), (5, 5, [57, 100]),
])
def test_wilson(k, n, interval):
    assert efficiency.share(k, n) == {"k": k, "n": n, "ci95": interval}


def test_too_few_sightings_give_counts_and_no_rate():
    assert efficiency.share(3, 4) == {"k": 3, "n": 4, "ci95": None}
    assert efficiency.shrunk(3, 4, 6, 44) is None
    assert efficiency.gap(3, 4, 6, 44) is None
    assert [efficiency.confidence(n) for n in (4, 5, 14, 15)] == ["not enough data", "hint", "hint", "usable"]


def test_a_rate_is_pulled_toward_the_rest_of_its_slot():
    assert efficiency.shrunk(5, 7, 6, 44) == 0.41
    assert efficiency.shrunk(3, 7, 14, 100) == 0.27
    assert efficiency.shrunk(1, 9, 14, 100) == 0.12
    assert efficiency.shrunk(5, 7, 0, 0) is None, "nothing to compare with"


def test_the_gap_between_two_rates():
    """Newcombe (1998), his method 10 and example (a): 56/70 against 48/80."""
    assert efficiency.gap(56, 70, 48, 80) == [5, 33]


# --- the report, from made-up facts -------------------------------------------------------

def card(name, *tags, value=2, **kw):
    return {"name": name, "mana_value": value, "land": False, "tags": list(tags), "on_list": True, **kw}


def played(turn=3, **kw):
    return {"played": True, "first_turn": turn, "casts": 1, "stays": [],
            **dict.fromkeys(efficiency.IMPACT, 0), **kw}


def held(playable=0, **kw):
    return {"in_hand": True, "in_play": False, "opening": False, "seen_turn": 2, "playable": playable,
            "unresolved": False, "lands_needed": 2, "delay": None, **kw}


def game(cards=None, hand=None, listed=(), won=True, lands_in_hand=(), **kw):
    cards = cards or {}
    return {"group": "vs_bots", "source": "events", "won": won, "own_turns": 8, "mulligans": 0,
            "lands_played": [1, 2, 3, 4, 4, 5, 5, 5], "listed": sorted({*listed, *cards, *(hand or {})}),
            "cards": cards, "hand": None if hand is None else {"cards": hand, "lands_in_hand": lands_in_hand},
            **kw}


def bots(facts, info, commander=None):
    return efficiency.report(facts, info, commander)["vs_bots"]


def row(facts, info, name):
    return next(c for c in bots(facts, info)["cards"] if c["name"] == name)


def a_slot(stuck, seen, tag="card advantage", good=16):
    """`good` games where a good card is cast, `stuck` of the first `seen` with a bad one held."""
    info = {"bad": card("Bad", tag), "good": card("Good", tag)}
    facts = [game({"good": played()}, {"good": held(), **({"bad": held(3 if i < stuck else 0)} if i < seen
                                                         else {})}, listed=["bad"]) for i in range(good)]
    return facts, info


def test_stuck_is_compared_with_the_rest_of_the_slot():
    bad = row(*a_slot(6, 8), "Bad")
    assert bad["stuck"] == {"k": 6, "n": 8, "ci95": [41, 93],
                            "rest_of_slot": [{"tag": "card advantage", "k": 0, "n": 16, "shrunk": 0.38}]}
    assert bad["flags"] == [
        {"flag": "stuck", "tag": "card advantage", "k": 6, "n": 8, "rest": {"k": 0, "n": 16},
         "maybe_held": False},
        {"flag": "seldom_cast", "tag": "card advantage", "k": 0, "n": 8, "rest": {"k": 16, "n": 16},
         "maybe_held": False}]
    assert row(*a_slot(6, 8), "Good")["flags"] == [], "a good card isn't flagged for the bad one"


@pytest.mark.parametrize("facts", [
    a_slot(7, 7),  # seven sightings
    a_slot(8, 8, good=14),  # fourteen of the rest
])
def test_no_flag_below_the_thresholds(facts):
    assert row(*facts, "Bad")["flags"] == []


def test_no_flag_for_a_card_without_a_slot_or_off_the_list_or_a_held_answer_never_cast():
    facts, info = a_slot(8, 8)
    for change in ({"tags": []}, {"on_list": False}):
        assert row(facts, info | {"bad": info["bad"] | change}, "Bad")["flags"] == []
    [flag] = row(*a_slot(8, 8, tag="mass disruption"), "Bad")["flags"]
    assert (flag["flag"], flag["maybe_held"]) == ("stuck", True)


def test_every_rate_counts_only_games_with_a_replay():
    facts = [game({"a": played()}, {"a": held()}), game({"a": played()}), game(listed=["a"], won=False),
             game({}, {}, listed=["a"], won=False), game({}, {"a": held(unresolved=True)}, won=None)]
    a = row(facts, {"a": card("A")}, "A")
    assert (a["listed"], a["replays"], a["played_games"], a["seen"]) == (5, 3, 2, 2)
    assert (a["cast"]["k"], a["cast"]["n"]) == (1, 2)
    assert (a["stuck"]["k"], a["stuck"]["n"]) == (0, 1), "still in hand when it ended says nothing yet"
    assert a["win"] == {"seen": {"k": 1, "n": 1}, "not_seen": {"k": 0, "n": 1}, "gap_ci95": None,
                        "note": "display only"}, "a draw is neither"


def test_a_card_put_into_play_was_seen_but_could_not_have_been_cast():
    cheated = {"a": held(in_hand=False, in_play=True, seen_turn=None, playable=None)}
    a = row([game({}, cheated), game({"a": played()}, cheated), game({}, {"a": held(in_play=True)})],
            {"a": card("A")}, "A")
    assert (a["seen"], a["put_into_play"]) == (3, 2)
    assert (a["cast"]["k"], a["cast"]["n"], a["stuck"]["n"]) == (1, 2, 1)
    five = row([game({}, cheated)] * 5, {"a": card("A")}, "A")
    assert (five["seen"], five["confidence"]) == (5, "not enough data"), "none says how often it is cast"


def test_a_slots_turn_is_over_every_play():
    info = {"a": card("A", "ramp"), "b": card("B", "ramp")}
    facts = [game({"a": played(2)}), game({"a": played(2)}), game({"a": played(2), "b": played(9)})]
    assert bots(facts, info)["slots"][0]["first_played_own_turn_median"] == 2
    assert "turns" not in bots(facts, info)["cards"][0]


def test_a_card_with_no_replay_is_not_recorded_rather_than_zero():
    a = row([game({"a": played()})], {"a": card("A")}, "A")
    unknown = ("seen", "cast", "stuck", "too_early", "win", "delay_own_turns_median")
    assert [a[k] for k in unknown] == [None] * len(unknown)
    assert a["impact"]["cards_drawn"] is None
    old = row([game({"a": played()}, source="log")], {"a": card("A")}, "A")
    assert (old["played_games"], old["casts"], old["impact"], old["left"]) == (1, None, None, None)


def test_too_early_counts_opening_hands_in_games_that_got_there():
    info = {"a": card("A")}
    opening = {"a": held(opening=True, lands_needed=4)}
    facts = [game({}, opening), game({"a": played(6)}, opening), game({"a": played(7)}, opening),
             game({}, opening, own_turns=5), game({}, {"a": held()})]
    early = row(facts, info, "A")["too_early"]
    assert (early["k"], early["n"]) == (2, 3)


def test_lands_and_the_commander_stay_out_of_the_slots():
    info = {"cap": card("Captain", "ramp"), "land": card("Tower", "ramp", value=0, land=True),
            "rock": card("Rock", "ramp")}
    facts = [game({"cap": played(4, casts=2), "land": played(1), "rock": played(2)},
                  {"land": held(5), "rock": held()})]
    got = bots(facts, info, "cap")
    assert [(s["tag"], s["cards"]) for s in got["slots"]] == [("ramp", 1)]
    assert [c["name"] for c in got["cards"]] == ["Rock", "Tower"]
    tower = got["cards"][1]
    assert (tower["seen"], tower["stuck"], tower["flags"]) == (1, None, [])
    assert (got["commander"]["name"], got["commander"]["casts_per_game"]) == ("Captain", 2.0)
    assert got["commander"]["first_cast_own_turn_median"] == 4


def test_the_mana_counts_only_games_that_got_that_far():
    facts = [game(lands_played=[1, 1, 2, 2, 3]), game(lands_played=[1, 2, 3, 4]), game(lands_played=[1, 2]),
             game({}, {}, lands_played=None, mulligans=None, lands_in_hand=[2, 2, 3, 3, 4, 4]),
             game({}, {}, lands_in_hand=[9] * 5, mulligans=2)]
    mana = bots(facts, {})["mana"]
    assert mana["lands_played_by_turn_4"] == 3.3
    assert (mana["screwed"]["k"], mana["screwed"]["n"]) == (1, 3)
    assert (mana["flooded"]["k"], mana["flooded"]["n"]) == (1, 1)
    assert mana["mulligans"] == 2
    assert bots([game()], {})["mana"]["flooded"] is None


def test_bots_and_people_are_never_added_together():
    info = {"a": card("A")}
    out = efficiency.report([game({"a": played()}), game({"a": played()}, group="with_humans", won=False)],
                            info, None)
    assert [(out[g]["games"]["counted"], out[g]["games"]["won"]) for g in ("vs_bots", "with_humans")] \
        == [(1, 1), (1, 0)]
    assert [out[g]["cards"][0]["listed"] for g in ("vs_bots", "with_humans")] == [1, 1]
    assert out["unknown"] is None


# --- one game's events and log --------------------------------------------------------------

OPPONENTS = [{"name": "Neyali", "deck": "Rebels"}, {"name": "Urza", "deck": "Iron"}]
# Neyali is out after the first round, so the table's turn 6 is Owner's third.
LOG = ["Mulligan: Owner has mulliganed down to 6 cards.",
       "Turn: Turn 1 (Owner)", "Land: Owner played Tower (30)",
       "Turn: Turn 2 (Neyali)", "Land: Neyali played Tower (90)", "Turn: Turn 3 (Urza)",
       "Turn: Turn 4 (Owner)", "Land: Owner played Insectile Bog (31)", "Add To Stack: Owner cast Wurm",
       "Turn: Turn 5 (Urza)", "Add To Stack: Owner cast Wipe targeting [Bear (50)]",
       "Turn: Turn 6 (Owner)", "Add To Stack: Urza cast Idle"]


def event(t, **kw):
    return {"t": t, **kw}


EVENTS = [
    event("deck", seat=0, cards=DECK), event("deck", seat=1, cards=["Bear", "Idle"]),
    event("cast", turn=4, seat=0, card="Wurm", id=10),
    event("damage", turn=4, seat=0, card="Wurm", id=10, amount=6, target={"kind": "player", "seat": 1}),
    event("damage", turn=4, seat=0, card="Wurm", id=10, amount=1, target={"kind": "player", "seat": 0}),
    event("damage", turn=4, seat=0, card="Wurm", id=10, amount=3,
          target={"kind": "card", "id": 50, "seat": 1}),
    event("leave", turn=4, seat=1, id=50, creature=True, to="graveyard", cause=None),
    event("cast", turn=5, seat=0, card="Wipe", id=11),
    event("leave", turn=5, seat=1, id=51, creature=True, to="graveyard",
          cause={"seat": 0, "card": "Wipe", "id": 11}),
    event("leave", turn=5, seat=0, id=10, creature=True, to="graveyard",
          cause={"seat": 0, "card": "Wipe", "id": 11}),
    event("cast", turn=6, seat=0, card="Captain", id=12),
    # Owner's thief casts Urza's Bear, and Urza's thief casts Owner's Idle
    event("cast", turn=6, seat=0, card="Bear", id=52), event("cast", turn=6, seat=2, card="Idle", id=13),
    event("end", winner=0, battlefield=[{"seat": 0, "cards": ["Captain", "Bear"]}]),
]


def facts_of(events=EVENTS, log=LOG, side=0, opponents=OPPONENTS):
    fronts = {"insectile bog": "delver"}
    return reader.from_events(events, 0, reader._Log(log, opponents, side), fronts)


def test_what_one_game_says_about_each_card():
    facts = facts_of()
    assert facts["listed"] == sorted(name.lower() for name in DECK)
    cards = facts["cards"]
    wurm, wipe, captain = cards["wurm"], cards["wipe"], cards["captain"]
    assert (wurm["casts"], wurm["first_turn"], wurm["kills"]) == (1, 2, 1)
    assert (wurm["damage_players"], wurm["damage_permanents"]) == (6, 3), "damage to yourself isn't counted"
    assert wurm["stays"] == [{"left": "own_card", "turns": 0}]
    assert (wipe["first_turn"], wipe["kills"], wipe["own_creatures_lost"]) == (2, 1, 1)
    assert captain["first_turn"] == 3, "own turns, though a player went out"
    assert captain["stays"] == [{"left": "still_there", "turns": 0}]
    assert (cards["tower"]["played"], cards["tower"]["casts"]) == (True, 0), "a land has no cast"
    assert cards["delver"]["first_turn"] == 2, "played as its other face"
    assert not {"idle", "bear"} & set(cards), "stolen cards count for nobody"


def test_kills_are_card_stats_own():
    data = _fixture()
    for seat in data["seats"]:
        if not seat.get("person"):
            continue
        facts = reader.from_events(data["events"], seat["index"], reader._Log([], [], 0), {})
        if facts is None:
            continue
        alone = card_stats.fold([seat], data["events"])[seat["person"]]
        for name in facts["names"].values():
            mine = facts["cards"].get(reader.card_key(name), {})
            assert [mine.get(k, 0) for k in ("kills", "life", "casts")] \
                == [alone.get(name, {}).get(k, 0) for k in ("kills", "life", "casts")], name


def test_a_card_removed_or_killed_in_combat():
    def left(*events):
        cast = event("cast", turn=1, seat=0, card="Wurm", id=10)
        cards = facts_of([EVENTS[0], cast, *events, event("end", winner=1, battlefield=[])])["cards"]
        return cards["wurm"]["stays"]

    gone = {"turn": 6, "seat": 0, "id": 10, "creature": True, "to": "graveyard"}
    hit = event("damage", turn=6, seat=1, card="Bear", id=50, amount=9,
                target={"kind": "card", "id": 10, "seat": 0})
    assert left(event("leave", **gone, cause={"seat": 1, "card": "Bear", "id": 50})) \
        == [{"left": "opponent_card", "turns": 2}]
    assert left(hit, event("leave", **gone, cause=None)) == [{"left": "damage", "turns": 2}]
    assert left(event("leave", **gone, cause=None)) == [{"left": "other", "turns": 2}]
    assert left() == [], "bounced, countered or a sorcery: not recorded"


def test_a_game_whose_events_are_not_whole_says_nothing():
    assert facts_of(EVENTS[:-1]) is None
    assert facts_of(EVENTS[1:]) is None


def test_the_log():
    log = reader._Log(LOG, OPPONENTS, 0)
    assert (log.name, log.own_turns, log.lands_played, log.mulligans) == ("Owner", 3, [1, 2, 2], 1)
    urza = reader._Log(LOG, [{"name": "Neyali", "deck": ""}, {"name": "Urza", "deck": ""}], 2)
    assert (urza.name, urza.own_turns) == ("Urza", 2)
    old = reader._Log(LOG, [{"name": "Neyali (go-wide aggro)"}, {"name": "Urza (artifacts)"}], 0)
    assert old.name == "Owner"
    unsure = reader._Log(LOG, [{"name": "Neyali"}], 0)
    assert (unsure.name, unsure.own_turns, unsure.own_turn(4)) == (None, None, None)


# --- over the API --------------------------------------------------------------------------

@pytest.fixture
def table(world):  # noqa: F811
    """`play(...)` stores a finished game Owner played with Keen Engineering."""
    conn = db.connect(world["db_path"])
    count = iter(range(1, 10))

    def play(at=None, *, winner="Owner", status="finished", events=EVENTS, log=LOG,
             people=("1", "deck:Rebels"), summary="x", opponents=OPPONENTS):
        n = next(count)
        match = f"{n:016x}"
        games.record_start(conn, match_id=match, host_id=1, format="commander", deck_id=world["keen"],
                           deck_name="Keen Engineering", opponents=opponents, ticket=None)
        games.record_result(conn, {
            "matchId": match, "status": status, "winner": winner, "turn": 6, "summary": summary, "log": log,
            "events": events, "seats": [{"index": i, "person": who} for i, who in enumerate(people)]})
        conn.execute("UPDATE play_games SET started_at = ? WHERE match_id = ?",
                     (at or LATER.format(n), match))
        conn.commit()
        return match

    world["play"] = play
    yield world
    conn.close()


def read(table, client=None, **params):
    resp = (client or person(table)).get(f"{API}/decks/{table['keen']}/efficiency", params=params)
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_only_the_owner_and_their_agent_may_read_it_and_it_writes_nothing(table):
    table["play"]()
    before = snapshot(table, skip=("service_credentials",))
    path = f"{API}/decks/{table['keen']}/efficiency"
    assert read(table) == read(table, system(table))
    friend = table["friend"].id
    for client in (person(table, friend), system(table, act_for=friend)):
        resp = client.get(path)
        assert (resp.status_code, error(resp)["code"]) == (403, "forbidden")
    assert person(table).get(f"{API}/decks/999/efficiency").status_code == 404
    assert snapshot(table, skip=("service_credentials",)) == before


def test_the_answer(table):
    match = table["play"]()
    out = read(table)
    assert out["deck"]["id"] == table["keen"]
    assert (out["with_humans"], out["unknown"], out["since_version"]) == (None, None, None)
    group = out["vs_bots"]
    assert group["games"] == {"counted": 1, "won": 1, "lost": 0, "drawn": 0, "full_events": 0,
                              "old_events": 1, "log_only": 0, "hand_known": 0, "with_replay": 0,
                              "own_turns_median": 3}
    wurm = next(c for c in group["cards"] if c["name"] == "Wurm")
    assert (wurm["casts"], wurm["impact"]["damage_players"]) == (1, 6)
    assert (wurm["seen"], wurm["on_list"]) == (None, False)
    assert "game_facts" not in out
    text = json.dumps(read(table, games=1))
    assert "Bear" not in text, "an opponent's card is never listed"
    [facts] = read(table, games=1)["game_facts"]
    assert (facts["id"], facts["replay"], facts["opponent_decks"]) == (match, None, ["Rebels", "Iron"])
    games.save_replay(table["db_path"], match, 0, b"\x1f\x8b")
    assert read(table, games=1)["game_facts"][0]["replay"] == f"{API}/games/{match}/replay"


def test_the_detail_counts_to_the_same_report(table):
    table["play"]()
    out = read(table, games=1)
    again = efficiency.report(out["game_facts"], out["card_info"], out["commander_key"])
    assert json.loads(json.dumps(again)) == {g: out[g] for g in efficiency.GROUPS}


def test_only_games_that_were_played_out_count(table):
    for status in ("ended", "abandoned"):
        table["play"](status=status, winner="Neyali")
    out = read(table)
    assert out["excluded"]["not_finished"] == 2
    assert [out[g] for g in efficiency.GROUPS] == [None] * 3


def test_nobody_winning_is_a_loss_unless_it_was_a_draw(table):
    """N-1: the last person is out and the bots stop playing. The events name a bot; the row names nobody."""
    table["play"](winner=None, summary="The game ended on turn 6 without a winner")
    table["play"](winner=None, summary="The game is a draw")
    table["play"](winner="Neyali")
    counted = read(table)["vs_bots"]["games"]
    assert (counted["won"], counted["lost"], counted["drawn"]) == (0, 2, 1)


def test_people_and_other_pilots(table):
    friend = str(table["friend"].id)
    with_alex = [{"name": "Alex", "deck": "Blue"}, OPPONENTS[1]]
    log = [line.replace("Neyali", "Alex") for line in LOG]
    table["play"](people=("1", friend), opponents=with_alex, log=log)
    table["play"](people=(friend, "deck:Rebels"))  # Owner started it, Alex played Owner's deck
    out = read(table)
    assert (out["with_humans"]["games"]["counted"], out["vs_bots"]) == (1, None)
    assert out["excluded"]["other_pilot"] == 1


def test_games_from_before_events_use_the_log_and_the_list_of_the_day(table):
    conn = db.connect(table["db_path"])
    names = [r[0] for r in conn.execute(
        "SELECT card_name FROM lots JOIN deck_cards ON lots.id = lot_id WHERE deck_id = ?"
        " AND card_name != (SELECT commander FROM decks WHERE id = deck_id)", (table["keen"],))]
    conn.close()
    log = ["Turn: Turn 1 (Owner)", *[f"Add To Stack: Owner cast {names[0]}"] * 2]
    table["play"](events=None, log=log)
    table["play"](events=None, log=log, at="2001-01-01T00:00:00+00:00")  # before the deck had a list
    table["play"](events=None, log=None)
    out = read(table)
    group = out["unknown"]
    assert (group["games"]["counted"], group["games"]["log_only"]) == (1, 1)
    assert out["excluded"]["no_data"] == 2
    card = next(c for c in group["cards"] if c["name"] == names[0])
    assert (card["listed"], card["played_games"], card["casts"], card["impact"]) == (1, 1, None, None)
    assert out["vs_bots"] is None


def test_an_old_game_with_a_friend_by_name(table):
    log = ["Turn: Turn 1 (Owner)", "Turn: Turn 2 (Alex)"]
    table["play"](events=None, log=log, opponents=[{"name": "Alex", "deck": "Blue"}])
    table["play"](events=None, log=log, opponents=[{"name": "Owner", "deck": "Blue"}])  # Alex had the deck
    out = read(table)
    assert (out["with_humans"]["games"]["counted"], out["excluded"]["other_pilot"]) == (1, 1)


def test_an_old_row_spells_its_opponents_another_way_than_its_winner(table):
    log = ["Turn: Turn 1 (Owner)", "Turn: Turn 2 (Neyali)"]
    old = [{"name": "Neyali (go-wide aggro)", "deck": None}]
    table["play"](events=None, log=log, opponents=old, winner="Neyali")
    table["play"](events=None, log=log, opponents=old, winner="Owner")
    counted = read(table)["unknown"]["games"]
    assert (counted["won"], counted["lost"]) == (1, 1)


def test_the_owner_in_another_seat(table):
    """Owner started the game and sat first. Alex's deck is matched by name, and counts from Alex's side."""
    friend, deck = table["friend"].id, table["friend_deck"]
    conn = db.connect(table["db_path"])
    name = conn.execute("SELECT name FROM decks WHERE id = ?", (deck,)).fetchone()[0]
    conn.close()
    log = ["Turn: Turn 1 (Owner)", "Land: Owner played Tower (1)", "Turn: Turn 2 (Alex)",
           "Land: Alex played Tower (2)", "Turn: Turn 3 (Owner)", "Turn: Turn 4 (Alex)"]
    table["play"](people=("1", str(friend)), opponents=[{"name": "Alex", "deck": name}], winner="Alex",
                  log=log,
                  events=[event("deck", seat=0, cards=["Wurm"]),
                          event("deck", seat=1, cards=["Bolt", "Tower"]),
                          event("cast", turn=1, seat=0, card="Wurm", id=1),
                          event("cast", turn=4, seat=1, card="Bolt", id=2),
                          event("end", winner=1, battlefield=[])])
    resp = person(table, friend).get(f"{API}/decks/{deck}/efficiency", params={"games": 1})
    group = resp.json()["with_humans"]
    assert (group["games"]["won"], group["games"]["own_turns_median"]) == (1, 2)
    cards = {c["name"]: c for c in group["cards"]}
    assert set(cards) == {"Bolt", "Tower"}
    assert (cards["Bolt"]["casts"], cards["Bolt"]["first_played_own_turn_median"]) == (1, 2)
    [facts] = resp.json()["game_facts"]
    assert (facts["seat"], facts["lands_played"], facts["won"]) == (1, [1, 1], True)
    mine = read(table)["with_humans"]["games"]
    assert (mine["won"], mine["lost"]) == (0, 1)


def test_a_list_edited_between_games(table):
    table["play"]()
    conn = db.connect(table["db_path"])
    version = decks.record_version(conn, table["keen"], note="later")
    conn.execute("UPDATE deck_versions SET created_at = '2999-06-01T00:00:00+00:00' WHERE deck_id = ?"
                 " AND version = (SELECT MAX(version) FROM deck_versions WHERE deck_id = ?)",
                 (table["keen"], table["keen"]))
    conn.commit()
    newest = conn.execute("SELECT version FROM decks WHERE id = ?", (table["keen"],)).fetchone()[0]
    conn.close()
    assert version is not None
    swapped = [event("deck", seat=0, cards=["Captain", "Newcomer"]), *EVENTS[1:]]
    table["play"](at="2999-07-01T00:00:00+00:00", events=swapped)
    listed = {c["name"]: c["listed"] for c in read(table)["vs_bots"]["cards"]}
    assert (listed["Captain"], listed["Wurm"], listed["Newcomer"]) == (2, 1, 1)
    out = read(table, since_version=newest)
    assert (out["vs_bots"]["games"]["counted"], out["excluded"]["older_version"]) == (1, 1)


def test_more_games_than_a_page_of_history(table):
    conn = db.connect(table["db_path"])
    for n in range(60):
        games.record_start(conn, match_id=f"many-{n}", host_id=1, format="commander", deck_id=table["keen"],
                           deck_name="Keen Engineering", opponents=[], ticket=None)
        games.record_result(conn, {"matchId": f"many-{n}", "status": "ended"})
    conn.close()
    assert read(table)["excluded"]["not_finished"] == 60


def within(old, new, path=""):
    """Everything `old` says, `new` still says; it may say more."""
    if isinstance(old, dict):
        for key, value in old.items():
            assert key in new, f"{path}.{key} is gone"
            within(value, new[key], f"{path}.{key}")
    elif isinstance(old, list) and old and isinstance(old[0], dict):
        assert len(old) == len(new), path
        for i, value in enumerate(old):
            within(value, new[i], f"{path}[{i}]")
    else:
        assert old == new, path


def test_a_game_from_before_the_new_events_is_answered_as_it_always_was(table):
    """The whole answer for one old game, recorded before the server's new events were read."""
    table["play"]()
    out = json.loads(json.dumps(read(table, games=1)))
    golden = OLD_ANSWER.read_text(encoding="utf-8")
    within(json.loads(golden), out)
