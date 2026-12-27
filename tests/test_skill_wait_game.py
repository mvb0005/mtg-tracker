"""The skill's wait_game.py: which games are news, what it rides out, and how it exits. The clock and the
site are made up; one test runs it against the app itself."""

import json
import sys
from pathlib import Path

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import wait_game  # noqa: E402

from mtgtracker import db  # noqa: E402
from mtgtracker.play import games  # noqa: E402
from tests.test_api import person, two_users, world  # noqa: E402, F401
from tests.test_system_user import CLIENT_ID  # noqa: E402

SECRETS = ("tok3n-id.access", "s3cr3t-value")


def game(id_, end="12:00", start="10:00", status="finished", replay=True, deck=5):
    return {"id": id_, "status": status, "started_at": f"2026-12-26T{start}:00.000001+00:00",
            "ended_at": end and f"2026-12-26T{end}:00.123456789Z",  # the game server's own format
            "deck": {"id": deck, "name": f"Deck {deck}"}, "opponents": [{"name": "Bob", "deck": "Bears"}],
            "winner": "Bob" if status == "finished" else None, "won": False if status == "finished" else None,
            "table_turns": 9, "replay": f"/api/v1/games/{id_}/replay" if replay else None}


class Site:
    """Answers /games with the next of `script` each time, the last one from then on: a list of games, an
    httpx.Response, or an exception. Doubles as the script's `time`: sleeping only moves the clock."""

    def __init__(self, *script):
        self.script, self.now, self.sleeps, self.on_sleep = list(script), 1000.0, [], None

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()

    def __call__(self, request):
        assert request.method == "GET"
        assert request.headers["CF-Access-Client-Secret"] == SECRETS[1]
        path = request.url.path.removeprefix("/api/v1")
        if path == "/me":
            return httpx.Response(200, json={"actor": {"kind": "system", "agent_of": 7}})
        if path.startswith("/decks/"):
            if path in ("/decks/5", "/decks/6"):
                return httpx.Response(200, json={"id": 5})
            return httpx.Response(404, json={"error": {"code": "not_found", "message": "No such deck"}})
        answer = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)
        deck = request.url.params.get("deck_id")
        listed = [g for g in answer if deck is None or g["deck"]["id"] == int(deck)]
        return httpx.Response(200, json={"games": listed})


@pytest.fixture
def run(monkeypatch, capsys):
    def go(site, *args):
        """(exit status, stdout, stderr), after checking that neither has a credential in it."""
        monkeypatch.setattr(wait_game, "time", site)
        client = httpx.Client(base_url="https://h.example", transport=httpx.MockTransport(site))
        _api.set_client(client, _api.Config("https://h.example", *SECRETS, "1", ""))
        status = 0
        try:
            wait_game.main(list(args))
        except SystemExit as exc:
            status = exc.code
        out, err = capsys.readouterr()
        assert not [s for s in SECRETS if s in out + err]
        assert (status == 0) == bool(out) == (not err)
        return status, out, err
    yield go
    _api.set_client(None, None)


def ids(out):
    return [line.split()[0] for line in out.splitlines()]


OLD = game("old", "09:00", "08:00")


def test_only_a_game_that_ends_while_it_waits_is_news(run):
    on = game("new", None, status="playing", replay=False)
    site = Site([OLD], [on, OLD], [on, OLD], [game("new"), OLD])
    status, out, _ = run(site)
    assert (status, out) == (0, "new  2026-12-26  Deck 5 vs Bob: lost to Bob, 9 table turns\n")
    # The first check is asked for twice: what is there already, then what is new.
    assert site.sleeps == [60, 60]


def test_a_game_already_on_at_the_start_and_one_only_listed_once_over_both_count(run):
    on = game("mine", None, status="playing", replay=False)
    assert ids(run(Site([on, OLD], [game("mine"), OLD]))[1]) == ["mine"]
    assert ids(run(Site([OLD], [game("a-friends"), OLD]))[1]) == ["a-friends"]


