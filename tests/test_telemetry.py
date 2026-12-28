"""Telemetry (web/telemetry.py, static/telemetry.js): the exact lines, and what must never be in one."""

import asyncio
import json
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi import Form, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from mtgtracker import db, users
from mtgtracker.web import telemetry
from mtgtracker.web.app import create_app
from mtgtracker.web.auth import AuthConfig
from tests.test_play import forge  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]
PAGE = {"ev": "fe.page", "route": "/decks/{deck_id}", "load_ms": 812, "first_byte_ms": 95}
ERR = {"ev": "fe.err", "page": "/play/lobby/{code}", "name": "TypeError", "at": "bulk.js:12:5"}


@pytest.fixture
def app(db_path, cache_dir):
    return create_app(db_path)


@pytest.fixture
def browser(app):
    return TestClient(app, raise_server_exceptions=False)


@pytest.fixture
def lines(capsys):
    """The JSON lines printed since the last call, as text."""
    return lambda: [line for line in capsys.readouterr().out.splitlines() if line.startswith("{")]


def _minute(app, lines) -> dict:
    app.state.telemetry.flush()
    return {line.get("route"): line for line in map(json.loads, lines())}


def _steady(monkeypatch, step=0.004):
    """A clock on which every request takes `step` seconds."""
    now = [0.0]

    def perf_counter():
        now[0] += step
        return now[0]

    monkeypatch.setattr(telemetry, "time", type("Clock", (), {"perf_counter": staticmethod(perf_counter)}))


# --- requests ---

def test_a_minute_is_one_exact_line_per_route(app, browser, lines, monkeypatch):
    monkeypatch.setattr(telemetry, "rss_mb", lambda: 118)
    _steady(monkeypatch)
    for path in ("/decks/1", "/decks/2", "/api/v1/decks/1", "/static/style.css?v=1"):
        assert browser.get(path).status_code == 200
    app.state.telemetry.flush()
    assert lines() == [
        '{"msg":"tr.min","ev":"tr.min","route":"/api/v1/decks/{deck_id}","n":1,"n5xx":0,"gone":0,"slow":0,"p50_ms":4,"p95_ms":4,"max_ms":4}',
        '{"msg":"tr.min","ev":"tr.min","route":"/decks/{deck_id}","n":2,"n5xx":0,"gone":0,"slow":0,"p50_ms":4,"p95_ms":4,"max_ms":4}',
        '{"msg":"tr.min","ev":"tr.min","route":"/static/*","n":1,"n5xx":0,"gone":0,"slow":0,"p50_ms":4,"p95_ms":4,"max_ms":4}',
        '{"msg":"tr.min","ev":"tr.min","loop_lag_max_ms":0,"rss_mb":118,"fe_dropped":0}',
    ]


def test_the_next_minute_starts_empty(app, browser, lines):
    browser.get("/decks/1")
    assert "/decks/{deck_id}" in _minute(app, lines)
    assert list(_minute(app, lines)) == [None]


def test_no_line_holds_a_token_a_query_a_header_or_a_path(db_path, cache_dir, lines, monkeypatch):
    """An API call by a system user, a lobby's invite, a body: with everything counted as slow, so every
    request prints."""
    monkeypatch.setattr(telemetry, "SLOW_MS", -1)
    _steady(monkeypatch)
    conn = db.connect(db_path)
    claude = users.create_system(conn, "Claude")
    users.add_credential(conn, claude.id, "abc123.access", "test token")
    conn.close()
    app = create_app(db_path, auth=AuthConfig(mode="dev"))
    api = TestClient(app, headers={
        "X-Dev-Service": "abc123.access", "X-Act-For": "1", "CF-Access-Client-Secret": "hushhush",
        "Cookie": "CF_Authorization=hushhush", "Referer": "https://x/?ticket=hushhush",
    })
    assert api.get("/api/v1/decks/1?confirm=hushhush").status_code == 200
    assert lines() == [
        '{"msg":"tr.slow","ev":"tr.slow","route":"/api/v1/decks/{deck_id}","ms":4,"status":200}'
    ]
    TestClient(app).get("/play/lobby/HUSHHUSH?ticket=hushhush")
    TestClient(app).post("/play/lobby/HUSHHUSH", json={"name": "hushhush"})
    TestClient(app).get("/hushhush/12?q=hushhush")
    app.state.telemetry.flush()
    printed = lines()
    assert {json.loads(line).get("route") for line in printed} == {
        "/play/lobby/{code}", "/api/v1/decks/{deck_id}", "(none)", None}
    assert "hush" not in "".join(printed).lower()
    assert "abc123" not in "".join(printed)


