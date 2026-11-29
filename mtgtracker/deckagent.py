"""Ask Claude for changes to a deck. A request goes to every arm
("model:effort" in AGENT_ARMS; Haiku alone by default) at once: each run
reads the same snapshot of the deck, researches cards with the deckbuilding
skill's own helpers (oracle text, Scryfall search, prices, the list checker),
then posts deck suggestions. A run that fails is retried on AGENT_FALLBACK
(Sonnet). What anyone already owns is left out, so it doesn't steer the
picks. It never changes a deck: the owner compares, swipes and accepts on the
Suggestions page as with any other suggestion.

Every card a run picks is an `agent_proposals` row with its own reason; a
card two arms both pick is one suggestion, so the owner votes once and the
vote scores both (`arm_stats`). Cards carry no model name, so votes are blind.

Spend guards: AGENT_MONTHLY_CAP_CENTS over every run this calendar month
(UTC), AGENT_DAILY_RUNS requests per person, one request at a time in the
process, and a task budget and iteration cap per run. No ANTHROPIC_API_KEY
means off.
"""

from __future__ import annotations

import collections
import functools
import importlib.util
import json
import logging
import os
import re
import sqlite3
import sys
import threading
import time
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from mtgtracker import db, deckmods, scryfall, skillpack, suggestions
from mtgtracker.services import CodedError, ServiceError
from mtgtracker.services import suggestions as suggestion_service
from mtgtracker.web import queries

log = logging.getLogger(__name__)

# Haiku did well in the first live runs at about 1/40 of Opus's cost (2026-11-28).
DEFAULT_ARMS = "claude-haiku-5-5:medium"
DEFAULT_FALLBACK = "claude-sonnet-5-5:medium"
EFFORTS = ("low", "medium", "high", "xhigh", "max")
# $ per million tokens = microdollars per token: (input, output, cache read).
# Cache writes (5-minute) are 1.25x input.
PRICES = {
    "claude-fable-5-2": (Decimal("8"), Decimal("40"), Decimal("0.20")),
    "claude-opus-5-5": (Decimal("4"), Decimal("20"), Decimal("0.20")),
    "claude-sonnet-5-5": (Decimal("2"), Decimal("10"), Decimal("0.10")),
    "claude-haiku-5-5": (Decimal("0.10"), Decimal("0.50"), Decimal("0.01")),
}
HAIKU_LONG = (Decimal("0.50"), Decimal("2.50"), Decimal("0.05"))  # prompts over 100K tokens
# Server-side refusal fallbacks exist for these (not Haiku).
FALLBACK_MODELS = {"claude-fable-5-2", "claude-opus-5-5", "claude-sonnet-5-5"}
BETAS = ("task-budgets-2026-03-13",)
FALLBACK_BETA = "server-side-fallback-2026-07-01"

MAX_REQUEST = 1000
MAX_ITERATIONS = 40
TASK_BUDGET = 250_000
MAX_SUGGESTIONS = 60
STALE_AFTER = timedelta(minutes=30)

_request_lock = threading.Lock()
# What each running run is doing, for the page's progress panel. In memory:
# one replica, and a restart ends every run anyway.
_progress: dict[int, list[str]] = {}
_progress_lock = threading.Lock()
MAX_STEPS = 40


def note(run_id: int, step: str) -> None:
    with _progress_lock:
        steps = _progress.setdefault(run_id, [])
        steps.append(step[:2000])
        del steps[:-MAX_STEPS]


def steps(run_id: int) -> list[str]:
    with _progress_lock:
        return list(_progress.get(run_id, ()))


STEP_SEP = " · "  # between card names in a step: names themselves can hold commas


def _names(names) -> str:
    return STEP_SEP.join(names or [])


def describe(tool: str, args: dict) -> str | None:
    """A tool call as one line for the owner to read while they wait."""
    if tool == "search_cards":
        return None  # search_cards notes the query as sent, with the deck's colors added
    if tool == "card_text":
        return f"Reading card text: {_names(args.get('names'))}"
    if tool == "prices":
        return f"Checking prices: {_names(args.get('names'))}"
    if tool == "check_list":
        n = len(args.get("adds") or [])
        return f"Checking the list with {n} swap{'s' if n != 1 else ''}" if n else "Checking the list"
    if tool == "post_suggestions":
        n = len(args.get("items") or [])
        return f"Posting {n} suggestion{'s' if n != 1 else ''}: {args.get('theme', '')}"
    if tool == "propose_commander":
        return f"Proposing a new commander: {args.get('name', '')}"
    if tool == "deck_history":
        return "Reading the deck's version history"
    return tool  # one request at a time: Scryfall's limits and the budget


class AgentError(ServiceError):
    """A request that can't start; the message is safe to show."""


class AgentLimit(CodedError):
    code = "agent_limit"
    status = 429


# -- configuration -------------------------------------------------------------

def enabled() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _arm(item: str, var: str) -> tuple[str, str]:
    model, _, effort = item.strip().partition(":")
    effort = effort or "medium"
    if model not in PRICES or effort not in EFFORTS:
        raise ValueError(f"{var}: unknown arm {item.strip()!r}")
    return model, effort


def arms() -> list[tuple[str, str]]:
    """The arms every request runs on (AGENT_ARMS, comma-separated)."""
    return [_arm(item, "AGENT_ARMS") for item in (os.environ.get("AGENT_ARMS") or DEFAULT_ARMS).split(",")]


def fallback() -> tuple[str, str] | None:
    """The arm a failed run is retried on (AGENT_FALLBACK; empty for none)."""
    item = os.environ.get("AGENT_FALLBACK", DEFAULT_FALLBACK).strip()
    return _arm(item, "AGENT_FALLBACK") if item else None


def monthly_cap_microusd() -> int:
    return int(os.environ.get("AGENT_MONTHLY_CAP_CENTS", "2500")) * 10_000


