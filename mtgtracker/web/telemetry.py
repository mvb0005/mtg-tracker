"""Telemetry: one JSON line per event on stdout, where the cluster's log collector picks it up. Nothing is
stored here, and nothing in this module opens the database.

- `tr.slow`: a request that took over a second (the first few per route a minute), or any 5xx (every one).
- `tr.min`: once a minute, one line per route used, plus one line without a route for the process itself.
  A client that hung up while its request's body was being read is only its `gone`: no error, no time, no
  traceback. One that leaves later isn't noticed: its request counts as the answer it would have got.
- `fe.page`, `fe.err`: what static/telemetry.js posts to /telemetry about a page.

What a line may never hold: a query string, a header, a body, a raw path (`/play/lobby/<code>` is an invite)
or an error's message. Routes are templates (`/decks/{deck_id}`), and what a browser sends is checked against
an exact list of fields.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import os
import re
import sys
import time
from collections import Counter

from fastapi import APIRouter, FastAPI, Request, Response
from starlette.requests import ClientDisconnect

PATH = "/telemetry"
API_PREFIX = "/api/v1"
MOUNTS = ("/discord/static/", "/static/")
NO_ROUTE = "(none)"  # no route matched, or the request was refused before one was looked for

SLOW_MS = 1000
MAX_SLOW_LINES = 5  # per route a minute: the lobby's polls are all slow while the game server is down
MINUTE = 60.0
LAG_EVERY = 0.5

MAX_BODY = 4096
MAX_PER_CLIENT = 30  # events a minute
MAX_CLIENTS = 200  # clients remembered in a minute; more than that are dropped
MAX_MS = 600_000


def emit(ev: str, **fields) -> None:
    """One line, in one write so other threads' prints can't land inside it. `msg` is what the log store
    shows; `ev` is what queries filter on. Never breaks the caller."""
    with contextlib.suppress(Exception):
        sys.stdout.write(json.dumps({"msg": ev, "ev": ev, **fields}, separators=(",", ":")) + "\n")
        sys.stdout.flush()


def route_of(scope) -> str:
    """The request's route template, never its path."""
    path = scope["path"]
    for mount in MOUNTS:
        if path.startswith(mount):
            return mount + "*"
    template = getattr(scope.get("route"), "path", None)
    if template is None:
        return NO_ROUTE
    # An included router's route doesn't know its prefix: the API's /decks/{deck_id} isn't the page's.
    if path.startswith(API_PREFIX + "/") and not template.startswith(API_PREFIX + "/"):
        return API_PREFIX + template
    return template


class Timings:
    """One route's requests in the current minute, as counts in buckets about 19% wide, so memory doesn't
    grow with traffic. The percentiles are a bucket's upper edge."""

    __slots__ = ("buckets", "gone", "max_ms", "n", "n5xx", "slow")

    def __init__(self):
        self.n = self.n5xx = self.slow = self.gone = 0
        self.max_ms = 0.0
        self.buckets: Counter[int] = Counter()

    def add(self, ms: float, status: int) -> None:
        self.n += 1
        self.n5xx += status >= 500
        self.slow += ms > SLOW_MS
        self.max_ms = max(self.max_ms, ms)
        self.buckets[math.ceil(4 * math.log2(ms)) if ms > 1 else 0] += 1

    def percentile(self, q: float) -> int:
        left = math.ceil(q * self.n)
        for bucket in sorted(self.buckets):
            left -= self.buckets[bucket]
            if left <= 0:
                return round(min(2 ** (bucket / 4), self.max_ms))
        return round(self.max_ms)


def rss_mb() -> int | None:
    """This process's memory, on Linux."""
    try:
        with open("/proc/self/statm") as f:
            return round(int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 2**20)
    except (OSError, AttributeError, ValueError):
        return None


class Telemetry:
    """An app's counters for the current minute. Only touched on the event loop, so there is no lock."""

    def __init__(self):
        self.routes: dict[str, Timings] = {}
        self.lag_ms = 0.0
        self.clients: Counter[str] = Counter()
        self.dropped = 0
        self.pages: frozenset[str] = frozenset()  # the page templates a browser may name

    def request(self, route: str, ms: float, status: int) -> None:
        t = self.routes.setdefault(route, Timings())
        t.add(ms, status)
        if status >= 500 or (ms > SLOW_MS and t.slow <= MAX_SLOW_LINES):
            emit("tr.slow", route=route, ms=round(ms), status=status)

    def gone(self, route: str) -> None:
        self.routes.setdefault(route, Timings()).gone += 1

    def allow(self, client: str) -> bool:
        if self.clients[client] >= MAX_PER_CLIENT or (
            client not in self.clients and len(self.clients) >= MAX_CLIENTS
        ):
            self.dropped += 1
            return False
        self.clients[client] += 1
        return True

    def flush(self) -> None:
        """Print the minute and start the next one."""
        for route, t in sorted(self.routes.items()):
            emit("tr.min", route=route, n=t.n, n5xx=t.n5xx, gone=t.gone, slow=t.slow,
                 p50_ms=t.percentile(0.5), p95_ms=t.percentile(0.95), max_ms=round(t.max_ms))
        rss = rss_mb()
        emit("tr.min", loop_lag_max_ms=round(self.lag_ms), **({} if rss is None else {"rss_mb": rss}),
             fe_dropped=self.dropped)
        self.routes.clear()
        self.clients.clear()
        self.lag_ms = 0.0
        self.dropped = 0

    async def run(self) -> None:
        """How late the event loop wakes this up is how long every request was held up."""
        flush_at = time.monotonic() + MINUTE
        while True:
            before = time.monotonic()
            await asyncio.sleep(LAG_EVERY)
            now = time.monotonic()
            self.lag_ms = max(self.lag_ms, (now - before - LAG_EVERY) * 1000)
            if now >= flush_at:
                self.flush()
                flush_at = now + MINUTE


