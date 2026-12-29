"""The skill's replay.load(): a game's states, card moves, counters and log, on a small made-up game, and the
replays it keeps on disk."""

import pytest

from mtgtracker import db
from mtgtracker.play import games, replays
from tests.test_api import person, two_users, world  # noqa: F401
from tests.test_skill_replay import ANN, BOB, CLIENT_ID, CMD, MATCH, Table, _api, a_game, replay

SPELL, ROCK = 70, 71


def details(table, id_, **more):
    table.cards[id_] |= more


def game(table, seat=1):
    return replay.Game(replays.project(table.end(), seat))


def locked_away():
    """Ann's commander puts a card from her hand in exile with three time counters, and each activation takes
    one off. She undoes one activation. The table is three turns further before the card is back."""
    t = Table()
    t.card(SPELL, "Big Sphinx", "hand")
    t.send(full=True)

    def activate(counters):
        t.say("STACK_ADD", "Ann activated Test Dragon")
        t.send()
        t.move(SPELL, "exile")
        details(t, SPELL, name="Big Sphinx", counters={"time": counters} if counters else {})
        t.say("STACK_RESOLVE", "Test Dragon (100) - Ann exiles a card")
        t.send()

    def phase(name, step):
        t.say("PHASE", f"{name}'s {step}")
        t.send()

    t.begin(1, "Bob")
    t.begin(2, "Ann")
    phase("Ann", "Main phase, precombat")
    activate(3)
    t.begin(3, "Bob")
    phase("Bob", "End step")
    activate(2)
    before = t.saved()
    activate(1)
    t.rewind(before)
    t.begin(4, "Ann")
    phase("Ann", "Upkeep step")
    activate(1)
    phase("Ann", "Main phase, precombat")
    activate(0)
    t.move(SPELL, "stack")
    t.say("STACK_ADD", "Ann cast Big Sphinx")
    t.send()
    t.move(SPELL, "battlefield")
    t.send()
    return t


def path(moves):
    return [(m.from_zone, m.to_zone) for m in moves]


def test_when_a_card_was_locked_away_when_it_came_back_and_the_activations_between():
    """The example in SKILL.md."""
    g = game(locked_away())
    away, back, entered = g.moves("Big Sphinx")
    assert path([away, back, entered]) == [("hand", "exile"), ("exile", "stack"), ("stack", "battlefield")]
    assert (away.my_turn, away.table_turn, away.is_my_turn) == (1, 2, True)
    assert (back.my_turn, back.table_turn, back.is_my_turn) == (2, 4, True)
    assert away.when == "my turn 1 (table turn 2), None"  # this made-up game's boards have no phase
    used = g.log(type="STACK_ADD", contains="activated Test Dragon")
    assert sum(away.ms < use.ms <= back.ms for use in used) == 3
    assert [(c.my_turn, c.is_my_turn, c.zone, c.counters) for c in g.counters("Big Sphinx")] == [
        (1, True, "exile", {"time": 3}), (1, False, "exile", {"time": 2}), (2, True, "exile", {"time": 1}),
        (2, True, "exile", {})]


def test_undone_plays_are_left_out_unless_asked_for():
    g = game(locked_away())
    used = {"type": "STACK_ADD", "contains": "activated"}
    assert (len(g.log(**used)), len(g.log(**used, undone=True))) == (4, 5)
    assert [e.undone for e in g.log(**used, undone=True)] == [False, False, True, False, False]
    counters = [(c.counters.get("time"), c.undone) for c in g.counters(SPELL, undone=True)]
    assert counters == [(3, False), (2, False), (1, True), (1, False), (None, False)]
    assert len(g.states(undone=True)) - len(g.states()) == 2
    assert not any(s.undone for s in g.states())
    assert [e.message for e in g.log()] == g.lines[-1]["result"]["log"]


@pytest.mark.parametrize("filler", [0, 90])
def test_the_log_is_the_reports_own(filler):
    lines = replays.project(a_game(filler).end(), 1)
    theirs = replay.log_part(lines, (0, float("inf")), set())["log"]
    ours = [(e.type, e.message, e.table_turn, e.my_turn, e.is_my_turn, e.by)
            for e in replay.Game(lines).log()]
    keys = ("type", "message", "table_turn", "your_turn", "yours", "by")
    assert ours == [tuple(e[k] for k in keys) for e in theirs]


