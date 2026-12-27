#!/usr/bin/env python3
"""Watches the live site and its node from WSL, outside the minikube node, and records incidents.

Runs as a systemd user service (install.sh); README.md says what it can and cannot see.
Standard library only. Everything above "The outside world" is pure: its clock and results are passed in.
"""

import argparse
import contextlib
import functools
import http.client
import json
import os
import queue
import signal
import socket
import ssl
import struct
import subprocess
import sys
import threading
import time
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit

HOST = "mtg.mattbonsall.com"
# Paths that reach our pods through Cloudflare without a sign-in: (path, status, where it must redirect).
# "/" and "/healthz" are answered by Cloudflare's sign-in, so they look fine with the tunnel down.
SITE = {"router": ("/play/table/", 302, "/play"), "tracker": ("/discord", 308, "/discord/")}
USER_AGENT = "uptime-probe/1.0"
NODE = "mtg"  # the minikube container
NAMESPACES = ("mtgtracker", "forge", "telemetry")

TICK = 10  # seconds between probe rounds
DEADLINE = 5  # for each probe
SLOW_MS = 2000
SITE_FAILS = 2  # in a row: an outage
API_FAILS = 3
CLOSE_AFTER = 5 * 60  # clean time that closes an outage
REOPEN_WITHIN = 30 * 60  # after the last failure it is still the same incident
REVIEW_AFTER = 30 * 60  # an outage still open by then is reviewed without waiting for its end
REVIEWS_A_DAY = 3
DEPLOY_WITHIN = 2 * 60
STALL_WITHIN = 2 * 60
BOOT_GRACE = 10 * 60
RESUME_GRACE = 2 * 60
LATE = 2  # a step this much longer than planned is a gap
PAUSE = 60  # a gap this long is a sleep or a pause of WSL, not a hiccup

MAX_BYTES = 10_000_000  # per file, before it rotates
KEEP = 4  # rotated files of each kind
KEEP_INCIDENTS = 1000


