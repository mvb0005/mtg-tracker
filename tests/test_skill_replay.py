"""The skill's replay.py: a small made-up game, recorded the way the game server records one (its
PROTOCOL.md "Replays"), and what the script says about it."""

import gzip
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import replay  # noqa: E402

from mtgtracker import db  # noqa: E402
from mtgtracker.play import games, replays  # noqa: E402
from tests.test_api import person, two_users, world  # noqa: E402, F401
from tests.test_system_user import CLIENT_ID  # noqa: E402

MATCH = "00000000000000ab"
BOB, ANN = 7, 8  # player ids; Ann sits in seat 1, and hers is the seat reported on
CMD, BEAR, HYDRA = 100, 60, 200


class Table:
    """Records a game: the board changes between sends, and each `send` is the next state message."""

    def __init__(self):
        self.players = {i: {"id": i, "name": name, "life": 40, "libraryCount": 90, "hasLost": False,
                            "zones": {"hand": []}}
                        for i, name in ((BOB, "Bob"), (ANN, "Ann"))}
        self.players[ANN]["commanders"] = [{"cardId": CMD, "casts": 0, "tax": 0}]
        self.cards = {}
        self.log, self.sent, self.seq, self.turn = [], 0, 0, 0
        self.lines = [{
            "replay": 2, "matchId": MATCH, "version": 2, "caps": [], "format": "commander", "startedAt": "x",
            "seats": [{"index": 0, "kind": "ai", "name": "Bob", "deck": "Bears"},
                      {"index": 1, "kind": "human", "name": "Ann", "deck": "Dragons"}],
        }]
        self.card(CMD, "Test Dragon", "command")

    def card(self, id_, name, zone, owner=ANN, controller=None):
        self.cards[id_] = {"id": id_, "name": name, "zone": zone, "hidden": False, "ownerId": owner,
                           "controllerId": controller or owner}
        hand = self.players[owner]["zones"]["hand"]
        if zone == "hand" and id_ not in hand:
            hand.append(id_)
        elif zone != "hand" and id_ in hand:
            hand.remove(id_)

    def move(self, id_, zone, **kw):
        self.card(id_, self.cards[id_]["name"], zone, self.cards[id_]["ownerId"], **kw)

    def say(self, type_, message):
        self.log.append({"type": type_, "message": message})

    def state(self, full):
        self.seq += 1
        m = {"t": "state", "seq": self.seq, "full": full, "game": {"turn": self.turn, "localPlayerIds": []},
             "players": list(self.players.values()), "cards": list(self.cards.values())}
        if full:
            m |= {"logAppend": self.log[-replay.LOG_WINDOW:], "logReset": True}
        elif self.log[self.sent:]:
            m["logAppend"] = self.log[self.sent:]
        self.sent = len(self.log)
        return json.loads(json.dumps(m))

    def send(self, full=False):
        self.lines.append({"ms": self.seq, "m": self.state(full)})

    def begin(self, turn, name, filler=0):
        self.turn = turn
        self.say("TURN", f"Turn {turn} ({name})")
        for n in range(filler):
            self.say("PHASE", f"{name}'s step {turn}.{n}")
        self.send()

    def saved(self):
        return json.loads(json.dumps([self.players, self.cards, self.log, self.turn]))

    def rewind(self, saved):
        players, cards, self.log, self.turn = json.loads(json.dumps(saved))
        self.players = {int(k): v for k, v in players.items()}
        self.cards = {int(k): v for k, v in cards.items()}
        self.send(full=True)
        self.lines.append({"ms": self.seq, "s": 1, "m": {"t": "notice", "title": "Rewound", "message": "x"}})

    def end(self, winner="Bob", status="finished"):
        result = {"status": status, "winner": winner, "turn": self.turn,
                  "log": [e["message"] for e in self.log]}
        self.lines.append({"ms": self.seq, "snapshot": True, "result": result, "m": self.state(True)})
        return self.lines


