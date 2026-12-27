"""What the newer game server's events say of one seat's game. The games are written by hand, event for event
in the shapes Forge's CardStatsTest asserts and docs/CARD-STATS.md gives. test_real_game.py
has a recorded one."""

import json
from itertools import count

import pytest

from mtgtracker import db, efficiency
from mtgtracker.play import card_stats, replays
from mtgtracker.play import efficiency as reader
from mtgtracker.play.stat_walk import Kind
from tests.test_api import API, person, two_users, world  # noqa: F401
from tests.test_card_stats import _fixture
from tests.test_efficiency import OPPONENTS, bots, card, facts_of, read, table  # noqa: F401
from tests.test_skill_efficiency import COSTS, a_game
from tests.test_skill_efficiency import efficiency as script
from tests.test_skill_replay import replay

NEW = {"hand", "turn", "draw", "drawn", "enter", "drop", "counter", "fizzle", "drain"}
KINDS = {
    "Tower": Kind(True, True, "", 0), "Rock": Kind(False, False, "{1}", 1),
    "Bear": Kind(False, False, "{1}{G}", 2), "Bolt": Kind(False, False, "{R}", 1),
    "Blast": Kind(False, False, "{X}{R}", 1), "Wurm": Kind(False, False, "{4}{G}{G}", 6),
    "Seer": Kind(False, False, "{1}{U}", 2), "Captain": Kind(False, False, "{2}{W}", 3),
    "Grove Sage": Kind(False, True, "{2}{G}", 3), "Giant": Kind(False, False, "{4}{R}", 5),
}
DECK = [*KINDS, "Mystery"]  # the site has no data on Mystery


def kind_of(name):
    return KINDS.get(name, Kind())


def by(name, id_, seat=0):
    return {"seat": seat, "card": name, "id": id_}


class Play:
    """Writes the events of a game between seat 0 (the person) and seat 1, who take turns."""

    def __init__(self, *opening, theirs=()):
        self.table_turn, self.events, self.ids = 0, [], count(500)
        self.add("deck", seat=0, cards=sorted(DECK))
        self.add("deck", seat=1, cards=["Giant", "Secret Plan"])
        for seat, cards in ((0, opening), (1, theirs)):
            self.add("hand", seat=seat, cards=[c for c, _ in cards], ids=[i for _, i in cards],
                     mulligans=1 - seat)
        self.turn()

    def add(self, t, **kw):
        self.events.append({"t": t, **kw})

    def turn(self, n=1):
        for _ in range(n):
            self.table_turn += 1
            self.add("turn", turn=self.table_turn, seat=(self.table_turn + 1) % 2)

    def draw(self, name, id_, seat=0, cause=None, tutored=False):
        self.add("draw", seat=seat, card=name, id=id_, **({"cause": cause} if cause else {}))
        if not tutored:
            self.add("drawn", id=id_)

    def cast(self, name, id_, mana=0, seat=0, made=None, zone="hand", targets=(), **kw):
        self.add("cast", turn=self.table_turn, seat=seat, card=name, id=id_, mana=mana, by=made or {},
                 **kw, **{"from": zone}, targets=list(targets))

    def enter(self, name, id_, seat=0, **kw):
        self.add("enter", seat=seat, card=name, id=id_, **kw)

    def lands(self, n):
        """Puts n lands into play the way a spell does, so they are no land drops."""
        for _ in range(n):
            self.enter("Tower", next(self.ids), cause=by("Rock", 499))

    def leave(self, name, id_, seat=0, to="graveyard", why="destroy", cause=None, creature=True):
        self.add("leave", turn=self.table_turn, id=id_, seat=seat, card=name, creature=creature, to=to,
                 cause=cause, why=why)

    def hit(self, name, id_, amount, target, seat=0, to_seat=1):
        self.add("damage", turn=self.table_turn, seat=seat, card=name, id=id_, amount=amount, combat=False,
                 target={"kind": "card", "id": target, "seat": to_seat})

    def end(self, *mine, board=True):
        self.add("end", winner=0, battlefield=[{"seat": 0, "cards": list(mine)}, {"seat": 1, "cards": []}]
                 if board else [])
        return self.events

    def facts(self, *mine):
        return self.read(self.end(*mine))

    @staticmethod
    def read(events):
        return reader.from_events(events, 0, reader._Log([], [], 0), {}, kind_of)


