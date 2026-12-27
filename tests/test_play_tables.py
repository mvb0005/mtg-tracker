"""Play with a game server per game (mtgtracker/play/tables.py, FORGE_TABLES=kube): table pods on a fake
Kubernetes API, the warm spare, the cap, a deploy swapping the spare, and finished tables cleared away."""

import asyncio
import json
import sqlite3
import tracemalloc
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient

from mtgtracker import db
from mtgtracker.cli import serve
from mtgtracker.discord import routes as discord_routes
from mtgtracker.play import games, lobbies, tables
from mtgtracker.play import routes as play

from .conftest import install_transport
from .test_play import REPLAY, ROSTER, SECRET, _deck, _start, _upload

NS = "/api/v1/namespaces/forge"


class FakeCluster:
    """The Kubernetes API for namespace forge, and the control API of each table pod it runs."""

    def __init__(self):
        self.image = "forge-web:one"
        self.pods: dict[str, dict] = {}
        self.matches: dict[str, dict] = {}  # table id -> its match
        self.ready = True  # whether new pods come up ready
        self.stuck: set[str] = set()  # tables that accept an end and play on
        self.quiet: set[str] = set()  # tables that don't answer
        self.old_secret: set[str] = set()  # tables started before the control secret changed

    def template(self) -> dict:
        return {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"labels": {"app": "forge-table"}},
            "spec": {"subdomain": "tables", "containers": [{"name": "table", "image": self.image}]},
        }

    def by_state(self, state):
        return [p for p in self.pods.values() if p["metadata"]["labels"].get(tables.STATE) == state]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "kubernetes.default.svc":
            assert request.headers["authorization"] == "Bearer kube-token"
            return self.kube(request)
        table = request.url.host.split(".")[0]
        assert request.url.host == f"{table}.tables.forge.svc.cluster.local"
        assert request.url.port == 7790
        assert request.headers.get("authorization") == f"Bearer {SECRET}"
        return self.table(table, request)

    def kube(self, request):
        path, method = request.url.path, request.method
        if path == f"{NS}/configmaps/forge-table":
            return httpx.Response(200, json={"data": {"pod.json": json.dumps(self.template())}})
        if path == f"{NS}/pods" and method == "GET":
            assert request.url.params["labelSelector"] == "app=forge-table"
            return httpx.Response(200, json={"items": list(self.pods.values())})
        if path == f"{NS}/pods" and method == "POST":
            pod = json.loads(request.content)
            assert pod["spec"]["hostname"] == pod["metadata"]["labels"]["forge/table"]
            pod["status"] = {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True" if self.ready else "False"}],
            }
            self.pods[pod["metadata"]["name"]] = pod
            return httpx.Response(201, json=pod)
        name = path.removeprefix(f"{NS}/pods/")
        pod = self.pods.get(name)
        if pod is None:
            return httpx.Response(404, json={"message": "not found"})
        if method == "GET":
            return httpx.Response(200, json=pod)
        if method == "DELETE":
            del self.pods[name]
            return httpx.Response(200, json={})
        if method == "PATCH":
            assert request.headers["content-type"] == "application/merge-patch+json"
            for label, value in json.loads(request.content)["metadata"]["labels"].items():
                pod["metadata"]["labels"].pop(label, None)
                if value is not None:  # a merge patch's null takes it off
                    pod["metadata"]["labels"][label] = value
            return httpx.Response(200, json=pod)
        return httpx.Response(405, json={})

    def table(self, table, request):
        path, method = request.url.path, request.method
        if table in self.quiet:
            raise httpx.ConnectTimeout("quiet", request=request)
        if table in self.old_secret:
            return httpx.Response(401, json={"error": "Wrong secret"})
        match = self.matches.get(table)
        if path == "/opponents":
            return httpx.Response(200, json={"opponents": ROSTER})
        if path == "/match" and method == "GET":
            if match is None:
                return httpx.Response(200, json={"state": "idle"})
            return httpx.Response(200, json=match)
        if path == "/match" and method == "POST":
            if match is not None:
                return httpx.Response(409, json={"error": "A game is already running here"})
            spec = json.loads(request.content)
            assert spec["matchId"] == table
            seats = [
                {
                    "index": i,
                    "kind": s["kind"],
                    "name": s.get("name") or s.get("opponent", "AI").title(),
                    **({"person": s["person"], "ticket": table * 2} if s["kind"] == "human" else {}),
                }
                for i, s in enumerate(spec["seats"])
            ]
            self.matches[table] = {"state": "playing", "matchId": table, "seats": seats}
            return httpx.Response(201, json={"matchId": table, "seats": seats})
        if path == f"/match/{table}" and method == "DELETE" and match and match["state"] == "playing":
            if table in self.stuck:
                return httpx.Response(202, json={"ok": True})
            match.update(
                state="finished", result={"matchId": table, "status": "ended", "summary": "Ended", "turn": 2}
            )
            return httpx.Response(202, json={"ok": True})
        return httpx.Response(404, json={"error": "No running match with that id"})

    def exit(self, table):
        """The table's server is done (its pod ended itself)."""
        self.pods[f"forge-table-{table}"]["status"]["phase"] = "Succeeded"