def daily_runs() -> int:
    return int(os.environ.get("AGENT_DAILY_RUNS", "10"))


def cost_microusd(model: str, usage) -> int:
    """What one response cost, from its usage block."""
    price_in, price_out, price_read = PRICES.get(model, PRICES["claude-opus-5-5"])
    read = usage.cache_read_input_tokens or 0
    write = usage.cache_creation_input_tokens or 0
    if model == "claude-haiku-5-5" and usage.input_tokens + read + write > 100_000:
        price_in, price_out, price_read = HAIKU_LONG
    total = (usage.input_tokens * price_in + usage.output_tokens * price_out + read * price_read
             + write * price_in * Decimal("1.25"))
    return int(total.to_integral_value())


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


# -- the skill's helpers -------------------------------------------------------

SCRIPTS = skillpack.SKILL_DIR / "scripts"
_skill: dict[str, object] = {}


def skill(name: str):
    """A module of the skill's scripts (`_common`, `search`, `cards`,
    `check_list`), so the agent and the downloaded skill share one copy."""
    if name not in _skill:
        if str(SCRIPTS) not in sys.path:
            sys.path.append(str(SCRIPTS))  # the scripts import `_common` by name
        if name == "_common":
            import _common  # type: ignore[import-not-found]
            _skill[name] = _common
        else:
            spec = importlib.util.spec_from_file_location(f"mtg_skill_{name}", SCRIPTS / f"{name}.py")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            _skill[name] = module
    return _skill[name]


def skill_guide() -> str:
    """Sections 1 and 2 of SKILL.md (the commander, the fundamentals)."""
    text = (skillpack.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    match = re.search(r"^## 1\..*?(?=^## 3\.)", text, re.S | re.M)
    return match.group(0).strip() if match else ""


# -- starting a run ------------------------------------------------------------

OPEN = ("queued", "running")


def settle_interrupted(conn: sqlite3.Connection) -> int:
    """At startup: runs live in this process's threads, and the site runs one
    replica, so any run still open was cut off by the restart (a deploy). Call
    them failed now rather than leaving the deck locked until STALE_AFTER."""
    cur = conn.execute(
        "UPDATE agent_runs SET status = 'failed', error = 'Interrupted by a restart; ask again.',"
        " finished_at = ?"
        " WHERE status IN ('queued', 'running')",
        (_now(),),
    )
    conn.commit()
    return cur.rowcount


def _settle_stale(conn: sqlite3.Connection) -> None:
    """Runs a restart interrupted never finish; call them failed."""
    cutoff = (datetime.now(UTC) - STALE_AFTER).isoformat(timespec="seconds")
    conn.execute(
        "UPDATE agent_runs SET status = 'failed', error = 'interrupted', finished_at = ?"
        " WHERE status IN ('queued', 'running') AND created_at < ?",
        (_now(), cutoff),
    )


def month_spend_microusd(conn: sqlite3.Connection) -> int:
    start = datetime.now(UTC).strftime("%Y-%m-01")
    return conn.execute(
        "SELECT COALESCE(SUM(cost_microusd), 0) FROM agent_runs WHERE created_at >= ?", (start,)
    ).fetchone()[0]


def start(conn: sqlite3.Connection, deck_id: int, user_id: int, request: str, *, commit: bool = True) -> int:
    """Queue a request with one run per arm (the caller has run
    require_own_deck) and return the request's id; the caller then runs
    `spawn` to work on it off the request thread."""
    request = (request or "").strip()
    if not enabled():
        raise AgentError("Asking Claude isn't set up on this site.")
    if not request:
        raise AgentError("Say what you'd like changed.")
    if len(request) > MAX_REQUEST:
        raise AgentError(f"Keep the request under {MAX_REQUEST} characters.")
    _settle_stale(conn)
    if conn.execute(
        "SELECT 1 FROM agent_runs r JOIN agent_requests q ON q.id = r.request_id"
        " WHERE q.deck_id = ? AND r.status IN ('queued', 'running')", (deck_id,)
    ).fetchone():
        raise AgentLimit("Claude is already working on this deck.")
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="seconds")
    today = conn.execute("SELECT COUNT(*) FROM agent_requests WHERE user_id = ? AND created_at >= ?",
                         (user_id, since)).fetchone()[0]
    if today >= daily_runs():
        raise AgentLimit(f"That's {today} requests in the last day; try again tomorrow.")
    if month_spend_microusd(conn) >= monthly_cap_microusd():
        raise AgentLimit("This month's budget for asking Claude is used up.")
    now = _now()
    request_id = conn.execute(
        "INSERT INTO agent_requests (deck_id, user_id, request, created_at) VALUES (?, ?, ?, ?)",
        (deck_id, user_id, request, now),
    ).lastrowid
    for model, effort in arms():
        conn.execute(
            "INSERT INTO agent_runs (request_id, arm, model, effort, created_at) VALUES (?, ?, ?, ?, ?)",
            (request_id, f"{model}:{effort}", model, effort, now),
        )
    if commit:
        conn.commit()
    return request_id


