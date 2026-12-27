"""The skill's efficiency.py: what a replay adds to the site's counts, the cache, and the text."""

import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import efficiency  # noqa: E402
import replay  # noqa: E402

from mtgtracker import db, decktags  # noqa: E402
from mtgtracker import efficiency as counting  # noqa: E402
from mtgtracker.play import games, replays  # noqa: E402
from tests.test_api import person, two_users, world  # noqa: E402, F401
from tests.test_efficiency import bots, card, game, held, played  # noqa: E402
from tests.test_skill_replay import ANN, BOB, Table  # noqa: E402

MATCH = "00000000000000cd"
COSTS = {"Tower": None, "Rock": "{1}", "Slow Wurm": "{2}{G}", "X Blast": "{X}{R}", "Egg Dragon": "{7}"}


class Costed(Table):
    def card(self, id_, name, zone, owner=ANN, controller=None):
        super().card(id_, name, zone, owner, controller)
        cost = COSTS.get(name, "")
        self.cards[id_] |= {"manaCost": cost, "typeLine": "Land" if cost is None else "Creature"}


def a_game():
    """Ann's five turns, a land on each of the first four. The wurm and the blast wait from the opening hand:
    the wurm costs 3, so it could be cast from her third turn, the blast from her second. The dragon is put
    into play, and the second rock comes too late to say anything."""
    t = Costed()
    for i, name in enumerate(("Rock", "Slow Wurm", "X Blast")):
        t.card(20 + i, name, "hand")
    for i in range(4):
        t.card(30 + i, "Tower", "hand")
    t.say("MULLIGAN", "Ann has kept a hand of 7 cards")
    t.send(full=True)
    for own in range(1, 6):
        t.begin(own * 2 - 1, "Bob")
        t.begin(own * 2, "Ann")
        if own <= 4:
            t.move(29 + own, "battlefield")
            t.say("LAND", f"Ann played Tower ({29 + own})")
            t.send()
        if own == 1:
            t.move(20, "battlefield")
            t.say("STACK_ADD", "Ann cast Rock")
            t.send()
        if own == 4:
            t.card(40, "Egg Dragon", "battlefield")
            t.card(41, "Bob's Bear", "battlefield", BOB, ANN)
            t.send()
    t.move(22, "graveyard")
    t.say("STACK_ADD", "Ann cast X Blast targeting [Bob]")
    t.card(42, "Late Card", "hand")
    t.send()
    t.begin(11, "Bob")
    return t


def lines():
    return replays.project(a_game().end("Ann"), 1)


def test_what_a_replay_says_about_each_card():
    facts = efficiency.hand_facts(replay.report(lines()), 1)
    assert facts["lands_in_hand"] == [3, 2, 1, 0, 0]
    cards = facts["cards"]
    wurm, blast, rock = cards["slow wurm"], cards["x blast"], cards["rock"]
    assert (wurm["opening"], wurm["lands_needed"], wurm["playable"], wurm["unresolved"], wurm["delay"]) \
        == (True, 3, 3, False, None), "three turn-ends with three lands: stuck, though still in hand"
    assert (blast["lands_needed"], blast["playable"], blast["delay"]) == (2, 3, 3)
    assert (rock["playable"], rock["delay"], rock["in_play"]) == (0, 0, True)
    assert (cards["late card"]["unresolved"], cards["late card"]["seen_turn"]) == (True, 5)
    assert cards["tower"]["land"] is True
    assert (cards["egg dragon"]["in_hand"], cards["egg dragon"]["in_play"]) == (False, True)
    assert "bobs bear" not in cards


@pytest.fixture
def site(world, monkeypatch):  # noqa: F811
    """One finished game of Keen Engineering on the site, with its replay; Rock and the wurm are tagged."""
    conn = db.connect(world["db_path"])
    names = ["Test Dragon", *COSTS, "Never Drawn"]
    games.record_start(conn, match_id=MATCH, host_id=1, format="commander", deck_id=world["keen"],
                       deck_name="Keen Engineering", ticket=None,
                       opponents=[{"name": "Bob", "deck": "Bears"}])
    log = [f"{kind}: {e['message']}" for e in a_game().log
           for kind in [{"TURN": "Turn", "LAND": "Land"}.get(e["type"], "Add To Stack")]]
    games.record_result(conn, {
        "matchId": MATCH, "status": "finished", "winner": "Ann", "turn": 11, "log": log,
        "seats": [{"index": 0, "person": "deck:Bears"}, {"index": 1, "person": "1"}],
        "events": [{"t": "deck", "seat": 1, "cards": names},
                   {"t": "cast", "turn": 2, "seat": 1, "card": "Rock", "id": 20},
                   {"t": "cast", "turn": 10, "seat": 1, "card": "X Blast", "id": 22},
                   {"t": "end", "winner": 1, "battlefield": [{"seat": 1, "cards": ["Rock"]}]}]})
    conn.close()
    games.save_replay(world["db_path"], MATCH, None, replays.write(a_game().end("Ann")))
    tags = {"rock": ["ramp"], "slow wurm": ["wurms"]}
    monkeypatch.setattr(decktags, "for_deck", lambda conn, deck_id: tags)
    _api.set_client(person(world), _api.Config("http://testserver", "", "", "1", ""))
    yield world
    _api.set_client(None, None)