@pytest.fixture
def cluster(monkeypatch, cache_dir, tmp_path):
    monkeypatch.setenv("FORGE_TABLES", "kube")
    monkeypatch.delenv("FORGE_CONTROL_URL", raising=False)
    monkeypatch.setenv("FORGE_CONTROL_SECRET", SECRET)
    monkeypatch.setenv("PLAY_RESULTS_URL", "http://tracker.test")
    monkeypatch.setenv("FORGE_TABLES_SPARES", "1")
    monkeypatch.setenv("FORGE_TABLES_CAPACITY", "4")
    sa = tmp_path / "sa"
    sa.mkdir()
    (sa / "token").write_text("kube-token\n")
    monkeypatch.setattr(tables, "SA_DIR", sa)
    monkeypatch.setattr(tables, "READY_WAIT", 0.0)
    monkeypatch.setattr(play, "_roster", (0.0, []))
    lobbies.clear()
    fake = FakeCluster()
    install_transport(monkeypatch, httpx.MockTransport(fake))
    return fake


def _location(response):
    return urlsplit(response.headers["location"])


def test_the_play_page_warms_a_spare(client, cluster):
    page = client.get("/play")
    assert page.status_code == 200
    roster = client.post(page.url.path, json={}).json()["roster"]
    assert "neyali" in [o["id"] for o in roster]
    assert len(cluster.by_state("spare")) == 1
    client.get("/play")
    assert len(cluster.pods) == 1, "one spare, not one per visit"


def test_a_game_takes_the_spare_and_a_new_spare_warms(client, cluster, db_path):
    client.get("/play")
    (spare,) = cluster.by_state("spare")
    table = spare["metadata"]["labels"]["forge/table"]
    res = _start(client, _deck(db_path)["id"], "neyali", "jeleva")
    assert res["started"]["tableUrl"] == f"/play/table/{table}/?ticket={table * 2}"
    assert spare["metadata"]["labels"][tables.STATE] == "playing"
    assert len(cluster.by_state("spare")) == 1
    conn = db.connect(db_path)
    (game,) = games.playing(conn)
    conn.close()
    assert game["match_id"] == table
    page = client.get("/play")
    assert f"/play/table/{table}/?ticket=" in page.text
    assert "End this game" in page.text


