"""The outage watcher (deploy/telemetry/watch): state machine, records, wait_incident.py, install.sh."""

import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parents[1] / "deploy" / "telemetry" / "watch"
sys.path.insert(0, str(HERE))

import wait_incident  # noqa: E402
import watch  # noqa: E402

START = 1798329600  # 2026-12-27T00:00:00Z
OK = {"ok": True, "ms": 20}
BAD = {"ok": False, "ms": 5000, "err": "no answer"}


def probes(*bad, **more):
    return {n: dict(BAD if n in bad else OK) for n in ("router", "tracker", "net", "udp", "api")} | more


class Sim:
    """A detector on its own clock, one round every 10 s."""

    def __init__(self, start=START, **kw):
        self.t = start
        self.d = watch.Detector(start, start, **kw)
        self.did = []

    def rounds(self, n, *bad, **more):
        for _ in range(n):
            self.did += self.d.round(self.t, self.t, probes(*bad, **more))
            self.t += 10
        return self

    def clean(self, minutes):
        return self.rounds(minutes * 6)

    @property
    def outage(self):
        return self.d.s["outage"]


TUNNEL = ("router", "tracker")


# ---- The timeline of 12-22 23:30 to 12-27 05:01, from cloudflared's log --------------------------------

BASE = 1797982200  # 2026-12-22T23:30:00Z
# (when, how long) no tunnel connection was up, in seconds since BASE
ZERO = [
    (115, 13), (140, 8), (173, 8), (191, 3), (204, 20), (233, 14), (264, 1), (277, 51), (1044, 0), (2661, 27),
    (4461, 14), (5192, 1), (5820, 10), (6156, 3), (6291, 57), (6527, 1), (6533, 3), (6626, 18), (7006, 5),
    (7594, 5), (7669, 0), (7697, 2), (7796, 1), (7802, 3), (7897, 43), (8238, 10), (14816, 63), (14898, 3),
    (19119, 20), (25902, 2), (26435, 17), (195704, 2), (196261, 3), (357972, 1), (358308, 51), (358556, 59),
]