def iso(wall):
    return datetime.fromtimestamp(wall, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class Clock:
    """One time line that never goes back.

    WSL's clocks disagree: the monotonic one runs about 0.15% fast here, and the wall clock is stepped back to
    match Windows or jumps forward after a pause. `t` advances by whichever moved more. It starts at the wall
    time, so what an earlier run saved can be shifted onto it. The wall clock is only for time stamps.
    """

    def __init__(self, mono=time.monotonic, wall=time.time):
        self._mono, self._wall = mono, wall
        self._m, self.wall = mono(), wall()
        self.t = self.wall

    def step(self, planned):
        """Advance to now. Returns a gap if this took much longer than planned or the wall clock jumped."""
        m, w = self._mono(), self._wall()
        dm, dw = m - self._m, w - self.wall
        self._m, self.wall = m, w
        self.t += max(dm, dw, 0)
        late, jump, lost = dm - planned, dw - dm, max(dm, dw) - planned
        if late > LATE or abs(jump) > LATE:
            return {"late_s": round(late, 1), "jump_s": round(jump, 1), "lost_s": round(max(lost, 0), 1)}
        return None


def verdict(p):
    """Which layer broke, from the other probes of the same round."""
    site = [n for n in SITE if not p[n]["ok"]]
    if not p["net"]["ok"]:
        return "internet"  # or Windows' or WSL's networking: from in here they look the same
    if not p["api"]["ok"]:
        return "node"
    if len(site) == 2:
        # No connection to Cloudflare at all is our side of it (DNS, routing), not the tunnel.
        return "internet" if all(p[n].get("err") in ("dns", "connect") for n in site) else "tunnel"
    return site[0]


class Detector:
    """Outages and degraded periods. `s` outlives a restart; `changed` holds the records to write."""

    def __init__(self, t, wall, saved=None, grace_until=0, last_stamp=0):
        self.s = {"outage": None, "degraded": {}, "reviews": [], "deploys": {}, "stamp": 0}
        self.t, self.wall, self.grace_until = t, wall, grace_until
        self.streaks = {n: [] for n in (*SITE, "api")}  # the (t, wall) of the failures in a row
        self.marks = {}  # what: the (t, time, why) of its latest failed or slow checks
        self.net_bad_t = None
        self.changed = {}
        if saved:
            self.s.update({k: saved[k] for k in self.s if k in saved})
            self._shift(saved["t"] - saved["wall"])
            for rec in (self.s["outage"], *self.s["degraded"].values()):
                if rec:
                    self._change(rec)  # in case the last run ended between its state and its records
        self.s["stamp"] = max(self.s["stamp"], last_stamp)

    def _shift(self, drift):
        for rec in (self.s["outage"], *self.s["degraded"].values()):
            for k in ("last_t", "opened_t", "clean_t"):
                if rec and rec.get(k) is not None:
                    rec[k] -= drift
        self.s["reviews"] = [r - drift for r in self.s["reviews"]]

    def saved(self):
        return {**self.s, "t": self.t, "wall": self.wall}

    def _record(self, wall, kind, name, **fields):
        """A new incident. Ids only ever grow, in the order of opening: wait_incident.py relies on it."""
        self.s["stamp"] = max(int(wall), self.s["stamp"] + 1)
        stamp = datetime.fromtimestamp(self.s["stamp"], UTC).strftime("%Y%m%d-%H%M%S")
        return {"id": f"{stamp}-{name}", "kind": kind, "open": True, "opened_at": iso(wall), **fields}

    def _change(self, rec):
        self.changed[rec["id"]] = rec

    def gap(self, t, lost):
        """Time nobody was watching: failures on both sides of it aren't in a row, nor is it clean time."""
        if lost < TICK:
            return
        for s in self.streaks.values():
            s.clear()
        self.marks.pop("stall:node", None)
        if self.s["outage"]:
            self.s["outage"]["clean_t"] = None
        if lost >= PAUSE:
            self.grace_until = max(self.grace_until, t + RESUME_GRACE)

    def round(self, t, wall, p):
        """One round of probes. Returns what happened to the outage: opened, reopened, closed, review."""
        self.t, self.wall = t, wall
        failed = [n for n in self.streaks if not p[n]["ok"]]
        for n, streak in self.streaks.items():
            if n in failed:
                streak.append((t, wall))
                del streak[API_FAILS:]
            else:
                streak.clear()
        if not p["net"]["ok"]:
            self.net_bad_t = t
        if not p["api"]["ok"] or p["api"]["ms"] > SLOW_MS:
            self.mark(t, wall, "stall:node", "api_slow" if p["api"]["ok"] else "api_failed")
        self._expire(t)

        did = []
        out = self.s["outage"]
        if out and out["open"] and t - out["last_t"] > REOPEN_WITHIN:
            # Only possible when nobody was watching: 5 clean minutes would have closed it.
            out.update(open=False, unobserved_end=True)
            did += ["closed", *self._review(t)]
        if out and out["open"]:
            if failed:
                self._failure(out, t, wall, p, failed)
            elif out["clean_t"] is None:
                out["clean_t"] = t
            elif t - out["clean_t"] >= CLOSE_AFTER:
                out.update(open=False, closed_at=iso(wall))
                did.append("closed")
            if not out["open"] or t - out["opened_t"] >= REVIEW_AFTER:
                did += self._review(t)
        elif t >= self.grace_until:
            due = [s[0] for n, s in self.streaks.items()
                   if len(s) >= (API_FAILS if n == "api" else SITE_FAILS)]
            if due:
                did.append(self._open(min(due), t, wall, out))
                self._failure(self.s["outage"], t, wall, p, failed)
        if did:
            self._change(self.s["outage"])
        return did

    def _open(self, first, t, wall, last):
        first_t, first_wall = first
        if last and first_t - last["last_t"] <= REOPEN_WITHIN:
            last.update(open=True, closed_at=None, reopened=last["reopened"] + 1)
            return "reopened"
        self.s["outage"] = self._record(
            wall, "outage", "outage", what=None, start=iso(first_wall), start_wall=first_wall, end=None,
            opened_t=t, clean_t=None, closed_at=None, reopened=0, rounds_failed=0, failed=[], verdicts={},
            errors={}, review=None,
        )
        return "opened"

    def _failure(self, out, t, wall, p, failed):
        out.update(last_t=t, end=iso(wall), clean_t=None, rounds_failed=out["rounds_failed"] + 1)
        out["failed"] = sorted({*out["failed"], *failed})
        v = verdict(p)
        out["verdicts"][v] = out["verdicts"].get(v, 0) + 1
        out["what"] = max(out["verdicts"], key=out["verdicts"].get)
        self._change(out)
        for n in (*failed, *(n for n in ("net", "udp") if not p[n]["ok"])):
            key = f"{n}: {p[n].get('err')} {p[n].get('status', '')}".strip()
            out["errors"][key] = out["errors"].get(key, 0) + 1

    def _review(self, t):
        """One review an outage. The ones past the day's limit are left to the daily review."""
        out = self.s["outage"]
        if out["review"]:
            return []
        self.s["reviews"] = [r for r in self.s["reviews"] if t - r < 24 * 3600]
        self._change(out)
        if self.during_deploy():
            out["review"] = "none: during a deploy"
        elif len(self.s["reviews"]) >= REVIEWS_A_DAY:
            out["review"] = "daily"
        else:
            out["review"] = "due"
            self.s["reviews"].append(t)
            return ["review"]
        return []

    def rollouts(self, pods):
        """Note new rollouts: their pods get a new pod-template-hash, also when only the config changed. A
        crash restarts the container in the same pod instead, and tables have no such label."""
        for pod in pods:
            if pod["hash"]:
                version = {"hash": pod["hash"], "made": pod["made"]}
                seen = self.s["deploys"].setdefault(pod["app"], {**version, "at": 0})
                if pod["hash"] != seen["hash"] and pod["made"] > seen["made"]:
                    seen.update(version, at=pod["made"])

    def during_deploy(self):
        """Did something roll out in the 2 minutes before the outage's first failure?"""
        out = self.s["outage"]
        apps = [a for a, d in self.s["deploys"].items() if -5 <= out["start_wall"] - d["at"] <= DEPLOY_WITHIN]
        if apps and "deploy" not in out:
            out["deploy"] = sorted(apps)
            self._change(out)
        return bool(apps)

    def mark(self, t, wall, what, why):
        """A failed or slow check of the node, or a gap of WSL's. Two within 2 minutes are a stall."""
        if t < self.grace_until:
            return
        new = [(t, iso(wall), why)]
        marks = self.marks[what] = [m for m in self.marks.get(what, []) if t - m[0] <= STALL_WITHIN] + new
        if len(marks) >= 2:
            known = self.s["degraded"].get(what)
            if not known or t - known["last_t"] > REOPEN_WITHIN:
                new = marks
            self.note(t, wall, what, Counter(m[2] for m in new), start=new[0][1])

    def note(self, t, wall, what, why, start=None):
        """Degraded: start or extend the incident of this kind. `why` counts the reasons."""
        self._expire(t)
        rec = self.s["degraded"].get(what)
        if not rec:
            name = what.replace(":", "-")
            rec = self._record(wall, "degraded", name, what=what, start=start or iso(wall), reasons={})
            self.s["degraded"][what] = rec
        rec.update(end=iso(wall), last_t=t)
        for k, n in why.items():
            rec["reasons"][k] = rec["reasons"].get(k, 0) + n
        self._change(rec)

    def _expire(self, t):
        for what in [w for w, r in self.s["degraded"].items() if t - r["last_t"] > REOPEN_WITHIN]:
            rec = self.s["degraded"].pop(what)
            rec["open"] = False
            self._change(rec)


def redirect_ok(host, path, status, location, want_status, want_path):
    """The site's own redirect, not Cloudflare's sign-in page or error."""
    to = urlsplit(urljoin(f"https://{host}{path}", location or ""))
    return status == want_status and to.hostname == host and to.path == want_path


def parse_node(text):
    """The output of NODE_SCRIPT as flat numbers."""
    out = {}
    for line in text.splitlines():
        w = line.split()
        if len(w) == 2:
            out[w[0]] = float(w[1]) if "." in w[1] else int(w[1]) if w[1].isdigit() else w[1]
        elif len(w) == 6:  # "io full avg10=0.00 avg60=0.58 avg300=0.51 total=1542581896"
            v = dict(x.split("=") for x in w[2:])
            out[f"{w[0]}_{w[1]}_10"], out[f"{w[0]}_{w[1]}_us"] = float(v["avg10"]), int(v["total"])
    return out


def parse_ping(text):
    """(sent, lost) from ping's summary."""
    line = next(x for x in text.splitlines() if "packets transmitted" in x)
    sent, got = (int(part.split()[0]) for part in line.split(",")[:2])
    return sent, sent - got


def parse_pods(body):
    out = []
    for p in body.get("items", []):
        meta, st = p["metadata"], p.get("status", {})
        labels = meta.get("labels") or {}
        cs = (st.get("containerStatuses") or [{}])[0]
        last = (cs.get("lastState") or {}).get("terminated") or {}
        limits = (p["spec"]["containers"][0].get("resources") or {}).get("limits") or {}
        out.append({
            "ns": meta["namespace"], "pod": meta["name"], "app": labels.get("app") or meta["name"],
            "hash": labels.get("pod-template-hash"), "table": labels.get("forge/state"),
            "made": datetime.fromisoformat(meta["creationTimestamp"]).timestamp(),
            "phase": st.get("phase"), "ready": bool(cs.get("ready")),
            "image": cs.get("image"), "image_id": (cs.get("imageID") or "")[-12:],
            "restarts": cs.get("restartCount", 0), "last_exit": last.get("reason"),
            "last_exit_at": last.get("finishedAt"), "mem_limit": limits.get("memory"),
        })
    return out


def quantity(text):
    """Bytes of a Kubernetes memory quantity."""
    for suffix, n in (("Ki", 2**10), ("Mi", 2**20), ("Gi", 2**30), ("k", 10**3), ("M", 10**6), ("G", 10**9)):
        if text.endswith(suffix):
            return float(text.removesuffix(suffix)) * n
    return float(text)


# Degraded states that only the stores know, asked once a minute: (kind, why, store, query).
# A query returns only what is bad, as rows with the value `n` and, about tables, the pod.
# A stored log line keeps its newline, so a pattern can't end in "ms$".
TABLES_VM = 'pod=~"forge-table-.*"'
TABLES_VL = '{kubernetes.pod_name=~"forge-table-.*"}'
RULES = [
    ("tunnel", "connection_lost", "vl",
     '_time:2m {kubernetes.pod_name=~"cloudflared-.*"} "Connection terminated"'
     " | stats count() n | filter n:>0"),
    ("tunnel", "registered_again", "vm", "sum(increase(cloudflared_tunnel_tunnel_register_success[2m])) > 0"),
    ("table", "throttled", "vm",
     f"sum by (pod) (increase(container_cpu_cfs_throttled_periods_total{{{TABLES_VM}}}[3m]))"
     f" / sum by (pod) (increase(container_cpu_cfs_periods_total{{{TABLES_VM}}}[3m])) > 0.25"),
    ("table", "memory", "vm",
     f"min by (pod) (min_over_time(container_memory_working_set_bytes{{{TABLES_VM}}}[3m]))"),
    ("table", "gc", "vl",
     f'_time:3m {TABLES_VL} "Pause" | extract_regexp "(?P<ms>[0-9.]+)ms[^a-z]*$"'
     " | stats by (kubernetes.pod_name) sum(ms) n | filter n:>18000"),
    ("feel", "slow_clicks", "vl",
     f'_time:200s {TABLES_VL} ev:="fe.min" click_p95_ms:>2000'
     " | stats by (kubernetes.pod_name, seat) count() n | filter n:>=3"),
    ("feel", "sockets_lost", "vl",
     f'_time:10m {TABLES_VL} ev:="fe.ws_close" | stats by (kubernetes.pod_name) count() n | filter n:>=3'),
    ("tracker", "errors_5xx", "vl",
     '_time:5m {kubernetes.pod_name=~"mtgtracker-.*"} ev:="tr.min" | stats sum(n5xx) n | filter n:>=3'),
]


def store_rows(store, body):
    """Rows of either store as [{"pod": ..., "n": ...}]."""
    if store == "vm":
        rows = json.loads(body)["data"]["result"]
        return [{"pod": r["metric"].get("pod"), "n": float(r["value"][1])} for r in rows]
    rows = [json.loads(line) for line in body.splitlines() if line.strip()]
    return [{"pod": r.get("kubernetes.pod_name"), "n": float(r.get("n") or 0)} for r in rows]


def bad_now(kind, why, rows, playing):
    """What a rule's rows make degraded. Tables count, and lost tunnel connections matter, only in a game: a
    spare table is throttled while it starts. `playing` is {pod: its memory limit in bytes}."""
    if kind == "tunnel":
        return ["tunnel"] if rows and playing else []
    if kind == "tracker":
        return ["tracker"] if rows else []
    rows = [r for r in rows if r["pod"] in playing]
    if why == "memory":
        rows = [r for r in rows if playing[r["pod"]] and r["n"] > 0.9 * playing[r["pod"]]]
    return sorted({f"{kind}:{r['pod']}" for r in rows})


# ---- The outside world ----------------------------------------------------------------------------------


def notify_matt(incident):
    """Does nothing, on purpose: Matt chose no paging of any kind (2026-12-27). An outage is told by its
    incident record and its report. Called once for each outage, so a notifier would go here."""


def start_review(incident, root):
    """Called once when an outage's review is due (its record says review: due). review.py runs in its own
    unit, out of reach of this one's memory limit and restarts, and does nothing for an incident that has
    a report. In a thread, because the probes must not wait for systemd."""
    name = f"mtg-review-{incident['id']}"
    cmd = ["systemd-run", "--user", "--collect", "--quiet", f"--unit={name}",
           "-p", f"EnvironmentFile=-{root / 'claude.env'}", "-p", "MemoryMax=2G", "-p", "RuntimeMaxSec=30min",
           sys.executable, str(Path(__file__).with_name("review.py")), "--claude",
           "--state-dir", str(root), "--incident", incident["id"]]

    def start():
        try:
            run(cmd, 30)
        except Exception as e:
            print(f"cannot start the review of {incident['id']}: {brief(e)}", file=sys.stderr, flush=True)

    threading.Thread(target=start, daemon=True).start()


class NotConfigured(Exception):
    pass


def brief(e):
    if isinstance(e, subprocess.TimeoutExpired):
        return "timeout"
    if isinstance(e, subprocess.CalledProcessError):
        return ((e.stderr or "").strip().splitlines() or [f"exit {e.returncode}"])[-1][:200]
    if isinstance(e, FileNotFoundError):
        return "missing"  # docker and kubectl come from Docker Desktop and vanish with it
    return f"{type(e).__name__}: {e}"[:200]


def run(cmd, timeout):
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=True, stdin=subprocess.DEVNULL
    ).stdout