def test_a_500_is_printed_at_once_without_its_message(app, browser, lines, monkeypatch):
    @app.get("/boom/{thing}")
    def boom(thing: str):
        raise RuntimeError("card names and secrets")

    _steady(monkeypatch)
    assert browser.get("/boom/hushhush?ticket=hushhush").status_code == 500
    assert lines() == ['{"msg":"tr.slow","ev":"tr.slow","route":"/boom/{thing}","ms":4,"status":500}']
    assert _minute(app, lines)["/boom/{thing}"]["n5xx"] == 1


def test_a_failure_before_routing_is_still_a_500(app, browser, lines, monkeypatch):
    def locked(*_args, **_kwargs):
        raise db.sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(db, "connect", locked)
    assert browser.get("/decks/1").status_code == 500
    line = json.loads(lines()[0])
    assert (line["ev"], line["route"], line["status"]) == ("tr.slow", "(none)", 500)


def test_only_slow_requests_print_a_line_of_their_own(app, browser, lines, monkeypatch):
    _steady(monkeypatch, 1.0)
    browser.get("/decks/1")
    assert lines() == []  # exactly a second isn't over a second
    _steady(monkeypatch, 1.25)
    browser.get("/decks/1")
    assert lines() == ['{"msg":"tr.slow","ev":"tr.slow","route":"/decks/{deck_id}","ms":1250,"status":200}']


def test_a_flood_of_slow_requests_prints_a_few_lines_and_counts_the_rest(app, browser, lines, monkeypatch):
    _steady(monkeypatch, 1.25)
    for _ in range(9):
        browser.get("/decks/1")
    browser.get("/cards")  # another route has its own allowance
    slow = [json.loads(line)["route"] for line in lines()]
    assert slow == ["/decks/{deck_id}"] * telemetry.MAX_SLOW_LINES + ["/cards"]
    minute = _minute(app, lines)
    assert (minute["/decks/{deck_id}"]["n"], minute["/decks/{deck_id}"]["slow"]) == (9, 9)
    assert minute["/cards"]["slow"] == 1
    browser.get("/decks/1")
    assert len(lines()) == 1  # a new minute


@pytest.mark.parametrize("step", [0.004, 1.25])
def test_every_500_prints_however_many_there_are(app, browser, lines, monkeypatch, step):
    @app.get("/boom")
    def boom():
        raise RuntimeError("boom")

    _steady(monkeypatch, step)
    for _ in range(12):
        browser.get("/boom")
    assert [json.loads(line)["status"] for line in lines()] == [500] * 12
    assert _minute(app, lines)["/boom"]["n5xx"] == 12


# --- clients that hang up ---

def _hang_up(app, path, body=b"", content_type="application/json", mid_response=False):
    """POSTs `body` and hangs up before the rest of it, or once the response has started. The statuses sent;
    raises what the server would log."""
    answered = asyncio.Event()
    messages = [{"type": "http.request", "body": body, "more_body": True}] if body else []
    sent = []

    async def receive():
        if messages:
            return messages.pop(0)
        if mid_response:
            await answered.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if message["type"] == "http.response.start":
            sent.append(message["status"])
            answered.set()

    scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(), "root_path": "",
        "query_string": b"", "client": ("127.0.0.1", 1), "server": ("testserver", 80),
        "headers": [(b"host", b"testserver"), (b"content-type", content_type.encode()),
                    (b"content-length", b"500")],
    }
    asyncio.run(app(scope, receive, send))
    return sent