def out(capsys, *args):
    efficiency.main([str(a) for a in args])
    return capsys.readouterr().out


def test_the_report_counts_the_replays_in(site, capsys):
    body = json.loads(out(capsys, site["keen"], "--json"))
    assert (body["slot_source"], body["replays_unreadable"]) == ("tags", [])
    assert not {"game_facts", "card_info", "commander_key"} & set(body)
    group = body["vs_bots"]
    assert (group["games"]["with_replay"], group["games"]["own_turns_median"]) == (1, 5)
    assert (group["mana"]["lands_played_by_turn_4"], group["mana"]["flooded"]["n"]) == (4.0, 0)
    cards = {c["name"]: c for c in group["cards"]}
    assert (cards["Slow Wurm"]["seen"], cards["Slow Wurm"]["stuck"]["k"]) == (1, 1)
    assert (cards["Slow Wurm"]["land"], cards["Slow Wurm"]["mana_value"]) == (False, 3), "from the replay"
    assert (cards["Tower"]["land"], cards["Tower"]["stuck"]) == (True, None)
    assert (cards["X Blast"]["cast"]["k"], cards["X Blast"]["delay_own_turns_median"]) == (1, 3)
    assert (cards["Egg Dragon"]["put_into_play"], cards["Egg Dragon"]["cast"]["n"]) == (1, 0)
    assert (cards["Never Drawn"]["seen"], cards["Never Drawn"]["win"]["not_seen"]) == (0, {"k": 1, "n": 1})
    assert [s["tag"] for s in group["slots"]] == ["ramp", "wurms", "untagged"]


def test_a_replay_is_downloaded_once(site, capsys, monkeypatch, cache_dir):
    first = out(capsys, site["keen"])
    [kept] = (cache_dir / "efficiency").iterdir()
    assert kept.name == f"{MATCH}-1-v{efficiency.CACHE_FORMAT}.json"

    def never(path):
        raise AssertionError(path)

    monkeypatch.setattr(_api, "download", never)
    assert out(capsys, site["keen"]) == first


def test_without_replays_nothing_is_said_about_the_hand(site, capsys, monkeypatch):
    monkeypatch.setattr(_api, "download", None)
    text = out(capsys, site["keen"], "--no-replays")
    assert "No replay was read" in text
    assert "seen" not in text.split("\n", 6)[-1]


def test_a_replay_that_cannot_be_read_is_counted_and_a_refusal_stops(site, capsys, monkeypatch):
    monkeypatch.setattr(_api, "download", lambda path: b"junk")
    text = out(capsys, site["keen"])
    assert "1 replay(s) couldn't be read" in text
    assert "1 FINISHED GAMES against bots" in text

    def refused(path):
        raise _api.ApiError(403, "forbidden", "no")

    monkeypatch.setattr(_api, "download", refused)
    with pytest.raises(_api.ApiError):
        efficiency.main([str(site["keen"])])


def test_one_card_and_one_slot(site, capsys):
    text = out(capsys, site["keen"], "--card", "slow wurm")
    assert "Slow Wurm (mana value 3): wurms" in text
    assert "stuck 3+ own turns with the lands for it: 1 of 1" in text
    assert "Rock" not in text
    text = out(capsys, site["keen"], "--slot", "ramp")
    assert "Rock (cut): seen 1, cast 1, own turn 1   [not enough data]" in text
    assert "Wurm" not in text
    assert "not in the deck" in out(capsys, site["keen"], "--card", "Black Lotus")


def test_an_old_game_learns_who_sat_there_from_its_replay(monkeypatch):
    monkeypatch.setattr(efficiency, "_cached", lambda g: {"people": g["n"], "lands_in_hand": [], "cards": {}})
    facts = [game(group="unknown", replay="x", n=1), game(group="unknown", replay="x", n=2),
             game(group="unknown", replay=None, n=1)]
    efficiency.add_replays(facts)
    assert [g["group"] for g in facts] == ["vs_bots", "with_humans", "unknown"]


def body(facts, info):
    return {"deck": {"id": 1, "name": "Deck", "version": 2, "commander": None}, "since_version": None,
            "excluded": {"not_finished": 0}, "slot_source": "tags", "replays_unreadable": [],
            **counting.report(facts, info, None)}