tls = functools.cache(ssl.create_default_context)


def get(out, host, port, path, context):
    """GET without following redirects. `out["err"]` says how far it got, also when it never returns."""
    conn = http.client.HTTPSConnection(host, port, timeout=DEADLINE, context=context)
    with contextlib.closing(conn):
        out["err"] = "connect"
        try:
            conn.connect()
        except socket.gaierror:
            out["err"] = "dns"
            raise
        out["err"] = "no answer"
        conn.request("GET", path, headers={"User-Agent": USER_AGENT})
        r = conn.getresponse()
        out["status"] = r.status
        return r


def probe_site(out, path, want_status, want_path):
    r = get(out, HOST, 443, path, tls())
    out["ok"] = redirect_ok(HOST, path, r.status, r.headers.get("Location"), want_status, want_path)
    out["err"] = None if out["ok"] else "wrong answer"


def probe_net(out):
    out["err"] = "connect"
    socket.create_connection(("1.1.1.1", 443), timeout=DEADLINE).close()
    out.update(ok=True, err=None)


DNS_QUERY = struct.pack(">6H", 0x6D74, 0x0100, 1, 0, 0, 0) + b"\x0acloudflare\x03com\x00\x00\x01\x00\x01"


def probe_udp(out):
    """The tunnel is QUIC: UDP can fail while TCP works. Evidence only, since one lost packet fails it."""
    out["err"] = "no answer"
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(DEADLINE)
        s.connect(("1.1.1.1", 53))
        s.send(DNS_QUERY)
        out["ok"] = s.recv(512)[:2] == DNS_QUERY[:2]
    out["err"] = None if out["ok"] else "wrong answer"


