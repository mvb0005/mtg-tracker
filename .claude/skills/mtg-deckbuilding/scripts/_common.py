"""Shared helpers for the deckbuilding scripts. `mtgtracker` is the tracker
itself in its repo (run with .venv/bin/python), or the copy vendored beside
these scripts in the downloaded skill (scripts/mtgtracker/)."""
import collections
import contextlib
import gzip
import json
import os
import re
import sqlite3
import sys
import tempfile
import time
import uuid
from pathlib import Path

import httpx

from mtgtracker import scryfall
from mtgtracker.importers.decklist_text import parse
from mtgtracker.money import parse_cents

BASICS = {"Plains", "Island", "Swamp", "Mountain", "Forest", "Wastes"}


def key(name: str) -> str:
    """Normalized front-face name, the way decks and lots are matched."""
    return scryfall._normalize(re.sub(r"\s*\(.*\)$", "", name).split(" // ")[0])


def read_names(args: list[str]) -> list[tuple[int, str]]:
    """(qty, name) from args, or from stdin when args == ['-']. Lines may be
    'N Name', 'Name', or a cart line 'N Name, $1.23'."""
    lines = sys.stdin.read().splitlines() if args == ["-"] else args
    out = []
    for line in lines:
        line = re.sub(r",\s*\$[\d.]+\s*$", "", line.strip())
        if not line or line.lower() in ("commander", "deck", "sideboard"):
            continue
        m = re.match(r"^(\d+)x?\s+(.+)$", line)
        out.append((int(m.group(1)), m.group(2)) if m else (1, line))
    return out


def emit_json(data) -> None:
    """What every script's --json prints: one JSON document on stdout."""
    print(json.dumps(data, indent=2, ensure_ascii=False))


def read_text(path: str) -> str:
    """A file's text, or stdin's when path is '-'."""
    if path == "-":
        return sys.stdin.read()
    with open(path) as f:
        return f.read()


def read_list(path: str) -> tuple[collections.Counter, dict, str | None]:
    """A decklist file (or '-' for stdin) -> (Counter by key, display names,
    commander name)."""
    return parse_list(read_text(path))


def parse_list(text: str) -> tuple[collections.Counter, dict, str | None]:
    """Decklist text -> (Counter by key, display names, commander name)."""
    parsed = parse(text)
    counts, names, commander = collections.Counter(), {}, None
    for e in parsed.entries:
        counts[key(e.name)] += e.qty
        names[key(e.name)] = e.name
        if e.commander:
            commander = e.name
    return counts, names, commander


# Prices come from Scryfall's daily "Default Cards" bulk file (every printing,
# https://scryfall.com/docs/api/bulk-data), boiled down to the cheapest paper
# USD per name (prices.json) and every printing's price per finish
# (printings.db), both refreshed at most once a day (prices only change daily).
# Only a name the file doesn't know falls back to the search API, paced by
# scryfall._send (2 searches a second, a 30s stop after any 429).
PRICES_MAX_AGE = 24 * 3600
NOT_CARDS = {"art_series", "token", "double_faced_token", "emblem", "planar", "scheme", "vanguard"}
_prices: dict | None = None


def _paper_printing(card: dict) -> bool:
    return ("paper" in card.get("games", ()) and card.get("layout") not in NOT_CARDS
            and not card.get("oversized") and card.get("set_type") != "memorabilia")


def bulk_dir():
    """In a subdirectory: cached_cards() reads every CACHE_DIR/*.json as cards."""
    return scryfall.CACHE_DIR / "bulk"


_PRINTINGS_SCHEMA = """
CREATE TABLE printings (n INTEGER PRIMARY KEY, id BLOB NOT NULL, set_code TEXT, number TEXT,
                        nonfoil INTEGER, foil INTEGER, etched INTEGER);  -- cents
CREATE TABLE names (norm TEXT NOT NULL, face INTEGER NOT NULL, n INTEGER NOT NULL);  -- paper only
CREATE TABLE meta (updated_at TEXT);
"""
FINISH_PRICES = {"nonfoil": "usd", "foil": "usd_foil", "etched": "usd_etched"}