def a_deck(n):
    """`n` games in which Bad waits in hand every time and Good never does."""
    info = {"bad": card("Bad", "ramp"), "good": card("Good", "ramp")}
    return [game({"good": played()}, {"bad": held(3), "good": held()}) for _ in range(n)], info


def test_the_text_with_no_games():
    assert efficiency.render(body([], {})) == "Deck (deck 1, v2)\nNo finished game to count yet."


def test_the_text_with_four_games_withholds_rates():
    text = efficiency.render(body(*a_deck(4)))
    assert "none clearly worse than its slot" in text
    assert "NOT ENOUGH DATA (under 5 sightings): 2 cards" in text
    assert "  Bad" not in text


def test_the_text_with_twenty_games_flags_and_quotes_counts():
    facts, info = a_deck(20)
    assert bots(facts, info)["cards"][0]["flags"]
    text = efficiency.render(body(facts, info))
    assert "  Bad: stuck in hand 20 of 20, the rest of ramp 0 of 20" in text
    assert "  Bad: seen 20, cast 0, stuck 20 of 20   [usable]" in text
    assert "not a verdict" in text
    assert "RAMP  40 sightings: cast 20 of 40 (35-65%), median own turn 3, stuck 20 of 40 (35-65%);" in text


def test_people_are_a_separate_report():
    facts, info = a_deck(2)
    facts.append({**facts[0], "group": "with_humans", "won": False})
    text = efficiency.render(body(facts, info))
    assert "2 FINISHED GAMES against bots: won 2, lost 0" in text
    assert "1 FINISHED GAMES with other people: won 0, lost 1" in text


def full_game(**recorded):
    """A game whose events say what was in hand; its replay, if any, isn't needed."""
    said = {**dict.fromkeys(counting.RECORDED, 0), "removed": {}, **recorded}
    hand = held(3) | {"land": False, "mana_value": 2}
    g = game({"rock": played(recorded=said)}, {"rock": hand}, lands_in_hand=[0] * 6, full_events=True,
             mana_turns=[[3, 2, 1], [4, 6, 0]], replay="x", id="f" * 16)
    g["hand"]["source"] = "events"
    return g


def test_a_game_that_records_hands_needs_no_replay(monkeypatch):
    asked = []
    facts = {"people": 1, "lands_in_hand": [9], "cards": {}}
    monkeypatch.setattr(efficiency, "_cached", lambda g: asked.append(g["id"]) or facts)
    new, old, unsure = full_game(), game(replay="x", id="old"), full_game() | {"id": "unsure"}
    unsure["hand"]["cards"]["rock"]["land"] = None  # a card the site has no data on
    assert efficiency.add_replays([new, old, unsure]) == []
    assert asked == ["old", "unsure"]
    assert new["hand"]["source"] == "events"
    assert unsure["hand"]["lands_in_hand"] == [9]


def test_the_text_of_games_of_both_kinds():
    info = {"rock": card("Rock", "ramp")}
    facts = [full_game(casts=1, priced_casts=1, mana_paid=1, mana_printed=2, cards_drawn=3, countered=1,
                       aimed=1, unclear=1, removed={"destroyed": 1}, removed_priced=1,
                       removed_mana_value=5.0),
             game({"rock": played()})]
    text = efficiency.render(body(facts, info))
    assert "1 of them record hands, draws and mana; 1 are from before that." in text
    assert "What was in hand is known for 1 (0 from the replay)." in text
    assert "8 mana spent on spells over 2 own turns with 7 lands in play" in text
    assert "1 of those lands paid for no spell" in text
    text = efficiency.render(body(facts, info), card="rock")
    for line in ("in the deck for 2 games (what was in hand is known for 1), played in 2",
                 "in the 1 game(s) that record it: cards drawn 3", "mana paid 1 over 1 casts, 2 by the",
                 "of 1 casts, 1 countered, 0 left without a target", "destroyed 1, mana value 5 in all",
                 "removed or countered one 0 times (1 more died with no cause recorded)"):
        assert line in text


def test_the_commanders_text_says_what_it_cost():
    facts = [full_game(casts=2, priced_casts=2, mana_paid=8, mana_printed=6)]
    counted = body(facts, {"rock": card("Rock")}) | counting.report(facts, {"rock": card("Rock")}, "rock")
    assert "mana paid 8 over 2 casts, 6 by the printed cost" in efficiency.render(counted, card="rock")
    old = [game({"rock": played()})]
    counted = body(old, {"rock": card("Rock")}) | counting.report(old, {"rock": card("Rock")}, "rock")
    assert "mana paid" not in efficiency.render(counted, card="rock")