def replay(windows, phase):
    """Probe every 10 s through the timeline, leaving out what is over an hour after a window: nothing can
    happen there. It starts before the log does, when the tunnel is taken as up."""
    s, down, near = Sim(BASE - 600 + phase), set(), set()
    for at, long in windows:
        down.update(range(BASE + at, BASE + at + long))
        near.update(range((at - 60) // 10, (at + 3600) // 10))
    for i in sorted(near):
        s.t = BASE + i * 10 + phase
        s.rounds(1, *(TUNNEL if s.t in down else ()))
    return s


@pytest.mark.parametrize("phase", range(10))
def test_real_timeline_windows_of_20_seconds_make_six_incidents(phase):
    s = replay([w for w in ZERO if w[1] >= 20], phase)
    assert s.did.count("opened") == 6
    assert s.outage["what"] == "tunnel"
    assert not s.outage["open"]


def test_real_timeline_with_the_shorter_windows_makes_six_or_seven():
    """A window of 10 to 20 s is caught or missed depending on when the probes fall. 12-23 06:50 (17 s) is the
    one that stands alone, so it is the seventh."""
    counts = [replay(ZERO, phase).did.count("opened") for phase in range(10)]
    assert set(counts) == {6, 7}


# ---- Outages -------------------------------------------------------------------------------------------


def test_one_failure_is_not_an_outage_and_two_are():
    s = Sim().rounds(3).rounds(1, "tracker").rounds(1).rounds(1, "router").rounds(1, "tracker")
    assert s.did == []
    s.rounds(1, "tracker")
    assert s.did == ["opened"]
    assert s.outage["what"] == "tracker"
    assert s.outage["failed"] == ["tracker"]


def test_the_node_alone_needs_three_failures():
    s = Sim().rounds(2, "api")
    assert s.did == []
    s.rounds(1, "api")
    assert s.did == ["opened"]
    assert s.outage["what"] == "node"
    assert s.outage["start"] == "2026-12-27T00:00:00Z"


def test_a_long_outage_is_opened_once_and_closes_after_five_clean_minutes():
    s = Sim().rounds(60, *TUNNEL)
    assert s.did == ["opened"]
    end = s.outage["end"]
    s.rounds(30)
    assert s.outage["open"]
    s.rounds(1)
    assert s.did == ["opened", "closed", "review"]
    assert s.outage["end"] == end
    assert s.outage["review"] == "due"
    assert s.outage["rounds_failed"] == 59  # the first failure came before it was an outage


def test_a_blip_while_open_restarts_the_clean_time():
    s = Sim().rounds(2, *TUNNEL).rounds(25).rounds(1, "router").rounds(25)
    assert s.did == ["opened"]


def test_a_failure_within_30_minutes_is_the_same_incident_with_one_review():
    s = Sim().rounds(3, *TUNNEL).clean(20).rounds(3, *TUNNEL).clean(20)
    assert s.did == ["opened", "closed", "review", "reopened", "closed"]
    assert s.outage["reopened"] == 1


def test_a_failure_after_30_minutes_is_a_new_incident():
    s = Sim().rounds(3, *TUNNEL)
    first = s.outage["id"]
    s.clean(31).rounds(3, *TUNNEL)
    assert s.did.count("opened") == 2
    assert s.outage["id"] > first


def test_an_outage_that_goes_on_is_reviewed_after_30_minutes():
    s = Sim().rounds(180, "api")
    assert s.did == ["opened"]
    s.rounds(10, "api").clean(6)
    assert s.did == ["opened", "review", "closed"]


def test_the_fourth_review_in_a_day_waits_for_the_daily():
    s = Sim()
    reviews = []
    for _ in range(5):
        s.rounds(2, *TUNNEL).clean(40)
        reviews.append(s.outage["review"])
    assert reviews == ["due", "due", "due", "daily", "daily"]
    s.clean(24 * 60).rounds(2, *TUNNEL).clean(6)
    assert s.outage["review"] == "due"


@pytest.mark.parametrize(("bad", "what"), [
    (("router", "tracker", "net", "udp"), "internet"),
    (("router", "tracker", "net", "api"), "internet"),
    (("router", "tracker", "api"), "node"),
    (("router", "tracker"), "tunnel"),
    (("router", "tracker", "udp"), "tunnel"),
    (("tracker",), "tracker"),
    (("router",), "router"),
    (("api",), "node"),
])
def test_verdict(bad, what):
    assert watch.verdict(probes(*bad)) == what


def test_no_connection_to_cloudflare_at_all_is_not_the_tunnel():
    dns = {"ok": False, "ms": 40, "err": "dns"}
    assert watch.verdict(probes(router=dns, tracker=dns)) == "internet"


# ---- Start, sleep, restart, deploy ---------------------------------------------------------------------


def test_nothing_opens_while_the_clusters_start():
    s = Sim(grace_until=START + 600).rounds(40, "router", "tracker", "api")
    assert s.did == []
    assert not s.d.s["degraded"]
    s.rounds(30).rounds(2, *TUNNEL)
    assert s.did == ["opened"]


def test_still_down_after_the_grace_opens_then_with_its_real_start():
    s = Sim(grace_until=START + 600).rounds(61, *TUNNEL)
    assert s.did == ["opened"]
    assert s.outage["start"] == "2026-12-27T00:00:00Z"
    assert s.outage["opened_at"] == "2026-12-27T00:10:00Z"


def test_sleep_is_neither_an_outage_nor_clean_time():
    s = Sim().rounds(1, *TUNNEL)
    s.t += 8 * 3600
    s.d.gap(s.t, 8 * 3600)
    s.rounds(6, *TUNNEL).clean(10)  # the network comes back within the grace
    assert s.did == []

    s.rounds(2, *TUNNEL).clean(3)
    s.t += 600
    s.d.gap(s.t, 600)
    s.clean(4)
    assert s.did == ["opened"]
    s.clean(2)
    assert s.did == ["opened", "closed", "review"]


def test_an_outage_left_open_by_a_long_sleep_ends_and_a_new_failure_is_a_new_one():
    s = Sim().rounds(3, *TUNNEL)
    end = s.outage["end"]
    s.t += 8 * 3600
    s.d.gap(s.t, 8 * 3600)
    s.rounds(1, *TUNNEL)
    assert s.did == ["opened", "closed", "review"]
    assert s.outage["unobserved_end"]
    assert s.outage["end"] == end
    s.rounds(13, *TUNNEL)
    assert s.did[3:] == ["opened"]


def test_a_restart_goes_on_with_the_same_incident():
    s = Sim().rounds(3, *TUNNEL)
    # The run's own time line had drifted 100 s ahead of the wall clock.
    saved = json.loads(json.dumps({**s.d.saved(), "t": s.d.t, "wall": s.d.wall - 100}))
    new = Sim(s.t - 100 + 20, saved=saved)
    new.rounds(2, *TUNNEL)
    assert new.did == []
    assert new.outage["id"] == s.outage["id"]
    new.clean(6).clean(20).rounds(2, *TUNNEL)
    assert new.did == ["closed", "review", "reopened"]


def pod(app="mtgtracker", version="aaa", made=START - 9999, **more):
    return {"ns": app, "pod": f"{app}-{version}", "app": app, "hash": version, "made": made, "restarts": 0,
            "last_exit": None, "table": None, "mem_limit": "256Mi", **more}


def test_an_outage_during_a_deploy_is_recorded_without_a_review():
    s = Sim()
    s.d.rollouts([pod()])
    s.rounds(6)
    s.d.rollouts([pod(), pod(version="bbb", made=START + 30)])
    s.rounds(3, "tracker").clean(6)
    assert s.did == ["opened", "closed"]
    assert s.outage["deploy"] == ["mtgtracker"]
    assert s.outage["review"] == "none: during a deploy"


@pytest.mark.parametrize("made", [START - 200, START + 60])  # long before the outage, or to fix it
def test_a_deploy_at_another_time_changes_nothing(made):
    s = Sim()
    s.d.rollouts([pod()])
    s.d.rollouts([pod(version="bbb", made=made)])
    s.rounds(8, "tracker").clean(6)
    assert s.did == ["opened", "closed", "review"]


def test_a_first_look_at_the_pods_or_a_crash_is_not_a_deploy():
    s = Sim()
    s.d.rollouts([pod(made=START - 5)])
    s.d.rollouts([pod(made=START - 5, restarts=1)])
    s.rounds(3, "tracker").clean(6)
    assert s.outage["review"] == "due"


# ---- The clock -----------------------------------------------------------------------------------------


class Clocks:
    def __init__(self):
        self.m, self.w = 1000.0, float(START)
        self.clock = watch.Clock(lambda: self.m, lambda: self.w)

    def step(self, mono, wall, planned=1):
        self.m += mono
        self.w += wall
        return self.clock.step(planned)


def test_clock_drift_is_no_gap_and_time_never_goes_back():
    c = Clocks()
    assert c.step(1.0015, 1) is None
    before = c.clock.t
    gap = c.step(1, -7)
    assert gap == {"late_s": 0, "jump_s": -8, "lost_s": 0}
    assert c.clock.t == before + 1


def test_a_stall_and_a_pause_are_gaps_whichever_clock_shows_them():
    c = Clocks()
    assert c.step(9, 9) == {"late_s": 8, "jump_s": 0, "lost_s": 8}
    assert c.step(1, 3600) == {"late_s": 0, "jump_s": 3599, "lost_s": 3599}
    assert c.clock.t == START + 3609


# ---- Degraded ------------------------------------------------------------------------------------------


def degraded(d, what):
    return d.s["degraded"].get(what)


def test_two_bad_node_checks_within_two_minutes_are_a_stall():
    s = Sim().rounds(1, "api").rounds(13).rounds(1, "api")
    assert not s.d.s["degraded"]
    s.rounds(3, api={"ok": True, "ms": 2500})
    rec = degraded(s.d, "stall:node")
    assert rec["reasons"] == {"api_failed": 1, "api_slow": 3}
    assert rec["start"] == "2026-12-27T00:02:20Z"
    assert s.did == []


def test_the_stall_of_0538_is_degraded_and_not_an_outage():
    """The node checks that failed on 12-27, as the netprobe logged them."""
    s = Sim(START + 5 * 3600 + 37 * 60)
    for second in (0, 10, 73, 77, 81, 85, 99):
        at = START + 5 * 3600 + 38 * 60 + second
        s.d.mark(at, at, "stall:node", "node_failed")
    assert degraded(s.d, "stall:node")["reasons"] == {"node_failed": 7}
    assert degraded(s.d, "stall:node")["start"] == "2026-12-27T05:38:00Z"
    assert s.outage is None


def test_degraded_periods_merge_within_30_minutes_and_then_end():
    s = Sim()
    s.d.note(s.t, s.t, "tunnel", {"connection_lost": 1})
    first = degraded(s.d, "tunnel")
    s.d.note(s.t + 1700, s.t + 1700, "tunnel", {"connection_lost": 1})
    assert degraded(s.d, "tunnel") is first
    assert first["reasons"] == {"connection_lost": 2}
    s.d.note(s.t + 3501, s.t + 3501, "tunnel", {"connection_lost": 1})
    assert not first["open"]
    assert degraded(s.d, "tunnel")["id"] > first["id"]


def test_ids_grow_even_if_the_wall_clock_goes_back():
    s = Sim()
    s.d.note(s.t, START, "a", {})
    s.d.note(s.t, START - 500, "b", {})
    assert degraded(s.d, "b")["id"] == "20261227-000001-b"
    fresh = watch.Detector(START - 900, START - 900, last_stamp=START + 1)
    fresh.note(START - 900, START - 900, "c", {})
    assert degraded(fresh, "c")["id"] > degraded(s.d, "b")["id"]


def test_rules_count_tables_only_in_a_game():
    playing = {"forge-table-a": 1000.0}
    rows = [{"pod": "forge-table-a", "n": 950.0}, {"pod": "forge-table-spare", "n": 990.0}]
    assert watch.bad_now("table", "memory", rows, playing) == ["table:forge-table-a"]
    assert watch.bad_now("table", "memory", [{"pod": "forge-table-a", "n": 900.0}], playing) == []
    assert watch.bad_now("table", "gc", rows, playing) == ["table:forge-table-a"]
    assert watch.bad_now("tunnel", "connection_lost", [{"pod": None, "n": 1}], {}) == []
    assert watch.bad_now("tunnel", "connection_lost", [{"pod": None, "n": 1}], playing) == ["tunnel"]
    assert watch.bad_now("tracker", "errors_5xx", [{"pod": None, "n": 3}], {}) == ["tracker"]


def test_the_tracker_rule_counts_5xx_and_not_clients_that_hung_up():
    [query] = [q for _, why, _, q in watch.RULES if why == "errors_5xx"]
    assert query.endswith('ev:="tr.min" | stats sum(n5xx) n | filter n:>=3')
    assert "gone" not in "".join(q for *_, q in watch.RULES)
    assert watch.bad_now("tracker", "errors_5xx", [], {}) == []


# ---- Parsing -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(("status", "location", "ok"), [
    (302, "/play", True),
    (302, "https://mtg.mattbonsall.com/play", True),
    (302, "https://mattbonsall.cloudflareaccess.com/cdn-cgi/access/login/mtg.mattbonsall.com", False),
    (302, "https://mattbonsall.cloudflareaccess.com/play", False),
    (530, None, False),
    (200, "/play", False),
])
def test_only_the_sites_own_redirect_counts(status, location, ok):
    assert watch.redirect_ok(watch.HOST, "/play/table/", status, location, 302, "/play") is ok