def a_game(filler=0):
    """Ann mulligans, casts a spell and undoes it, loses her commander twice and dies on Bob's turn.
    `filler` log lines per turn push the early turns out of the log a full state carries."""
    t = Table()
    t.send(full=True)
    t.card(50, "Mulliganed Card", "hand")
    t.card(51, "Mountain", "hand")
    t.send()
    t.say("MULLIGAN", "Ann has mulliganed down to 2 cards.")
    t.move(50, "library")
    t.move(51, "library")
    t.send()
    for id_, name in ((51, "Mountain"), (52, "Quick Bolt"), (53, "Slow Wurm")):
        t.card(id_, name, "hand")
    t.say("MULLIGAN", "Ann has kept a hand of 3 cards")
    t.send()

    t.begin(1, "Bob", filler)
    t.card(BEAR, "Bear", "battlefield", BOB)
    t.say("STACK_ADD", "Bob cast Bear")
    t.send()

    t.begin(2, "Ann", filler)
    t.move(51, "battlefield")
    t.say("LAND", "Ann played Mountain (51)")
    t.send()
    before = t.saved()
    t.card(54, "Undone Draw", "hand")
    t.move(52, "stack")
    t.say("STACK_ADD", "Ann cast Quick Bolt targeting [Bob]")
    t.send()
    t.move(52, "graveyard")
    t.say("DAMAGE", "Quick Bolt (52) deals 3 non-combat damage to Bob.")
    t.send()
    t.rewind(before)
    t.card(CMD, "Test Dragon", "battlefield")
    t.players[ANN]["commanders"][0]["casts"] = 1
    t.say("STACK_ADD", "Ann cast Test Dragon")
    t.send()

    t.begin(3, "Bob", filler)
    t.move(52, None)  # being paid for: not on the stack yet, and not in the log
    t.send()
    t.move(52, "hand")  # ...and cancelled
    t.send()
    t.say("STACK_ADD", "Bob cast Doom targeting [Test Dragon (100)]")
    t.say("ZONE_CHANGE", "Test Dragon (100) was put into Graveyard from Battlefield.")
    t.move(CMD, "command")
    t.send()

    t.begin(4, "Ann", filler)
    t.move(CMD, "battlefield")
    t.players[ANN]["commanders"][0]["casts"] = 2
    t.say("STACK_ADD", "Ann cast Test Dragon")
    t.send()
    t.card(HYDRA, "Test Dragon Token", "battlefield", BOB)
    t.say("DAMAGE", "Test Dragon (100) deals 5 combat damage to Bob.")
    t.say("DAMAGE", "Test Dragon (100) deals 4 damage to Bear (60).")
    t.say("DAMAGE", "Bear (60) deals 2 damage to Test Dragon (100).")
    t.players[BOB]["life"] = 35
    t.players[BOB]["commanderDamage"] = [{"cardId": CMD, "name": "Test Dragon", "damage": 5}]
    t.send()

    t.begin(5, "Bob", filler)
    t.move(52, "graveyard")
    t.say("STACK_ADD", "Ann cast Quick Bolt targeting [Bob]")
    t.say("DAMAGE", "Quick Bolt (52) deals 3 non-combat damage to Bob.")
    t.send()
    t.say("STACK_ADD", "Bob cast Bounce targeting [Test Dragon (100)]")
    t.move(CMD, "hand")
    t.send()

    t.begin(6, "Ann", filler)
    t.move(CMD, "battlefield")
    t.say("STACK_ADD", "Ann cast Test Dragon")
    t.send()

    t.begin(7, "Bob", filler)
    t.say("DAMAGE", "Bear (60) deals 40 combat damage to Ann.")
    t.players[ANN] |= {"life": 0, "hasLost": True, "zones": {"hand": []}}
    for card in t.cards.values():
        if card["ownerId"] == ANN:
            card["zone"] = "other"
    t.send()
    return t


def ann(table):
    return replay.report(replays.project(table.end(), 1))


