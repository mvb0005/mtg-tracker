"""On-demand Scryfall lookups, scoped to a single set at a time.

This is deliberately not the daily "default_cards" bulk-data pipeline from
the original brief (descoped for v1, no live pricing). It fetches a set's
printings via the search API (paginated, per Scryfall's API guidelines: a
descriptive User-Agent, no per-card calls) and caches the result locally so
repeated runs don't re-hit the network. Every request is paced to Scryfall's
published rate limits, and a 429 stops all requests for the cooldown (_send).
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import threading
import time
from pathlib import Path

import httpx

USER_AGENT = "mtgtracker/0.1 (personal collection tracker, local use only)"
CACHE_DIR = Path(__file__).parent.parent / ".scryfall_cache"

# Scryfall's published limits (https://scryfall.com/docs/api/rate-limits):
# 2 a second for these endpoints, 10 a minute for the manifest, 10 a second
# for everything else. A 429 locks us out for 30 seconds, and sending more
# during that time risks a ban, so a 429 starts a cooldown in which every
# request is refused here without reaching the network. One throttle per
# process, shared by the web's threadpool (hence the lock).
SLOW_PATHS = frozenset({"/cards/search", "/cards/named", "/cards/random", "/cards/collection"})
INTERVALS = {"slow": 0.5, "manifest": 6.0, "other": 0.1}
COOLDOWN = 30.0
_throttle_lock = threading.Lock()
_last_sent: dict[str, float] = {}
_cooldown_until = 0.0


class RateLimited(httpx.HTTPError):
    """Scryfall answered 429, or we're still in the cooldown after one."""

    def __init__(self, seconds: float):
        self.retry_after = max(1, math.ceil(seconds))
        super().__init__(f"Scryfall asked us to slow down; try again in {self.retry_after} seconds")


def _group(path: str) -> str:
    """Each 2/s endpoint is limited on its own; the rest share one budget."""
    if path in SLOW_PATHS:
        return path
    return "manifest" if path == "/cards/manifest" else "other"


def _interval(group: str) -> float:
    return INTERVALS["slow"] if group.startswith("/") else INTERVALS[group]


def _send(client: httpx.Client, method: str, url: str, **kwargs) -> httpx.Response:
    """Every request to api.scryfall.com goes through here: wait out the
    endpoint's interval, refuse during a cooldown, and start one on a 429
    (Retry-After if given, else COOLDOWN). Raises RateLimited for both."""
    global _cooldown_until
    group = _group(httpx.URL(url).path)
    with _throttle_lock:
        now = time.monotonic()
        if now < _cooldown_until:
            raise RateLimited(_cooldown_until - now)
        wait = max(0.0, _last_sent.get(group, -math.inf) + _interval(group) - now)
        _last_sent[group] = now + wait
    if wait:
        _pause(wait)
    resp = client.request(method, url, **kwargs)
    if resp.status_code == 429:
        try:
            seconds = max(float(resp.headers.get("Retry-After", "")), COOLDOWN)
        except ValueError:
            seconds = COOLDOWN
        with _throttle_lock:
            _cooldown_until = max(_cooldown_until, time.monotonic() + seconds)
        raise RateLimited(seconds)
    return resp


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _normalize(name: str) -> str:
    name = name.casefold()
    name = re.sub(r"[^a-z0-9 ]", "", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name


def name_keys(card_name: str) -> set[str]:
    """A card name's normalized form and its front face's ("A // B" -> "a b",
    "a"), so a double-faced card matches however a list or a lot spells it."""
    return {_normalize(card_name), _normalize(card_name.split("//")[0])}


def fetch_set_cards(set_code: str, *, use_cache: bool = True) -> list[dict]:
    """All printings in a set, via the search API (unique=prints)."""
    cache_path = CACHE_DIR / f"{set_code}.json"
    if use_cache and cache_path.exists():
        return json.loads(cache_path.read_text())

    cards: list[dict] = []
    url = f"https://api.scryfall.com/cards/search?q=e%3A{set_code}&unique=prints&order=set"
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    with httpx.Client(timeout=15) as client:
        while url:
            resp = _send(client, "GET", url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            cards.extend(data["data"])
            url = data.get("next_page") if data.get("has_more") else None

    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(cards))
    invalidate_cache()
    return cards


SETS_MAX_AGE = 24 * 3600  # a refresh is only offered for a cache older than this


def fetch_sets(*, refresh: bool = False) -> list[dict]:
    """Every Scryfall set (/sets: code, name, ...), cached as
    CACHE_DIR/meta/sets.json. It lives in meta/ because cached_cards() and the
    printings queue treat every CACHE_DIR/*.json as a list of cards. A cached
    list is reused; refresh=True re-fetches it, but only when the cache is
    older than SETS_MAX_AGE (so an unknown set name can't hammer Scryfall)."""
    path = CACHE_DIR / "meta" / "sets.json"
    if path.exists() and not (refresh and time.time() - path.stat().st_mtime > SETS_MAX_AGE):
        return json.loads(path.read_text())
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(timeout=15) as client:
        resp = _send(client, "GET", "https://api.scryfall.com/sets", headers=headers)
    resp.raise_for_status()
    sets = [{"code": s["code"], "name": s["name"], "set_type": s.get("set_type")}
            for s in resp.json()["data"]]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(sets))
    return sets