def test_two_games_run_at_once_and_the_fifth_is_refused(client, cluster, db_path):
    deck = _deck(db_path)["id"]
    links = {_start(client, deck, "neyali")["started"]["tableUrl"] for _ in range(4)}
    assert len(links) == 4, "each game at its own table"
    assert len(cluster.by_state("playing")) == 4
    assert cluster.by_state("spare") == [], "no spare while every table is taken"
    res = _start(client, deck, "neyali")
    assert res["error"] == "All 4 tables are in use. Try again when a game ends."
    page = client.get("/play")
    assert "All 4 tables are in use" in page.text
    assert page.text.count("End this game") == 4


def test_a_deploy_swaps_the_spare_and_leaves_running_games(client, cluster, db_path):
    _start(client, _deck(db_path)["id"], "neyali")
    (playing,) = cluster.by_state("playing")
    cluster.image = "forge-web:two"
    client.get("/play")
    (spare,) = cluster.by_state("spare")
    assert spare["spec"]["containers"][0]["image"] == "forge-web:two"
    assert cluster.by_state("playing") == [playing]
    assert playing["spec"]["containers"][0]["image"] == "forge-web:one"


def test_a_game_that_is_over_frees_its_table_at_once(client, cluster, db_path):
    deck = _deck(db_path)["id"]
    for _ in range(4):
        _start(client, deck, "neyali")
    first = cluster.by_state("playing")[0]["metadata"]["labels"]["forge/table"]
    client.post("/play/end", data={"match_id": first}, follow_redirects=False)
    client.get("/play")
    assert [p["metadata"]["labels"]["forge/table"] for p in cluster.by_state("done")] == [first]
    assert len(cluster.by_state("spare")) == 1, "the ended game no longer counts against the cap"
    assert _start(client, deck, "neyali")["started"]["tableUrl"].startswith("/play/table/")


def test_a_finished_table_is_cleared_and_its_game_settled(client, cluster, db_path):
    _start(client, _deck(db_path)["id"], "neyali")
    (playing,) = cluster.by_state("playing")
    table = playing["metadata"]["labels"]["forge/table"]
    cluster.exit(table)
    client.get("/play")
    assert f"forge-table-{table}" not in cluster.pods
    conn = db.connect(db_path)
    row = conn.execute("SELECT status FROM play_games WHERE match_id = ?", (table,)).fetchone()
    conn.close()
    assert row["status"] == "abandoned"


def test_ending_a_game_reaches_its_own_table(client, cluster, db_path):
    _start(client, _deck(db_path)["id"], "neyali")
    _start(client, _deck(db_path)["id"], "jeleva")
    first, second = (p["metadata"]["labels"]["forge/table"] for p in cluster.by_state("playing"))
    res = client.post("/play/end", data={"match_id": first}, follow_redirects=False)
    assert parse_qs(_location(res).query)["notice"] == ["The game is ending."]
    assert cluster.matches[first]["state"] == "finished"
    assert cluster.matches[second]["state"] == "playing"


def test_no_ready_table_says_so(client, cluster, db_path):
    cluster.ready = False
    page = client.get("/play")
    assert "The game server is warming up" in client.post(page.url.path, json={}).json()["problem"]
    res = _start(client, _deck(db_path)["id"], "neyali")
    assert res["started"] is None, "the AI can't be picked until a table is ready"


def test_extra_spares_are_trimmed(cluster):
    where = tables.Pods.from_env()
    where.sweep()
    where._create_spare(where._template())
    assert len(cluster.pods) == 2
    where.sweep()
    assert len(cluster.pods) == 1


def test_the_sweeper_sweeps_at_once_when_a_deploy_changes_the_template(cluster):
    where = tables.Pods.from_env()
    state: dict = {}
    assert tables.sweep_tick(where, state, 0.0)  # first look: sweeps (warms a spare)
    assert not tables.sweep_tick(where, state, 3.0)  # nothing changed, not due yet
    cluster.image = "forge-web:two"
    assert tables.sweep_tick(where, state, 6.0)  # a deploy: swept now, not at SWEEP_EVERY
    (spare,) = cluster.by_state("spare")
    assert spare["spec"]["containers"][0]["image"] == "forge-web:two"
    assert not tables.sweep_tick(where, state, 9.0)
    assert tables.sweep_tick(where, state, 6.0 + tables.SWEEP_EVERY)  # and still every SWEEP_EVERY