def get(conn: sqlite3.Connection, request_id: int) -> dict | None:
    """A request with its runs (each with how many cards it proposed) and an
    overall status: running while any run is, else done if any run is."""
    row = conn.execute("SELECT * FROM agent_requests WHERE id = ?", (request_id,)).fetchone()
    if row is None:
        return None
    runs = [dict(r) for r in conn.execute(
        "SELECT r.*, (SELECT COUNT(*) FROM agent_proposals p WHERE p.run_id = r.id) AS proposed,"
        " (julianday(r.finished_at) - julianday(r.started_at)) * 86400 AS seconds"
        " FROM agent_runs r WHERE r.request_id = ? ORDER BY r.id", (request_id,))]
    for r in runs:
        r["picks"] = [dict(p) for p in conn.execute(
            "SELECT s.card_name, s.cut_card_name, p.reason FROM agent_proposals p"
            " JOIN deck_suggestions s ON s.id = p.suggestion_id WHERE p.run_id = ? ORDER BY p.id",
            (r["id"],))]
    statuses = {r["status"] for r in runs}
    status = "running" if statuses & set(OPEN) else "done" if "done" in statuses else "failed"
    suggested = conn.execute(
        "SELECT COUNT(DISTINCT p.suggestion_id) FROM agent_proposals p JOIN agent_runs r ON r.id = p.run_id"
        " WHERE r.request_id = ?", (request_id,)).fetchone()[0]
    for r in runs:
        # Live while it runs, from the row once it's over.
        r["steps"] = steps(r["id"]) if r["status"] in OPEN else json.loads(r["steps"] or "[]")
        total_in = r["input_tokens"] + r["cache_read_tokens"] + r["cache_write_tokens"]
        r["cache_share"] = r["cache_read_tokens"] / total_in if total_in else None
    return {**dict(row), "runs": runs, "status": status, "suggested": suggested,
            "cost_microusd": sum(r["cost_microusd"] for r in runs),
            "elapsed": elapsed_seconds(row["created_at"])}


def elapsed_seconds(since: str) -> int:
    return max(0, int((datetime.now(UTC) - datetime.fromisoformat(since)).total_seconds()))


def runs_for(conn: sqlite3.Connection, suggestion_ids) -> list[dict]:
    """Every run that proposed any of these suggestions, each with its
    request's text, in run order (the "From Claude" line on a theme). From
    agent_proposals, not agent_run_id: a card two arms picked was created by
    whichever posted first, and the other must still show up."""
    sids = sorted(set(suggestion_ids))
    if not sids:
        return []
    ids = sorted({r[0] for r in conn.execute(
        "SELECT DISTINCT run_id FROM agent_proposals"
        f" WHERE suggestion_id IN ({','.join('?' * len(sids))})", sids)})
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    out = []
    for (request_id,) in conn.execute(
        f"SELECT DISTINCT request_id FROM agent_runs WHERE id IN ({marks}) ORDER BY request_id", ids
    ):
        req = get(conn, request_id)
        out += [{**r, "request": req["request"]} for r in req["runs"] if r["id"] in ids]
    return out


def history(conn: sqlite3.Connection, deck_id: int, *, limit: int = 10) -> list[dict]:
    """The deck's requests before the latest one, newest first."""
    ids = [r[0] for r in conn.execute("SELECT id FROM agent_requests WHERE deck_id = ? ORDER BY id DESC"
                                      " LIMIT ? OFFSET 1", (deck_id, limit))]
    return [get(conn, i) for i in ids]


def latest_for(conn: sqlite3.Connection, deck_id: int) -> dict | None:
    row = conn.execute("SELECT id FROM agent_requests WHERE deck_id = ? ORDER BY id DESC LIMIT 1",
                       (deck_id,)).fetchone()
    return get(conn, row["id"]) if row else None


# -- the prompt ----------------------------------------------------------------

SYSTEM = """You are a Magic: The Gathering Commander deckbuilding assistant on a small \
private collection-tracker site that friends share. The deck's owner asked you for changes. \
Research the deck and candidate cards with your tools, then post your recommendations with \
post_suggestions. The owner reviews them on the deck's Suggestions page (side by side with \
the card each replaces, or one at a time with like/pass) and applies the ones they accept. \
You cannot change the deck yourself, and nothing you post changes it.

How to work:
- Start from the owner's request and the deck notes: the notes hold their rules (budget caps, \
borrowing, play style) and past decisions. Honor them without asking; you cannot ask \
questions mid-run, so where something is unclear make a reasonable call and say so in the \
closing summary.
- Read exact oracle text with card_text before relying on what a card does. Never write a \
reason from memory: a wrong number in a reason is worse than none.
- Find candidates with search_cards (Scryfall syntax). Look from a few angles, not just the \
first page of one query.
- Check prices with prices when the owner has a budget. Pick the best cards for the deck; \
whether the owner already has them doesn't matter here.
- Run check_list with your proposed adds and cuts to see the slot counts, curve, color \
identity and legality before you post.
- Each suggestion fixes a named gap or improves the engine. Pair it with the card it replaces \
(`replaces`, the exact name on the list) so the deck stays at 100; several options for the \
same slot are fine and show side by side. Say in `replaces_reason` why that card is the one to \
cut (one sentence, from its real text and role here). Leave `replaces` empty only when the deck is \
short of 100 or the owner asked for a pool of candidates.
- Earlier suggestions are listed with their state and the owner's votes and notes. Never \
re-suggest a dismissed card, and treat dismissals and pass notes as feedback. deck_history \
shows what past versions added and cut; don't undo a recent decision without saying why.
- When the owner asks for a different commander, call propose_commander first. It posts the \
commander swap as a suggestion (the owner accepts it like any other), and from then on \
search_cards, check_list and post_suggestions use the new commander's colors, so you can \
rebuild around it. The old commander stays in the 99, no longer the commander: the new \
one takes the slot of another card (the weakest fit), never the old commander's. Suggest \
cutting the old commander separately only if it no longer works in the deck.
- Give each batch a short theme ("Cheaper card draw") and each card a one- or two-sentence \
reason drawn from its real text and this deck's plan.
- Be economical: a focused request usually needs 3 to 12 suggestions, not dozens. Stop \
researching once you have a good answer.

When you are done, post with post_suggestions (you may call it more than once for different \
themes), then end with a short plain-text summary for the owner: what you suggested and why, \
anything you deliberately left out, and any assumption you made. No tables, no headings.

The site's deckbuilding guide follows; use it as guardrails, not laws.

"""