class Api:
    """The node's apiserver on its published local port, which can change when the container restarts."""

    def __init__(self, port=None):
        self.port = port
        self.context = ssl.create_default_context()
        # It is only asked whether it is ready, without a credential, and its CA isn't in the system's list.
        self.context.check_hostname, self.context.verify_mode = False, ssl.CERT_NONE

    def refresh(self):
        self.port = int(run(["docker", "port", NODE, "8443"], 4).splitlines()[0].rsplit(":", 1)[1])

    def probe(self, out):
        out["err"] = "no port"
        try:
            if not self.port:
                self.refresh()
            out["ok"] = get(out, "127.0.0.1", self.port, "/readyz", self.context).status == 200
            out["err"] = None if out["ok"] else "not ready"
        finally:
            if not out["ok"]:
                with contextlib.suppress(Exception):
                    self.refresh()


class Probes:
    """Runs the probes of a round at once, each in its own thread: a name lookup has no timeout, so the
    deadline is kept here. A probe still stuck from an earlier round has failed again and isn't stacked."""

    def __init__(self, fns):
        self.fns, self.threads = fns, {}

    def round(self):
        outs, end = {}, time.monotonic() + DEADLINE
        for name, fn in self.fns.items():
            old = self.threads.get(name)
            if old and old.is_alive():
                outs[name] = {"ok": False, "ms": 0, "err": "stuck"}
                continue
            outs[name] = {"ok": False, "ms": DEADLINE * 1000, "err": None}
            self.threads[name] = threading.Thread(target=self._run, args=(fn, outs[name]), daemon=True)
            self.threads[name].start()
        for th in self.threads.values():
            th.join(max(0, end - time.monotonic()))
        # Copies, because a late thread still writes to its own.
        return {n: {k: v for k, v in dict(o).items() if v is not None} for n, o in outs.items()}

    @staticmethod
    def _run(fn, out):
        start = time.monotonic()
        try:
            fn(out)
        except Exception as e:
            out["why"] = brief(e)
        out["ms"] = round((time.monotonic() - start) * 1000)


