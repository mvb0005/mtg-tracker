"""Server-rendered web UI over the tracker database.

This module owns the Jinja environment and create_app, which wires the
middlewares (web/middleware.py) and the routers (web/routes/). Request-level
helpers are in web/deps.py, and the write logic behind the forms is in
mtgtracker/services/. POSTs from another origin are rejected, so a random web
page can't drive the forms of this localhost app.

Every request opens its own short-lived connection (deps.get_conn), never
shared. Migrations run once, when the app is created.
"""

from __future__ import annotations

import functools
import hashlib
import os
import re
import secrets
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

from mtgtracker import cardinfo, cloudflare, confirm, db, deckagent
from mtgtracker import values as card_values
from mtgtracker.cardinfo import BASIC_LAND_NAMES, SECTION_ORDER
from mtgtracker.discord import routes as discord_routes
from mtgtracker.money import format_cents
from mtgtracker.play import routes as play_routes
from mtgtracker.web import filters, middleware, queries, telemetry
from mtgtracker.web.api import v1 as api_v1
from mtgtracker.web.auth import DEV_COOKIE, AccessVerifier, AuthConfig
from mtgtracker.web.deps import require_person
from mtgtracker.web.routes import (
    ask,
    assemble,
    decks,
    exports,
    modify,
    pages,
    people,
    printings,
    purchases,
    scan,
    suggestions,
    values,
)

WEB_DIR = Path(__file__).parent
# The play and discord modules (mtgtracker/play, mtgtracker/discord) keep their own templates.
templates = Jinja2Templates(directory=[
    WEB_DIR / "templates", WEB_DIR.parent / "play" / "templates", WEB_DIR.parent / "discord" / "templates"
])


templates.env.filters["money"] = format_cents


def gain(cents: int | None) -> str:
    """A gain with its sign: "+$1.25", "-$0.40", "$0.00"; a dash for none."""
    return f"{'+' if cents and cents > 0 else ''}{format_cents(cents)}"


def value_texts(v: card_values.Total) -> dict:
    """A display row's numbers in words, for the list rows and the details
    panel. A sum that doesn't cover every copy says so ("$4.00 on 1 of 2")."""
    def some(text: str, n: int) -> str:
        return text if n == v.copies else f"{text} on {n} of {v.copies}"

    return {
        "cost": some(format_cents(v.cost_cents), v.with_cost) if v.with_cost else None,
        "price": some(format_cents(v.price_cents), v.with_price) if v.with_price else None,
        "as_of": v.as_of, "source": v.source, "old": v.old > 0,
        "gain": some(gain(v.gain_cents), v.with_both) if v.with_both else None,
        "loss": (v.gain_cents or 0) < 0,
    }


templates.env.filters["gain"] = gain
templates.env.globals["value_texts"] = value_texts
templates.env.globals["price_old_days"] = card_values.OLD_AFTER_DAYS

_MANA_SYMBOL_RE = re.compile(r"\{([^}]+)\}")


def mana_symbols(cost: str | None, lazy: bool = True) -> Markup:
    """"{2}{R}{R}" -> Scryfall mana-symbol images (same source as the hover
    panel). Anything that isn't a {symbol} is escaped as plain text.
    lazy=False loads them at once, for a page that is about to be printed."""
    parts = []
    for i, piece in enumerate(_MANA_SYMBOL_RE.split(cost or "")):
        if i % 2 == 0:
            parts.append(escape(piece))
        else:
            name = quote(piece.replace("/", ""), safe="")
            parts.append(Markup(
                '<img class="mana" src="https://svgs.scryfall.io/card-symbols/{}.svg" alt="{{{}}}"'
                ' referrerpolicy="no-referrer"{}>'
            ).format(name, piece, Markup(' loading="lazy"') if lazy else ""))
    return Markup("").join(parts)


templates.env.filters["mana_symbols"] = mana_symbols


def theme_attrs(identity) -> Markup:
    """Body attributes that theme a deck page by its colors: --accent is the
    first color's ink (links, buttons, labels), --accent-2 the last color's
    (secondary data), --identity a hard-stop stripe of all of them
    (colorless decks use the neutral ink). Only W/U/B/R/G ever reach the
    markup."""
    colors = [c for c in (identity or ()) if c in "WUBRG"] or ["C"]
    n = len(colors)
    stops = ", ".join(
        f"var(--ink-{c}) {100 * i / n:.2f}% {100 * (i + 1) / n:.2f}%" for i, c in enumerate(colors)
    )
    template = (
        'data-identity="{}" style="--accent: var(--ink-{}); --accent-2: var(--ink-{});'
        ' --identity: linear-gradient(90deg, {})"'
    )
    return Markup(template).format("".join(colors), colors[0], colors[-1], Markup(stops))