@pytest.mark.parametrize("status", ["ended", "abandoned"])
def test_a_game_that_was_not_played_out_is_reported_as_that(run, status):
    out = run(Site([OLD], [game("new", status=status), OLD]))[1]
    assert out.endswith(f"vs Bob: {status}, 9 table turns\n")


def test_json(run):
    out = run(Site([OLD], [game("new"), OLD]), "--json")[1]
    assert json.loads(out) == {"games": [game("new")]}


def test_since_goes_by_when_games_ended_not_when_they_started(run):
    listed = [game("quick", "10:30", "10:10"), game("last", "11:00", "10:05"), game("long", "12:00", "08:00"),
              game("longer", "13:00", "07:00")]
    site = Site(listed)
    assert ids(run(site, "--since", "last")[1]) == ["long", "longer"]  # the last to end last
    assert site.sleeps == []


def test_since_may_be_a_game_of_another_deck(run):
    listed = [game("other", "11:30", deck=6), game("mine", "11:20"), game("last", "11:00", deck=6)]
    assert ids(run(Site(listed), "--since", "last", "--deck", "5")[1]) == ["mine"]


def test_since_waits_when_nothing_ended_after_it(run):
    site = Site([OLD], [OLD], [game("new"), OLD])
    assert ids(run(site, "--since", "old")[1]) == ["new"]
    assert site.sleeps == [60]


def test_deck_leaves_other_decks_games_alone(run):
    site = Site([OLD], [OLD], [game("other", deck=6), OLD], [game("mine"), game("other", deck=6), OLD])
    assert ids(run(site, "--deck", "5")[1]) == ["mine"]


@pytest.mark.parametrize("status", ["finished", "ended", "abandoned"])
def test_a_replay_that_is_late_is_waited_for(run, status):
    """The game server sends one however the game stopped, apart from the result."""
    bare = game("new", status=status, replay=False)
    site = Site([OLD], [bare, OLD], [bare, OLD], [game("new", status=status), OLD])
    out = run(site)[1]
    assert ids(out) == ["new"]
    assert "no replay" not in out
    assert site.sleeps == [60, 60]


@pytest.mark.parametrize("status", ["finished", "abandoned"])
def test_a_replay_that_never_comes_does_not_hide_the_game(run, status):
    site = Site([OLD], [game("new", status=status, replay=False), OLD])
    out = run(site)[1]
    assert out.endswith("(no replay)\n")
    assert sum(site.sleeps) == wait_game.REPLAY_GRACE


def test_a_game_is_not_reported_past_one_that_ended_before_it(run):
    """--since the later one would skip the earlier."""
    ready, late = game("ready", "11:05"), game("late", "11:00")
    site = Site([OLD], [ready, late | {"replay": None}, OLD], [ready, late, OLD])
    assert ids(run(site)[1]) == ["late", "ready"]


DOWN = (httpx.ConnectError(f"refused {SECRETS[1]}"), httpx.ReadTimeout("slow"),
        httpx.Response(502, text=f"<html>{SECRETS[1]}"),
        httpx.Response(429, json={"error": {"code": "slow_down", "message": "later"}}))


def test_trouble_is_ridden_out_with_longer_and_longer_pauses(run):
    site = Site(*DOWN, [OLD], [OLD], DOWN[0], [game("new"), OLD])
    assert ids(run(site)[1]) == ["new"]
    assert site.sleeps == [60, 120, 240, 480, 60, 60]  # and starts over once a check worked


@pytest.mark.parametrize("trouble", DOWN)
def test_trouble_that_does_not_pass(run, trouble):
    site = Site([OLD], [OLD], trouble)
    status, _, err = run(site)
    assert status == wait_game.UNREACHABLE == 4
    assert err.startswith("wait_game: the last 8 check(s) failed: ")
    assert err.endswith("; start again with --since old\n")
    assert err.count("\n") == 1
    assert max(site.sleeps) == wait_game.MOST_BACKOFF