def target(id_, kind="card", seat=1):
    return {"kind": kind, "id": id_, "seat": seat}


def test_the_hand_the_lands_and_the_mana():
    g = Play(("Tower", 1), ("Tower", 2), ("Bear", 10), ("Wurm", 11))
    g.enter("Tower", 1)
    g.turn(2)  # own turn 2
    g.draw("Rock", 12)
    g.enter("Tower", 2)
    g.cast("Rock", 12, mana=1, made={"1": 1})
    g.enter("Rock", 12)
    g.turn(2)
    g.turn(2)  # own turn 4
    g.cast("Bear", 10, mana=2, made={"12": 1, "2": 1})
    g.enter("Bear", 10)
    f = g.facts("Tower", "Rock", "Bear")
    assert f["full_events"] is True
    assert (f["own_turns"], f["mulligans"], f["lands_played"]) == (4, 1, [1, 2, 2, 2])
    assert f["mana_turns"] == [[1, 0, 1], [2, 1, 1], [2, 0, 2]], "the last turn has no next one"
    assert (f["hand"]["source"], f["hand"]["lands_in_hand"]) == ("events", [1, 0, 0])
    hand = f["hand"]["cards"]
    bear, wurm, rock = hand["bear"], hand["wurm"], hand["rock"]
    assert (bear["opening"], bear["lands_needed"], bear["playable"], bear["delay"]) == (True, 2, 2, 2)
    assert (wurm["playable"], wurm["unresolved"], wurm["delay"]) == (0, True, None)
    assert (rock["opening"], rock["seen_turn"], rock["delay"]) == (False, 2, 0)
    assert f["cards"]["tower"]["first_turn"] == 1
    assert f["cards"]["rock"]["recorded"]["mana_made"] == 1
    assert f["cards"]["bear"]["stays"] == [{"left": "still_there", "turns": 0}]


def test_the_events_and_the_replay_of_one_game_say_the_same():
    """tests/test_skill_efficiency.py's game, which the skill reads from its replay, told in events."""
    g = Play(theirs=())
    g.events, g.table_turn = [], 0
    g.add("deck", seat=0, cards=["Bob's Bear"])
    g.add("deck", seat=1, cards=[*COSTS, "Late Card", "Test Dragon"])
    g.add("hand", seat=0, cards=[], ids=[], mulligans=0)
    g.add("hand", seat=1, cards=["Rock", "Slow Wurm", "X Blast"] + ["Tower"] * 4,
          ids=[20, 21, 22, 30, 31, 32, 33], mulligans=0)
    for turn in range(1, 12):
        g.turn()
        own = turn // 2
        if turn % 2 or turn > 10:
            continue
        if own <= 4:
            g.enter("Tower", 29 + own, seat=1)
        if own == 1:
            g.cast("Rock", 20, mana=1, seat=1, made={"30": 1})
            g.enter("Rock", 20, seat=1)
        if own == 4:
            g.enter("Egg Dragon", 40, seat=1, cause=by("Rock", 20, 1))
            g.enter("Bob's Bear", 41, seat=1, cause=by("Rock", 20, 1))
        if own == 5:
            g.cast("X Blast", 22, mana=4, seat=1, x=3)
            g.draw("Late Card", 42, seat=1)
    events = g.end()

    def kinds(name):
        cost = COSTS.get(name, "")
        value = 0 if cost is None else replay.mana_value(cost)
        return Kind(cost is None, cost is None, cost or "", value)

    ours = reader.from_events(events, 1, reader._Log([], [], 0), {}, kinds)
    theirs = script.hand_facts(replay.report(replays.project(a_game().end("Ann"), 1)), 1)
    assert ours["own_turns"] == 5
    assert ours["hand"]["lands_in_hand"] == theirs["lands_in_hand"]
    theirs["cards"]["x blast"]["in_play"] = True  # that replay has no board with the blast on the stack
    assert ours["hand"]["cards"] == theirs["cards"]


