"""A real game's events (fixtures/efficiency_real_game.json) against its text log and its replay. It was
played on a Forge dev server at 23f16954cf3 by a script and a bot: a deck built to blink and bounce, and a stock one.
`replay_hands` is what the skill's efficiency.py made of the replay of the same game, a seat at a time."""

import json
from pathlib import Path

import pytest

from mtgtracker.decktags import card_key
from mtgtracker.play import efficiency as reader
from mtgtracker.play.stat_walk import Kind

GAME = json.loads((Path(__file__).parent / "fixtures/efficiency_real_game.json").read_text(encoding="utf-8"))
EVENTS, SEATS = GAME["events"], range(len(GAME["seats"]))
CYCLED = [{"secluded steppe"}, {"starstorm"}]


def facts(seat):
    others = [{"name": name} for i, name in enumerate(GAME["seats"]) if i != seat]
    log = reader._Log(GAME["log"], others, 0)
    return log, reader.from_events(EVENTS, seat, log, {}, lambda name: Kind(*GAME["kinds"].get(name, ())))


@pytest.mark.parametrize("seat", SEATS)
def test_the_turns_and_land_drops_are_the_text_logs(seat):
    log, f = facts(seat)
    assert f["full_events"] is True
    assert log.name == GAME["seats"][seat]
    for said in ("own_turns", "lands_played", "mulligans"):
        assert f[said] == getattr(log, said), said


@pytest.mark.parametrize("seat", SEATS)
def test_the_hand_is_the_replays(seat):
    _, f = facts(seat)
    replay = GAME["replay_hands"][seat]
    assert f["hand"]["lands_in_hand"] == replay["lands_in_hand"]
    ours, theirs = f["hand"]["cards"], {k: v for k, v in replay["cards"].items() if k in f["names"]}
    used = {k for k in ours if ours[k].pop("used") != theirs[k].pop("used")}
    assert ours == theirs
    assert used == CYCLED[seat], "a replay can't tell cycling from a discard"


def test_what_paid_for_a_spell_adds_up_to_what_was_spent():
    casts = [e for e in EVENTS if e["t"] == "cast"]
    assert {e["seat"] for e in casts} == set(SEATS)
    assert [e for e in casts if sum(e["by"].values()) != e["mana"]] == []


def test_a_blinked_permanent_comes_back_by_the_card_that_exiled_it():
    out, blinks = {}, 0
    for e in EVENTS:
        if e["t"] == "leave" and e["to"] == "exile":
            out[e["id"]] = e["cause"]["id"]
        elif e["t"] == "enter" and e["id"] in out:
            assert e["cause"]["id"] == out.pop(e["id"])
            blinks += 1
    assert blinks >= 5
    _, f = facts(0)
    guardian = f["cards"][card_key("Felidar Guardian")]
    assert len(guardian["stays"]) == 1, "blinked, and still one stay in play"


def test_a_bounced_commander_left_by_nobody_known():
    """Grixis Charm returned Brago "to its owner's hand"; it went to the command zone, and nothing says why."""
    bounced = next(e for e in EVENTS if e["t"] == "leave" and e["to"] == "command")
    assert (bounced["card"], bounced["why"], bounced["cause"]) == ("Brago, King Eternal", "effect", None)
    _, mine = facts(0)
    _, theirs = facts(1)
    assert mine["cards"][card_key(bounced["card"])]["stays"][0]["left"] == "other"
    charm = theirs["cards"]["grixis charm"]["recorded"]
    assert (charm["aimed"], charm["answered"], charm["unclear"]) == (1, 0, 1)