class CardLookupError(Exception):
    """A by-name lookup found no card, or the name matches several."""


def fetch_named_card(name: str) -> dict:
    """One card by (fuzzy) name via /cards/named -- an explicit user action,
    e.g. planning a card you don't own. The result is cached as
    CACHE_DIR/cards/<id>.json, a single card object, which cached_cards()
    includes (so it gets an image and type) but which is never a "set" for
    cached_set_codes(). Raises CardLookupError for no match or an ambiguous
    name; other HTTP failures propagate as httpx errors."""
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(timeout=15) as client:
        resp = _send(client, "GET", "https://api.scryfall.com/cards/named", params={"fuzzy": name},
                     headers=headers)
    if resp.status_code == 404:
        error = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
        if error.get("type") == "ambiguous":
            raise CardLookupError(f"'{name}' matches several cards; be more specific")
        raise CardLookupError(f"no card named '{name}'")
    resp.raise_for_status()
    card = resp.json()
    _cache_single(card)
    return card


MAX_QUERY = 900  # characters per search query, well inside what Scryfall accepts
# Scryfall answers 400 to a search with more than 20 nested conditions, and
# each `(e:set (!"A" or !"B"))` clause is two of them.
MAX_CLAUSES = 10


def _prints_path(name: str, set_code: str) -> Path:
    key = hashlib.sha1(_normalize(name).encode()).hexdigest()[:16]
    return CACHE_DIR / "prints" / f"{set_code}-{key}.json"