def test_two_spares_are_kept_warm_but_never_past_the_cap(cluster, monkeypatch):
    monkeypatch.setenv("FORGE_TABLES_SPARES", "2")
    monkeypatch.setenv("FORGE_TABLES_CAPACITY", "3")
    where = tables.Pods.from_env()
    where.sweep()
    assert len(cluster.by_state("spare")) == 2
    where.sweep()
    assert len(cluster.pods) == 2, "a second sweep adds none"
    for pod in cluster.by_state("spare"):
        pod["metadata"]["labels"]["forge/state"] = "playing"
    where.sweep()
    assert len(cluster.by_state("spare")) == 1, "two playing, a cap of three: room for one spare"


def test_the_defaults_fit_the_node():
    assert (tables.CAPACITY, tables.SPARES) == (30, 2)


def _spare_still_starting(client, cluster, db_path):
    """One game on, and the next table still coming up."""
    cluster.ready = False
    first = _start(client, _deck(db_path)["id"], "neyali")["started"]["matchId"]
    assert [p["status"]["conditions"][0]["status"] for p in cluster.by_state("spare")] == ["False"]
    return first


def test_a_start_waits_for_a_table_to_be_ready(client, cluster, db_path, monkeypatch):
    client.get("/play")
    first = _spare_still_starting(client, cluster, db_path)
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        if len(waits) == 2:
            cluster.by_state("spare")[0]["status"]["conditions"][0]["status"] = "True"

    monkeypatch.setattr(tables.time, "sleep", sleep)
    monkeypatch.setattr(tables, "READY_WAIT", 30.0)
    started = _start(client, _deck(db_path)["id"], "neyali")
    assert started["error"] is None
    assert started["started"]["matchId"] in set(cluster.matches) - {first}
    assert len(waits) == 2


def test_a_start_gives_up_when_no_table_comes_up(client, cluster, db_path, monkeypatch):
    client.get("/play")
    first = _spare_still_starting(client, cluster, db_path)
    monkeypatch.setattr(tables, "READY_WAIT", -1.0)
    started = _start(client, _deck(db_path)["id"], "neyali")
    assert started["error"] == "No table came up in time. Try again in a moment."
    assert (started["started"], started["starting"], list(cluster.matches)) == (None, False, [first])


# --- a table that doesn't end its game, or is gone ---


def _table_of(client, db_path):
    return _start(client, _deck(db_path)["id"], "neyali")["started"]["matchId"]


def _end(client, match_id):
    res = client.post("/play/end", data={"match_id": match_id}, follow_redirects=False)
    return parse_qs(_location(res).query)


def _row(db_path, match_id):
    conn = db.connect(db_path)
    row = conn.execute(
        "SELECT status, winner, summary, ticket FROM play_games WHERE match_id = ?", (match_id,)
    ).fetchone()
    conn.close()
    return tuple(row)


def _labels(cluster, match_id):
    return cluster.pods[f"forge-table-{match_id}"]["metadata"]["labels"]


def _asked_long_ago(cluster, match_id, seconds=tables.END_GRACE + 1):
    labels = _labels(cluster, match_id)
    labels[tables.END_ASKED] = str(int(labels[tables.END_ASKED]) - int(seconds))


def _missed_a_sweep_ago(cluster, match_id):
    labels = _labels(cluster, match_id)
    labels[tables.QUIET_SINCE] = str(int(labels[tables.QUIET_SINCE]) - int(tables.SWEEP_EVERY))


def _settle(db_path):
    """The sweeper's settling: no page load."""
    play.settle_games(db_path, tables.Pods.from_env())


CLOSED = ("abandoned", None, "The table stopped answering", None)