def test_a_card_that_comes_back_to_the_hand():
    """A bounce is a `leave` to the hand, so the wait starts again there. A Regrowth writes nothing."""
    g = Play(("Bear", 10), ("Bolt", 11))
    g.lands(3)
    g.cast("Bear", 10, mana=2)
    g.enter("Bear", 10)
    g.cast("Bolt", 11, mana=1)
    g.turn(1)
    g.leave("Bear", 10, to="hand", why="effect", cause=by("Secret Plan", 90, 1))
    g.turn(1)
    g.turn(2)
    g.turn(2)
    g.turn(2)  # own turn 5: the bear has waited through 2, 3 and 4
    g.cast("Bolt", 11, mana=1)
    f = g.facts()
    bear, bolt = f["hand"]["cards"]["bear"], f["hand"]["cards"]["bolt"]
    assert (bear["playable"], bear["seen_turn"], bear["unresolved"]) == (3, 0, False)
    assert f["cards"]["bear"]["stays"] == [{"left": "opponent_bounce", "turns": 0}]
    assert (bolt["playable"], bolt["delay"]) == (0, 0), "the second time says nothing of when it came back"
    assert f["cards"]["bolt"]["casts"] == 2

    g = Play()
    g.lands(3)
    g.turn(6)
    g.cast("Bolt", 11, mana=1)  # milled, returned, cast
    bolt = g.facts()["hand"]["cards"]["bolt"]
    assert (bolt["in_hand"], bolt["playable"], bolt["delay"]) == (True, None, None)


def test_someone_elses_card_does_not_come_back_to_my_hand():
    g = Play(theirs=[("Giant", 70)])
    g.enter("Giant", 70, cause=by("Seer", 5))  # stolen; my deck has a Giant too
    g.leave("Giant", 70, to="hand", why="effect", cause=by("Seer", 5))
    assert "giant" not in g.facts()["hand"]["cards"]


def test_a_card_of_mine_that_an_opponent_cast_from_my_library_is_still_mine():
    """Etali, Primal Storm, in a real game: no event names the card before its new controller casts it."""
    g = Play()
    g.cast("Wurm", 70, seat=1, zone="exile")
    g.enter("Wurm", 70, seat=1)
    g.cast("Giant", 71, seat=1, zone="exile")  # both decks have one: taken for the caster's
    f = g.facts()
    assert (f["hand"]["cards"]["wurm"]["in_play"], f["hand"]["cards"]["wurm"]["in_hand"]) == (True, False)
    assert "giant" not in f["hand"]["cards"]
    assert "wurm" not in f["cards"], "and I didn't cast it"
    g = Play()
    g.enter("Wurm", 70, seat=1, cause=by("Secret Plan", 90, 1))
    g.leave("Wurm", 70, seat=1, to="hand", why="effect", cause=by("Seer", 5))
    assert g.facts()["hand"]["cards"]["wurm"]["in_hand"] is True, "a bounce gives it back to me"


def test_cycling_is_not_a_cast_that_failed():
    g = Play(("Bear", 10), ("Bolt", 11))
    g.add("drop", seat=0, card="Bear", id=10, to="graveyard", cause=by("Bear", 10))
    g.draw("Rock", 12, cause=by("Bear", 10))
    g.add("drop", seat=0, card="Bolt", id=11, to="graveyard")
    f = g.facts()
    assert (f["hand"]["cards"]["bear"]["used"], f["hand"]["cards"]["bolt"]["used"]) == (True, False)
    assert f["cards"]["bear"]["recorded"]["cards_drawn"] == 1
    info = {k: card(k) for k in f["listed"]}
    facts = f | {"group": "vs_bots", "source": "events", "won": True}
    rows = {c["name"]: c for c in bots([facts], info)["cards"]}
    assert (rows["bear"]["seen"], rows["bear"]["cast"]["n"], rows["bolt"]["cast"]["n"]) == (1, 0, 1)