@pytest.mark.parametrize("filler", [0, 90])
def test_a_game_reads_the_same_however_long_its_log_is(filler):
    """With 90 lines a turn the closing board carries only the last turns, and the undo's board a window
    that starts inside the log."""
    table = a_game(filler)
    lines = replays.project(table.end(), 1)
    truth = lines[-1]["result"]["log"]
    assert [e["message"] for e in replay.track(lines)["log"]] == truth
    assert (len(truth) > replay.LOG_WINDOW) == bool(filler)
    r = replay.report(lines)
    assert (r["your_turns"], r["table_turns"], r["undos"], r["won"]) == (3, 7, 1, False)


GOLDEN = Path(__file__).parent / "fixtures" / "skill_replay_outputs.json"


def everything_it_says(filler):
    """Every kind of output for a_game(), as text lines and as data. The filler lines of a long log say nothing."""
    lines = replays.project(a_game(filler).end(), 1)
    report, log = replay.report(lines), replay.log_part(lines, (0, float("inf")), set())
    log["log"] = [e for e in log["log"] if e["type"] != "PHASE"]
    boards = [replay.board(lines, turn) for turn in range(1, 8)]
    return json.loads(json.dumps({
        "report": report, "report_text": replay.render(report).splitlines(),
        "log": log, "log_text": replay.render_log(log).splitlines(),
        "boards": boards, "boards_text": [replay.render_board(b).splitlines() for b in boards]}))


@pytest.mark.parametrize("filler", [0, 90])
def test_the_whole_output_stays_as_it_was(filler):
    """Written before replay.load() existed, so that sharing its code changes nothing here."""
    assert everything_it_says(filler) == json.loads(GOLDEN.read_text(encoding="utf-8"))[str(filler)]


def test_undone_plays_and_mulliganed_cards_are_not_counted():
    r = ann(a_game())
    assert r["mulligans"] == 1
    assert r["kept_hand"] == ["Mountain", "Quick Bolt", "Slow Wurm"]
    first, second, third = r["turns"]
    assert [c["card"] for c in first["played"]] == ["Mountain", "Test Dragon"]
    assert (first["table_turn"], first["damage_to_opponents"]) == (2, 0)
    assert [(c["card"], c["commander"]) for c in second["played"]] == [("Test Dragon", True)]
    assert [(c["card"], c["table_turn"]) for c in second["on_others_turns"]] == [("Quick Bolt", 5)]
    assert [c["card"] for c in third["played"]] == ["Test Dragon"]
    assert not {"Mulliganed Card", "Undone Draw"} & {s["card"] for s in r["hand"]}


def test_what_happened_to_the_commander():
    r = ann(a_game())
    assert r["commanders"] == [{"name": "Test Dragon", "casts": 2}]
    died, bounced = r["commander_left"]  # leaving the table with a player who is out isn't a removal
    assert (died["what"], died["table_turn"], died["your_turn"], died["yours"]) == ("died", 3, 1, False)
    assert died["before"] == ["Bob cast Doom targeting [Test Dragon (100)]"]
    assert (bounced["what"], bounced["table_turn"]) == ("returned to hand", 5)
    assert bounced["before"] == ["Bob cast Bounce targeting [Test Dragon (100)]"]


FLING = "As an additional cost to cast this spell, sacrifice a creature.\nFling deals damage."
ALTAR = "Sacrifice a creature: Add {C}{C}."
OUTLET = "{T}: Add {C}.\r\n\r\n{T}, Sacrifice a creature: You gain 1 life. (Not \"{1}: Draw a card.\")"


def how_it_left(*after, before=(), text=None, controller=ANN):
    """How the report says the commander left when these log entries follow its death. `text` is the rules
    text of the card called Thing."""
    t = Table()
    t.send(full=True)
    t.begin(1, "Ann")
    t.move(CMD, "battlefield")
    t.card(70, "Thing", "battlefield", controller)
    t.cards[70]["text"] = text
    t.send()
    for entry in before:
        t.say(*entry)
    t.say("ZONE_CHANGE", "Test Dragon (100) was put into Graveyard from Battlefield.")
    t.move(CMD, "graveyard")
    t.send()  # a board can come between a cost and what it paid for
    for entry in after:
        t.say(*entry)
    t.send()
    [left] = ann(t)["commander_left"]
    return left