def test_parse_node_and_ping():
    text = ("mem 10644570112\nmem_cap max\nanon 2136363008\nfile 7979393024\nmax 93784\noom_kill 3\n"
            "io some avg10=0.00 avg60=0.58 avg300=0.52 total=1574747293\n"
            "io full avg10=1.25 avg60=0.58 avg300=0.51 total=1542581896\n"
            "load 1.17\nclock 1798352047.865782823\n")
    got = watch.parse_node(text)
    assert got["mem"] == 10644570112
    assert got["mem_cap"] == "max"
    assert (got["io_full_10"], got["io_full_us"], got["load"]) == (1.25, 1542581896, 1.17)
    ping = "PING 1.1.1.1\n\n20 packets transmitted, 17 received, 15% packet loss, time 1ms\n"
    assert watch.parse_ping(ping) == (20, 3)


def test_parse_pods():
    item = {
        "metadata": {"namespace": "forge", "name": "forge-table-1",
                     "creationTimestamp": "2026-12-27T00:00:00Z",
                     "labels": {"app": "forge-table", "forge/state": "playing"}},
        "spec": {"containers": [{"resources": {"limits": {"memory": "2304Mi"}}}]},
        "status": {"phase": "Running", "containerStatuses": [{
            "ready": True, "image": "forge:dev", "imageID": "docker://sha256:0123456789abcdef",
            "restartCount": 2,
            "lastState": {"terminated": {"reason": "OOMKilled", "finishedAt": "2026-12-27T01:17:54Z"}}}]},
    }
    pending = {"metadata": {**item["metadata"], "labels": None}, "spec": {"containers": [{}]}, "status": {}}
    got, bare = watch.parse_pods({"items": [item, pending]})
    assert (got["table"], got["hash"], got["restarts"], got["last_exit"]) == ("playing", None, 2, "OOMKilled")
    assert got["made"] == START
    assert watch.quantity(got["mem_limit"]) == 2304 * 2**20
    assert (bare["app"], bare["ready"], bare["mem_limit"]) == ("forge-table-1", False, None)