def fetch_prints_in_sets(pairs: list[tuple[str, str]]) -> dict[tuple[str, str], list[dict]]:
    """Every printing of each (card name, set code) pair, so counting a card's
    printings in a set doesn't need the whole set cached. Pairs not already
    answered (CACHE_DIR/prints/) are asked in as few searches as fit
    MAX_QUERY and MAX_CLAUSES: `(e:soc (!"A" or !"B")) or (e:fic (!"C"))`,
    unique=prints, every page. Each answer is cached, so a dry run and the real run after it ask
    once. Keyed by (normalized name, set code); every card found is cached as
    a single."""
    out: dict[tuple[str, str], list[dict]] = {}
    todo: dict[str, set[str]] = {}
    for name, code in pairs:
        key = (_normalize(name), code)
        path = _prints_path(name, code)
        if path.exists():
            out[key] = json.loads(path.read_text())
        else:
            todo.setdefault(code, set()).add(name)
    clauses = []
    for code, names in sorted(todo.items()):
        quoted = [f'!"{n}"' for n in sorted(names)]
        while quoted:  # one set's names split over clauses if they'd overflow a query
            take = 1
            while take < len(quoted) and len(" or ".join(quoted[:take + 1])) + 20 < MAX_QUERY:
                take += 1
            group, quoted = quoted[:take], quoted[take:]
            clauses.append((code, group, f"(e:{code} ({' or '.join(group)}))"))
    queries, current = [], []
    for clause in clauses:
        if current and (len(current) >= MAX_CLAUSES
                        or len(" or ".join(c[2] for c in [*current, clause])) > MAX_QUERY):
            queries.append(current)
            current = []
        current.append(clause)
    if current:
        queries.append(current)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(timeout=15) as client:
        for query in queries:
            found: list[dict] = []
            url = "https://api.scryfall.com/cards/search"
            params: dict | None = {"q": " or ".join(c[2] for c in query), "unique": "prints"}
            while url:
                resp = _send(client, "GET", url, params=params, headers=headers)
                if resp.status_code == 404:  # a search with no results
                    break
                resp.raise_for_status()
                data = resp.json()
                found.extend(data.get("data", []))
                url, params = (data.get("next_page"), None) if data.get("has_more") else (None, None)
            for card in found:
                _cache_single(card)
            for code, group, _ in query:
                for quoted in group:
                    name = quoted[2:-1]
                    key = (_normalize(name), code)
                    out[key] = [c for c in found if c["set"] == code and key[0] in _names(c)]
                    path = _prints_path(name, code)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(json.dumps(out[key]))
    return out


def _cache_single(card: dict) -> None:
    cards_dir = CACHE_DIR / "cards"
    cards_dir.mkdir(parents=True, exist_ok=True)
    (cards_dir / f"{card['id']}.json").write_text(json.dumps(card))
    invalidate_cache()


def _find(cards: list[dict], ident: dict) -> dict | None:
    """The card among `cards` that an identifier means; by name, the closest one (_name_rank)."""
    if "id" in ident:
        return next((c for c in cards if c["id"] == ident["id"]), None)
    if "set" in ident:
        return next((c for c in cards if c["set"] == ident["set"]
                     and c["collector_number"] == ident["collector_number"]), None)
    wanted = _normalize(ident["name"])
    return min((c for c in cards if wanted in _names(c)), key=lambda c: _name_rank(c, wanted), default=None)


def _name_rank(card: dict, name: str) -> int:
    """How surely one of a card's _names means this card: 0 for its whole
    name, 1 for its front face, 2 when another card may have that name
    ("Brainstorm" is also the back of Harmonized Trio // Brainstorm, and
    tokens, art cards and reversible printings repeat names)."""
    if name == _normalize(card["name"]):
        return 0
    front = name == _normalize(card["name"].split("//")[0])
    repeats = card.get("layout") in ("double_faced_token", "art_series", "reversible_card")
    return 1 if front and not repeats else 2


def _names(card: dict) -> set[str]:
    return {_normalize(card["name"])} | {_normalize(f["name"]) for f in card.get("card_faces") or []}


def _fetch_one(client: httpx.Client, ident: dict, headers: dict) -> dict | None:
    """One card by identifier via the per-card endpoints. None for a 404; a
    429 raises RateLimited (never retried: see _send)."""
    if "id" in ident:
        url, params = f"https://api.scryfall.com/cards/{ident['id']}", None
    elif "set" in ident:
        url, params = f"https://api.scryfall.com/cards/{ident['set']}/{ident['collector_number']}", None
    else:
        url, params = "https://api.scryfall.com/cards/named", {"fuzzy": ident["name"]}
    resp = _send(client, "GET", url, params=params, headers=headers)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def _fetch_each(
    client: httpx.Client, idents: list[dict], headers: dict, original: Exception,
) -> list[dict | None]:
    """Fallback for a batch the collection endpoint failed: one GET per
    identifier, in order. If Scryfall can't be reached at all, raises
    `original` (the batch's own failure) rather than a per-card error."""
    out: list[dict | None] = []
    reached = False
    for ident in idents:
        try:
            card = _fetch_one(client, ident, headers)
        except httpx.TransportError:
            if not reached:
                raise original from None
            raise
        reached = True
        if card is not None:
            _cache_single(card)
        out.append(card)
    return out