def test_a_commander_sacrificed_for_your_own_spell_or_ability():
    doom = ("STACK_ADD", "Bob cast Doom targeting [Test Dragon (100)]")
    mana = ("MANA", "Swamp (9) - {T}: Add {B}.")
    for text, entry in (
        (FLING, ("STACK_ADD", "Ann cast Thing targeting [Bob]")),
        (FLING.replace("a creature", "an artifact or creature"), ("STACK_ADD", "Ann cast Thing")),
        (OUTLET, ("STACK_ADD", "Ann activated Thing")),
        (None, ("MANA", f"Thing (70) - {ALTAR}")),
    ):
        left = how_it_left(entry, before=[("STACK_ADD", "Bob cast Bear"), mana], text=text)
        assert (left["what"], left["before"]) == ("sacrificed to Thing", []), entry
    left = how_it_left(("STACK_ADD", "Ann cast Thing"), before=[doom, mana], text=FLING)
    assert left["before"] == [doom[1]], "what it was sacrificed in response to"
    left = how_it_left(("STACK_ADD", "Ann activated Test Dragon"), before=[mana])
    assert left["what"] == "sacrificed for its own ability"


def test_a_death_that_may_not_be_a_sacrifice_stays_a_death():
    cast, used = ("STACK_ADD", "Ann cast Thing"), ("STACK_ADD", "Ann activated Thing")
    egg = ("ZONE_CHANGE", "Egg (71) was put into Graveyard from Battlefield.")
    hit = ("DAMAGE", "Bear (60) deals 9 damage to Test Dragon (100).")
    for text, after in (
        (FLING, [egg, cast]),  # the egg was the cost
        (FLING, [("PHASE", "Ann's End step"), cast]),
        (FLING, [("STACK_ADD", "Bob cast Thing")]),
        ("As an additional cost to cast this spell, sacrifice a creature or pay {3}.", [cast]),
        ("As an additional cost to cast this spell, you may sacrifice a creature.", [cast]),
        ("Each player sacrifices a creature.", [cast]),
        (None, [cast]),
        ("{T}: Draw a card.", [used]),
        ("Sacrifice a creature: Scry 1.\r\n\r\n{T}: Draw a card.", [used]),  # which one was it?
        ("Sacrifice a creature: Scry 1.\r\n\r\nEquip {1}", [used]),
        ("Sacrifice this artifact: Draw a card.", [used]),
        (None, [("MANA", "Thing (70) - {T}, Sacrifice this token: Add one mana of any color.")]),
        (None, [("MANA", "Thing (70) - Sacrifice Thing: Add {C}.")]),
        (None, [("MANA", "Thing (70) - {T}: Add {C}.")]),
        (None, []),
    ):
        left = how_it_left(*after, before=[hit], text=text)
        assert (left["what"], left["before"]) == ("died", [hit[1]]), (text, after)
    altar = ("MANA", f"Thing (70) - {ALTAR}")
    assert how_it_left(altar, controller=BOB)["what"] == "died", "Bob's altar"
    assert how_it_left(cast, before=[cast, hit], text=FLING)["what"] == "died", "a copy costs nothing"


def test_a_commander_someone_takes():
    t = Table()
    t.send(full=True)
    t.begin(1, "Ann")
    t.move(CMD, "battlefield")
    t.send()
    t.move(CMD, "battlefield", controller=BOB)
    t.send()
    t.say("DAMAGE", "Test Dragon (100) deals 5 combat damage to Ann.")
    t.send()
    r = ann(t)
    assert [e["what"] for e in r["commander_left"]] == ["taken by Bob"]
    assert r["damage"]["to_yourself"] == 0, "Bob's, not hers"


def test_damage_is_credited_to_whoever_controlled_the_source():
    d = ann(a_game())["damage"]
    assert (d["to_opponents"], d["combat"], d["to_permanents"], d["unknown_source"]) == (8, 5, 4, 0)
    assert d["by_opponent"] == {"Bob": 8}
    assert d["commander"] == [{"commander": "Test Dragon", "to": "Bob", "damage": 5}]