def test_store_rows():
    vm = '{"status":"success","data":{"result":[{"metric":{"pod":"p"},"value":[1,"0.5"]}]}}'
    assert watch.store_rows("vm", vm) == [{"pod": "p", "n": 0.5}]
    assert watch.store_rows("vl", '{"kubernetes.pod_name":"p","n":"4"}\n{"n":"2"}\n') == [
        {"pod": "p", "n": 4.0}, {"pod": None, "n": 2.0}]


# ---- The probes' threads -------------------------------------------------------------------------------


def test_a_hung_probe_fails_at_the_deadline_and_is_not_stacked(monkeypatch):
    monkeypatch.setattr(watch, "DEADLINE", 1.5)
    release, calls = threading.Event(), []

    def hang(out):
        calls.append(1)
        out["err"] = "connect"
        release.wait(10)
        out["ok"] = True

    def raises(out):
        raise OSError("no route")

    p = watch.Probes({"a": hang, "b": lambda out: out.update(ok=True), "c": raises})
    got = p.round()
    assert (got["a"]["ok"], got["a"]["err"], got["b"]["ok"]) == (False, "connect", True)
    assert "no route" in got["c"]["why"]
    assert p.round()["a"]["err"] == "stuck"
    assert len(calls) == 1
    release.set()
    p.threads["a"].join()
    assert p.round()["a"]["ok"]