FORM = "application/x-www-form-urlencoded"


@pytest.mark.parametrize("body", [b"", b'{"deckId":'])
def test_a_client_that_hangs_up_mid_request_is_gone_not_a_500(app, lines, body):
    _hang_up(app, "/play/lobby/abcdef12", body)
    _hang_up(app, "/play/end", body, FORM)
    assert lines() == []
    minute = _minute(app, lines)
    for route in ("/play/lobby/{code}", "/play/end"):
        assert minute[route] == {"msg": "tr.min", "ev": "tr.min", "route": route, "n": 0, "n5xx": 0,
                                 "gone": 1, "slow": 0, "p50_ms": 0, "p95_ms": 0, "max_ms": 0}


def test_a_body_fastapi_reads_itself_is_gone_too(app, lines):
    @app.post("/typed")
    def typed(a: str = Form(...)):
        return a

    _hang_up(app, "/typed", b"a=1", FORM)
    assert (_minute(app, lines)["/typed"]["gone"], lines()) == (1, [])


def test_a_real_failure_after_the_client_left_is_still_a_500(app, lines):
    @app.post("/boom")
    async def boom(request: Request):
        try:
            await request.body()
        except ClientDisconnect:
            raise RuntimeError("boom") from None

    with pytest.raises(RuntimeError):
        _hang_up(app, "/boom")
    assert json.loads(lines()[0])["status"] == 500
    minute = _minute(app, lines)["/boom"]
    assert (minute["n"], minute["n5xx"], minute["gone"]) == (1, 1, 0)


def test_a_client_that_leaves_mid_response_counts_as_answered(app, lines):
    @app.post("/big")
    async def big():
        async def chunks():
            yield b"x"
            raise ClientDisconnect

        return StreamingResponse(chunks())

    assert _hang_up(app, "/big", mid_response=True) == [200]
    minute = _minute(app, lines)["/big"]
    assert (minute["n"], minute["n5xx"], minute["gone"]) == (1, 0, 0)


def test_requests_that_reach_no_route_are_counted(db_path, cache_dir, lines):
    config = AuthConfig(mode="cloudflare", team_domain="t.example", audience="aud")
    app = create_app(db_path, auth=config)
    stranger = TestClient(app, client=("10.0.0.9", 1))
    owner = TestClient(app, client=("127.0.0.1", 1))
    assert stranger.get("/decks/1").status_code == 401
    assert owner.get("/nowhere").status_code == 404
    assert owner.post("/telemetry", headers={"Origin": "https://evil.example"}).status_code == 403
    minute = _minute(app, lines)
    assert set(minute) == {"(none)", None}
    assert (minute["(none)"]["n"], minute["(none)"]["n5xx"]) == (3, 0)


def test_percentiles_come_from_buckets_and_never_pass_the_slowest():
    t = telemetry.Timings()
    for ms in range(1, 1001):
        t.add(ms, 200)
    assert 500 <= t.percentile(0.5) <= 600
    assert 950 <= t.percentile(0.95) <= 1000
    assert len(t.buckets) < 45
    one = telemetry.Timings()
    one.add(0.2, 200)
    assert (one.percentile(0.5), one.percentile(0.95)) == (0, 0)


def test_a_blocked_event_loop_shows_as_lag(app, lines, monkeypatch):
    monkeypatch.setattr(telemetry, "LAG_EVERY", 0.01)
    monkeypatch.setattr(telemetry, "MINUTE", 0.15)

    async def scenario():
        async with telemetry.lifespan(app):
            await asyncio.sleep(0.03)
            telemetry.time.sleep(0.1)  # the point: nothing else can run
            await asyncio.sleep(0.2)

    asyncio.run(scenario())
    lags = [json.loads(line)["loop_lag_max_ms"] for line in lines()]
    assert len(lags) >= 2  # its own minute, and the last one at shutdown
    assert max(lags) >= 80