def test_how_long_cards_sat_in_hand():
    hand = {(s["card"], s["opening_hand"]): s for s in ann(a_game())["hand"]}
    wurm = hand["Slow Wurm", True]
    assert (wurm["your_turns_waited"], wurm["left"]) == (3, None), "still there when Ann was out"
    bolt = hand["Quick Bolt", True]
    assert (bolt["your_turns_waited"], bolt["left"]) == (2, "played"), "a cancelled cast isn't leaving"
    assert (hand["Mountain", True]["your_turns_waited"], hand["Mountain", True]["left"]) == (0, "played")
    assert hand["Test Dragon", False]["left"] == "played"


@pytest.mark.parametrize(("cost", "value", "with_x"), [
    ("{2}{W/U}{B}", 4, 4), ("{X}{X}{R}", 1, 3), ("{0}", 0, 0), ("{10}{G/P}", 11, 11), ("{2/W}{S}{C}", 4, 4),
    ("{1}{R} // {4}{U}", 2, 2), ("", 0, 0),
])
def test_mana_values(cost, value, with_x):
    assert (replay.mana_value(cost), replay.mana_value(cost, x=1)) == (value, with_x)


def test_a_card_shuffled_away_and_drawn_again_was_not_in_hand_meanwhile():
    """A library isn't in the replay: the card just drops out, as it does while a spell is being paid for."""
    t = Table()
    t.send(full=True)
    t.card(52, "Quick Bolt", "hand")
    t.send()
    t.begin(1, "Ann")
    t.begin(2, "Bob")
    t.say("STACK_RESOLVE", "Each player shuffles their hand into their library.")
    t.move(52, None)
    t.send()
    for turn, name in ((3, "Ann"), (4, "Bob"), (5, "Ann"), (6, "Bob")):
        t.begin(turn, name)
    t.move(52, "hand")
    t.send()
    t.begin(7, "Ann")
    t.begin(8, "Bob")
    first, again = ann(t)["hand"]
    assert (first["your_turns_waited"], first["left"]) == (1, "left your hand")
    assert (again["drawn_table_turn"], again["your_turns_waited"], again["left"]) == (6, 1, None)


def test_the_kept_hand_when_its_board_comes_with_the_first_turn():
    t = Table()
    t.send(full=True)
    t.card(51, "Mountain", "hand")
    t.send()  # caught halfway through drawing the new hand
    t.card(52, "Quick Bolt", "hand")
    t.say("MULLIGAN", "Ann has kept a hand of 2 cards")
    t.begin(1, "Ann")
    t.card(53, "Slow Wurm", "hand")
    t.send()
    r = ann(t)
    assert r["kept_hand"] == ["Mountain", "Quick Bolt"]
    assert [s["opening_hand"] for s in r["hand"]] == [True, True, False]


def test_the_report_from_the_site(world, capsys):  # noqa: F811
    friend = world["friend"]
    conn = db.connect(world["db_path"])
    games.record_start(conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="Bears",
                       opponents=[{"name": "Ann", "deck": "Dragons"}], ticket=None)
    games.record_result(conn, {
        "matchId": MATCH, "status": "finished", "winner": "Bob", "turn": 7, "events": [],
        "seats": [{"index": 0, "person": "1"}, {"index": 1, "person": str(friend.id)}]})
    conn.close()
    games.save_replay(world["db_path"], MATCH, None, replays.write(a_game(90).end()))
    client = person(world, 1)
    client.cookies.clear()
    config = _api.Config("http://testserver", "", "", str(friend.id), CLIENT_ID)
    _api.set_client(client, config)
    try:
        replay.main([])
        listed = capsys.readouterr().out
        assert listed.startswith(MATCH)
        assert "Dragons vs Owner: lost to Bob, 7 table turns" in listed
        replay.main(["--deck", "999"])
        assert capsys.readouterr().out == "no games\n"
        replay.main([MATCH])
        text = capsys.readouterr().out
        assert "You: Ann, playing Dragons. 3 turns of your own (7 at the table)." in text
        assert "Test Dragon died, after your turn 1 (table turn 3)" in text
        assert "Slow Wurm: opening hand, waited 3 of your turns" in text
        replay.main([MATCH, "--seat", "0", "--json"])
        assert json.loads(capsys.readouterr().out)["you"] == "Bob"
    finally:
        _api.set_client(None, None)