def test_without_a_kubeconfig_nothing_is_asked(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "run", lambda *a: pytest.fail("ran something"))
    cluster = watch.Cluster(tmp_path / "kubeconfig", watch.Api(1))
    for ask in (cluster.pods, cluster.events, cluster.rules):
        with pytest.raises(watch.NotConfigured):
            ask()


# ---- The watcher and its files -------------------------------------------------------------------------


class Rig:
    """A watcher on fake clocks, writing to a folder."""

    def __init__(self, root, clocks=None, boot_id="b1"):
        self.clocks, self.store = clocks or Clocks(), watch.Store(root)
        self.clocks.clock = clock = watch.Clock(lambda: self.clocks.m, lambda: self.clocks.w)
        saved = self.store.load()
        d = watch.Detector(clock.t, clock.wall, saved, last_stamp=self.store.last_stamp())
        self.w = watch.Watcher(self.store, d, clock, saved, boot_id)

    def rounds(self, n, *bad):
        for _ in range(n):
            self.w.round(probes(*bad))
            self.clocks.step(10, 10, 10)
        return self

    def lines(self, name):
        return [json.loads(x) for x in (self.store.root / f"{name}.jsonl").read_text().splitlines()]

    def records(self):
        return [json.loads(p.read_text()) for p in sorted(self.store.incidents.glob("*.json"))]


@pytest.fixture
def told(monkeypatch):
    calls = []
    monkeypatch.setattr(watch, "notify_matt", lambda rec: calls.append(("notify", rec["id"])))
    monkeypatch.setattr(watch, "start_review", lambda rec, root: calls.append(("review", rec["id"])))
    return calls