@pytest.mark.parametrize("how", ["stuck", "quiet"])
def test_a_table_that_doesnt_end_its_game_is_closed_after_the_grace(client, cluster, db_path, how):
    table = _table_of(client, db_path)
    other = _table_of(client, db_path)
    getattr(cluster, how).add(table)
    assert _end(client, table)["notice"] == ["The game is ending."]
    _settle(db_path)
    assert _row(db_path, table)[0] == "playing", "it has END_GRACE to end by itself"
    assert f"forge-table-{table}" in cluster.pods
    _asked_long_ago(cluster, table)
    _settle(db_path)
    if how == "quiet":
        _settle(db_path)
        assert _row(db_path, table)[0] == "playing", "one miss, however often it is asked in that moment"
        assert f"forge-table-{table}" in cluster.pods
        _missed_a_sweep_ago(cluster, table)
        _settle(db_path)
    assert f"forge-table-{table}" not in cluster.pods
    assert _row(db_path, table) == CLOSED
    assert _row(db_path, other)[0] == "playing"
    assert f"forge-table-{other}" in cluster.pods
    conn = db.connect(db_path)
    game = next(g for g in games.history(conn, 1) if g["match_id"] == table)
    conn.close()
    assert (game["status"], game["winner"], game["won"]) == ("abandoned", None, None)


def test_a_result_after_the_table_was_closed_changes_nothing(client, cluster, db_path):
    table = _table_of(client, db_path)
    cluster.stuck.add(table)
    _end(client, table)
    _asked_long_ago(cluster, table)
    _settle(db_path)
    late = {"matchId": table, "status": "finished", "winner": "Owner"}
    res = client.post("/play/results", json=late, headers={"Authorization": f"Bearer {SECRET}"})
    assert res.status_code == 204
    assert _row(db_path, table) == CLOSED


def test_asking_again_doesnt_start_the_grace_over(client, cluster, db_path):
    table = _table_of(client, db_path)
    cluster.stuck.add(table)
    _end(client, table)
    _asked_long_ago(cluster, table)
    asked = _labels(cluster, table)[tables.END_ASKED]
    _end(client, table)
    assert _labels(cluster, table)[tables.END_ASKED] == asked


def test_a_table_that_ended_its_game_keeps_its_pod_and_result(client, cluster, db_path):
    table = _table_of(client, db_path)
    _end(client, table)
    _asked_long_ago(cluster, table)
    _settle(db_path)
    assert f"forge-table-{table}" in cluster.pods, "it lingers for a last look, and closes itself"
    assert _row(db_path, table)[::2] == ("ended", "Ended")


def test_a_quiet_table_nobody_ended_keeps_its_game(client, cluster, db_path):
    table = _table_of(client, db_path)
    cluster.quiet.add(table)
    _settle(db_path)
    assert _row(db_path, table)[0] == "playing"
    assert f"forge-table-{table}" in cluster.pods


def test_a_stuck_table_the_cluster_wont_delete_is_tried_again(client, cluster, db_path, monkeypatch):
    table = _table_of(client, db_path)
    cluster.stuck.add(table)
    _end(client, table)
    _asked_long_ago(cluster, table)

    def refuses(request):
        return httpx.Response(500) if request.method == "DELETE" else cluster(request)

    install_transport(monkeypatch, httpx.MockTransport(refuses))
    _settle(db_path)
    assert _row(db_path, table)[0] == "playing"
    install_transport(monkeypatch, httpx.MockTransport(cluster))
    _settle(db_path)
    assert _row(db_path, table) == CLOSED


def test_a_spare_is_never_marked_as_ending(client, cluster):
    client.get("/play")
    spare = cluster.by_state("spare")[0]["metadata"]["labels"]["forge/table"]
    assert _end(client, spare)["notice"] == ["That game had already ended."]
    assert tables.END_ASKED not in _labels(cluster, spare), "its next game would be closed for it"