@pytest.mark.parametrize("status", ["abandoned", "ended"])
def test_a_game_that_was_not_played_out_is_not_a_loss(world, capsys, status):  # noqa: F811
    table = Table()
    table.send(full=True)
    conn = db.connect(world["db_path"])
    games.record_start(conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="Dragons",
                       opponents=[{"name": "Bob", "deck": "Bears"}], ticket=None)
    games.record_result(conn, {
        "matchId": MATCH, "status": status, "winner": "Bob", "turn": 0, "summary": "Bob won on turn 0",
        "events": [], "seats": [{"index": 1, "person": "1"}]})
    conn.close()
    games.save_replay(world["db_path"], MATCH, None, replays.write(table.end(status=status)))
    client = person(world, 1)
    client.cookies.clear()
    _api.set_client(client, _api.Config("http://testserver", "", "", "1", CLIENT_ID))
    try:
        replay.main([])
        assert f"Dragons vs Bob: {status}\n" in capsys.readouterr().out
        replay.main([MATCH])
        assert capsys.readouterr().out.startswith(f"Game {MATCH} (commander, {status}): no result\n")
        replay.main([MATCH, "--json"])
        r = json.loads(capsys.readouterr().out)
        assert (r["status"], r["winner"], r["won"]) == (status, None, None)
    finally:
        _api.set_client(None, None)


def shown(capsys, tmp_path, table, *args):
    """What the script prints of Ann's replay."""
    file = tmp_path / "ann.jsonl.gz"
    file.write_bytes(replays.write(replays.project(table.end(), 1)))
    replay.main(["--file", str(file), *args])
    return capsys.readouterr().out


@pytest.mark.parametrize("filler", [0, 90])
def test_the_log_of_some_turns_leaves_undone_plays_out(capsys, tmp_path, filler):
    kinds = "stack_add,damage,LAND"
    assert shown(capsys, tmp_path, a_game(filler), "--log", "2-4", "--type", kinds) == """\
Your turn 1 (table turn 2)
  LAND          Ann played Mountain (51)
  STACK_ADD     Ann cast Test Dragon
After your turn 1 (table turn 3)
  STACK_ADD     Bob cast Doom targeting [Test Dragon (100)]
Your turn 2 (table turn 4)
  STACK_ADD     Ann cast Test Dragon
  DAMAGE        Test Dragon (100) deals 5 combat damage to Bob.  [Ann's]
  DAMAGE        Test Dragon (100) deals 4 damage to Bear (60).  [Ann's]
  DAMAGE        Bear (60) deals 2 damage to Test Dragon (100).  [Bob's]
"""


def test_log_ranges_and_types(capsys, tmp_path):
    def turns(*args):
        found = json.loads(shown(capsys, tmp_path, a_game(), "--json", "--log", *args))["log"]
        return sorted({e["table_turn"] for e in found})
    assert turns() == [0, 1, 2, 3, 4, 5, 6, 7]
    assert turns("6-") == [6, 7]
    assert turns("0") == [0]  # the mulligans
    assert shown(capsys, tmp_path, a_game(), "--log", "--type", "LIFE") == (
        "no such entries; this game's log has DAMAGE, LAND, MULLIGAN, STACK_ADD, TURN, ZONE_CHANGE\n")


def test_the_board_as_a_turn_began(capsys, tmp_path):
    table = a_game()
    assert shown(capsys, tmp_path, table, "--board", "5") == """\
After your turn 2 (table turn 5), Bob's, at its start

Bob: 35 life, 90 in library, 0 in hand
  in play: Bear, Test Dragon Token

Ann (you): 40 life, 90 in library, 2 in hand
  in play: Test Dragon, Mountain
  hand: Slow Wurm, Quick Bolt
  exile: nothing
"""
    with pytest.raises(SystemExit, match="no table turn 8; the game had 7"):
        shown(capsys, tmp_path, a_game(), "--board", "8")