def test_one_outage_tells_once_even_across_a_restart(tmp_path, told):
    rig = Rig(tmp_path).rounds(4, *TUNNEL)
    again = Rig(tmp_path, rig.clocks).rounds(4, *TUNNEL).rounds(40)
    [rec] = again.records()
    assert told == [("notify", rec["id"]), ("review", rec["id"])]
    assert (rec["kind"], rec["what"], rec["open"], rec["review"]) == ("outage", "tunnel", False, "due")
    assert not [k for k in rec if k.endswith("_t")]


def test_the_record_is_kept_up_to_date_during_the_outage(tmp_path):
    rig = Rig(tmp_path).rounds(2, "tracker").rounds(4, "router", "tracker", "api")
    [rec] = [r for r in rig.records() if r["kind"] == "outage"]
    assert rec["verdicts"] == {"tracker": 1, "node": 4}
    assert (rec["what"], rec["failed"]) == ("node", ["api", "router", "tracker"])


@pytest.mark.parametrize(("boot_id", "why"), [("b1", "watcher restarted"), ("b2", "WSL restarted")])
def test_it_records_how_long_nobody_was_watching(tmp_path, boot_id, why):
    rig = Rig(tmp_path).rounds(1)
    rig.clocks.w += 7200
    rig.clocks.m = 5  # a new boot, a new monotonic clock
    start = Rig(tmp_path, rig.clocks, boot_id).lines("host")[-1]
    assert (start["ev"], start["why"], start["away_s"]) == ("start", why, 7210)


def test_a_stall_of_wsl_voids_the_round_and_is_recorded(tmp_path):
    rig = Rig(tmp_path).rounds(1, *TUNNEL)
    rig.w.gap(rig.clocks.step(9, 9))
    rig.w.round(probes(*TUNNEL), void=True)
    assert rig.lines("probes")[-1]["void"]
    assert rig.records() == []  # one hiccup is only noted
    rig.w.gap(rig.clocks.step(9, 9))
    rig.w.round(probes())
    [rec] = rig.records()
    assert (rec["kind"], rec["what"]) == ("degraded", "stall:wsl")
    assert rig.lines("host")[-1]["lost_s"] == 8


def test_slow_checks_reach_the_files_and_the_detector(tmp_path):
    rig = Rig(tmp_path).rounds(1)
    w = rig.w
    w.job("node", {"ok": False, "err": "timeout", "ms": 5000})
    w.job("node", {"ok": True, "ms": 200})
    assert not w.d.s["degraded"]
    w.job("ping", {"ok": False, "sent": 20, "lost": 4})
    assert w.d.s["degraded"]["stall:node"]["reasons"] == {"node_failed": 1, "node_ping_lost": 1}
    w.job("pods", watch.NotConfigured())
    assert w.checks["pods"] == "not configured"
    w.job("pods", [pod()])
    w.job("pods", [pod()])
    assert len(rig.lines("pods")) == 1
    w.job("pods", [pod(restarts=1, last_exit="OOMKilled")])
    assert w.d.s["degraded"]["tracker"]["reasons"] == {"OOMKilled": 1}
    w.job("pods", [])
    assert rig.lines("pods")[-1]["phase"] == "gone"
    event = {"uid": "u", "count": 1, "reason": "Unhealthy"}
    w.job("events", [event])
    w.job("events", [event])
    w.job("events", [event | {"count": 2}])
    assert [e["count"] for e in rig.lines("events")] == [1, 2]


def test_lost_pings_mean_nothing_when_the_internet_is_down(tmp_path):
    rig = Rig(tmp_path).rounds(1, "net")
    rig.w.job("ping", {"ok": False, "sent": 20, "lost": 20})
    assert not rig.w.d.s["degraded"]


def test_a_store_that_fails_is_said_to_fail(tmp_path):
    rig = Rig(tmp_path)
    rig.w.job("pods", [pod("forge-table", None, pod="forge-table-1", table="playing", mem_limit="1Gi")])
    rig.w.job("rules", [("table", "throttled", "vm", [], "timeout"),
                        ("table", "gc", "vl", [{"pod": "forge-table-1", "n": 20000.0}], None)])
    assert rig.w.checks["vm"] == "throttled: timeout"
    assert rig.w.checks["vl"] == "ok"
    assert list(rig.w.d.s["degraded"]) == ["table:forge-table-1"]