def test_drawn_and_fetched_cards_belong_to_what_did_it():
    g = Play()
    seer = by("Seer", 5)
    g.draw("Bear", 10)
    g.draw("Bolt", 11, cause=seer)
    g.draw("Rock", 12, cause=seer, tutored=True)
    g.draw("Giant", 70, seat=1, cause=seer)
    g.draw("Wurm", 13, cause=by("Giant", 71, 1))
    said = g.facts()["cards"]["seer"]["recorded"]
    assert (said["cards_drawn"], said["cards_fetched"]) == (1, 1)


def test_tokens_are_their_makers_and_never_its_own_play():
    g = Play(("Seer", 5))
    g.enter("Seer", 800, token=True, cause=by("Seer", 5))
    g.cast("Bolt", 11, mana=1, made={"800": 1}, zone="graveyard")
    g.leave("Seer", 800, to="hand", why="effect", cause=by("Bolt", 11))
    f = g.facts("Seer")
    seer = f["cards"]["seer"]
    assert (seer["played"], seer["stays"]) == (False, [])
    assert (seer["recorded"]["tokens"], seer["recorded"]["mana_made"]) == (1, 1)
    assert f["hand"]["cards"]["seer"]["in_play"] is False


def test_paid_and_printed():
    g = Play()
    g.cast("Captain", 1, mana=3, zone="command")
    g.cast("Captain", 1, mana=5, zone="command")
    g.cast("Blast", 2, mana=4, x=3)
    g.cast("Mystery", 3, mana=4)
    g.events[-1].pop("mana")
    g.cast("Mystery", 4, mana=4)
    cards = g.facts()["cards"]
    paid = {k: tuple(cards[k]["recorded"][w] for w in ("priced_casts", "mana_paid", "mana_printed"))
            for k in ("captain", "blast", "mystery")}
    assert paid == {"captain": (2, 8, 6), "blast": (1, 4, 4), "mystery": (0, 0, 0)}


def test_a_turn_whose_payment_is_missing_is_left_out_of_the_mana():
    g = Play()
    g.cast("Bolt", 1)
    del g.events[-1]["mana"]
    g.turn(2)
    g.cast("Bolt", 1, mana=1)
    g.turn(2)
    assert g.facts()["mana_turns"] == [[0, 1, 0]]


def test_a_rocks_mana_does_not_use_up_the_lands():
    g = Play(("Tower", 1), ("Tower", 2), ("Tower", 3))
    for land in (1, 2, 3):
        g.enter("Tower", land)
    g.cast("Captain", 5, mana=3, made={"12": 2, "1": 1})  # a Sol Ring and one land
    g.turn(1)
    g.cast("Bolt", 6, mana=1, made={"2": 1})  # on their turn, from the same lands
    g.turn(1)
    assert g.facts()["mana_turns"] == [[3, 4, 1]]


def test_a_token_with_no_known_maker_does_not_come_to_the_hand():
    """It has no `enter` to say it is a token, and its `leave` has no name."""
    g = Play(("Tower", 1))
    g.leave(None, 800, to="hand", why="effect", cause=by("Secret Plan", 90, 1))
    g.turn(2)
    assert g.facts()["hand"]["lands_in_hand"] == [1]


