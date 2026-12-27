"""Wait for your next finished game on the site, print it, and exit.

    python3 scripts/wait_game.py                    # any game that ends from now on
    python3 scripts/wait_game.py --deck DECK_ID     # only games played with that deck
    python3 scripts/wait_game.py --since GAME_ID    # every game that ended after that one, already or later
    python3 scripts/wait_game.py ... --json         # the games as the API gives them

Made to run in the background: it says nothing while it waits, and its exit is
the news. It prints one line per game, the last to end last, so the last id is
the next run's --since. A game that was ended or abandoned counts too, and its
line says so. A game is held back until its replay is there, for at most five
minutes; a line that says "(no replay)" is one that never came. Read-only.
"""
import argparse
import sys
import time
from datetime import UTC, datetime

import _api
from _common import emit_json
from replay import game_line

REFUSED, UNREACHABLE, TIMED_OUT = 3, 4, 5
STATUSES = """exit status:
  0  a game ended: it is on stdout
  1  a bug in this script
  2  bad arguments
  3  the site refused: no or wrong token or address, or no such deck or game
  4  the site couldn't be reached, or kept failing, for 8 checks in a row
  5  --timeout passed and no game ended
After 3, 4 and 5 there is one line on stderr, with the --since that misses nothing."""

LEAST_INTERVAL = 30  # seconds
MOST_BACKOFF = 600
GIVE_UP = 8  # failed checks in a row; 45 minutes at the default interval
REPLAY_GRACE = 300  # the game server gives up sending a replay well before this
LIMIT = 200  # the most the API lists


class Stop(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def over(deck_id: int | None = None) -> list[dict]:
    """The games that are over. One that a friend started is only listed once it is."""
    deck = {"deck_id": deck_id} if deck_id is not None else {}
    return [g for g in _api.get("/games", limit=LIMIT, **deck)["games"] if g["status"] != "playing"]


def ended(game: dict) -> datetime:
    """The list is in the order games started, which isn't the order they ended."""
    when = datetime.fromisoformat(game["ended_at"] or game["started_at"])
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def passing(exc: _api.ApiError) -> bool:
    return exc.code == "network" or exc.status == 429 or exc.status >= 500


def already_known(deck_id: int | None, since: str | None) -> tuple[set[str], str | None]:
    """The games that aren't news, and the last of them to end."""
    if deck_id is not None:
        _api.get(f"/decks/{deck_id}")  # a wrong id would list no games, forever
    if since is None:
        games = over(deck_id)
        return {g["id"] for g in games}, max(games, key=ended)["id"] if games else None
    games = over()  # it may have been played with another deck
    last = next((g for g in games if g["id"] == since), None)
    if last is None:
        raise Stop(REFUSED, f"--since {since}: not one of your last {LIMIT} games, or not over yet")
    return {g["id"] for g in games if ended(g) <= ended(last)}, since


def wait(deck_id: int | None, since: str | None, interval: int, timeout: float) -> list[dict]:
    """The new games, in the order they ended."""
    deadline = time.monotonic() + timeout
    known, resume = None, since
    new: list[dict] = []
    first_seen: dict[str, float] = {}
    failures, trouble = 0, ""

    def stop(status: int, message: str) -> Stop:
        return Stop(status, message + (f"; start again with --since {resume}" if resume else ""))

    while True:
        try:
            if known is None:
                known, resume = already_known(deck_id, since)
            new = sorted((g for g in over(deck_id) if g["id"] not in known), key=ended)
        except _api.ApiError as exc:
            if not passing(exc):
                raise stop(REFUSED, str(exc)) from None
            failures, trouble = failures + 1, f"the last {failures + 1} check(s) failed: {exc}"
            if failures == GIVE_UP:
                raise stop(UNREACHABLE, trouble) from None
            pause = max(interval, min(MOST_BACKOFF, interval * 2 ** (failures - 1)))
        else:
            failures, trouble, pause = 0, "", interval
            now = time.monotonic()
            # All or none: --since the one reported would skip one that ended before it.
            if new and not any(
                g["replay"] is None and g["status"] != "abandoned"
                and now - first_seen.setdefault(g["id"], now) < REPLAY_GRACE for g in new
            ):
                return new
        left = deadline - time.monotonic()
        if left > pause:
            time.sleep(pause)
            continue
        time.sleep(max(left, 0))
        if new:
            return new
        raise stop(TIMED_OUT, f"no game ended in {timeout / 3600:g} hours"
                              + (f" ({trouble})" if trouble else ""))


def main(argv: list[str]) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0], epilog=STATUSES,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--deck", type=int, metavar="DECK_ID", help="only games played with this deck")
    ap.add_argument("--since", metavar="GAME_ID", help="report every game that ended after this one")
    ap.add_argument("--interval", type=int, default=60, metavar="SECONDS",
                    help=f"time between checks (default 60, at least {LEAST_INTERVAL})")
    ap.add_argument("--timeout", type=float, default=12, metavar="HOURS",
                    help="give up after this (default 12)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    args = ap.parse_args(argv)
    if args.interval < LEAST_INTERVAL:
        ap.error(f"--interval must be at least {LEAST_INTERVAL} seconds")
    if not 0 < args.timeout <= 24 * 365:
        ap.error("--timeout must be a number of hours above 0")
    try:
        games = wait(args.deck, args.since, args.interval, args.timeout * 3600)
    except Stop as exc:
        print("wait_game:", " ".join(str(exc).split()), file=sys.stderr)
        sys.exit(exc.status)
    if args.json:
        emit_json({"games": games})
    else:
        for g in games:
            print(game_line(g))


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")  # a deck's name mustn't lose the news on a Windows pipe
    main(sys.argv[1:])