def test_files_rotate_and_old_incidents_go(tmp_path, monkeypatch):
    monkeypatch.setattr(watch, "MAX_BYTES", 100)
    monkeypatch.setattr(watch, "KEEP_INCIDENTS", 3)
    store = watch.Store(tmp_path)
    for i in range(40):
        store.line("probes", START, i=i)
        store.incident({"id": f"20261227-0000{i:02}-outage"})
    names = sorted(p.name for p in tmp_path.glob("probes*"))
    assert names == ["probes.1.jsonl", "probes.2.jsonl", "probes.3.jsonl", "probes.4.jsonl", "probes.jsonl"]
    assert '"i":39' in (tmp_path / "probes.jsonl").read_text()
    assert len(list(store.incidents.iterdir())) == 3


def test_a_broken_state_file_is_put_aside(tmp_path):
    (tmp_path / "state.json").write_text("{")
    assert watch.Store(tmp_path).load() is None
    assert (tmp_path / "state.bad").exists()


# ---- wait_incident.py ----------------------------------------------------------------------------------


class Waiting:
    """The watcher's folder as wait_incident sees it; `each` runs at every poll."""

    def __init__(self, root):
        self.root, self.now, self.polls, self.each = root, float(START), 0, lambda: None
        (root / "incidents").mkdir()

    def beat(self):
        (self.root / "heartbeat").write_text("x")
        os.utime(self.root / "heartbeat", (self.now, self.now))

    def record(self, name, kind="outage", still_open=True, reopened=0):
        rec = {"id": name, "kind": kind, "open": still_open, "start": "S", "what": "tunnel",
               "failed": ["router"], "reopened": reopened}
        (self.root / "incidents" / f"{name}.json").write_text(json.dumps(rec))

    def sleep(self, seconds):
        self.now += seconds
        self.polls += 1
        self.each()

    def wait(self, since=None, timeout=3600):
        status, lines = wait_incident.wait(
            self.root, since, timeout, self.sleep, lambda: self.now, lambda: self.now)
        return status, [x.split()[0] for x in lines]


@pytest.fixture
def waiting(tmp_path):
    w = Waiting(tmp_path)
    w.beat()
    w.each = w.beat
    return w


A, B, C = "20261227-010000-outage", "20261227-020000-stall-node", "20261227-020001-outage"


def test_wait_returns_as_soon_as_an_incident_opens(waiting):
    waiting.record(A, still_open=False)

    def each():
        waiting.beat()
        if waiting.polls == 100:
            waiting.record(B, "degraded")

    waiting.each = each
    assert waiting.wait() == (0, [B])
    assert waiting.polls == 100


def test_wait_reports_what_opened_between_two_runs(waiting):
    waiting.record(A)
    waiting.record(B, "degraded", still_open=False)
    waiting.record(C)
    assert waiting.wait(since=A) == (0, [B, C])
    assert waiting.polls == 0
    assert waiting.wait(since=C, timeout=60) == (4, [])


def test_wait_without_since_reports_what_is_still_open(waiting):
    waiting.record(A, still_open=False)
    waiting.record(B, "degraded")
    assert waiting.wait() == (0, [B])


def test_wait_reports_an_outage_that_comes_back_meanwhile(waiting):
    waiting.record(A, still_open=False, reopened=1)

    def each():
        waiting.beat()
        if waiting.polls >= 50:
            waiting.record(A, reopened=2)

    waiting.each = each
    assert waiting.wait(since=A) == (0, [A])
    assert waiting.polls == 50
    assert waiting.wait(since=A, timeout=60) == (4, [])  # still the same one


def test_wait_says_when_the_heartbeat_stops(waiting):
    waiting.each = lambda: waiting.polls < 100 and waiting.beat()
    assert waiting.wait() == (3, [])
    assert 140 <= waiting.polls <= 146