def test_countered_and_fizzled():
    g = Play()
    g.cast("Bear", 1, mana=2)
    g.add("counter", seat=0, card="Bear", id=1, by=by("Secret Plan", 90, 1))
    g.cast("Bolt", 2, mana=1, targets=[target(70)])
    g.add("fizzle", seat=0, card="Bolt", id=2)
    g.cast("Giant", 71, mana=5, seat=1)
    g.cast("Seer", 3, mana=2, targets=[target(71, "spell")])
    g.add("counter", seat=1, card="Giant", id=71, by=by("Seer", 3))
    cards = g.facts()["cards"]
    assert (cards["bear"]["recorded"]["countered"], cards["bear"]["stays"]) == (1, []), "it never entered"
    bolt, seer = cards["bolt"]["recorded"], cards["seer"]["recorded"]
    assert (bolt["fizzled"], bolt["aimed"], bolt["answered"]) == (1, 1, 0)
    assert (seer["counters"], seer["aimed"], seer["answered"]) == (1, 1, 1)
    assert "giant" not in cards, "theirs, though my deck has one too"


def test_removal_by_kind_and_what_it_was_worth():
    g = Play()
    for id_ in (70, 71, 72, 73):
        g.enter("Giant", id_, seat=1)
    g.enter("Giant", 74, seat=1, token=True, cause=by("Giant", 70, 1))
    g.cast("Seer", 1, mana=2, targets=[target(70), target(74)])
    g.leave("Giant", 70, 1, cause=by("Seer", 1))
    g.leave("Giant", 74, 1, to="exile", why="effect", cause=by("Seer", 1))
    g.cast("Bolt", 2, mana=1, targets=[target(71)])
    g.hit("Bolt", 2, 5, 71)
    g.leave("Giant", 71, 1)
    g.cast("Blast", 3, mana=1, x=0, targets=[target(72)])
    g.leave("Giant", 72, 1, why="rule")  # -X/-X: no cause
    g.cast("Rock", 4, mana=1, targets=[target(73)])
    f = g.facts()
    said = {k: f["cards"][k]["recorded"] for k in ("seer", "bolt", "blast", "rock")}
    assert said["seer"]["removed"] == {"destroyed": 1, "exiled": 1}
    worth = (said["seer"]["removed_priced"], said["seer"]["removed_mana_value"])
    assert worth == (2, 5), "a token is worth 0"
    assert (said["seer"]["aimed"], said["seer"]["answered"]) == (1, 1), "a spell counts once"
    assert (said["bolt"]["removed"], said["bolt"]["answered"]) == ({"damage": 1}, 1)
    assert f["cards"]["bolt"]["kills"] == 1
    assert [said["blast"][k] for k in ("aimed", "answered", "unclear")] == [1, 0, 1]
    assert said["blast"]["removed"] == {}
    assert [said["rock"][k] for k in ("aimed", "answered", "unclear")] == [1, 0, 0]


@pytest.mark.parametrize(("why", "to", "cause", "left"), [
    ("destroy", "graveyard", by("Secret Plan", 90, 1), "opponent_card"),
    ("sacrifice", "graveyard", by("Secret Plan", 90, 1), "opponent_card"),
    ("sacrifice", "graveyard", by("Seer", 5), "sacrificed"),
    ("sacrifice", "graveyard", None, "sacrificed"),
    ("effect", "library", by("Secret Plan", 90, 1), "opponent_bounce"),
    ("effect", "hand", by("Seer", 5), "own_bounce"),
    ("effect", "exile", by("Seer", 5), "own_card"),
    ("destroy", "graveyard", None, "damage"),
    ("rule", "graveyard", None, "other"),
])
def test_how_a_permanent_left(why, to, cause, left):
    g = Play(("Bear", 10))
    g.enter("Bear", 10, cause=by("Seer", 5))  # put into play, not cast
    g.turn(4)
    g.leave("Bear", 10, to=to, why=why, cause=cause)
    f = g.facts()
    assert f["cards"]["bear"]["stays"] == [{"left": left, "turns": 2}]
    assert f["cards"]["bear"]["played"] is False
    own = cause and cause["seat"] == 0 and to in ("graveyard", "exile")
    assert f["cards"].get("seer", {"own_creatures_lost": 0})["own_creatures_lost"] == (1 if own else 0)