NODE_SCRIPT = """cd /sys/fs/cgroup
echo mem $(cat memory.current); echo mem_cap $(cat memory.max)
grep -E '^(anon|file) ' memory.stat; grep -E '^(max|oom_kill) ' memory.events
for p in cpu memory io; do sed "s/^/$p /" $p.pressure; done
echo load $(cut -d' ' -f1 /proc/loadavg); echo clock $(date +%s.%N)"""


def wsl_stats():
    """WSL's own load, to tell a stalled node from a stalled WSL."""
    out = {"load": float(Path("/proc/loadavg").read_text().split()[0])}
    for what in ("cpu", "memory", "io"):
        out[f"{what}_some_10"] = float(Path(f"/proc/pressure/{what}").read_text().split()[1].split("=")[1])
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable"):
            out["mem_free_mb"] = int(line.split()[1]) // 1024
    for line in Path("/proc/net/sockstat").read_text().splitlines():
        w = line.split()
        if w[0] in ("TCP:", "UDP:"):
            out[f"{w[0][:-1].lower()}_sockets"] = int(w[2])
    return out


def check_node():
    out, start = {"ok": False}, time.monotonic()
    try:
        out.update(parse_node(run(["docker", "exec", NODE, "sh", "-c", NODE_SCRIPT], DEADLINE)), ok=True)
        out["clock_off_s"] = round(out.pop("clock") - time.time(), 2)
    except Exception as e:
        out["err"] = brief(e)
    out["ms"] = round((time.monotonic() - start) * 1000)
    with contextlib.suppress(OSError):
        out["wsl"] = wsl_stats()
    return out