def test_wait_says_soon_when_the_watcher_was_not_running(waiting):
    waiting.each = lambda: None
    waiting.now += 3600
    assert waiting.wait() == (3, [])
    assert waiting.polls <= 16
    (waiting.root / "heartbeat").unlink()
    assert waiting.wait() == (3, [])


def test_wait_gives_the_watcher_a_moment_after_a_pause(waiting):
    waiting.now += 8 * 3600  # both slept
    waiting.each = lambda: waiting.polls >= 5 and waiting.beat()
    assert waiting.wait(timeout=600) == (4, [])


def test_wait_reports_an_incident_even_if_the_watcher_died(waiting):
    waiting.now += 3600
    waiting.record(C)
    assert waiting.wait(since=A) == (0, [C])


def cli(*args):
    return subprocess.run([sys.executable, HERE / "wait_incident.py", *map(str, args)],
                          capture_output=True, text=True, timeout=60)


def test_wait_command_line(tmp_path):
    rig = Rig(tmp_path).rounds(3, "tracker")
    [rec] = rig.records()
    got = cli("--state-dir", tmp_path)
    path = tmp_path / "incidents" / f"{rec['id']}.json"
    assert got.returncode == 0
    assert got.stdout == f"{rec['id']} outage 2026-12-27T00:00:00Z tracker:tracker {path}\n"
    late = cli("--state-dir", tmp_path, "--since", rec["id"], "--timeout", "0.0001")
    assert (late.returncode, late.stdout) == (4, "")
    for bad in (["--since", "yesterday"], ["--timeout", "0"], ["--timeout", "x"], ["--nope"]):
        assert cli("--state-dir", tmp_path, *bad).returncode == 2
    assert "exit status:" in cli("--help").stdout


# ---- install.sh ----------------------------------------------------------------------------------------


@pytest.mark.skipif(sys.platform != "linux", reason="installs into WSL")
@pytest.mark.parametrize("lingering", [True, False])
def test_install_twice_and_uninstall(tmp_path, lingering):
    """With a scratch HOME and stand-ins for systemctl and loginctl: nothing real is touched."""
    fake, home, log = tmp_path / "bin", tmp_path / "home", tmp_path / "log"
    linger = tmp_path / "linger"
    fake.mkdir()
    home.mkdir()
    if lingering:
        linger.touch()
    (fake / "systemctl").write_text(f'#!/bin/sh\necho "systemctl $*" >> {log}\n')
    (fake / "loginctl").write_text(
        f'#!/bin/sh\necho "loginctl $1" >> {log}\ncase $1 in\n'
        f"show-user) [ -e {linger} ] && echo yes || echo no;;\n"
        f"enable-linger) touch {linger};;\ndisable-linger) rm {linger};;\nesac\n")
    for f in fake.iterdir():
        f.chmod(0o755)

    def install(*args):
        return subprocess.run(["bash", HERE / "install.sh", *args], capture_output=True, text=True,
                              env={"HOME": str(home), "PATH": f"{fake}:/usr/bin:/bin"})

    app, unit = home / ".local/share/mtg-watch", home / ".config/systemd/user/mtg-watch.service"
    for _ in range(2):
        got = install()
        assert got.returncode == 0, got.stderr
    assert (app / "watch.py").read_bytes() == (HERE / "watch.py").read_bytes()
    assert (app / "wait_incident.py").exists()
    assert (app / "prompt.txt").read_bytes() == (HERE / "prompt.txt").read_bytes()
    review, timer = unit.with_name("mtg-review.service"), unit.with_name("mtg-review.timer")
    assert "review.py --claude" in review.read_text()
    assert "OnCalendar=*-*-* 09:00:00" in timer.read_text()
    assert log.read_text().count("enable mtg-review.timer") == 2
    assert "/mnt/" not in unit.read_text()
    assert linger.exists()
    assert log.read_text().count("restart mtg-watch.service") == 2
    assert log.read_text().count("enable-linger") == (0 if lingering else 1)

    record = home / ".local/state/mtg-watch/probes.jsonl"
    record.write_text("{}\n")
    for _ in range(2):
        assert install("--uninstall").returncode == 0
    assert not app.exists()
    assert not list(unit.parent.iterdir())
    assert record.exists()
    assert linger.exists() is lingering
    assert install("--nope").returncode == 1