def test_a_blink_loses_nothing_and_does_not_end_the_stay():
    g = Play()
    g.enter("Bear", 10)
    g.turn(4)
    g.leave("Bear", 10, to="exile", why="effect", cause=by("Seer", 5))
    g.enter("Bear", 10, cause=by("Seer", 5))
    g.turn(2)
    f = g.facts("Bear")
    assert f["cards"]["bear"]["stays"] == [{"left": "still_there", "turns": 3}]
    assert f["cards"]["seer"]["own_creatures_lost"] == 0


def test_an_exile_that_lets_go_took_nothing_away():
    g = Play()
    for id_ in (70, 71):
        g.enter("Giant", id_, seat=1)
        g.leave("Giant", id_, 1, to="exile", why="effect", cause=by("Seer", 5))
    g.turn(4)
    g.enter("Giant", 70, seat=1, cause=by("Seer", 5))
    said = g.facts()["cards"]["seer"]["recorded"]
    assert (said["removed"], said["removed_priced"], said["removed_mana_value"]) == ({"exiled": 1}, 1, 5)


def test_a_player_who_is_out_takes_their_cards_along():
    def stays(battlefield):
        g = Play()
        g.enter("Bear", 10)
        g.turn(4)
        g.add("end", winner=1, battlefield=battlefield)
        return g.read(g.events)["cards"]["bear"]["stays"]

    assert stays([{"seat": 1, "cards": ["Giant"]}]) == [{"left": "out_of_game", "turns": 2}]
    assert stays([]) == [{"left": "unknown", "turns": None}], "the match was closed without its board"
    taken = [{"seat": 0, "cards": ["Rock"]}, {"seat": 1, "cards": ["Bear"]}]
    assert stays(taken) == [{"left": "unknown", "turns": None}]


def test_what_counts_as_a_land_drop():
    g = Play(("Tower", 1), ("Grove Sage", 2), ("Tower", 3), ("Bear", 4))
    g.enter("Tower", 1)
    g.enter("Grove Sage", 2)  # its back face
    g.enter("Tower", 3, cause=by("Rock", 9))  # fetched
    g.enter("Bear", 4)  # by a card with no name
    g.turn(1)
    f = g.facts()
    assert (f["lands_played"], f["cards"]["grove sage"]["played"]) == ([2], True)
    assert (f["cards"]["bear"]["played"], f["hand"]["cards"]["bear"]["in_play"]) == (False, True)
    g.events.pop()
    g.turn(1)
    assert g.facts()["mana_turns"] == [[3, 0, 3]]


def test_a_card_the_site_has_no_data_on_is_not_known_rather_than_zero():
    g = Play(("Mystery", 1), ("Bear", 2))
    g.lands(2)
    g.turn(2)
    f = g.facts()
    assert f["hand"]["lands_in_hand"] == []
    assert (f["hand"]["cards"]["mystery"]["playable"], f["hand"]["cards"]["bear"]["playable"]) == (None, 1)
    assert script.needs_replay(f)
    g = Play(("Bear", 2))
    g.enter("Mystery", 1, cause=by("Rock", 9))  # maybe a land
    g.turn(2)
    f = g.facts()
    assert (f["hand"]["cards"]["bear"]["playable"], f["mana_turns"]) == (None, [])
    assert not script.needs_replay(f)


def test_a_log_that_starts_at_a_saved_board_is_read_as_an_old_one():
    g = Play(("Bear", 10))
    events = [e | {"turn": 5} if e["t"] == "turn" else e for e in g.end()]
    f = Play.read(events)
    assert (f["full_events"], "hand" in f) == (False, False)


def test_life_drained():
    g = Play()
    g.add("drain", seat=0, card="Seer", id=5, amount=2, target={"kind": "player", "seat": 1})
    g.add("drain", seat=1, card="Giant", id=70, amount=9, target={"kind": "player", "seat": 0})
    cards = g.facts()["cards"]
    assert cards["seer"]["recorded"]["drained"] == 2
    assert "giant" not in cards