@pytest.mark.parametrize("refusal", [
    httpx.Response(302, headers={"Location": "https://login"}), httpx.Response(403, text="<html>"),
    httpx.Response(401, json={"error": {"code": "unauthorized", "message": "who?"}}),
    httpx.Response(200, text="<html>sign in"),
])
def test_a_refusal_stops_it_at_once(run, refusal):
    site = Site(refusal)
    status, _, err = run(site)
    assert (status, site.sleeps, err.count("\n")) == (3, [], 1)


def test_what_would_wait_forever_is_refused(run, monkeypatch, capsys):
    assert run(Site([OLD]), "--deck", "99")[::2] == (3, "wait_game: 404 not_found: No such deck\n")
    on = game("on", None, status="playing", replay=False)
    for id_ in ("nope", "on"):
        status, _, err = run(Site([on, OLD]), "--since", id_)
        assert status == 3
        assert err.startswith(f"wait_game: --since {id_}: not one of your last 200 games")
    for base in ("", "h.example"):
        _api.set_client(None, _api.Config(base, *SECRETS, "1", ""))
        with pytest.raises(SystemExit) as exc:
            wait_game.main([])
        assert exc.value.code == 3
        err = capsys.readouterr().err
        assert err.startswith("wait_game: config: ")
        assert err.count("\n") == 1


def test_timeout_is_kept_and_says_where_to_go_on(run):
    site = Site([OLD])
    status, _, err = run(site, "--timeout", "0.51")
    assert (status, err) == (5, "wait_game: no game ended in 0.51 hours; start again with --since old\n")
    assert sum(site.sleeps) == pytest.approx(0.51 * 3600)
    assert run(Site([]), "--timeout", "1")[2] == "wait_game: no game ended in 1 hours\n"
    # Down when time ran out: say that too.
    err = run(Site([OLD], [OLD], DOWN[0]), "--timeout", "0.1")[2]
    assert "check(s) failed: network" in err


def test_a_game_still_waiting_for_its_replay_at_the_timeout_is_reported(run):
    site = Site([OLD], [game("new", replay=False), OLD])
    assert run(site, "--timeout", "0.02")[1].endswith("(no replay)\n")


@pytest.mark.parametrize("args", [["--interval", "29"], ["--timeout", "0"], ["--timeout", "nan"]])
def test_bad_arguments(run, args):
    with pytest.raises(SystemExit) as exc:
        wait_game.main(args)
    assert exc.value.code == 2


def test_help_lists_every_status(capsys):
    with pytest.raises(SystemExit):
        wait_game.main(["--help"])
    text = capsys.readouterr().out
    assert all(f"\n  {n}  " in text for n in range(6))


def test_against_the_site(world, monkeypatch, capsys):  # noqa: F811
    """A game under way ends while it waits, its replay a check later than its result."""
    match, before = "00000000000000ab", "00000000000000aa"

    def result(id_):
        games.record_result(conn, {"matchId": id_, "status": "finished", "winner": "Bob", "turn": 7,
                                   "events": [], "endedAt": "2099-01-01T00:00:00.123456789Z",
                                   "seats": [{"index": 0, "person": "1"}]})
    conn = db.connect(world["db_path"])
    for id_ in (before, match):
        games.record_start(conn, match_id=id_, host_id=1, format="commander", deck_id=None,
                           deck_name="Dragons", opponents=[{"name": "Bob", "deck": "Bears"}], ticket="t1cket")
    result(before)
    client = person(world, 1)
    client.cookies.clear()
    _api.set_client(client, _api.Config("http://testserver", "", "", "1", CLIENT_ID))
    clock = Site()
    steps = [lambda: None, lambda: result(match),
             lambda: games.save_replay(world["db_path"], match, None, b"\x1f\x8b")]
    clock.on_sleep = lambda: steps.pop(0)()
    monkeypatch.setattr(wait_game, "time", clock)
    try:
        wait_game.main([])
    finally:
        _api.set_client(None, None)
        conn.close()
    out = capsys.readouterr().out
    assert out.startswith(f"{match}  ")
    assert out.endswith("  Dragons vs Bob: lost to Bob, 7 table turns\n")
    assert (steps, len(out.splitlines())) == ([], 1)