def fetch_collection(identifiers: list[dict]) -> list[dict | None]:
    """Resolve many cards at once via POST /cards/collection (75 per
    request, a short pause between batches, per Scryfall's guidelines).
    Each identifier is {"id": <scryfall id>}, {"set": ..., "collector_number":
    ...} or {"name": ...}. Anything already in the cache is answered from it
    (a name matches the first cached printing, any one will do, of the card
    with that whole name, else of one with that front face; a back face alone
    isn't trusted, since the card with that whole name may just not be
    cached, so it is asked for and only used if Scryfall has nothing). The
    rest go to Scryfall. If the collection POST times out, fails to connect or
    returns a 5xx, that batch is resolved one card at a time instead (GET
    /cards/{id}, /cards/{set}/{number}, /cards/named?fuzzy=), paced by
    _send; if Scryfall can't be reached at all, the POST's own exception is
    raised, and a 429 raises RateLimited. Returns one card (or None if not found)
    per identifier, in order, and caches every card found like
    fetch_named_card does. An explicit user action only (e.g. importing a
    list) -- never called on page load."""
    by_id: dict[str, dict] = {}
    by_number: dict[tuple[str, str], dict] = {}
    by_name: dict[str, dict] = {}
    for card in cached_cards():
        by_id[card["id"]] = card
        by_number[(card["set"], card["collector_number"])] = card
        for name in _names(card):
            if name not in by_name or _name_rank(card, name) < _name_rank(by_name[name], name):
                by_name[name] = card
    results: list[dict | None] = []
    carriers: dict[int, dict] = {}  # index -> a cached card that only has the name on a back face
    missing: list[int] = []
    for i, ident in enumerate(identifiers):
        if "id" in ident:
            results.append(by_id.get(ident["id"]))
        elif "set" in ident:
            results.append(by_number.get((ident["set"], ident["collector_number"])))
        else:
            name = _normalize(ident["name"])
            card = by_name.get(name)
            if card is not None and _name_rank(card, name) == 2:
                carriers[i], card = card, None
            results.append(card)
        if results[-1] is None:
            missing.append(i)

    if not missing:
        return results
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    with httpx.Client(timeout=30) as client:
        for start in range(0, len(missing), 75):
            batch = missing[start:start + 75]
            idents = [identifiers[i] for i in batch]
            try:
                resp = _send(client, "POST", "https://api.scryfall.com/cards/collection",
                             json={"identifiers": idents}, headers=headers)
                if resp.status_code >= 500:
                    resp.raise_for_status()
            except (httpx.TransportError, httpx.HTTPStatusError) as e:
                for i, card in zip(batch, _fetch_each(client, idents, headers, e), strict=True):
                    results[i] = card or carriers.get(i)
                continue
            resp.raise_for_status()
            found = resp.json().get("data", [])
            for card in found:
                _cache_single(card)
            for i in batch:
                results[i] = _find(found, identifiers[i]) or carriers.get(i)
    return results


# What a token's file leaves out: a Treasure links to hundreds of cards, and nothing here reads its prices.
_TOKEN_DROPS = ("all_parts", "prices", "purchase_uris", "related_uris")
_tokens: dict[Path, dict] = {}


def cached_token(token_id: str) -> dict | None:
    """A token card from CACHE_DIR/tokens/, never hitting the network; None
    until fetch_tokens has asked for it."""
    path = CACHE_DIR / "tokens" / f"{token_id}.json"
    if path not in _tokens:
        try:
            _tokens[path] = json.loads(path.read_text())
        except FileNotFoundError:
            return None
    return _tokens[path]