def _fresh(path) -> bool:
    return path.exists() and time.time() - path.stat().st_mtime < PRICES_MAX_AGE


def _build_price_index(client: httpx.Client, path) -> dict:
    """Download the daily file once and boil it down to prices.json (`path`)
    and printings.db beside it, a line at a time: the printings go straight
    to disk, so memory stays the size of the name table."""
    meta = scryfall._send(client, "GET", "https://api.scryfall.com/bulk-data/default-cards")
    meta.raise_for_status()
    info = meta.json()
    url = info["jsonl_download_uri"]  # on data.scryfall.io: no rate limit
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:  # its own, so two runs can't collide
        return _download_and_reduce(client, url, info, path, Path(tmp))


def _add_printing(db: sqlite3.Connection, card: dict, name: str, faces: set[str], paper: bool) -> None:
    prices = card.get("prices") or {}
    cents = [parse_cents(prices[k]) if prices.get(k) else None for k in FINISH_PRICES.values()]
    n = db.execute(
        "INSERT INTO printings (id, set_code, number, nonfoil, foil, etched) VALUES (?, ?, ?, ?, ?, ?)",
        (uuid.UUID(card["id"]).bytes, card.get("set"), card.get("collector_number"), *cents)).lastrowid
    if paper:
        db.executemany("INSERT INTO names VALUES (?, ?, ?)", [(name, 0, n), *((f, 1, n) for f in faces)])


def _download_and_reduce(client: httpx.Client, url: str, info: dict, path, tmp_dir) -> dict:
    tmp = tmp_dir / "default-cards.jsonl.gz"
    size = info.get("compressed_size", 0) // 1_000_000
    print(f"Downloading Scryfall's daily card data ({size} MB) for prices...", file=sys.stderr)
    with client.stream("GET", url, timeout=300) as resp:
        resp.raise_for_status()
        with open(tmp, "wb") as f:
            for chunk in resp.iter_bytes():
                f.write(chunk)
    names: dict[str, float] = {}
    faces: dict[str, float] = {}
    with (contextlib.closing(sqlite3.connect(tmp_dir / "printings.db")) as db,
          gzip.open(tmp, "rt", encoding="utf-8") as f):
        # A printings.db that can't be written is given up on: the name table must still come out.
        broken = None
        try:
            db.executescript("PRAGMA journal_mode = OFF; PRAGMA synchronous = OFF;"
                             " PRAGMA temp_store = MEMORY;" + _PRINTINGS_SCHEMA)
        except sqlite3.Error as exc:
            broken = exc
        for line in f:
            line = line.strip().rstrip(",")
            if not line.startswith("{"):
                continue
            card = json.loads(line)
            paper = _paper_printing(card)
            name = scryfall._normalize(card["name"])
            face_names = {scryfall._normalize(face["name"]) for face in card.get("card_faces") or []}
            if card.get("id") and not broken:
                try:
                    _add_printing(db, card, name, face_names, paper)
                except (sqlite3.Error, ValueError, ArithmeticError) as exc:
                    broken = exc
            usd = (card.get("prices") or {}).get("usd")
            if not usd or not paper:
                continue
            usd = float(usd)
            names[name] = min(usd, names.get(name, usd))
            for fname in face_names:
                faces[fname] = min(usd, faces.get(fname, usd))
        try:
            if not broken:
                db.execute("CREATE INDEX printings_id ON printings (id)")
                db.execute("CREATE INDEX names_norm ON names (norm, face)")
                db.execute("INSERT INTO meta VALUES (?)", (info.get("updated_at"),))
                db.commit()
        except sqlite3.Error as exc:
            broken = exc
    index = {"updated_at": info.get("updated_at"), "names": names, "faces": faces}
    part = tmp_dir / "prices.json"
    part.write_text(json.dumps(index))
    os.replace(part, path)
    try:
        if not broken:
            os.replace(tmp_dir / "printings.db", path.with_name("printings.db"))
    except OSError as exc:  # Windows: another script has it open
        broken = exc
    if broken:
        print(f"Couldn't save the prices per printing ({broken}).", file=sys.stderr)
    return index