def check_ping():
    """A ping a second from inside the node: its network can fail while the node itself answers."""
    try:
        cmd = ["docker", "exec", NODE, "sh", "-c", "ping -c 20 -i 1 -W 1 -q 1.1.1.1; true"]
        sent, lost = parse_ping(run(cmd, 27))
        return {"ok": lost == 0, "sent": sent, "lost": lost}
    except Exception as e:
        return {"ok": False, "err": brief(e)}


class Cluster:
    """Read-only access with the telemetry-reader's kubeconfig. Never falls back to Matt's own."""

    def __init__(self, kubeconfig, api):
        self.kubeconfig, self.api = kubeconfig, api

    def raw(self, path):
        if not self.kubeconfig.exists():
            raise NotConfigured
        server = [f"--server=https://127.0.0.1:{self.api.port}"] if self.api.port else []
        cmd = ["kubectl", f"--kubeconfig={self.kubeconfig}", *server, "--request-timeout=8s"]
        return run([*cmd, "get", "--raw", path], 10)

    def pods(self):
        return [p for ns in NAMESPACES
                for p in parse_pods(json.loads(self.raw(f"/api/v1/namespaces/{ns}/pods")))]

    def events(self):
        return [
            {"uid": e["metadata"]["uid"], "count": e.get("count") or 1, "ns": ns,
             "last": e.get("lastTimestamp") or e.get("eventTime"), "reason": e.get("reason"),
             "object": e["involvedObject"].get("name"), "message": (e.get("message") or "")[:300]}
            for ns in NAMESPACES
            for e in json.loads(self.raw(f"/api/v1/namespaces/{ns}/events")).get("items", [])
        ]

    def store(self, store, query):
        svc, path = {"vm": ("victoria-metrics:8428", "api/v1/query"),
                     "vl": ("victoria-logs:9428", "select/logsql/query")}[store]
        query = urlencode({"query": query})
        return self.raw(f"/api/v1/namespaces/telemetry/services/{svc}/proxy/{path}?{query}")

    def rules(self):
        """Every rule's rows, or the error: missing data must never read as fine."""
        out = []
        for kind, why, store, query in RULES:
            try:
                out.append((kind, why, store, store_rows(store, self.store(store, query)), None))
            except NotConfigured:
                raise
            except Exception as e:
                out.append((kind, why, store, [], brief(e)))
        return out