def _deck_context(conn: sqlite3.Connection, deck_id: int, user_id: int) -> tuple[str, str, dict]:
    """(the deck, what's in flight, facts for the tools). The first part
    changes only when the deck or its notes do, so it gets its own cache
    breakpoint: asking again about the same deck reads it from the cache.
    Everything in it is sorted, never in set or dict-iteration order."""
    detail = queries.get_deck(conn, deck_id, viewer_id=user_id)
    deck = detail["deck"]
    counts: collections.Counter = collections.Counter()
    for g in detail["groups"]:
        counts[g["card_name"]] += g["qty"]
    identity = "".join(detail["identity"]) or "colorless"
    parts = [
        f"Deck: {deck['name']} (format {deck['format'] or 'unknown'}, version {deck['version']})",
        f"Commander: {deck['commander'] or 'none set'}",
        f"Color identity: {identity}. Cards on the list: {detail['list_count']}.",
        "Notes from the owner:\n" + (deck["notes"].strip() if deck["notes"] else "(none)"),
    ]
    # Card names only: what the owner (or friends) already own stays out, so
    # it doesn't steer the picks.
    listed = sorted(counts.items(), key=lambda kv: (kv[0].casefold(), kv[0]))
    parts.append("The list:\n" + "\n".join(f"{n} {name}" for name, n in listed))
    stable, parts = "\n\n".join(parts), []
    pending = deckmods.pending_changes(conn, deck_id)
    if pending:
        parts.append(f"{len(pending)} change(s) are queued on the Modify page already:\n" + "\n".join(
            f"- add {c['add_card_name']}" + (f" for {c['cut_card_name']}" if c["cut_card_name"] else "")
            for c in pending
        ))
    earlier = suggestions.list_for(conn, deck_id)[-150:]
    if earlier:
        rows = []
        for s in earlier:
            vote = {"up": ", liked", "down": ", passed"}.get(s.get("vote") or "", "")
            note = f", note: {s['vote_note']}" if s.get("vote_note") else ""
            cut = f" for {s['cut_card_name']}" if s["cut_card_name"] else ""
            as_cmd = " (as the new commander)" if s["as_commander"] else ""
            rows.append(f"- {s['card_name']}{as_cmd}{cut}: {s['state']}{vote}{note}")
        parts.append("Earlier suggestions:\n" + "\n".join(rows))
    in_flight = "\n\n".join(parts) or "No queued changes and no earlier suggestions."
    return stable, in_flight, {"counts": counts, "commander": deck["commander"], "identity": identity}


# -- tools ---------------------------------------------------------------------

class Suggestion(BaseModel):
    model_config = ConfigDict(extra="forbid")  # strict tool schemas must be closed

    name: str = Field(description="The card to add, its exact English name.")
    replaces: str | None = Field(description="The card on the list it replaces, or null.")
    reason: str = Field(description="One or two sentences: why this card, for this deck.")
    replaces_reason: str | None = Field(
        description="One sentence: why the replaced card is the one to cut (its weakness in this"
                    " deck), or null when nothing is replaced.")


_post_lock = threading.Lock()


def _proposal_target(conn: sqlite3.Connection, deck_id: int, item: dict, created: set[int]) -> int | None:
    """The suggestion a posted item ended up as: the one just created for it,
    an open one already in the same slot, or a dismissed one (any slot). None
    when the card is already on the list."""
    keys = scryfall.name_keys(item["name"])
    cut = scryfall.name_keys(item["replaces"]) if item["replaces"] else set()
    rows = conn.execute("SELECT id, card_name, cut_card_name, status FROM deck_suggestions"
                        " WHERE deck_id = ? ORDER BY id DESC", (deck_id,)).fetchall()

    def same(row):
        row_cut = scryfall.name_keys(row["cut_card_name"]) if row["cut_card_name"] else set()
        same_slot = bool(row_cut & cut) if cut else not row_cut
        return bool(scryfall.name_keys(row["card_name"]) & keys) and same_slot

    for row in rows:
        if row["id"] in created and same(row):
            return row["id"]
    for row in rows:
        if row["status"] != "dismissed" and same(row):
            return row["id"]
    for row in rows:
        if row["status"] == "dismissed" and scryfall.name_keys(row["card_name"]) & keys:
            return row["id"]
    return None


def _retrying(fn):
    """Wait out one Scryfall cooldown: this runs off the request thread."""
    try:
        return fn()
    except scryfall.RateLimited as exc:
        time.sleep(exc.retry_after)
        return fn()


