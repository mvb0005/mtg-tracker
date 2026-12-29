"""A game's replay as one perspective (forge-gui-web PROTOCOL.md "Replays", docs/REPLAYS.md D-R7).

A game server records one file per game (format 2): the table as everyone who may see a card sees it,
with each card that some seat saw otherwise carrying that seat's version (``as``), each human seat's own
messages tagged with the seat (``s``), and a saved board at each turn (``board``). The game server decided
all of it; this only picks. Projecting gives the per-seat format (1) the viewer reads: for seat N every
card becomes its ``as.N`` where there is one, ``game.localPlayerIds`` is seat N's player, and only seat N's
own messages stay; for everyone (seat None) the cards stay as they are and no seat's messages do. Saved
boards never leave (they show every library)."""

from __future__ import annotations

import gzip
import io
import json
import sys

PROJECTION = 1  # part of a served replay's ETag: raise it when project() or write() gives other bytes


def read(data: bytes) -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(data).decode("utf-8").splitlines() if line.strip()]


def is_table(data: bytes) -> bool:
    """A format 2 (one file per game) replay, judged by its header."""
    with gzip.open(io.BytesIO(data)) as f:
        return json.loads(f.readline()).get("replay") == 2


def _project_state(m: dict, seat: int | None, ids: dict[str, int], name: str | None) -> dict:
    m = dict(m)
    for p in m.get("players") or []:
        ids[p["name"]] = p["id"]
    if "cards" in m:
        key = None if seat is None else str(seat)
        cards = []
        for c in m["cards"]:
            mine = (c.get("as") or {}).get(key) if key is not None else None
            if mine is None:
                mine = {k: v for k, v in c.items() if k != "as"}
            cards.append(mine)
        m["cards"] = cards
    if "game" in m:
        m["game"] = dict(m["game"], localPlayerIds=[ids[name]] if name in ids else [])
    return m


def project(lines: list[dict], seat: int | None) -> list[dict]:
    """The replay as seat ``seat`` saw it, or as everyone (None), in format 1."""
    header = lines[0]
    seats = header.get("seats") or []
    name = None
    human = False
    if seat is not None:
        s = next((s for s in seats if s.get("index") == seat), None)
        if s is None:
            raise ValueError(f"No seat {seat} in this replay")
        name, human = s["name"], s.get("kind") == "human"
    out = [
        dict(
            {k: v for k, v in header.items() if k != "replay"},
            replay=1,
            seat=-1 if seat is None else seat,
            who=name or "Everyone",
            perspectives=True,  # any seat, or everyone, may be asked for (the viewer offers them)
            boards=[b["turn"] for b in boards(lines)],  # the turns a new game may start from (play from here)
        )
    ]
    ids: dict[str, int] = {}
    for line in lines[1:]:
        if "board" in line:
            continue
        m = line.get("m")
        if line.get("snapshot"):
            end = {"ms": line["ms"], "snapshot": True, "result": line.get("result")}
            if m is not None:
                end["m"] = _project_state(m, seat, ids, name)
            out.append(end)
        elif "s" in line:
            if line["s"] == seat:
                out.append({"ms": line["ms"], "m": m})
        elif m.get("t") == "state":
            out.append({"ms": line["ms"], "m": _project_state(m, seat, ids, name)})
        elif not human:
            # the table's own messages (the game's end) are for views that have none of their own
            out.append({"ms": line["ms"], "m": m})
    return out


def write(lines: list[dict]) -> bytes:
    text = "".join(json.dumps(line, separators=(",", ":")) + "\n" for line in lines)
    return gzip.compress(text.encode("utf-8"), compresslevel=6, mtime=0)  # the same lines, the same bytes


def boards(lines: list[dict]) -> list[dict]:
    """The saved boards (play from here): turn, seq, players in the board's order, and the GameState text."""
    return [line["board"] for line in lines if "board" in line]


if __name__ == "__main__":
    # python -m mtgtracker.play.replays IN.jsonl.gz SEAT|all OUT.jsonl.gz
    src, which, dst = sys.argv[1:4]
    with open(src, "rb") as f:
        got = project(read(f.read()), None if which == "all" else int(which))
    with open(dst, "wb") as f:
        f.write(write(got))
    print(f"{len(got)} lines -> {dst}")