class Store:
    """JSON lines that rotate by size, a file for each incident, the state and the heartbeat."""

    def __init__(self, root):
        self.root, self.incidents = root, root / "incidents"
        self.incidents.mkdir(parents=True, exist_ok=True)

    def line(self, name, wall, **fields):
        path = self.root / f"{name}.jsonl"
        try:
            if path.exists() and path.stat().st_size > MAX_BYTES:
                files = [path, *(self.root / f"{name}.{i}.jsonl" for i in range(1, KEEP + 1))]
                for new, old in reversed(list(zip(files[1:], files[:-1], strict=True))):
                    if old.exists():
                        os.replace(old, new)
            with path.open("a", encoding="utf-8") as f:
                f.write(json.dumps({"at": iso(wall), **fields}, separators=(",", ":")) + "\n")
        except OSError as e:
            print(f"cannot write {path}: {e}", file=sys.stderr, flush=True)

    def write(self, path, text):
        """Whole or not at all, for whoever is reading it."""
        tmp = path.with_name(path.name + ".tmp")
        try:
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            print(f"cannot write {path}: {e}", file=sys.stderr, flush=True)

    def incident(self, rec):
        shown = {k: v for k, v in rec.items() if not k.endswith("_t")}
        self.write(self.incidents / f"{rec['id']}.json", json.dumps(shown, indent=1))
        for old in sorted(self.incidents.glob("*.json"))[:-KEEP_INCIDENTS]:
            old.unlink(missing_ok=True)

    def last_stamp(self):
        """When the newest incident was opened, in case the state is lost: ids must not go back."""
        names = sorted(p.name[:15] for p in self.incidents.glob("*.json"))
        return int(datetime.strptime(names[-1] + "Z", "%Y%m%d-%H%M%S%z").timestamp()) if names else 0

    def load(self):
        path = self.root / "state.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except ValueError:
            os.replace(path, path.with_suffix(".bad"))
            return None


class Watcher:
    def __init__(self, store, detector, clock, saved=None, boot_id=None):
        self.store, self.d, self.clock, self.boot_id = store, detector, clock, boot_id
        self.pods = (saved or {}).get("pods", {})
        self.events = (saved or {}).get("events", {})
        self.checks = {}
        self.port = None
        self.wake_pods = lambda: None
        away = {}
        if saved:
            # The one trace of WSL or Windows having been down: how long nobody was watching.
            lost = clock.wall - saved["wall"]
            same = saved.get("boot_id") == boot_id
            away = {"away_s": round(lost), "last_seen": iso(saved["wall"]),
                    "why": "watcher restarted" if same else "WSL restarted"}
            detector.gap(clock.t, min(lost, PAUSE - 1) if same else lost)
        store.line("host", clock.wall, ev="start", **away)

    def gap(self, gap):
        t, wall = self.clock.t, self.clock.wall
        self.store.line("host", wall, ev="gap", **gap)
        self.d.gap(t, gap["lost_s"])
        if LATE < gap["lost_s"] < PAUSE:
            self.d.mark(t, wall, "stall:wsl", "gap")

    def round(self, probes, void=False):
        """`void`: WSL itself stalled during this round, so its failures say nothing about the site."""
        wall = self.clock.wall
        self.store.line("probes", wall, **probes, **({"void": True} if void else {}))
        did = [] if void else self.d.round(self.clock.t, wall, probes)
        if "opened" in did:
            self.wake_pods()  # to learn at once whether something is being deployed
        self.save()  # first, so that a restart here can't tell the same thing twice
        for _, rec in sorted(self.d.changed.items()):  # in the order of their ids, see wait_incident.py
            self.store.incident(rec)
        self.d.changed.clear()
        self.store.write(self.store.root / "heartbeat", iso(wall) + "\n")
        out = self.d.s["outage"]
        if did:
            self.store.line("host", wall, ev="outage", id=out["id"], did=did)
        if "opened" in did:
            notify_matt(out)
        if "review" in did:
            start_review(out, self.store.root)

    def save(self):
        state = {**self.d.saved(), "t": self.clock.t, "wall": self.clock.wall, "boot_id": self.boot_id,
                 "port": self.port, "checks": self.checks, "pods": self.pods, "events": self.events}
        self.store.write(self.store.root / "state.json", json.dumps(state))

    def status(self, check, text):
        if self.checks.get(check) != text:
            self.checks[check] = text
            self.store.line("host", self.clock.wall, ev="check", check=check, status=text)

    def job(self, name, result):
        """A slower check finished: `result` is its answer, or the exception that ended it."""
        t, wall = self.clock.t, self.clock.wall
        if isinstance(result, Exception):
            self.status(name, "not configured" if isinstance(result, NotConfigured) else brief(result))
            return
        self.status(name, "ok")
        if name == "node":
            self.store.line("node", wall, ev="node", **result)
            if not result["ok"] or result["ms"] > SLOW_MS:
                self.d.mark(t, wall, "stall:node", "node_slow" if result["ok"] else "node_failed")
        elif name == "ping":
            self.store.line("node", wall, ev="ping", **result)
            if not result["ok"] and (self.d.net_bad_t is None or t - self.d.net_bad_t > 40):
                self.d.mark(t, wall, "stall:node", "node_ping_lost")
        elif name == "pods":
            self._pods(t, wall, result)
        elif name == "events":
            for e in result:
                if self.events.get(e["uid"]) != e["count"]:
                    self.store.line("events", wall, **{k: v for k, v in e.items() if k != "uid"})
            self.events = {e["uid"]: e["count"] for e in result}
        elif name == "rules":
            self._rules(t, wall, result)

    def _pods(self, t, wall, pods):
        self.d.rollouts(pods)
        out = self.d.s["outage"]
        if out and out["open"]:
            self.d.during_deploy()
        for p in pods:
            old = self.pods.get(p["pod"])
            if old != p:
                self.store.line("pods", wall, **p)
            if old and p["restarts"] > old["restarts"] and p["app"] == "mtgtracker":
                self.d.note(t, wall, "tracker", {p["last_exit"] or "restart": 1})
        for name in self.pods.keys() - {p["pod"] for p in pods}:
            self.store.line("pods", wall, pod=name, phase="gone")
        self.pods = {p["pod"]: p for p in pods}

    def _rules(self, t, wall, answers):
        playing = {n: quantity(p["mem_limit"]) if p["mem_limit"] else None
                   for n, p in self.pods.items() if p["table"] == "playing"}
        errors = {}
        for kind, why, store, rows, err in answers:
            if err:
                errors[store] = f"{why}: {err}"
            for what in bad_now(kind, why, rows, playing):
                self.d.note(t, wall, what, {why: 1})
        for store in ("vm", "vl"):
            self.status(store, errors.get(store, "ok"))