class Middleware:
    """Times every request until its response starts, so a slow download isn't a slow page. Plain ASGI and
    outermost: it sees the other middlewares' refusals and the exceptions that become a 500. A client that
    hangs up while its body is read (a page that navigates away cancels its polls) ends here, whichever route
    was reading."""

    def __init__(self, app, telemetry: Telemetry):
        self.app, self.telemetry = app, telemetry

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        started = left = False

        async def watched_receive():
            nonlocal left
            message = await receive()
            left = left or message["type"] == "http.disconnect"
            return message

        async def timed_send(message):
            nonlocal started
            if message["type"] == "http.response.start" and not started:
                started = True
                # FastAPI answers 400 when a body it reads itself breaks off
                if left and message["status"] < 500:
                    self.gone(scope)
                else:
                    self.record(scope, start, message["status"])
            await send(message)

        try:
            await self.app(scope, watched_receive, timed_send)
        except ClientDisconnect:
            if not started:
                self.gone(scope)
        except Exception:
            if not started:
                self.record(scope, start, 500)
            raise

    def gone(self, scope) -> None:
        with contextlib.suppress(Exception):
            self.telemetry.gone(route_of(scope))

    def record(self, scope, start: float, status: int) -> None:
        with contextlib.suppress(Exception):
            self.telemetry.request(route_of(scope), (time.perf_counter() - start) * 1000, status)


# --- what a browser may send ---

_NAME = re.compile(r"[A-Za-z][A-Za-z0-9]{0,39}")
_AT = re.compile(r"(?:[a-z][a-z0-9-]{0,39}\.js|inline|other):[0-9]{1,6}:[0-9]{1,6}")


def _ms(value, _pages) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return round(min(max(value, 0), MAX_MS))


def _page(value, pages) -> str | None:
    return value if isinstance(value, str) and value in pages else None


def _matching(pattern: re.Pattern):
    return lambda value, _pages: value if isinstance(value, str) and pattern.fullmatch(value) else None


EVENTS = {
    "fe.page": {"route": _page, "load_ms": _ms, "first_byte_ms": _ms},
    "fe.err": {"page": _page, "name": _matching(_NAME), "at": _matching(_AT)},
}


def _no_constant(_name: str):
    raise ValueError("NaN and Infinity aren't JSON")


def clean(body: bytes, pages) -> tuple[str, dict] | None:
    """The event in a posted body, with its known fields only; None unless every one of them is there and
    right."""
    try:
        data = json.loads(body, parse_constant=_no_constant)
    except (ValueError, RecursionError):
        return None
    ev = data.get("ev") if isinstance(data, dict) else None
    spec = EVENTS.get(ev) if isinstance(ev, str) else None
    if spec is None:
        return None
    fields = {key: check(data.get(key), pages) for key, check in spec.items()}
    return None if None in fields.values() else (ev, fields)


async def _read(request: Request) -> bytes | None:
    body = b""
    with contextlib.suppress(ClientDisconnect):  # half an event isn't one: clean() refuses it
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_BODY:
                return None
    return body


router = APIRouter()


@router.post(PATH, include_in_schema=False)
async def receive(request: Request) -> Response:
    """One event from static/telemetry.js. No identity (middleware.identify skips it), no connection, no
    audit row: its only effect is a line on stdout."""
    telemetry = request.app.state.telemetry
    # Everyone arrives from cloudflared's address, so count by the one Cloudflare names. Never printed.
    client = request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "")
    if not telemetry.allow(client[:45]):
        return Response(status_code=429)
    body = await _read(request)
    event = clean(body, telemetry.pages) if body is not None else None
    if event is None:
        telemetry.dropped += 1
        return Response(status_code=413 if body is None else 400)
    emit(event[0], **event[1])
    return Response(status_code=204)


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    task = asyncio.create_task(app.state.telemetry.run())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        app.state.telemetry.flush()