# --- what browsers send ---

def test_a_page_and_an_error_are_one_exact_line_each(browser, lines):
    for event in (PAGE, ERR):
        assert browser.post("/telemetry", content=json.dumps(event)).status_code == 204
    assert lines() == [
        '{"msg":"fe.page","ev":"fe.page","route":"/decks/{deck_id}","load_ms":812,"first_byte_ms":95}',
        '{"msg":"fe.err","ev":"fe.err","page":"/play/lobby/{code}","name":"TypeError","at":"bulk.js:12:5"}',
    ]


def test_unknown_fields_are_left_out_and_numbers_clamped(browser, lines):
    event = {**PAGE, "load_ms": 1e300, "first_byte_ms": -5.5, "url": "hush", "time": "2020", "msg": "hush"}
    assert browser.post("/telemetry", content=json.dumps(event)).status_code == 204
    assert lines() == [
        '{"msg":"fe.page","ev":"fe.page","route":"/decks/{deck_id}","load_ms":600000,"first_byte_ms":0}'
    ]


@pytest.mark.parametrize("body", [
    b"", b"not json", b"\xff\xfe", b"[]", b"1", b"null", b"[" * 4000, b"{}",
    json.dumps({**PAGE, "ev": "fe.other"}).encode(),
    json.dumps({**PAGE, "ev": "tr.min"}).encode(),
    json.dumps({**PAGE, "ev": ["fe.page"]}).encode(),
    json.dumps({**PAGE, "route": "/decks/12"}).encode(),  # a path, not a template
    json.dumps({**PAGE, "route": ["/"]}).encode(),
    json.dumps({**PAGE, "load_ms": True}).encode(),
    json.dumps({**PAGE, "load_ms": "812"}).encode(),
    json.dumps({**PAGE, "load_ms": float("nan")}).encode(),
    b'{"ev":"fe.page","route":"/","load_ms":' + b"9" * 4050 + b"}",
    json.dumps({"ev": "fe.page", "route": "/"}).encode(),
    json.dumps({**ERR, "name": "Sol Ring is missing"}).encode(),
    json.dumps({**ERR, "name": "A" * 41}).encode(),
    json.dumps({**ERR, "at": "https://mtg.example/static/bulk.js:1:1"}).encode(),
    json.dumps({**ERR, "at": "bulk.js:1:1\n{}"}).encode(),
])
def test_anything_else_is_refused_and_prints_nothing(app, browser, lines, body):
    assert browser.post("/telemetry", content=body).status_code in (400, 413)
    assert lines() == []
    assert _minute(app, lines)[None]["fe_dropped"] == 1


def test_a_body_over_4_kb_is_refused(browser, lines):
    event = json.dumps({**PAGE, "x": "y" * 4096})
    assert browser.post("/telemetry", content=event).status_code == 413
    assert lines() == []


def test_thirty_events_a_minute_each_then_the_rest_are_counted(app, browser, lines):
    def post(who):
        headers = {"CF-Connecting-IP": who}
        return browser.post("/telemetry", content=json.dumps(PAGE), headers=headers).status_code

    assert [post("203.0.113.7") for _ in range(33)] == [204] * 30 + [429] * 3
    assert post("203.0.113.8") == 204  # someone else isn't held to the first one's count
    printed = lines()
    assert len(printed) == 31
    assert "203.0.113" not in "".join(printed)
    assert _minute(app, lines)[None]["fe_dropped"] == 3
    assert post("203.0.113.7") == 204


def test_it_remembers_a_limited_number_of_clients():
    t = telemetry.Telemetry()
    assert sum(t.allow(str(i)) for i in range(telemetry.MAX_CLIENTS + 50)) == telemetry.MAX_CLIENTS
    assert len(t.clients) == telemetry.MAX_CLIENTS
    assert t.dropped == 50