def identity_pips(identity) -> Markup:
    """A deck's colors as mana symbols ({C} for colorless)."""
    colors = [c for c in (identity or ()) if c in "WUBRG"] or ["C"]
    return mana_symbols("".join(f"{{{c}}}" for c in colors))


templates.env.globals["theme_attrs"] = theme_attrs
templates.env.globals["borrow_summary"] = queries.borrow_summary
templates.env.globals["identity_pips"] = identity_pips
templates.env.globals["ask_enabled"] = deckagent.enabled


def usd_micro(micro) -> str:
    """Millionths of a dollar for display: cents from $1 up, else tenths of a
    cent, so a $0.004 Haiku run doesn't read as free. Integer math."""
    micro = int(micro or 0)
    if micro >= 1_000_000:
        return format_cents((micro + 5_000) // 10_000)
    mills = (micro + 500) // 1_000
    return f"${mills // 1000}.{mills % 1000:03d}"


templates.env.filters["usd_micro"] = usd_micro


def bold_only(text) -> Markup:
    """Claude's summaries: escaped, with **bold** as <strong> and nothing else."""
    return Markup(re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", str(escape(text or ""))))


templates.env.filters["bold_only"] = bold_only

_STEP_NAMES = ("Reading card text: ", "Checking prices: ")


def card_row(name: str) -> dict:
    """A card by name as a row panel_json can show (the details panel on
    hover), from the cache: page loads never call Scryfall."""
    art = cardinfo.lookup(None, name, "nonfoil")
    # qty None: the panel shows it for reference, without "You have" or the printing nudge.
    return {"card_name": name, "art": art, "qty": None, "finish": "nonfoil",
            "set_code": None, "collector_number": None, "cost_cents": None, "decks": [],
            "disposition_type": None, "where": "Looked at by Claude", "printing": None}


def step_parts(step: str) -> dict:
    """One of Claude's steps, split for the page: a Scryfall search (its
    query and link), a list of cards (each a row for the hover panel and a
    Scryfall link), or plain text. Old steps listed names with ", "."""
    if step.startswith("Searching Scryfall: "):
        query = step.removeprefix("Searching Scryfall: ")
        return {"kind": "search", "prefix": "Searching Scryfall: ", "query": query,
                "url": "https://scryfall.com/search?q=" + quote(query)}
    for prefix in _STEP_NAMES:
        if step.startswith(prefix):
            rest = step.removeprefix(prefix)
            rest, _, more = rest.partition(" and ") if " · " not in rest else (rest, "", "")
            names = [n for n in rest.split(" · " if " · " in rest else ", ") if n]
            return {"kind": "cards", "prefix": prefix, "more": f" and {more}" if more else "",
                    "cards": [{**card_row(n), "url": "https://scryfall.com/search?q=" + quote(f'!"{n}"')}
                              for n in names]}
    return {"kind": "text", "text": step}


templates.env.globals["step_parts"] = step_parts
templates.env.globals["card_row"] = card_row


def step_links(step: str) -> Markup:
    """One of Claude's steps, with its Scryfall search or card names linked
    (escaped; a trailing "and N more" stays text)."""
    if step.startswith("Searching Scryfall: "):
        query = step.removeprefix("Searching Scryfall: ")
        url = "https://scryfall.com/search?q=" + quote(query)
        link = Markup('<a href="{}" target="_blank" rel="noopener">{}</a>').format(url, query)
        return Markup('Searching Scryfall: ') + link
    for prefix in _STEP_NAMES:
        if step.startswith(prefix):
            names, _, more = step.removeprefix(prefix).partition(" and ")
            links = [Markup('<a href="{}" target="_blank" rel="noopener">{}</a>').format(
                "https://scryfall.com/search?q=" + quote(f'!"{name}"'), name) for name in names.split(", ")]
            tail = f" and {more}" if more else ""
            return Markup(escape(prefix)) + Markup(", ").join(links) + escape(tail)
    return Markup(escape(step))


templates.env.filters["step_links"] = step_links


@functools.cache
def static_version(path: str) -> str:
    """Short content hash of a static file, appended as ?v= so browsers can
    cache it forever yet pick up changes immediately. Computed once per
    process -- static files only change with a new build or restart."""
    return hashlib.sha256((WEB_DIR / "static" / path).read_bytes()).hexdigest()[:12]


templates.env.globals["static_version"] = static_version
# The lobby script and styles the web lobby shares with the Discord Activity live under /discord/static.
templates.env.globals["discord_static_version"] = discord_routes.asset_version
templates.env.globals["basic_names"] = BASIC_LAND_NAMES
templates.env.globals["sorts"] = filters.SORTS
templates.env.globals["groupings"] = filters.GROUPS
templates.env.globals["colors"] = filters.COLORS
templates.env.globals["type_labels"] = SECTION_ORDER
templates.env.globals["type_options"] = {label: label for label in SECTION_ORDER}
templates.env.globals["mana_values"] = filters.MANA_VALUES
templates.env.globals["color_modes"] = filters.COLOR_MODES


_ENV = object()  # create_app's "read it from the environment" default


def create_app(
    db_path: str | Path, *, auth: AuthConfig | None = None, jwks_client=None, agent_issuer=_ENV
) -> FastAPI:
    """The web app over db_path. `auth` defaults to AuthConfig.from_env()
    (MTG_AUTH etc.); tests pass one, plus a fake `jwks_client` for
    cloudflare mode, and may pass an `agent_issuer` (default: from the
    environment, see cloudflare.issuer_from_env)."""
    auth = auth or AuthConfig.from_env()
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(db_path)
    db.migrate(conn)
    deckagent.settle_interrupted(conn)
    conn.close()

    app = FastAPI(
        title="mtgtracker", docs_url=None, redoc_url=None, openapi_url=None, lifespan=telemetry.lifespan,
    )
    # What request handlers and middleware need from setup (web/deps.py reads these).
    app.state.db_path = db_path
    app.state.auth = auth
    app.state.verifier = AccessVerifier(auth, jwks_client) if auth.mode == "cloudflare" else None
    app.state.templates = templates
    app.state.telemetry = telemetry.Telemetry()
    # Mints people's own agent credentials (mtgtracker/cloudflare.py); None when not set up.
    app.state.agent_issuer = cloudflare.issuer_from_env(auth.mode) if agent_issuer is _ENV else agent_issuer
    # Signs the confirm tokens system actors need for risky actions
    # (mtgtracker/confirm.py). Random per start unless MTG_CONFIRM_SECRET is set.
    secret = os.environ.get("MTG_CONFIRM_SECRET", "")
    if secret and len(secret) < 16:
        raise ValueError("MTG_CONFIRM_SECRET must be at least 16 characters")
    app.state.confirm_secret = secret.encode() or secrets.token_bytes(32)
    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    # The Discord Activity's own files: inside Discord only /discord/ is reachable (mtgtracker/discord).
    app.mount(
        "/discord/static", StaticFiles(directory=WEB_DIR.parent / "discord" / "static"), name="discord-static"
    )

    middleware.install(app)

    @app.exception_handler(confirm.ConfirmRequired)
    def confirm_required(request: Request, exc: confirm.ConfirmRequired):
        return JSONResponse(
            {"error": {"code": exc.code, "message": exc.message}, "preview": exc.preview,
             "confirm": exc.token},
            status_code=409,
        )

    @app.get("/healthz", response_class=PlainTextResponse)
    def healthz():
        return "ok"

    if auth.mode == "dev":
        @app.get("/dev/as/{user_id}", dependencies=[Depends(require_person)])
        def dev_as(user_id: int):
            """Local multi-user testing only: act as another user."""
            response = RedirectResponse("/", status_code=303)
            response.set_cookie(DEV_COOKIE, str(user_id), httponly=True, samesite="lax")
            return response

    app.state.agent_spawn = deckagent.spawn  # tests swap in their own
    modules = [
        pages, decks, people, modify, assemble, exports, printings, purchases, suggestions, ask, values,
    ]
    if scan.enabled():  # the on-device card scanner prototype, off by default
        modules.append(scan)
    modules.append(play_routes)
    for module in modules:
        app.include_router(module.router)
    app.include_router(telemetry.router)
    app.state.telemetry.pages = frozenset(route.path for module in modules for route in module.router.routes)
    discord_routes.install(app)
    api_v1.install(app)

    return app


def app_from_env() -> FastAPI:
    """App factory for `uvicorn --reload`, which needs an import string rather
    than an app object. `mtg serve --reload` passes the db path via env."""
    return create_app(os.environ.get("MTGTRACKER_DB", "data/mtgtracker.db"))