def printings_db(client: httpx.Client) -> sqlite3.Connection:
    """The daily file's prices per printing and finish, for printing_cents and
    cheapest_printing. The caller closes it. Raises httpx.HTTPError, OSError
    or ValueError when the file can't be had: there is no card-by-card
    fallback, which for a collection would be hundreds of searches."""
    path = bulk_dir() / "printings.db"
    if not _fresh(path):
        _build_price_index(client, bulk_dir() / "prices.json")
        if not _fresh(path):
            raise OSError("the prices per printing couldn't be saved")
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    return db


def printing_cents(db: sqlite3.Connection, scryfall_id: str, finish: str) -> int | None:
    """That printing's price in that finish; None when Scryfall has none."""
    row = db.execute("SELECT * FROM printings WHERE id = ?", (uuid.UUID(scryfall_id).bytes,)).fetchone()
    return row[finish] if row else None


def cheapest_printing(db: sqlite3.Connection, name: str, finish: str) -> sqlite3.Row | None:
    """The cheapest paper printing in one finish, by full name, or by face
    name only when no card has that full name (see cheapest_usd)."""
    norm = scryfall._normalize(name)
    return db.execute(
        f"SELECT printings.*, {finish} AS cents FROM names JOIN printings USING (n)"
        f" WHERE norm = ? AND face = (SELECT MIN(face) FROM names WHERE norm = ?) AND {finish} IS NOT NULL"
        f" ORDER BY {finish}, n LIMIT 1", (norm, norm)).fetchone()


def price_index(client: httpx.Client) -> dict:
    """{names, faces}: cheapest paper USD (nonfoil) per normalized name,
    from the bulk file, rebuilt when over a day old. Empty if the download
    fails, so callers fall back to the search API."""
    global _prices
    if _prices is None:
        path = bulk_dir() / "prices.json"
        try:
            _prices = json.loads(path.read_text()) if _fresh(path) else _build_price_index(client, path)
        except (httpx.HTTPError, OSError, ValueError, sqlite3.Error) as exc:
            print(f"Couldn't get Scryfall's bulk prices ({exc}); searching card by card.", file=sys.stderr)
            _prices = {"names": {}, "faces": {}}
    return _prices


def cheapest_usd(client: httpx.Client, name: str) -> float | None:
    """Cheapest paper USD price over all printings (nonfoil). The full name
    is matched before a face name, so a card never takes the price of a
    double-faced card that shares one face's name."""
    index = price_index(client)
    norm = scryfall._normalize(name)
    for table in (index["names"], index["faces"]):
        if norm in table:
            return table[norm]
    for attempt in range(2):
        try:
            r = scryfall._send(client, "GET", "https://api.scryfall.com/cards/search",
                               params={"q": f'!"{name}" game:paper', "order": "usd", "unique": "prints"})
            break
        except scryfall.RateLimited as exc:
            if attempt:
                raise
            print(f"Scryfall asked us to slow down; waiting {exc.retry_after}s.", file=sys.stderr)
            time.sleep(exc.retry_after)
    if r.status_code != 200:
        return None
    usd = [float(p["prices"]["usd"]) for p in r.json().get("data", []) if p["prices"].get("usd")]
    return min(usd) if usd else None


def to_cents(dollars: float | None) -> int | None:
    """A Scryfall USD price (two decimals) as integer cents."""
    return None if dollars is None else parse_cents(f"{dollars:.2f}")


def scryfall_client() -> httpx.Client:
    return httpx.Client(timeout=20, headers={"User-Agent": scryfall.USER_AGENT, "Accept": "application/json"})