def make_tools(conn: sqlite3.Connection, run_id: int, deck_id: int, user_id: int, deck: dict, stats: dict):
    from anthropic import beta_tool
    from anthropic.lib.tools import ToolError

    common = skill("_common")
    http = common.scryfall_client()
    # This arm's own copy: propose_commander changes its colors, and the
    # arms share one snapshot.
    deck = {**deck, "new_commander": None}

    def counted(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            stats["tool_calls"] += 1
            if (step := describe(fn.__name__, kwargs)) is not None:
                note(run_id, step)
            try:
                return fn(*args, **kwargs)
            except ToolError:
                raise
            except scryfall.RateLimited as exc:
                raise ToolError(f"Scryfall asked us to slow down for {exc.retry_after}s; "
                                "work with what you have.") from exc
            except Exception as exc:
                log.exception("agent run %s: tool %s failed", run_id, fn.__name__)
                raise ToolError(f"{fn.__name__} failed: {exc}") from exc
        return wrapper

    @beta_tool(strict=True)
    @counted
    def card_text(names: list[str]) -> str:
        """Exact oracle text, cost, type, color identity, Commander legality and Game Changer status of cards.

        Args:
            names: Card names (up to 40).
        """
        cards_mod = skill("cards")
        names = names[:40]
        found = _retrying(lambda: scryfall.fetch_collection([{"name": n} for n in names]))
        return "\n\n".join(cards_mod.describe(c) if c else f"{n}: not found on Scryfall"
                           for n, c in zip(names, found, strict=True))

    @beta_tool(strict=True)
    @counted
    def search_cards(query: str, order: str, limit: int) -> str:
        """Search Scryfall with Scryfall syntax (https://scryfall.com/docs/syntax),
        e.g. 'o:"draw a card" t:creature mv<=3 usd<=2'. The deck's color identity,
        Commander legality and paper are added for you.

        Args:
            query: A Scryfall query.
            order: edhrec (popular first, usually best), usd, cmc or name.
            limit: How many cards to return, at most 75.
        """
        search_mod = skill("search")
        q = query
        if not re.search(r"\b(id|identity|ci|commander)[<>=:]", q):
            q += f" id<={deck['identity'] if deck['identity'] != 'colorless' else 'c'}"
        q += " legal:commander game:paper"
        order = order if order in ("edhrec", "usd", "cmc", "name") else "edhrec"
        note(run_id, f"Searching Scryfall: {q}")
        try:
            cards, total = _retrying(lambda: search_mod.search(http, q, order, max(1, min(limit, 75))))
        except SystemExit as exc:  # the script's way of saying "bad query"
            raise ToolError(str(exc)) from exc
        lines = []
        for c in cards:
            usd = (c.get("prices") or {}).get("usd")
            text = " / ".join(search_mod._text(c).splitlines())
            text = text[:217] + "..." if len(text) > 220 else text
            lines.append(f"- {c['name']} [{search_mod._cost(c)}] {c.get('type_line', '')} | "
                         f"{'$' + usd if usd else 'no price'} | {text}")
        shown = f"{len(cards)} of {total}" if total > len(cards) else str(len(cards))
        return "\n".join(lines) + f"\n\n{shown} cards for: {q}"

    @beta_tool(strict=True)
    @counted
    def prices(names: list[str]) -> str:
        """Cheapest paper USD price over all printings (nonfoil) for each card.

        Args:
            names: Card names.
        """
        out = []
        for n in names[:80]:
            usd = 0.10 if n in common.BASICS else _retrying(lambda n=n: common.cheapest_usd(http, n))
            out.append(f"{n}: {f'${usd:.2f}' if usd is not None else 'no price found'}")
        return "\n".join(out)


    @beta_tool(strict=True)
    @counted
    def check_list(adds: list[str], cuts: list[str]) -> str:
        """Check the deck with some cards added and cut: count, singleton rule, color
        identity, legality, heuristic slot counts (ramp, draw, interaction, wipes...),
        curve and pips. Pass empty lists to check the deck as it is.

        Args:
            adds: Cards to add.
            cuts: Cards to cut (names on the list).
        """
        key = common.key
        counts, names = collections.Counter(), {}
        for name, qty in deck["counts"].items():
            counts[key(name)] += qty
            names[key(name)] = name
        missing, swap = [], deck["new_commander"]
        # Count the proposed commander in, unless the model already did.
        if swap and counts[key(swap["name"])] == 0 and key(swap["name"]) not in {key(a) for a in adds}:
            adds = [swap["name"], *adds]
            if swap["replaces"] and key(swap["replaces"]) not in {key(c) for c in cuts}:
                cuts = [swap["replaces"], *cuts]
        for c in cuts:
            if counts[key(c)] > 0:
                counts[key(c)] -= 1
            else:
                missing.append(c)
        for a in adds:
            counts[key(a)] += 1
            names.setdefault(key(a), a)
        report = _retrying(lambda: skill("check_list").check(+counts, names, deck["commander"]))
        if missing:
            report = "Not on the list, so not cut: " + ", ".join(missing) + "\n\n" + report
        if swap:
            for_ = f" for {swap['replaces']}" if swap["replaces"] else ""
            report = f"Counted with the proposed commander {swap['name']} in{for_}.\n\n" + report
        return report

    @beta_tool(strict=True)
    @counted
    def post_suggestions(theme: str, items: list[Suggestion]) -> str:
        """Post a batch of suggestions to the deck's Suggestions page for the owner
        to review. Prices are looked up for you.

        Args:
            theme: A short title for the batch, e.g. "Cheaper card draw".
            items: The suggestions.
        """
        items = [i if isinstance(i, Suggestion) else Suggestion.model_validate(i) for i in items]
        # The search filters by the deck's colors, but a model can name any card.
        allowed = set() if deck["identity"] == "colorless" else set(deck["identity"])
        problems = []
        found = _retrying(lambda: scryfall.fetch_collection([{"name": i.name} for i in items]))
        for card in filter(None, found):
            outside = set(card.get("color_identity") or ()) - allowed
            legal = (card.get("legalities") or {}).get("commander")
            if outside:
                problems.append(f"{card['name']} is outside the deck's colors ({''.join(sorted(outside))});"
                                " if the owner wants a new commander, call propose_commander first")
            elif legal is not None and legal != "legal":
                problems.append(f"{card['name']} isn't Commander-legal ({legal})")
        if problems:
            raise ToolError("Nothing was posted. " + "; ".join(problems) + ". Drop those and post again.")
        return post(theme, items)[0]

    def post(theme: str, items: list[Suggestion], *, as_commander: bool = False) -> tuple[str, dict]:
        so_far = conn.execute("SELECT COUNT(*) FROM agent_proposals WHERE run_id = ?",
                              (run_id,)).fetchone()[0]
        if so_far + len(items) > MAX_SUGGESTIONS:
            raise ToolError(f"At most {MAX_SUGGESTIONS} suggestions per request; {so_far} posted so far.")
        batch = []
        for item in items:
            usd = None if item.name in common.BASICS else _retrying(
                lambda n=item.name: common.cheapest_usd(http, n))
            batch.append({"name": item.name, "replaces": item.replaces or None, "reason": item.reason,
                          "replaces_reason": item.replaces_reason, "as_commander": as_commander,
                          "theme": theme, "price_cents": common.to_cents(usd)})
        with _post_lock:  # the arms post in parallel; create() reads, then writes
            try:
                result = suggestion_service.create(conn, deck_id, batch, suggested_by=user_id, commit=False)
            except CodedError as exc:
                conn.rollback()
                names = getattr(exc, "extra", {}).get("names") or []
                detail = f": {', '.join(names)}" if names else ""
                msg = f"Nothing was posted. {exc}{detail}. Fix those and post the batch again."
                raise ToolError(msg) from exc
            except ServiceError as exc:
                conn.rollback()
                raise ToolError(f"Nothing was posted. {exc}. Fix that and post the batch again.") from exc
            created = dict(zip(result["created"], [None] * len(result["created"]), strict=True))
            if created:
                marks = ",".join("?" * len(created))
                conn.execute(f"UPDATE deck_suggestions SET agent_run_id = ? WHERE id IN ({marks})",
                             (run_id, *created))
            # Record every proposal, including cards already suggested (by another
            # arm, or before), so each arm is scored on everything it picked. A
            # card another arm of this request posted first counts as posted
            # here too: the arms work independently and shouldn't hear of it.
            siblings = {r[0] for r in conn.execute(
                "SELECT id FROM agent_runs WHERE request_id ="
                " (SELECT request_id FROM agent_runs WHERE id = ?)",
                (run_id,))}
            posted, from_sibling = len(created), set()
            for item in batch:
                sid = _proposal_target(conn, deck_id, item, set(created))
                if sid is None:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO agent_proposals (run_id, suggestion_id, reason, created_at)"
                    " VALUES (?, ?, ?, ?)", (run_id, sid, item["reason"], _now()))
                if sid not in created:
                    owner = conn.execute("SELECT agent_run_id FROM deck_suggestions WHERE id = ?",
                                         (sid,)).fetchone()[0]
                    if owner in siblings:
                        posted += 1
                        from_sibling |= scryfall.name_keys(item["name"])
            conn.commit()
        skipped = "; ".join(f"{s['name']} ({s['reason']})" for s in result["skipped"]
                            if not (s["reason"] == "already suggested"
                                    and scryfall.name_keys(s["name"]) & from_sibling))
        return f"Posted {posted}." + (f" Skipped: {skipped}." if skipped else ""), result

    @beta_tool(strict=True)
    @counted
    def propose_commander(name: str, replaces: str | None, theme: str, reason: str,
                          replaces_reason: str | None) -> str:
        """Suggest a new commander for the deck. It is posted as a suggestion like any
        other (the owner accepts it, and applying it makes the card the commander), and
        from then on this run's search_cards, check_list and post_suggestions use the
        new commander's color identity. Call it before researching cards for the new
        colors. The current commander stays in the 99, no longer the commander.

        Args:
            name: The new commander, its exact English name (a legendary creature).
            replaces: The card on the list it takes the place of (not the current commander), or null.
            theme: The theme the rest of the rebuild will post under, so they show together.
            reason: One or two sentences: why this commander, for this deck.
            replaces_reason: One sentence: why the replaced card is the one to cut, or null.
        """
        card, = _retrying(lambda: scryfall.fetch_collection([{"name": name}]))
        if card is None:
            raise ToolError(f"{name}: not found on Scryfall")
        front = (card.get("type_line") or "").split("//")[0]
        if "Legendary" not in front or "Creature" not in front:
            raise ToolError(f"{card['name']} isn't a legendary creature, so it can't be the commander.")
        legal = (card.get("legalities") or {}).get("commander")
        if legal is not None and legal != "legal":
            raise ToolError(f"{card['name']} isn't Commander-legal ({legal}).")
        if scryfall.name_keys(card["name"]) & scryfall.name_keys(deck["commander"] or ""):
            raise ToolError(f"{card['name']} is already the commander.")
        current = scryfall.name_keys(deck["commander"]) if deck["commander"] else set()
        if replaces and scryfall.name_keys(replaces) & current:
            raise ToolError(f"Keep {deck['commander']} in the 99: the new commander replaces another card."
                            " Suggest cutting the old commander separately only if it no longer fits.")
        item = Suggestion(name=card["name"], replaces=replaces, reason=reason,
                          replaces_reason=replaces_reason)
        text, result = post(theme, [item], as_commander=True)
        if any(s["reason"] == "dismissed before" for s in result["skipped"]):
            raise ToolError(f"The owner dismissed {card['name']} before; don't build around it.")
        old = deck["commander"]
        identity = "".join(c for c in "WUBRG" if c in (card.get("color_identity") or ())) or "colorless"
        on_list = deck["counts"].get(card["name"], 0) > 0
        deck.update(commander=card["name"], identity=identity,
                    new_commander=None if on_list else {"name": card["name"], "replaces": item.replaces})
        return (f"{text} From now on this run builds for {card['name']} (colors {identity}): searches,"
                f" check_list and post_suggestions use them. {old or 'The old commander'} stays in the 99"
                " unless you suggest a replacement for it. Run check_list to see what is now outside"
                " the colors.")

    @beta_tool(strict=True)
    @counted
    def deck_history(limit: int) -> str:
        """The deck's recorded versions, newest first: when, the owner's note, and the
        cards each version added and cut.

        Args:
            limit: How many versions, at most 30.
        """
        rows = deckmods.versions(conn, deck_id)[:max(1, min(limit, 30))]
        if not rows:
            return "No versions recorded."
        out = []
        for v in rows:
            head = f"v{v['version']} ({v['created_at'][:10]}, {v['card_count']} cards)"
            if v["note"]:
                head += f": {v['note']}"
            diff = [f"+{n} {name}" for name, n in v["added"]] + [f"-{n} {name}" for name, n in v["removed"]]
            out.append(head + ("\n  " + "; ".join(diff) if diff else ""))
        return "\n".join(out)

    tools = [card_text, search_cards, prices, check_list, post_suggestions, propose_commander, deck_history]
    return tools, http