def test_the_sweeper_settles_a_game_whose_pod_is_gone(client, cluster, db_path):
    """Deleted by hand, or lost with its node: no page load needed."""
    table = _table_of(client, db_path)
    del cluster.pods[f"forge-table-{table}"]
    where = tables.Pods.from_env()
    tables.sweeper_step(where, {}, 0.0, lambda w: play.settle_games(db_path, w))
    assert _row(db_path, table) == ("abandoned", None, "The game server stopped without a result", None)


def test_a_cluster_that_is_only_busy_hasnt_lost_the_pod(client, cluster, db_path, monkeypatch):
    table = _table_of(client, db_path)
    install_transport(monkeypatch, httpx.MockTransport(lambda _request: httpx.Response(429, json={})))
    _settle(db_path)
    assert _row(db_path, table)[0] == "playing"


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database is locked"), KeyError("seat")])
def test_the_sweeper_settles_every_sweep_and_outlives_errors(cluster, monkeypatch, error):
    where, state, settled = tables.Pods.from_env(), {}, []

    def settle(_where):
        settled.append(1)
        raise error

    tables.sweeper_step(where, state, 0.0, settle)
    assert len(cluster.by_state("spare")) == 1, "it still swept"
    tables.sweeper_step(where, state, 3.0, settle)
    assert len(settled) == 1
    monkeypatch.setattr(tables, "sweep_tick", lambda *_: (_ for _ in ()).throw(tables.ServiceError("no")))
    tables.sweeper_step(where, state, tables.SWEEP_EVERY, settle)
    assert len(settled) == 2, "a failing sweep doesn't stop it"


@pytest.mark.parametrize("how", ["stuck", "quiet"])
def test_the_lobby_says_what_happens_to_a_game_that_doesnt_end(client, cluster, db_path, how):
    table = _table_of(client, db_path)
    getattr(cluster, how).add(table)
    before = client.get("/play").text
    assert "End this game" in before, "End is there even when the table is quiet"
    assert ("The table isn't answering." in before) == (how == "quiet")
    res = client.post("/play/end", data={"match_id": table}, follow_redirects=False)
    page = client.get(res.headers["location"]).text
    assert "The game is ending." in page
    assert "it will be closed in a few minutes" in page
    _asked_long_ago(cluster, table)
    if how == "quiet":
        assert "The game is ending." in client.get(res.headers["location"]).text, "one miss isn't enough"
        _missed_a_sweep_ago(cluster, table)
    page = client.get(res.headers["location"]).text  # the same address, reloaded
    assert "The game is over." in page
    assert "The game is ending." not in page
    assert "End this game" not in page
    assert '<span class="tag">Abandoned</span>' in page


@pytest.mark.parametrize("how", ["stuck", "quiet"])
def test_end_from_discord_closes_a_table_that_doesnt_end(client, cluster, db_path, how):
    table = _table_of(client, db_path)
    getattr(cluster, how).add(table)
    conn = db.connect(db_path)
    assert discord_routes._end_match(conn, table) is None
    conn.close()
    assert _row(db_path, table)[0] == "playing"
    _asked_long_ago(cluster, table)
    _settle(db_path)
    if how == "quiet":
        assert _row(db_path, table)[0] == "playing", "one miss isn't enough"
        _missed_a_sweep_ago(cluster, table)
        _settle(db_path)
    assert _row(db_path, table) == CLOSED


def test_serve_gives_the_sweeper_the_database_it_serves(cluster, db_path, monkeypatch):
    import uvicorn

    started = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **_: started.append(app.state.db_path))
    monkeypatch.setattr(tables, "start_sweeper", lambda settle: settle(tables.Pods.from_env()))
    conn = db.connect(db_path)
    games.record_start(
        conn, match_id="a" * 16, host_id=1, format="commander", deck_id=None, deck_name="D",
        opponents=[], ticket="t",
    )
    conn.close()
    serve(db_path=db_path, host="127.0.0.1", port=8000, reload=False)
    assert started == [db_path]
    assert _row(db_path, "a" * 16)[0] == "abandoned"


