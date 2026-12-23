"""The scanner's table: every paper printing of every card, and a fingerprint of each face's picture.

One SQLite file of its own, built by scripts/scan_table.py and put on the data volume beside the tracker's
database (`path_for`). It isn't part of the tracker's data: it can be deleted and built again, and nothing
refers to its rows. No file means no scanner. A face without a fingerprint yet has `print` NULL, so a lookup
can say whether all of a card's printings can be compared.

A fingerprint is the 768 bits web/static/scan-core.js describes, 96 bytes. The phone sends only those.
numpy is imported on first use: it costs memory, and most visits never scan.
"""

from __future__ import annotations

import base64
import os
import sqlite3
import threading
from pathlib import Path

PRINT = 96  # bytes in a fingerprint
MOST = 40  # fingerprints in one lookup: more than the phone sends, and far less than any picture
NEAREST = 40  # rows a lookup answers with...
CARDS = 3  # ...and for this many of the nearest cards...
PRINTINGS = 30  # ...this many of their own nearest printings, to choose between those
FAR = 260  # bits; past this the nearest rows are chance, whatever the phone does with them

SCHEMA = """
CREATE TABLE IF NOT EXISTS faces (
    n                 INTEGER PRIMARY KEY,
    id                TEXT NOT NULL,     -- Scryfall card id
    face              INTEGER NOT NULL,  -- 0 front, 1 back
    oracle_id         TEXT NOT NULL,     -- the card, whatever its printing
    name              TEXT NOT NULL,     -- the whole card's: "A // B"
    set_code          TEXT NOT NULL,
    collector_number  TEXT NOT NULL,
    released          TEXT NOT NULL,
    finishes          TEXT NOT NULL,     -- comma-separated
    picture           TEXT,              -- its address, which changes when Scryfall replaces it
    print             BLOB CHECK (print IS NULL OR length(print) = 96),
    UNIQUE (id, face)
) STRICT;
CREATE INDEX IF NOT EXISTS faces_by_card ON faces (oracle_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL) STRICT;
"""


def path_for(db_path: str | Path) -> Path:
    """MTG_SCAN_TABLE, or scan/prints.db beside the tracker's database."""
    return Path(os.environ.get("MTG_SCAN_TABLE") or Path(db_path).parent / "scan" / "prints.db")


class Table:
    """An open table: its fingerprints in memory (96 bytes a face), the rest read from the file."""

    def __init__(self, path: Path):
        import numpy as np

        self.lock = threading.Lock()
        self.conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        # faces.n of each fingerprint, ascending.
        self.rows = np.array([n for (n,) in self.conn.execute(
            "SELECT n FROM faces WHERE print IS NOT NULL ORDER BY n")], np.int64)
        prints = b"".join(p for (p,) in self.conn.execute(
            "SELECT print FROM faces WHERE print IS NOT NULL ORDER BY n"))
        # One array for each of a fingerprint's twelve 64-bit words: quicker than going row by row.
        self.words = np.frombuffer(prints, "<u8").reshape(-1, PRINT // 8).T.copy()
        self.cards = self.conn.execute(
            "SELECT COUNT(DISTINCT oracle_id) FROM faces WHERE print IS NOT NULL").fetchone()[0]

    def distances(self, prints: bytes):
        """For each face, the bits in which it differs from the nearest of `prints`, and which one that is."""
        import numpy as np

        asked = np.frombuffer(prints, "<u8").reshape(-1, PRINT // 8)
        size = len(self.rows)
        nearest, which = np.full(size, 999, np.uint16), np.zeros(size, np.uint8)
        step = 16384  # rows at a time, to stay in the processor's cache
        for start in range(0, size, step):
            words = self.words[:, start:start + step]
            near, at = nearest[start:start + step], which[start:start + step]
            for i, one in enumerate(asked):
                differ = np.zeros(words.shape[1], np.uint16)
                for word, mine in zip(words, one, strict=True):
                    differ += np.bitwise_count(word ^ mine)
                closer = differ < near
                near[closer] = differ[closer]
                at[closer] = i
        return nearest, which

    def lookup(self, prints: bytes) -> dict:
        """The faces nearest to any of `prints`, nearest first, each with its fingerprint so that the phone
        can go on from there. `whole` has the cards all of whose printings have a fingerprint: only for those
        does being nearer than the other printings mean anything."""
        import numpy as np

        nearest, which = self.distances(prints)
        if not len(nearest) or nearest.min() > FAR:
            return {"rows": [], "whole": []}

        def top(among, n):
            return among[np.argsort(nearest[among], kind="stable")[:n]]

        close = np.arange(len(nearest))
        if len(nearest) > NEAREST:
            close = np.argpartition(nearest, NEAREST)[:NEAREST]
        close = top(close, NEAREST)
        with self.lock:
            found = self._read(close)
            whole = []
            for card in list(dict.fromkeys(found[i]["oracle_id"] for i in close.tolist()))[:CARDS]:
                printings = self.conn.execute(
                    "SELECT n, print IS NULL AS missing FROM faces WHERE oracle_id = ?", (card,)).fetchall()
                if not any(p["missing"] for p in printings):
                    whole.append(card)
                ns = [p["n"] for p in printings if not p["missing"]]
                close = np.union1d(close, top(np.searchsorted(self.rows, ns), PRINTINGS))
            found = self._read(close)
        return {"whole": whole, "rows": [
            {"id": r["id"], "face": r["face"], "card": r["oracle_id"], "name": r["name"],
             "set": r["set_code"], "number": r["collector_number"], "finishes": r["finishes"].split(","),
             "print": base64.b64encode(r["print"]).decode(),
             "distance": int(nearest[i]), "asked": int(which[i])}
            for i in top(close, len(close)).tolist() for r in [found[i]]
        ]}

    def printings(self, card: str) -> list[dict]:
        """Every printing of a card (oracle id), newest first."""
        with self.lock:
            rows = self.conn.execute(
                "SELECT id, name, set_code, collector_number, finishes, released FROM faces"
                " WHERE oracle_id = ? GROUP BY id ORDER BY released DESC, set_code, n", (card,)).fetchall()
        return [{"id": r["id"], "name": r["name"], "set": r["set_code"], "number": r["collector_number"],
                 "finishes": r["finishes"].split(","), "released": r["released"]} for r in rows]

    def _read(self, at) -> dict[int, sqlite3.Row]:
        marks = ",".join("?" * len(at))
        rows = self.conn.execute(f"SELECT * FROM faces WHERE n IN ({marks})", self.rows[at].tolist())
        by_n = {row["n"]: row for row in rows}
        return {i: by_n[n] for i, n in zip(at.tolist(), self.rows[at].tolist(), strict=True)}


_open: dict[Path, tuple[tuple, Table]] = {}
_opening = threading.Lock()


def table(path: Path) -> Table | None:
    """The table in that file, read once and again when the file changes. None if there is none."""
    try:
        stat = path.stat()
    except OSError:
        return None
    version = (stat.st_mtime_ns, stat.st_size)
    with _opening:
        if path not in _open or _open[path][0] != version:
            _open[path] = (version, Table(path))
        return _open[path][1]


def valid(prints: bytes) -> bool:
    """Whether this can be a lookup: 1 to MOST fingerprints, whose spare bits (the last of each colour)
    are 0, which makes it hard to be anything else."""
    return 0 < len(prints) <= MOST * PRINT and len(prints) % PRINT == 0 and all(
        byte < 128 for byte in prints[31::32])