# -- running -------------------------------------------------------------------

def _update(conn: sqlite3.Connection, run_id: int, **fields) -> None:
    sets = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(f"UPDATE agent_runs SET {sets} WHERE id = ?", (*fields.values(), run_id))
    conn.commit()


def execute(db_path: str | Path, run_id: int, *, client=None, context: tuple | None = None) -> None:
    """Run one arm's run to the end, on its own connection. `context` is the
    request's deck snapshot (`_deck_context`), taken once for all arms so
    none sees another's suggestions. Never raises: failures land in the row."""
    conn = db.connect(db_path, check_same_thread=False)
    try:
        _execute(conn, run_id, client, context)
    except Exception as exc:  # the row must not stay "running"
        log.exception("agent run %s failed", run_id)
        try:
            conn.rollback()
            _update(conn, run_id, status="failed", error=f"{type(exc).__name__}: {exc}"[:500],
                    finished_at=_now())
        except Exception:
            log.exception("agent run %s: couldn't record the failure", run_id)
    finally:
        # Keep the step log for the usage details, then let go of it here.
        try:
            if logged := steps(run_id):  # a run that never started keeps what it has
                _update(conn, run_id, steps=json.dumps(logged))
        except Exception:
            log.exception("agent run %s: couldn't save its steps", run_id)
        conn.close()
        with _progress_lock:
            _progress.pop(run_id, None)