# --- a table holds the only copy of its replay until the tracker has it ---


def _sweeper(db_path):
    """What the sweeper does every 30 s: settle, then sweep."""
    state: dict = {}
    tables.sweeper_step(tables.Pods.from_env(), state, 0.0, lambda w: play.settle_games(db_path, w))
    assert state["swept_at"] == 0.0


def _stats(db_path):
    conn = db.connect(db_path)
    rows = [tuple(r) for r in conn.execute("SELECT * FROM card_stats ORDER BY 1, 2")]
    conn.close()
    return rows


def _result(table):
    return {
        "matchId": table,
        "status": "finished",
        "winner": "Owner",
        "summary": "Owner won",
        "seats": [{"index": 0, "kind": "human", "name": "Owner", "person": "1", "deck": "D"}],
        "events": [
            {"t": "deck", "seat": 0, "cards": ["Shock"]},
            {"t": "end", "winner": 0, "battlefield": []},
        ],
    }


def _post_result(client, table):
    body = _result(table)
    return client.post("/play/results", json=body, headers={"Authorization": f"Bearer {SECRET}"}).status_code


def _game_over(cluster, table):
    kept = _result(table)
    del kept["seats"]
    cluster.matches[table].update(state="finished", result=kept)


@pytest.mark.parametrize("result_first", [True, False])
def test_a_table_that_is_over_stays_until_it_exits(client, cluster, db_path, result_first):
    """However long the replay takes, over a Forge ship and an End that was asked for long ago."""
    table = _table_of(client, db_path)
    cluster.stuck.add(table)
    _end(client, table)
    _asked_long_ago(cluster, table, 7200)
    _game_over(cluster, table)
    if result_first:
        assert _post_result(client, table) == 204
    for image in ("forge-web:one", "forge-web:two"):
        cluster.image = image
        _sweeper(db_path)
        client.get("/play")
    assert _labels(cluster, table)[tables.STATE] == "done"
    assert _row(db_path, table)[::2] == ("finished", "Owner won"), "posted, or the one the table kept"
    assert _upload(client, f"/play/replays/{table}").status_code == 204
    cluster.exit(table)
    _sweeper(db_path)
    assert f"forge-table-{table}" not in cluster.pods
    assert _row(db_path, table)[::2] == ("finished", "Owner won"), "its pod going changes nothing"
    assert (db_path.parent / "replays" / f"{table}.jsonl.gz").read_bytes() == REPLAY


def test_a_result_sent_twice_counts_once(client, cluster, db_path):
    """The tracker stopped after it wrote the result and before it said so: the table sends it again."""
    table = _table_of(client, db_path)
    _game_over(cluster, table)
    assert _post_result(client, table) == 204
    once = _stats(db_path)
    assert once
    assert _post_result(client, table) == 204
    _sweeper(db_path)
    assert _stats(db_path) == once


def test_a_result_the_database_couldnt_take_isnt_confirmed(client, cluster, db_path, monkeypatch):
    client = TestClient(client.app, raise_server_exceptions=False)
    table = _table_of(client, db_path)

    def locked(*_args, **_kwargs):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as m:
        m.setattr(games, "record_result", locked)
        m.setattr(games, "save_replay", locked)
        assert _post_result(client, table) == 500
        assert _upload(client, f"/play/replays/{table}").status_code == 500
    assert _post_result(client, table) == 204
    assert _row(db_path, table)[0] == "finished"