def test_going_back_is_no_move_even_from_a_play_the_log_had_not_named_yet():
    t = Table()
    t.card(SPELL, "Quick Bolt", "hand")
    t.send(full=True)
    t.begin(1, "Ann")
    before = t.saved()
    t.move(SPELL, "stack")  # announced: the log has no line yet, so the undo cuts nothing from before it
    t.send()
    t.say("STACK_ADD", "Ann cast Quick Bolt")
    t.send()
    t.move(SPELL, "graveyard")
    t.send()
    t.rewind(before)
    t.begin(2, "Bob")
    g = game(t)
    assert g.moves() == []
    assert {c.name for s in g.states() for c in s.me.hand} == {"Quick Bolt"}
    assert not any(s.me.graveyard for s in g.states())
    assert path(g.moves("Quick Bolt", undone=True)) == [("hand", "stack"), ("stack", "graveyard")]


def test_the_two_turn_numbers():
    g = game(a_game())
    assert {(s.table_turn, s.my_turn, s.is_my_turn) for s in g.states()} == {
        (0, 0, False), (1, 0, False), (2, 1, True), (3, 1, False), (4, 2, True), (5, 2, False), (6, 3, True),
        (7, 3, False)}
    assert {s.table_turn for s in g.states(my_turn=2)} == {4}
    assert {s.table_turn for s in g.states(my_round=2)} == {4, 5}
    assert {s.table_turn for s in g.states(my_turn=range(2, 4))} == {4, 6}
    assert {s.my_turn for s in g.states(table_turn=2)} == {1}
    assert g.states(my_turn=9) == []
    first, last = g.states(my_turn=2)[0], g.log(table_turn=7)[-1]
    assert first.when.startswith("my turn 2 (table turn 4)")
    assert last.when.startswith("after my turn 3 (table turn 7)")


def test_the_table_at_a_moment():
    t = locked_away()
    details(t, SPELL, typeLine="Creature — Sphinx", types=["Creature"], manaCost="{2}{U}{U}", power=5,
            toughness=6)
    t.card(ROCK, "Mountain", "battlefield")
    details(t, ROCK, typeLine="Basic Land — Mountain", types=["Land"], manaCost="", tapped=True)
    t.card(72, "Bear", "battlefield", BOB, controller=ANN)
    details(t, 72, types=["Creature"], sick=True, keywords=["trample"], counters={"+1/+1": 2}, token=True,
            controllerId=ANN)
    t.players[BOB]["life"] = 31
    t.send()
    now = game(t).states()[-1]
    assert (now.me.name, now.me.life, now.me.library, now.me.out) == ("Ann", 40, 90, False)
    assert [(p.name, p.life) for p in now.opponents] == [("Bob", 31)]
    sphinx, bear = now.me.creatures
    assert (sphinx.name, sphinx.mana_value, sphinx.power, sphinx.toughness, sphinx.type_line) == (
        "Big Sphinx", 4, 5, 6, "Creature — Sphinx")
    assert (bear.owner, bear.controller, bear.sick, bear.keywords, bear.counters, bear.token) == (
        "Bob", "Ann", True, ("trample",), {"+1/+1": 2}, True)
    [mountain] = now.me.lands
    assert (mountain.mana_value, mountain.tapped) == (0, True)
    assert [c.name for c in now.me.command] == ["Test Dragon"]
    assert now.me.command[0].mana_value is None, "no cost shown"
    assert len({sphinx, bear, mountain}) == 3


def test_phases():
    """A board's phase is the replay's; a log entry's comes from the PHASE lines before it, since one board
    can carry entries of several."""
    t = Table()
    t.send(full=True)
    t.say("TURN", "Turn 1 (Ann)")
    t.say("PHASE", "Ann's Main phase, precombat")
    t.say("LAND", "Ann played Mountain (71)")
    t.say("PHASE", "Ann's Combat Damage Step")
    t.say("DAMAGE", "Test Dragon (100) deals 5 combat damage to Bob.")
    t.send()
    t.lines[-1]["m"]["game"]["phase"] = "COMBAT_DAMAGE"
    del t.lines[-1]["m"]["game"]["turn"]
    t.send()
    del t.lines[-1]["m"]["game"]  # nothing of it changed
    g = game(t)
    assert [(e.type, e.phase) for e in g.log()] == [
        ("TURN", "UNTAP"), ("PHASE", "MAIN1"), ("LAND", "MAIN1"), ("PHASE", "COMBAT_DAMAGE"),
        ("DAMAGE", "COMBAT_DAMAGE")]
    assert [s.phase for s in g.states()] == [None] + ["COMBAT_DAMAGE"] * 3
    assert [e.type for e in g.log(phase="MAIN1", my_turn=1)] == ["PHASE", "LAND"]
    assert [e.by for e in g.log(type="DAMAGE")] == ["Ann"]