CACHE = {"type": "ephemeral"}  # 5 minutes: a run's turns are seconds apart


def request_params(model: str, effort: str, tools: list, stable: str, in_flight: str, request: str) -> dict:
    """The tool runner's arguments, laid out for the prompt cache, which
    matches byte for byte from the start (tools, then system, then
    messages):
    - tools and the system prompt never vary between runs on one arm (same
      tools in the same order, no per-run text), and an explicit breakpoint
      after the system prompt caches them for every run, on any deck;
    - the deck block (`stable`) gets a second breakpoint, so a follow-up
      request on an unchanged deck reads it too;
    - what's in flight and the request come last, and the automatic
      breakpoint follows the conversation as the tool loop grows it.
    Model, effort, thinking, betas and fallbacks stay fixed within an arm:
    changing any of them would start a new cache."""
    params = {}
    betas = list(BETAS)
    if model in FALLBACK_MODELS:
        betas.append(FALLBACK_BETA)
        params["fallbacks"] = "default"
    return {
        "model": model,
        "max_tokens": 16000,
        "max_iterations": MAX_ITERATIONS,
        "system": [{"type": "text", "text": SYSTEM + skill_guide(), "cache_control": CACHE}],
        "cache_control": CACHE,
        "output_config": {"effort": effort, "task_budget": {"type": "tokens", "total": TASK_BUDGET}},
        "betas": betas,
        "tools": tools,
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": stable, "cache_control": CACHE},
            {"type": "text", "text": f"{in_flight}\n\nThe owner's request:\n{request}"},
        ]}],
        **params,
    }


MORE = ("The owner asked for more suggestions for this same request. Suggest cards that differ from the "
        "earlier suggestions listed above; don't repeat any of them.")


def _asked(conn: sqlite3.Connection, run) -> str:
    """The request as the model reads it. The same text asked again on the
    deck ("Generate more suggestions") asks for different cards; the earlier
    picks are already in the in-flight block."""
    again = conn.execute("SELECT 1 FROM agent_requests WHERE deck_id = ? AND request = ? AND id < ?",
                         (run["deck_id"], run["request"], run["request_id"])).fetchone()
    return f"{run['request']}\n\n{MORE}" if again else run["request"]


def more(conn: sqlite3.Connection, deck_id: int, user_id: int, request_id: int, *,
         commit: bool = True) -> int:
    """Ask the same thing again for different cards: a new request with the
    earlier one's text, under the same limits."""
    earlier = conn.execute("SELECT request FROM agent_requests WHERE id = ? AND deck_id = ?",
                           (request_id, deck_id)).fetchone()
    if earlier is None:
        raise AgentError("No such request for this deck.")
    return start(conn, deck_id, user_id, earlier["request"], commit=commit)


def _execute(conn: sqlite3.Connection, run_id: int, client, context: tuple | None) -> None:
    run = conn.execute(
        "SELECT r.*, q.deck_id, q.user_id, q.request FROM agent_runs r"
        " JOIN agent_requests q ON q.id = r.request_id WHERE r.id = ?", (run_id,)).fetchone()
    if run is None or run["status"] != "queued":
        return
    _update(conn, run_id, status="running", started_at=_now())
    note(run_id, "Reading the deck and your notes")
    if client is None:
        import anthropic
        # A key pasted or piped from Windows can carry a CR, which fails every call as a bare
        # "Connection error".
        client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"].strip())
    stable, in_flight, deck = context or _deck_context(conn, run["deck_id"], run["user_id"])
    stats = collections.Counter()
    tools, http = make_tools(conn, run_id, run["deck_id"], run["user_id"], deck, stats)
    totals = collections.Counter()
    last = None
    try:
        runner = client.beta.messages.tool_runner(
            **request_params(run["model"], run["effort"], tools, stable, in_flight, _asked(conn, run)))
        for message in runner:
            last = message
            u = message.usage
            totals["turns"] += 1
            totals["input_tokens"] += u.input_tokens
            totals["output_tokens"] += u.output_tokens
            totals["cache_read_tokens"] += u.cache_read_input_tokens or 0
            totals["cache_write_tokens"] += u.cache_creation_input_tokens or 0
            totals["cost_microusd"] += cost_microusd(getattr(message, "model", None) or run["model"], u)
            _update(conn, run_id, tool_calls=stats["tool_calls"], **totals)
    finally:
        http.close()
    summary = "\n".join(b.text for b in (last.content if last else []) if b.type == "text").strip()
    posted = conn.execute("SELECT COUNT(*) FROM agent_proposals WHERE run_id = ?", (run_id,)).fetchone()[0]
    error = None
    if last is None:
        error = "No response."
    elif last.stop_reason == "refusal":
        error = "Claude declined this request."
    elif last.stop_reason == "max_tokens":
        error = "The reply was cut off."
    elif last.stop_reason == "tool_use":
        error = "Stopped after too many steps."
    _update(conn, run_id, status="failed" if error and not posted else "done", error=error,
            summary=summary or None, tool_calls=stats["tool_calls"], finished_at=_now())