# --- bounces in the older reading, and the totals ------------------------------------------------

def test_a_bounce_is_not_a_creature_lost_in_the_older_events_either():
    cast = {"t": "cast", "turn": 1, "seat": 0, "card": "Wurm", "id": 10}
    gone = {"t": "leave", "turn": 6, "seat": 0, "id": 10, "creature": True, "to": "hand",
            "cause": by("Wipe", 11)}
    deck = {"t": "deck", "seat": 0, "cards": ["Wurm", "Wipe"]}
    cards = facts_of([deck, cast, gone, {"t": "end", "winner": 1, "battlefield": []}])["cards"]
    assert cards["wurm"]["stays"] == [{"left": "own_bounce", "turns": 2}]
    assert "wipe" not in cards


def a_busy_game():
    g = Play(("Bear", 10), ("Bolt", 11), ("Seer", 5), theirs=[("Giant", 70), ("Secret Plan", 90)])
    g.lands(3)
    g.cast("Bear", 10, mana=2)
    g.enter("Bear", 10)
    g.turn()
    g.draw("Secret Plan", 91, seat=1)
    g.cast("Giant", 70, mana=5, seat=1)
    g.enter("Giant", 70, seat=1)
    g.enter("Secret Plan", 95, seat=1, token=True, cause=by("Secret Plan", 91, 1))
    g.add("drop", seat=1, card="Secret Plan", id=90, to="graveyard", cause=by("Seer", 5))
    g.cast("Bolt", 11, mana=1, targets=[target(70)])
    g.hit("Bolt", 11, 5, 70)
    g.leave("Giant", 70, 1)
    g.leave("Bear", 10, to="hand", why="effect", cause=by("Secret Plan", 91, 1))
    g.leave("Secret Plan", 95, 1, to="hand", why="effect", cause=by("Seer", 5))
    g.turn()
    g.cast("Seer", 5, mana=2, targets=[target(91, "spell")])
    g.add("counter", seat=1, card="Secret Plan", id=91, by=by("Seer", 5))
    g.add("fizzle", seat=1, card="Secret Plan", id=91)
    g.add("drain", seat=0, card="Seer", id=5, amount=2, target={"kind": "player", "seat": 1})
    g.add("life", turn=g.table_turn, seat=0, card="Seer", id=5, amount=2)
    g.draw("Rock", 12, cause=by("Seer", 5))
    return g.end("Seer")


def as_before(events):
    """The same game as an older server writes it."""
    out = []
    for e in events:
        if e["t"] in NEW or (e["t"] == "leave" and e["to"] in ("hand", "library")):
            continue
        extra = {"cast": ("mana", "by", "x", "from", "targets"), "leave": ("card", "why")}.get(e["t"], ())
        out.append({k: v for k, v in e.items() if k not in extra})
    return out


def test_the_stored_totals_are_the_same_with_and_without_the_new_events():
    seats = [{"index": 0, "person": "1"}, {"index": 1, "person": "deck:Rebels"}]
    events = a_busy_game()
    assert {e["t"] for e in events} >= NEW
    totals = card_stats.fold(seats, events)
    assert totals == card_stats.fold(seats, as_before(events))
    assert (totals["1"]["Bolt"]["kills"], totals["1"]["Seer"]["life"]) == (1, 2)
    shared = _fixture()
    old = shared["events"]
    new = [e for e in events if e["t"] in NEW] * len(old)
    mixed = [e for pair in zip(old, new, strict=False) for e in pair]
    assert card_stats.fold(shared["seats"], mixed) == shared["stats"]


# --- over the API --------------------------------------------------------------------------------