def test_moves_between_zones_the_replay_does_not_show_whole():
    t = Table()
    t.card(SPELL, "Quick Bolt", "hand")
    t.send(full=True)
    t.begin(1, "Ann")
    t.move(SPELL, None)  # being paid for
    t.send()
    t.move(SPELL, "stack")
    t.say("STACK_ADD", "Ann cast Quick Bolt")
    t.send()
    t.move(SPELL, "other")  # on its way
    t.send()
    t.move(SPELL, "graveyard")
    t.send()
    t.say("STACK_RESOLVE", "Shuffle your graveyard into your library.")
    t.move(SPELL, "library")
    t.send()
    del t.cards[SPELL]
    t.lines.append({"ms": 99, "m": {"t": "state", "seq": 99, "full": False, "removedCards": [SPELL]}})
    t.say("PHASE", "Ann's End step")
    t.card(SPELL, "Quick Bolt", "hand")
    t.send()
    g = game(t)
    assert path(g.moves("quick bolt")) == [
        ("hand", "stack"), ("stack", "graveyard"), ("graveyard", None), (None, "hand")]
    assert g.moves("Never Seen") == []


@pytest.mark.parametrize("through", [[None], ["stack"], [None, "stack"], ["stack", None]])
@pytest.mark.parametrize("undo", [False, True])
def test_a_cast_that_was_called_off_is_no_move(through, undo):
    """By an undo too, which has no log line to take back then."""
    t = Table()
    t.card(SPELL, "Quick Bolt", "hand")
    t.send(full=True)
    t.begin(1, "Ann")
    before = t.saved()
    for zone in through:
        t.move(SPELL, zone)
        t.send()
    if undo:
        t.rewind(before)
    else:
        t.move(SPELL, "hand")
        t.send()
    assert game(t).moves() == []


def test_a_spell_returned_from_the_stack_did_move():
    t = Table()
    t.card(SPELL, "Quick Bolt", "hand")
    t.send(full=True)
    t.begin(1, "Ann")
    t.move(SPELL, "stack")
    t.say("STACK_ADD", "Ann cast Quick Bolt")
    t.send()
    t.say("STACK_ADD", "Bob cast Remand targeting [Quick Bolt]")
    t.say("STACK_RESOLVE", "Return target spell to its owner's hand.")
    t.move(SPELL, "hand")
    t.send()
    assert path(game(t).moves()) == [("hand", "stack"), ("stack", "hand")]


def test_a_name_finds_the_card_and_not_what_copies_it():
    t = Table()
    t.card(SPELL, "Big Sphinx", "hand")
    t.card(ROCK, "Clone", "hand")
    t.send(full=True)
    t.begin(1, "Ann")
    t.move(SPELL, "battlefield")
    t.card(ROCK, "Big Sphinx", "battlefield")
    t.card(72, "Dragon Token", "battlefield")
    t.send()
    t.card(SPELL, "Sphinx Unbound", "battlefield")  # its other face
    t.send()
    t.move(SPELL, "graveyard")
    t.send()
    g = game(t)
    assert {m.card.id for m in g.moves("Big Sphinx")} == {SPELL}
    assert {m.card.id for m in g.moves("Clone")} == {ROCK}
    assert {m.card.id for m in g.moves("Dragon Token")} == {72}
    assert {m.card.id for m in g.moves("Big Sphinx // Sphinx Unbound")} == {SPELL}
    assert g.moves(ROCK) == g.moves("Clone")


def test_what_the_seat_could_not_see_has_no_name():
    t = Table()
    t.send(full=True)
    morph = {"faceDown": True, "power": 2, "toughness": 2}
    for id_, zone, more in ((80, "hand", {}), (81, "battlefield", morph)):
        t.card(id_, "Bob's Secret", zone, BOB)
        t.cards[id_] |= more | {"text": "Secret text", "manaCost": "{9}"}
    t.cards[80]["as"] = {"1": {**t.cards[80], "hidden": True, "name": "", "text": "", "manaCost": ""}}
    t.begin(1, "Bob")
    g = game(t)
    [bob] = g.states()[-1].opponents
    assert [str(c) for c in bob.hand + bob.battlefield] == ["a hidden card", "a face-down card"]
    for c in bob.hand + bob.battlefield:
        assert (c.hidden, c.text, c.mana_cost, c.mana_value) == (True, "", "", None)
    assert bob.battlefield[0].power == 2
    assert "Secret" not in "".join(map(str, g.moves()))
    assert g.moves("Bob's Secret") == []