def _run_with_fallback(db_path: str | Path, run_id: int, client, context: tuple) -> None:
    """One arm's run; if it fails (an error, a refusal, cut off or out of
    steps with nothing posted), the same request again on AGENT_FALLBACK,
    from the same snapshot. Haiku has no server-side refusal fallback, so
    this is its fallback; Sonnet keeps its own."""
    execute(db_path, run_id, client=client, context=context)
    spare = fallback()
    if spare is None:
        return
    conn = db.connect(db_path, check_same_thread=False)
    try:
        run = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        if run["status"] != "failed" or (run["model"], run["effort"]) == spare or run["fallback_for"]:
            return
        model, effort = spare
        retry = conn.execute(
            "INSERT INTO agent_runs (request_id, arm, model, effort, fallback_for, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (run["request_id"], f"{model}:{effort}", model, effort, run_id, _now()),
        ).lastrowid
        conn.commit()
    finally:
        conn.close()
    execute(db_path, retry, client=client, context=context)


def run_request(db_path: str | Path, request_id: int, *, client=None) -> None:
    """Every arm of one request, in parallel, from one deck snapshot. One
    request at a time per process (Scryfall's limits and the budget)."""
    with _request_lock:
        conn = db.connect(db_path, check_same_thread=False)
        try:
            req = conn.execute("SELECT * FROM agent_requests WHERE id = ?", (request_id,)).fetchone()
            run_ids = [r[0] for r in conn.execute(
                "SELECT id FROM agent_runs WHERE request_id = ? AND status = 'queued' ORDER BY id",
                (request_id,))]
            try:
                context = _deck_context(conn, req["deck_id"], req["user_id"])
            except Exception as exc:
                log.exception("agent request %s: couldn't read the deck", request_id)
                for run_id in run_ids:
                    _update(conn, run_id, status="failed", error=f"Couldn't read the deck: {exc}"[:500],
                            finished_at=_now())
                return
        finally:
            conn.close()
        threads = [threading.Thread(target=_run_with_fallback, args=(db_path, run_id, client, context),
                                    name=f"agent-run-{run_id}", daemon=True) for run_id in run_ids]
        for t in threads:
            t.start()
        for t in threads:
            t.join()


def spawn(db_path: str | Path, request_id: int) -> threading.Thread:
    thread = threading.Thread(target=run_request, args=(db_path, request_id),
                              name=f"agent-request-{request_id}", daemon=True)
    thread.start()
    return thread


# -- the A/B report ------------------------------------------------------------

def arm_stats(conn: sqlite3.Connection) -> list[dict]:
    """Per arm: runs, failures, cost, time, cache share, and how its
    suggestions fared with the owners. A suggestion is good once liked,
    accepted (queued or applied) or on the list another way, bad once passed
    or dismissed; the hit rate is good over decided."""
    rows = conn.execute(
        """
        SELECT arm, COUNT(*) AS runs, SUM(status = 'failed') AS failed,
               SUM(cost_microusd) AS cost_microusd,
               1.0 * SUM(cache_read_tokens)
                   / NULLIF(SUM(input_tokens + cache_read_tokens + cache_write_tokens), 0) AS cache_share,
               AVG(CASE WHEN status = 'done' THEN cost_microusd END) AS avg_cost_microusd,
               AVG(CASE WHEN status = 'done' THEN
                   (julianday(finished_at) - julianday(started_at)) * 86400 END) AS avg_seconds
        FROM agent_runs GROUP BY arm ORDER BY arm
        """
    ).fetchall()
    # Score from the suggestions' derived state, so a change removed on
    # Modify (the suggestion is open again) no longer counts as accepted.
    # Every arm that proposed a card is scored by it, and a card several arms
    # picked counts as shared.
    by_arm: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    proposers: dict[int, list[str]] = collections.defaultdict(list)
    for p in conn.execute("SELECT p.suggestion_id, r.arm FROM agent_proposals p"
                          " JOIN agent_runs r ON r.id = p.run_id ORDER BY p.id"):
        proposers[p["suggestion_id"]].append(p["arm"])
    decks = [r[0] for r in conn.execute(
        "SELECT DISTINCT s.deck_id FROM deck_suggestions s JOIN agent_proposals p ON p.suggestion_id = s.id"
        " ORDER BY s.deck_id")]
    for deck_id in decks:
        for s in suggestions.list_for(conn, deck_id):
            for arm in proposers.get(s["id"], ()):
                _score(by_arm[arm], s, shared=len(set(proposers[s["id"]])) > 1)
    out = []
    for row in rows:
        counts = by_arm[row["arm"]]
        decided = counts["good"] + counts["bad"]
        out.append({**dict(row), "suggested": counts["suggested"], "shared": counts["shared"],
                    "liked": counts["liked"], "accepted": counts["accepted"], "good": counts["good"],
                    "bad": counts["bad"], "decided": decided,
                    "hit_rate": counts["good"] / decided if decided else None})
    return out


def _score(counts: collections.Counter, s: dict, *, shared: bool) -> None:
    counts["suggested"] += 1
    counts["shared"] += shared
    counts["liked"] += s["vote"] == "up"
    counts["accepted"] += s["state"] in ("queued", "applied")
    if s["vote"] == "up" or s["state"] in ("queued", "applied", "on_list"):
        counts["good"] += 1
    elif s["vote"] == "down" or s["state"] == "dismissed":
        counts["bad"] += 1