def test_a_turn_that_was_taken_back_and_began_again_shows_its_second_start(capsys, tmp_path):
    t = Table()
    t.send(full=True)
    t.begin(1, "Bob")
    before = t.saved()
    t.card(70, "Undone Land", "battlefield")
    t.begin(2, "Ann")
    t.rewind(before)
    t.card(71, "Kept Land", "battlefield")
    t.begin(2, "Ann")
    out = shown(capsys, tmp_path, t, "--board", "2")
    assert "in play: Kept Land" in out
    assert "Undone Land" not in out


def test_the_board_never_names_what_the_seat_could_not_see(capsys, tmp_path):
    t = Table()
    t.send(full=True)
    unseen = {"hidden": True, "name": ""}

    def secret(id_, name, zone, owner, seen_by_ann, **more):
        """The table's file has every name; a seat that may not see a card has its own version of it."""
        t.card(id_, name, zone, owner)
        t.cards[id_] |= more
        if not seen_by_ann:
            t.cards[id_]["as"] = {"1": {k: v for k, v in t.cards[id_].items() if k != "as"} | unseen}
    secret(80, "Bob's Secret", "hand", BOB, False)
    secret(81, "Bob's Revealed Card", "hand", BOB, True)  # seen, but still his hand
    secret(82, "Bob's Morph", "battlefield", BOB, False, faceDown=True, power=2, toughness=2)
    secret(83, "Bob's Named Morph", "battlefield", BOB, True, faceDown=True)
    secret(84, "Bob's Exile", "exile", BOB, True)
    secret(85, "Ann's Locked Card", "exile", ANN, False, faceDown=True)
    secret(86, "Ann's Foretold Card", "exile", ANN, True, faceDown=True)
    secret(87, "Ann's Suspended Card", "exile", ANN, True, counters={"time": 3})
    t.begin(1, "Bob")
    text = shown(capsys, tmp_path, t, "--board", "1")
    assert "Bob: 40 life, 90 in library, 2 in hand\n" in text
    assert "\n  in play: a face-down card 2/2, a face-down card\n" in text
    assert "exile: a face-down card, Ann's Foretold Card, Ann's Suspended Card (3 time)\n" in text
    data = shown(capsys, tmp_path, t, "--board", "1", "--json")
    for name in ("Secret", "Revealed", "Morph", "Bob's Exile", "Locked"):
        assert name not in text + data


@pytest.mark.parametrize("args", [
    ["--log"], ["--board", "2"], [MATCH, "--type", "LAND"], [MATCH, "--log", "x"], ["--log", MATCH],
    [MATCH, "--log", "2", "--board", "2"],
])
def test_log_and_board_need_a_game_and_a_turn(args):
    with pytest.raises(SystemExit) as exc:
        replay.main(args)
    assert exc.value.code == 2


def test_a_draw_is_a_result():
    text = replay.render(replay.report(replays.project(a_game().end(winner=None), 1)))
    assert "(commander, finished): nobody won" in text


def test_a_downloaded_file_and_files_that_are_not_replays(tmp_path, capsys):
    lines = a_game().end()
    good, table, junk = tmp_path / "a.gz", tmp_path / "b.gz", tmp_path / "c.gz"
    good.write_bytes(replays.write(replays.project(lines, 1)))
    table.write_bytes(replays.write(lines))
    junk.write_bytes(gzip.compress(b"hello"))
    replay.main(["--file", str(good)])
    assert "WHAT YOU PLAYED" in capsys.readouterr().out
    everyone = tmp_path / "d.gz"
    everyone.write_bytes(replays.write(replays.project(lines, None)))
    for path in (table, junk, everyone):
        with pytest.raises(SystemExit, match="replay: "):
            replay.main(["--file", str(path)])