def test_what_the_game_keeps_in_the_command_zone_is_no_card():
    t = Table()
    t.send(full=True)
    t.card(90, "Test Dragon (100)'s Effect", "command")
    details(t, 90, typeLine="")
    t.players[ANN]["zones"]["command"] = [CMD]
    t.begin(1, "Ann")
    g = game(t)
    assert [c.name for c in g.states()[-1].me.command] == ["Test Dragon"]
    assert g.moves() == []


def test_everyones_view_has_no_seat_to_ask_about():
    with pytest.raises(SystemExit, match="isn't from a seat"):
        game(a_game(), seat=None)


# --- what is kept on disk ---------------------------------------------------------

@pytest.fixture
def site(world, cache_dir, monkeypatch):  # noqa: F811
    """Ann's finished game on the site, asked about as Ann; `site(status)` changes how it ended."""
    friend = world["friend"]
    conn = db.connect(world["db_path"])
    games.record_start(conn, match_id=MATCH, host_id=1, format="commander", deck_id=None, deck_name="Bears",
                       opponents=[{"name": "Ann", "deck": "Dragons"}], ticket=None)
    games.record_result(conn, {
        "matchId": MATCH, "status": "finished", "winner": "Bob", "turn": 7, "events": [],
        "seats": [{"index": 0, "person": "1"}, {"index": 1, "person": str(friend.id)}]})
    conn.close()

    def ended(status="finished"):
        lines = a_game().end(status=status)
        games.save_replay(world["db_path"], MATCH, None, replays.write(lines))
    ended()
    client = person(world, 1)
    client.cookies.clear()

    def ask_as(user_id):
        _api.set_client(client, _api.Config("http://testserver", "", "", str(user_id), CLIENT_ID))
    ask_as(friend.id)
    ended.ask_as, ended.kept, ended.downloads = ask_as, cache_dir / "replays", []
    real = _api.download_with_headers
    monkeypatch.setattr(_api, "download_with_headers", lambda p: (ended.downloads.append(p), real(p))[1])
    yield ended
    _api.set_client(None, None)


def test_a_finished_game_is_downloaded_once(site, capsys):
    first = replay.load(MATCH)
    again = replay.load(MATCH)
    assert (first.id, first.me, first.status, first.winner) == (MATCH, "Ann", "finished", "Bob")
    assert again.lines == first.lines
    replay.main([MATCH])
    assert "You: Ann" in capsys.readouterr().out
    assert site.downloads == [f"/games/{MATCH}/replay"]
    [kept] = site.kept.iterdir()  # and no half-written file beside it
    assert kept.name.startswith(f"{MATCH}-own-")
    replay.load(MATCH, fresh=True)
    replay.main([MATCH, "--fresh"])
    assert len(site.downloads) == 3


def test_each_seat_and_each_person_has_their_own(site):
    assert replay.load(MATCH).me == "Ann"
    assert replay.load(MATCH, seat=0).me == "Bob"
    site.ask_as(1)
    assert replay.load(MATCH).me == "Bob"
    assert len(list(site.kept.iterdir())) == len(site.downloads) == 3


@pytest.mark.parametrize("status", ["ended", "abandoned", None])
def test_a_game_without_a_result_is_not_kept(site, status):
    site(status)
    replay.load(MATCH)
    replay.load(MATCH)
    assert len(site.downloads) == 2
    assert not site.kept.exists()


def test_a_replay_the_site_calls_unfinished_is_not_kept(site, monkeypatch):
    real = _api.download_with_headers
    monkeypatch.setattr(_api, "download_with_headers", lambda p: (real(p)[0], {"cache-control": "no-store"}))
    replay.load(MATCH)
    assert not site.kept.exists()


def test_a_damaged_copy_is_downloaded_again_and_the_cache_can_be_cleared(site, capsys):
    replay.load(MATCH)
    [kept] = site.kept.iterdir()
    kept.write_bytes(kept.read_bytes()[:50])
    assert replay.load(MATCH).me == "Ann"
    assert len(site.downloads) == 2
    assert replay.Game(replay.read(kept.read_bytes())).me == "Ann"
    replay.main(["--clear-cache", "f" * 16])
    assert kept.exists()
    replay.main(["--clear-cache"])
    assert capsys.readouterr().out == "forgot 0 kept replay(s)\nforgot 1 kept replay(s)\n"
    assert not kept.exists()


def test_the_kept_name_never_leaves_the_folder(site):
    with pytest.raises(_api.ApiError):
        replay.load("../../evil")
    assert not site.kept.exists()