def fetch_tokens(token_ids: list[str]) -> list[str]:
    """Look up token cards by Scryfall id (75 per request) and cache each as
    CACHE_DIR/tokens/<id>.json. Ids already cached aren't asked again.
    Returns the ids Scryfall doesn't know. They have their own folder because
    some tokens are named like a real card (Llanowar Elves): in cards/ one
    could become that card's default printing or answer a lookup by name. An
    explicit user action only, never called on page load."""
    missing = [i for i in dict.fromkeys(token_ids) if cached_token(i) is None]
    if not missing:
        return []
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    tokens_dir = CACHE_DIR / "tokens"
    with httpx.Client(timeout=30) as client:
        for start in range(0, len(missing), 75):
            idents = [{"id": i} for i in missing[start:start + 75]]
            resp = _send(client, "POST", "https://api.scryfall.com/cards/collection",
                         json={"identifiers": idents}, headers=headers)
            resp.raise_for_status()
            tokens_dir.mkdir(parents=True, exist_ok=True)
            for card in resp.json().get("data", []):
                kept = {k: v for k, v in card.items() if k not in _TOKEN_DROPS}
                (tokens_dir / f"{card['id']}.json").write_text(json.dumps(kept))
    return [i for i in missing if cached_token(i) is None]


_cached_cards: dict[str, object] = {}

# How often cached_cards() re-checks every cache file's mtime. In between it
# only stats the two cache directories, whose mtimes change whenever a file
# is added or removed. A page does hundreds of card lookups, and statting
# every one of hundreds of cached cards per lookup made pages take seconds.
FULL_CHECK_SECONDS = 5.0


def _dir_mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except FileNotFoundError:
        return None


def invalidate_cache() -> None:
    """Make the next cached_cards() call re-check every file (called after
    this process writes to the cache)."""
    _cached_cards.pop("checked_at", None)


def cached_cards() -> list[dict]:
    """Every card already cached, never hitting the network: each set in
    CACHE_DIR/*.json plus single cards in CACHE_DIR/cards/*.json (from
    fetch_named_card). Parsed once and reused until a cache file is added or
    changes: added/removed files are seen at once (directory mtimes), a file
    rewritten in place by another process within FULL_CHECK_SECONDS."""
    cheap = (str(CACHE_DIR), _dir_mtime(CACHE_DIR), _dir_mtime(CACHE_DIR / "cards"))
    now = time.monotonic()
    if (
        "cards" in _cached_cards and _cached_cards.get("cheap") == cheap
        and now - _cached_cards.get("checked_at", -FULL_CHECK_SECONDS) < FULL_CHECK_SECONDS  # type: ignore[operator]
    ):
        return _cached_cards["cards"]  # type: ignore[return-value]
    set_files = sorted(CACHE_DIR.glob("*.json"))
    card_files = sorted((CACHE_DIR / "cards").glob("*.json"))
    key = tuple((str(p), p.stat().st_mtime_ns) for p in (*set_files, *card_files))
    if _cached_cards.get("key") != key:
        cards = [card for p in set_files for card in json.loads(p.read_text())]
        cards += [json.loads(p.read_text()) for p in card_files]
        _cached_cards["cards"] = cards
        _cached_cards["key"] = key
    _cached_cards["cheap"] = cheap
    _cached_cards["checked_at"] = now
    return _cached_cards["cards"]  # type: ignore[return-value]


def index_by_name(cards: list[dict]) -> dict[str, list[dict]]:
    index: dict[str, list[dict]] = {}
    for card in cards:
        index.setdefault(_normalize(card["name"]), []).append(card)
    return index


def find_matches(index: dict[str, list[dict]], name: str) -> list[dict]:
    return index.get(_normalize(name), [])