@pytest.mark.parametrize("over", [False, True])
@pytest.mark.parametrize("why", ["a ship", "too many spares"])
def test_a_table_with_a_game_is_never_swept_as_a_spare(client, cluster, db_path, why, over):
    """Its label still says spare: the game started while a sweep was looking, or it was never written."""
    table = _table_of(client, db_path)
    if over:
        _game_over(cluster, table)
    _labels(cluster, table)[tables.STATE] = "spare"
    where = tables.Pods.from_env()
    if why == "a ship":
        cluster.image = "forge-web:two"
    else:
        where.spares = 0
    where.sweep()
    where.sweep()
    assert _labels(cluster, table)[tables.STATE] == ("done" if over else "playing")
    assert len(cluster.pods) == 1 + where.spares, "the real spares are still swapped and trimmed"


def test_a_table_out_of_reach_for_a_moment_keeps_its_replay(client, cluster, db_path):
    """Asked to end, over, its replay not delivered: two misses with an answer between aren't in a row."""
    table = _table_of(client, db_path)
    _end(client, table)
    _asked_long_ago(cluster, table)
    for _ in range(2):
        cluster.quiet.add(table)
        _settle(db_path)
        _missed_a_sweep_ago(cluster, table)
        cluster.quiet.clear()
        _settle(db_path)
        assert tables.QUIET_SINCE not in _labels(cluster, table)
    assert _upload(client, f"/play/replays/{table}").status_code == 204
    assert _row(db_path, table)[0] == "ended"
    assert f"forge-table-{table}" in cluster.pods


def test_end_frees_a_table_that_has_another_control_secret(client, cluster, db_path):
    """Over or not, it can neither deliver nor be asked: End from the page closes it, without its result."""
    table = _table_of(client, db_path)
    _game_over(cluster, table)
    cluster.old_secret.add(table)
    _sweeper(db_path)
    page = client.get("/play").text
    assert "The table isn't answering." in page
    assert "End this game" in page
    assert _end(client, table)["notice"] == ["The game is ending."]
    _asked_long_ago(cluster, table)
    _sweeper(db_path)
    assert f"forge-table-{table}" in cluster.pods
    _missed_a_sweep_ago(cluster, table)
    _sweeper(db_path)
    assert f"forge-table-{table}" not in cluster.pods
    assert _row(db_path, table) == CLOSED


# --- a replay that is too large ---


@pytest.mark.parametrize("seat", ["", "/0"])
@pytest.mark.parametrize("how", ["its length says so", "no length", "a length that lies"])
def test_a_replay_that_is_too_large_is_refused_for_good(client, cluster, db_path, monkeypatch, seat, how):
    """400 is the answer a table doesn't send it again after."""
    monkeypatch.setattr(games, "MAX_REPLAY", len(REPLAY))
    path = f"/play/replays/{'a' * 16}{seat}"
    headers = {"Authorization": f"Bearer {SECRET}"}
    body = REPLAY + b"x"
    if how == "no length":
        body = iter([REPLAY, b"x"])
    elif how == "a length that lies":
        headers["Content-Length"] = "5"
    res = client.post(path, content=body, headers=headers)
    assert (res.status_code, res.json()["error"]["message"]) == (400, "Replay too large")
    assert not list(db_path.parent.glob("replays/*"))
    exact = iter([REPLAY]) if how == "no length" else REPLAY
    headers.pop("Content-Length", None)
    assert client.post(path, content=exact, headers=headers).status_code == 204


@pytest.mark.parametrize("length", [None, str(64 << 20)])
def test_a_replay_that_is_too_large_is_never_in_memory(monkeypatch, length):
    monkeypatch.setattr(games, "MAX_REPLAY", 1 << 20)
    read = []

    class Upload:
        headers = {"content-length": length} if length else {}

        async def stream(self):
            for _ in range(64):
                read.append(1)
                yield bytes(1 << 20)

    tracemalloc.start()
    try:
        with pytest.raises(ValueError, match="too large"):
            asyncio.run(play._replay_body(Upload()))
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 6 << 20
    assert len(read) == 64, "read to the end, so the table hears the answer"