def test_a_report_mixes_games_of_every_kind_and_says_how_many(table):  # noqa: F811
    events = json.loads(json.dumps(a_busy_game()).replace("Tower", "Island"))  # a card the site knows
    table["play"](events=events)
    table["play"](events=as_before(events))
    out = read(table)
    group = out["vs_bots"]
    counted = {k: group["games"][k] for k in ("counted", "full_events", "old_events", "log_only",
                                              "hand_known", "with_replay")}
    assert counted == {"counted": 2, "full_events": 1, "old_events": 1, "log_only": 0, "hand_known": 1,
                       "with_replay": 0}
    seer = next(c for c in group["cards"] if c["name"] == "Seer")
    assert (seer["listed"], seer["hand_known"], seer["seen"], seer["cast"]["n"]) == (2, 1, 1, 1)
    assert (seer["casts"], seer["impact"]["games"], seer["impact"]["cards_drawn"]) == (2, 2, None)
    said = seer["recorded"]
    assert (said["games"], said["casts"], said["cards_drawn"]) == (1, 1, 1)
    assert group["mana"]["spells"] == {"games": 1, "own_turns": 1, "lands_in_play": 3, "mana_spent": 3,
                                       "lands_no_spell_used": 3}
    again = read(table, games=1)
    recounted = efficiency.report(again["game_facts"], again["card_info"], again["commander_key"])
    assert json.loads(json.dumps(recounted["vs_bots"])) == group


def test_nobody_is_told_what_another_seat_held(table):  # noqa: F811
    """Two people, each with cards of their own name in hand, drawn, dropped and named as a cause."""
    friend, deck = table["friend"].id, table["friend_deck"]
    conn = db.connect(table["db_path"])
    name = conn.execute("SELECT name FROM decks WHERE id = ?", (deck,)).fetchone()[0]
    conn.close()
    g = Play()
    g.events, g.table_turn = [], 0
    both = (0, "Mine"), (1, "Theirs")
    for seat, who in both:
        g.add("deck", seat=seat,
              cards=[f"{who} {what}" for what in ("Held", "Drawn", "Dropped", "Shown", "Cast")])
    for seat, who in both:
        g.add("hand", seat=seat, cards=[f"{who} Held", f"{who} Dropped"],
              ids=[seat * 100 + 1, seat * 100 + 2], mulligans=0)
    g.turn()
    for seat, who in both:
        other, them = both[1 - seat]
        does = by(f"{them} Shown", other * 100 + 9, other)
        g.draw(f"{who} Drawn", seat * 100 + 3, seat=seat, cause=does)
        g.add("drop", seat=seat, card=f"{who} Dropped", id=seat * 100 + 2, to="graveyard", cause=does)
        g.enter(f"{who} Shown", seat * 100 + 9, seat=other, cause=does)
        g.cast(f"{who} Cast", seat * 100 + 4, mana=1, seat=seat, made={str(other * 100 + 3): 1},
               targets=[target(other * 100 + 9, seat=other)])
        g.add("counter", seat=seat, card=f"{who} Cast", id=seat * 100 + 4, by=does)
        g.leave(f"{who} Shown", seat * 100 + 9, seat, to="hand", why="effect", cause=does)
    events = g.end()
    match = table["play"](people=("1", str(friend)), opponents=[{"name": "Alex", "deck": name}],
                          events=events, log=["Turn: Turn 1 (Owner)", "Turn: Turn 2 (Alex)"])
    for deck_id, who, own, other in ((table["keen"], 1, "Mine", "Theirs"), (deck, friend, "Theirs", "Mine")):
        client = person(table, who)
        answer = client.get(f"{API}/decks/{deck_id}/efficiency", params={"games": 1})
        assert answer.status_code == 200
        assert answer.json()["with_humans"]["games"]["full_events"] == 1
        assert f"{own} Held" in answer.text
        assert other.casefold() not in answer.text.casefold()
        not_theirs = table["keen"] if deck_id == deck else deck
        assert client.get(f"{API}/decks/{not_theirs}/efficiency", params={"games": 1}).status_code == 403
        listed = client.get(f"{API}/games").text
        assert match in listed
        assert not {"Mine", "Theirs"} & set(listed.replace('"', " ").split())
        page = client.get("/play/stats").text
        assert f"{other} Held" not in page