@pytest.mark.parametrize("headers", [{"Origin": "https://evil.example"}, {"Sec-Fetch-Site": "cross-site"}])
def test_another_site_cannot_post(browser, lines, headers):
    assert browser.post("/telemetry", content=json.dumps(PAGE), headers=headers).status_code == 403
    assert lines() == []


def test_our_own_pages_can(browser):
    headers = {"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
    assert browser.post("/telemetry", content=json.dumps(PAGE), headers=headers).status_code == 204


@pytest.mark.parametrize("mode", ["single", "cloudflare"])
def test_it_opens_no_database_and_leaves_no_audit_row(db_path, cache_dir, monkeypatch, mode):
    conn = db.connect(db_path)
    before = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    config = AuthConfig(mode=mode, team_domain="t.example", audience="aud") if mode == "cloudflare" else None
    app = create_app(db_path, auth=config)
    browser = TestClient(app, client=("10.0.0.9", 1), raise_server_exceptions=False)
    opened = []
    real = db.sqlite3.connect
    monkeypatch.setattr(db.sqlite3, "connect", lambda *a, **k: opened.append(a) or real(*a, **k))
    assert browser.post("/telemetry", content=json.dumps(PAGE)).status_code == 204
    assert browser.post("/telemetry", content=b"junk").status_code == 400
    assert opened == []
    assert conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == before
    conn.close()
    browser.get("/decks/1")
    assert opened  # the check can fail: a page does open it


def test_only_that_path_skips_sign_in(db_path, cache_dir):
    config = AuthConfig(mode="cloudflare", team_domain="t.example", audience="aud")
    stranger = TestClient(create_app(db_path, auth=config), client=("10.0.0.9", 1))
    assert stranger.post("/telemetry/", content=json.dumps(PAGE), follow_redirects=False).status_code == 401
    assert stranger.post("/telemetry/x", content=json.dumps(PAGE)).status_code == 401
    assert stranger.get("/decks/1").status_code == 401


# --- the page's side ---

def test_pages_name_their_route_template(browser, app):
    routes = {"/": "/", "/decks/1": "/decks/{deck_id}", "/play/lobby/ABCDEF": "/play/lobby/{code}"}
    for path, route in routes.items():
        html = browser.get(path).text
        assert f'telemetry.js?v={app_version()}" data-route="{route}" defer' in html
        assert route in app.state.telemetry.pages


def app_version() -> str:
    from mtgtracker.web.app import static_version

    return static_version("telemetry.js")


def test_the_lobby_says_what_is_recorded(browser, forge):  # noqa: F811
    html = browser.get("/play").text  # goes to a new lobby
    assert "lost connections, errors and window size per seat, for 30 days." in html


def test_the_script(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node")
    shutil.copy(ROOT / "mtgtracker" / "web" / "static" / "telemetry.js", tmp_path)
    shutil.copy(ROOT / "tests" / "js" / "telemetry.test.mjs", tmp_path)
    run = subprocess.run(
        [node, "--test", "telemetry.test.mjs"],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr


# --- mtg serve ---

@pytest.mark.parametrize("args", [[], ["--reload"]])
def test_serve_turns_off_the_access_log(db_path, monkeypatch, args):
    """Its lines hold raw paths and query strings."""
    import uvicorn
    from typer.testing import CliRunner

    from mtgtracker import cli
    from mtgtracker.play import tables

    runs = []
    monkeypatch.setenv("MTGTRACKER_DB", "")  # --reload sets it: put it back afterwards
    monkeypatch.setattr(uvicorn, "run", lambda *_args, **kwargs: runs.append(kwargs))
    monkeypatch.setattr(tables, "start_sweeper", lambda *_args: None)
    result = CliRunner().invoke(cli.app, ["serve", "--db", str(db_path), *args])
    assert result.exit_code == 0, result.output
    assert [(run["access_log"], run["proxy_headers"]) for run in runs] == [(False, False)]