class Job(threading.Thread):
    """Repeats a slow check in its own thread, so that a hung one never delays the probes."""

    def __init__(self, name, every, fn, results):
        super().__init__(daemon=True)
        self.job, self.every, self.fn, self.results = name, every, fn, results
        self.wake = threading.Event()

    def run(self):
        while True:
            start = time.monotonic()
            try:
                result = self.fn()
            except Exception as e:
                result = e
            self.results.put((self.job, result))
            self.wake.wait(max(1, self.every - (time.monotonic() - start)))
            self.wake.clear()


def lock(root):
    """One watcher for each state folder."""
    import fcntl  # not on Windows, where the tests run

    f = (root / "lock").open("w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        sys.exit(f"another watcher is using {root}")
    return f


def state_dir():
    return Path.home() / ".local/state/mtg-watch"


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--state-dir", type=Path, default=state_dir())
    ap.add_argument("--seconds", type=float, help="stop after this long (for tests)")
    ap.add_argument("--router-path", help="probe another path, e.g. /healthz, to see an outage (for tests)")
    args = ap.parse_args()

    store = Store(args.state_dir)
    held = lock(args.state_dir)
    saved = store.load()
    clock = Clock()
    uptime = float(Path("/proc/uptime").read_text().split()[0])
    detector = Detector(clock.t, clock.wall, saved, clock.t + max(0, BOOT_GRACE - uptime), store.last_stamp())
    boot_id = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    watcher = Watcher(store, detector, clock, saved, boot_id)

    api = Api((saved or {}).get("port"))
    cluster = Cluster(args.state_dir / "kubeconfig", api)
    site = dict(SITE)
    if args.router_path:
        site["router"] = (args.router_path, *SITE["router"][1:])
    probes = Probes({
        **{n: lambda out, a=a: probe_site(out, *a) for n, a in site.items()},
        "net": probe_net, "udp": probe_udp, "api": api.probe,
    })
    results = queue.Queue()
    jobs = {name: Job(name, every, fn, results) for name, every, fn in (
        ("node", 30, check_node), ("ping", 30, check_ping), ("pods", 60, cluster.pods),
        ("events", 300, cluster.events), ("rules", 60, cluster.rules),
    )}
    for j in jobs.values():
        j.start()
    watcher.wake_pods = jobs["pods"].wake.set
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"watching {HOST}, writing to {args.state_dir}", flush=True)

    begin = due = time.monotonic()
    clock.step(0)
    while not args.seconds or time.monotonic() - begin < args.seconds:
        found = probes.round()
        gap = clock.step(DEADLINE)
        if gap:
            watcher.gap(gap)
        while not results.empty():
            watcher.job(*results.get())
        watcher.port = api.port
        watcher.round(found, void=bool(gap and gap["lost_s"] > LATE))
        due = max(due + TICK, time.monotonic())
        while (left := due - time.monotonic()) > 0:
            nap = min(1, left)
            time.sleep(nap)
            gap = clock.step(nap)
            if gap:
                watcher.gap(gap)
    held.close()


if __name__ == "__main__":
    main()
