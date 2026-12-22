"""Games with friends (mtgtracker/play), from each side of the table: the way back to your own seat, the
history and the replay of everyone who sat down, and ending a game others are in."""

from mtgtracker.play import lobbies

from .test_play import _deck, _friend, _lobby, _new_lobby, _start, forge  # noqa: F401 (fixture)
from .test_play_tables import cluster  # noqa: F401 (fixture)


def _shared_game(client, alex, alex_deck, db_path, starter=None):
    """Owner sits down first, then Alex, against an AI; `starter` (Owner) presses Start. The match's id."""
    code = _new_lobby(client)
    _lobby(client, code, deckId=_deck(db_path)["id"], opponents=["neyali"])
    _lobby(alex, code, deckId=alex_deck)
    return _lobby(starter or client, code, start=True).json()["started"]["matchId"]


def _tables(page):
    """The page's running games, each a chunk of HTML."""
    section = page.split('class="play-running"')[1].split("</section>")[0]
    return section.split('<div class="play-game">')[1:]


def test_a_friend_gets_back_to_their_own_seat(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    sam, _, _ = _friend(db_path, "Sam", "sam@example.com")
    _shared_game(client, alex, alex_deck, db_path)
    [game] = _tables(alex.get("/play").text)
    assert "You and Owner are playing." in game
    assert '<a class="btn primary" href="/play/table/m1/?ticket=' + "t11" * 4 + '">Rejoin game</a>' in game
    assert "Spectate" not in game
    assert "End" not in game, "ending it is still its host's"
    [game] = _tables(sam.get("/play").text)
    assert "Owner, Alex are playing." in game
    assert ">Spectate</a>" in game and "Rejoin" not in game
    assert "t1" not in game, "no seat's ticket"


def test_an_admin_in_a_friends_game_may_still_end_it(client, forge, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path, starter=alex)
    [game] = _tables(client.get("/play").text)
    assert "You and Alex are playing." in game
    assert "Rejoin game" in game and "End their game" in game


def test_your_own_seat_comes_before_other_games(client, cluster, db_path):  # noqa: F811
    alex, _, alex_deck = _friend(db_path)
    sam, _, sam_deck = _friend(db_path, "Sam", "sam@example.com")
    other = _start(sam, sam_deck, "neyali")["started"]["matchId"]
    ours = _shared_game(client, alex, alex_deck, db_path)
    for match in cluster.matches.values():
        match["watchTicket"] = "watch"
    first, second = _tables(alex.get("/play").text)
    assert f"/play/table/{ours}/" in first and "Rejoin game" in first
    assert f"/play/table/{other}/" in second and "Spectate" in second
    assert "btn primary" in first and "btn primary" not in second


def test_a_seat_whose_ticket_is_lost_is_not_a_game_to_spectate(client, forge, db_path):  # noqa: F811
    """Seat tickets live in the lobby, in memory: after a restart the game goes on, but the way back is gone."""
    alex, _, alex_deck = _friend(db_path)
    _shared_game(client, alex, alex_deck, db_path)
    lobbies.clear()
    [game] = _tables(alex.get("/play").text)
    assert "You and Owner are playing." in game
    assert "Spectate" not in game and "Rejoin" not in game
    assert "lost the link to your seat" in game
