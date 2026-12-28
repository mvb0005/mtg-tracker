#!/usr/bin/env python3
"""Reviews a period of the live site: collects the numbers into a bundle folder, then writes a report.

  review.py                        the last 24 hours
  review.py --incident ID          one incident of the watcher's, 15 minutes before to 10 after
  review.py --since T --until T    any period (ISO 8601; UTC unless it says otherwise)

With --claude, headless Claude Code reads the bundle and its text goes into the report. It can only read, and
only that folder; this script writes the report. The report with the numbers alone is written first, so a
Claude that fails, hangs or isn't signed in costs only its own text. README.md has the rest.

Reads the watcher's files and asks the two stores as the read-only account. Writes only to <out>/bundles and
<out>/reports. Standard library only. Prints the report's path.
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from urllib.parse import urlencode

from watch import KEEP, NAMESPACES, Api, Cluster, brief, iso, quantity, state_dir

DAY = 24 * 3600
BEFORE, AFTER = 15 * 60, 10 * 60  # around an incident
KEEP_BUNDLES, KEEP_REPORTS = 30, 90  # days: as long as the stores keep logs and metrics
ROWS = 200  # from one query
# Bytes. Together they are the bundle's own cap, 200 KB.
CAPS = {
    "README.txt": 6_000,
    "summary.json": 16_000,
    "incidents.json": 14_000,
    "tunnel.json": 14_000,
    "probes.json": 12_000,
    "node.json": 10_000,
    "pods.json": 16_000,
    "tables.json": 24_000,
    "tracker.json": 14_000,
    "router.json": 8_000,
    "deploys.json": 6_000,
    "minutes.csv": 20_000,
    "logs.txt": 22_000,
    "raw.txt": 18_000,
}
MODEL, BUDGET_USD, CLAUDE_TIMEOUT = "opus", 2, 15 * 60
NAME = re.compile(r"(\d{8})-(?:\d{4}-(?:daily|period)|\d{6}-[\w.-]+)")  # what rotation may delete
INCIDENT = re.compile(r"\d{8}-\d{6}-[\w.-]+")


def epoch(text):
    t = datetime.fromisoformat(text)
    return (t if t.tzinfo else t.replace(tzinfo=UTC)).timestamp()


def num(v):
    """A store's value: every one is a string, and one that isn't there is "" or NaN."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return None if v != v else int(v) if v == int(v) else round(v, 3)


def pct(part, whole):
    return round(100 * part / whole, 1) if whole else None


def many(n, thing):
    return f"{n} {thing}" + ("" if n == 1 else "s")


def quantile(values, q):
    values = sorted(values)
    return values[min(len(values) - 1, int(q * len(values)))] if values else None


# ---- What may leave: no credentials, and no more than the caps ------------------------------------------

# Also run inside the log store, before it folds digits, which would hide a ticket from the first one. So only
# what both Python and Go's RE2 understand. A match id has 16 digits and stays.
SECRETS = [
    (r"[0-9a-fA-F]{32,}", "<hex>"),
    (r"eyJ[A-Za-z0-9_=-]+(\.[A-Za-z0-9_=-]+)*", "<jwt>"),
    (r"(?i)\b(bearer|basic) +[A-Za-z0-9._~+/=-]{8,}", "<credential>"),
    (
        r"(?i)\b(set-cookie|cookie|authorization|cf-access-[a-z-]+|x-control-secret)[\"']?[:=] *[^\n]+",
        "<credential>",
    ),
    (
        r"(?i)[a-z0-9_-]*(ticket|token|secret|password|passwd|api_?key|cf_authorization)[\"']?[:=] "
        r"*[\"']?[^ \"'&,;}\n]+",
        "<credential>",
    ),
    (r"sk-ant-[A-Za-z0-9_-]+", "<credential>"),
    (r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", "<email>"),
    (r"(?i)(/|%2F)play(/|%2F)lobby(/|%2F)[A-Za-z0-9_-]+", "/play/lobby/<code>"),  # its invite
    (r"(https?://[^ ?\"']+|/[A-Za-z0-9._~/%-]*)\?[^ \"'\n]+", "<url with a query>"),
]
_SECRETS = [(re.compile(p), to) for p, to in SECRETS]
LOBBY = r"(?:/|%2[Ff])play(?:/|%2[Ff])lobby(?:/|%2[Ff])(?P<lobby>[A-Za-z0-9_-]+)"
_LOBBY = re.compile(LOBBY)


def lobby_name(code, lobbies):
    """lobby-1, lobby-2...: which lobby, for one bundle's reader, without its code."""
    return f"<lobby-{lobbies.setdefault(code, len(lobbies) + 1)}>"


def scrub(value, lobbies=None):
    """`lobbies` numbers the codes it meets, {code: number}; without it they all read <code>."""
    if isinstance(value, str):
        if lobbies is not None:
            value = _LOBBY.sub(lambda m: "/play/lobby/" + lobby_name(m["lobby"], lobbies), value)
        for pattern, to in _SECRETS:
            value = pattern.sub(to, value)
        return value
    if isinstance(value, dict):
        return {scrub(k, lobbies): scrub(v, lobbies) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [scrub(v, lobbies) for v in value]
    return value


def dump(data):
    """JSON with one line for each row of a list, so that a cut and a search both work by rows."""
    parts = []
    for k, v in data.items():
        if isinstance(v, list) and v:
            text = "[\n  " + ",\n  ".join(json.dumps(x, ensure_ascii=False) for x in v) + "\n ]"
        else:
            text = json.dumps(v, ensure_ascii=False)
        parts.append(f" {json.dumps(k)}: {text}")
    return "{\n" + ",\n".join(parts) + "\n}\n"


class Bundle:
    """The folder. Everything written goes through here: scrubbed first, then cut to its file's cap."""

    def __init__(self, folder, lobbies):
        self.folder, self.lobbies, self.cuts = folder, lobbies, []

    def _write(self, name, text):
        (self.folder / name).write_text(text, encoding="utf-8", newline="\n")

    def json(self, name, data):
        """`data`'s lists hold the most important rows first: a cut takes the last ones of the longest."""
        data, cut = scrub(data, self.lobbies), {}
        while len(dump(data).encode()) > CAPS[name] - 300:
            lists = [k for k, v in data.items() if isinstance(v, list) and v]
            if not lists:
                data = {"about": "too large to include"}
                cut = {"everything": 1}
                break
            k = max(lists, key=lambda k: len(json.dumps(data[k])))
            drop = max(1, len(data[k]) // 10)
            data[k] = data[k][:-drop]
            cut[k] = cut.get(k, 0) + drop
        if cut:
            said = ", ".join(f"{n} rows of {k}" for k, n in cut.items())
            data["cut"] = f"left out to stay small: {said}"
            self.cuts.append(f"{name}: {said}")
        self._write(name, dump(data))

    def text(self, name, lines):
        lines, out, size = [scrub(x, self.lobbies) for x in lines], [], 0
        for line in lines:
            line = line if len(line) <= 600 else line[:600] + " [cut]"
            size += len(line.encode()) + 1
            if size > CAPS[name] - 100:
                left = len(lines) - len(out)
                out.append(f"[cut: {left} more lines]")
                self.cuts.append(f"{name}: {left} lines")
                break
            out.append(line)
        self._write(name, "\n".join(out) + "\n")


# ---- The stores -----------------------------------------------------------------------------------------


STORES = {
    "metrics": "victoria-metrics:8428/proxy/api/v1/",
    "logs": "victoria-logs:9428/proxy/select/logsql/",
}


class Stores:
    """Bounded questions about one period. None means the answer is missing, which is never "nothing"."""

    def __init__(self, raw, start, end):
        self.raw, self.start, self.end = raw, start, end
        self.failed, self.down, self.cuts = [], {}, []

    def _get(self, store, path, **params):
        return self.raw(
            f"/api/v1/namespaces/telemetry/services/{STORES[store]}{path}?{urlencode(params)}"
        )

    def up(self, store):
        """None if it answers, else why not."""
        try:
            if store == "metrics":
                json.loads(self._get(store, "query", query="vector(1)"))["data"]["result"][0]
            else:
                json.loads(self._get(store, "query", query="_time:1h | count() n"))
        except Exception as e:
            return brief(e)

    def _ask(self, store, name, path, parse, **params):
        if store in self.down:
            self.failed.append({"query": name, "store": store, "why": "not asked: the store is down"})
            return None
        try:
            return parse(self._get(store, path, **params))
        except Exception as e:
            self.failed.append({"query": name, "store": store, "why": brief(e)})
            why = self.up(store)
            if why:
                self.down[store] = why
            return None

    def metrics(self, name, query):
        """[{label: ..., "v": number}] at the end of the period; $R in the query is its length."""

        def parse(body):
            return [{**r["metric"], "v": num(r["value"][1])} for r in json.loads(body)["data"]["result"]]

        query = query.replace("$R", f"{int(self.end - self.start)}s")
        return self._ask("metrics", name, "query", parse, query=query, time=int(self.end))

    def by_pod(self, name, query):
        rows = self.metrics(name, query)
        return None if rows is None else {r.get("pod"): r["v"] for r in rows}

    def logs(self, name, query, limit=ROWS, since=None):
        """One dict of strings for each row. The query sorts; a limit that bites is noted."""

        def parse(body):
            rows = [json.loads(x) for x in body.splitlines() if x.strip()]
            if len(rows) > limit:
                self.cuts.append(f"query {name}: more than {limit} rows")
            return rows[:limit]

        a, b = (datetime.fromtimestamp(t, UTC).isoformat() for t in (since or self.start, self.end))
        a, b = a.replace("+00:00", "Z"), b.replace("+00:00", "Z")
        return self._ask("logs", name, "query", parse, query=f"_time:[{a},{b}) {query} | limit {limit + 1}")


POD = "kubernetes.pod_name"
NS_VL = '{kubernetes.pod_namespace=~"' + "|".join(NAMESPACES) + '"}'
NS_VM = 'namespace=~"' + "|".join(NAMESPACES) + '"'
TABLES = '{kubernetes.pod_name=~"forge-table-.*"}'
TRACKER = '{kubernetes.pod_name=~"mtgtracker-.*"}'
ROUTER = '{kubernetes.pod_name=~"forge-router-.*"}'
CLOUDFLARED = '{kubernetes.pod_name=~"cloudflared-.*"}'
THROTTLED = (
    f"sum by (pod) (increase(container_cpu_cfs_throttled_periods_total{{{NS_VM}}}[3m]))"
    f" / sum by (pod) (increase(container_cpu_cfs_periods_total{{{NS_VM}}}[3m]))"
)


# ---- The tunnel, from cloudflared's log -----------------------------------------------------------------

LOST = re.compile(r"failed to serve tunnel connection|Serve tunnel error|Connection terminated")
CONN = re.compile(r"connIndex=(\d+)")
TUNNEL_LINES = (
    '("Registered tunnel connection" or "failed to serve tunnel connection" or "Serve tunnel error"'
    ' or "Connection terminated" or "Starting tunnel" or "Initiating graceful shutdown")'
)


def tunnel(lines, before, start, end):
    """Follows each edge connection through cloudflared's lines: [(t, pod, msg)], oldest first. `before` is
    the last state line of each from before the period: {(pod, conn): msg}.

    A line about a connection that is already down is a failed retry, not another loss: "Connection
    terminated" is printed for both, so counting that line is wrong in both directions."""
    up = {k for k, msg in before.items() if not LOST.search(msg)}
    known, losses, zero = bool(before), [], []
    if (
        not before
    ):  # the store has nothing older: every connection was up unless its first line says otherwise
        first = {}
        for _, pod, msg in lines:
            if m := CONN.search(msg):
                first.setdefault((pod, m[1]), msg)
        up = {k for k, msg in first.items() if LOST.search(msg)}
        known = bool(up)
    none_since = start if known and not up else None
    for t, pod, msg in lines:
        m = CONN.search(msg)
        if m is None:
            up = {k for k in up if k[0] != pod}  # this cloudflared starts or stops
        elif LOST.search(msg):
            if (pod, m[1]) in up:
                up.discard((pod, m[1]))
                error = re.search(r'error="([^"]*)"', msg)
                losses.append({"t": t, "conn": m[1], "error": error[1] if error else ""})
        else:
            up.add((pod, m[1]))
        if up and none_since is not None:
            zero.append((none_since, t))
            none_since = None
        elif not up and none_since is None:
            none_since = t
    if none_since is not None and lines:
        zero.append((none_since, end))

    drops = []  # losses within a minute of each other are one
    for x in losses:
        if not drops or x["t"] - drops[-1]["last"] > 60:
            drops.append({"t": x["t"], "last": x["t"], "lost": 0, "errors": Counter()})
        drops[-1]["last"] = x["t"]
        drops[-1]["lost"] += 1
        drops[-1]["errors"][x["error"]] += 1
    return losses, zero, drops


def tunnel_file(c):
    fields = f" | fields _time, _msg, {POD}"
    rows = c.stores.logs("tunnel lines", f"{CLOUDFLARED} {TUNNEL_LINES}{fields} | sort by (_time)", 5000)
    old = c.stores.logs(
        "tunnel before the period",
        f'{CLOUDFLARED} {TUNNEL_LINES} _time:<{iso(c.start)} | extract_regexp "connIndex=(?P<conn>[0-9]+)"'
        f" | stats by ({POD}, conn) row_max(_time, _time, _msg) last",
        since=c.start - 30 * DAY,
    )
    low = c.stores.metrics(
        "lowest connections", "min by (pod) (min_over_time(cloudflared_tunnel_ha_connections[$R]))"
    )
    if rows is None:
        c.drops = None
        return {"about": "NO ANSWER: cloudflared's log could not be read, so nothing is known here"}
    before = {}
    latest = max(
        (r[POD] for r in old or []),
        default=None,
        key=lambda p: max(json.loads(r["last"])["_time"] for r in old if r[POD] == p),
    )
    for r in old or []:
        if r.get("conn") and r[POD] == latest:  # an older pod's connections went with it
            before[r[POD], r["conn"]] = json.loads(r["last"])["_msg"]
    losses, zero, drops = tunnel(
        [(epoch(r["_time"]), r[POD], r["_msg"]) for r in rows], before, c.start, c.end
    )
    c.drops, c.losses, c.zero = drops, losses, zero
    seconds = sum(b - a for a, b in zero)
    c.numbers.update(
        tunnel_losses=len(losses),
        tunnel_drops=len(drops),
        tunnel_zero_windows=len(zero),
        tunnel_zero_s=round(seconds),
    )
    dark = [b - a for a, b in zero if b - a >= 20]  # what the watcher's two probes in a row are sure to catch
    if dark:
        c.find(
            2,
            f"the tunnel had no connection for {sum(dark):.0f} s in {many(len(dark), 'window')} of 20 s or "
            "more, so nobody could reach the site",
            "tunnel.json",
        )
    if losses:
        longest = max((b - a for a, b in zero), default=0)
        c.find(
            1,
            f"the tunnel lost {many(len(losses), 'connection')} in {many(len(drops), 'drop')}; none was left "
            f"for {seconds:.0f} s in all, {longest:.0f} s at the longest",
            "tunnel.json",
        )
    return {
        "about": "Losses of cloudflared's 4 edge connections, rebuilt from its log. A player's socket "
                 "dies with its "
        "connection even when others are up; with none up nobody reaches the site. cloudflared notices a "
        "dead connection only after 5 s or so of silence, so the real dark time starts a little earlier.",
        "losses": len(losses),
        "seconds_with_no_connection": round(seconds),
        "state_before_the_period": "known" if before else "assumed up: no older lines",
        "lowest_connections_scraped": {r.get("pod"): r["v"] for r in low} if low else None,
        "drops": [
            {
                "first_loss": iso(d["t"]),
                "last_loss": iso(d["last"]),
                "connections_lost": d["lost"],
                "seconds_with_none": round(
                    sum(b - a for a, b in zero if d["t"] - 1 <= a <= d["last"] + 60), 1
                ),
                "errors": dict(d["errors"]),
            }
            for d in sorted(drops, key=lambda d: -d["lost"])
        ],
        "windows_with_none": [
            {"from": iso(a), "to": iso(b), "seconds": round(b - a, 1)}
            for a, b in sorted(zero, key=lambda z: z[0] - z[1])
        ],
    }


# ---- The watcher's files --------------------------------------------------------------------------------


def records(root, name, start, end):
    """The lines of <name>.jsonl, rotated ones too, within the period, each with its time as `t`."""
    a, b, out = iso(start), iso(end), []
    for path in [*(root / f"{name}.{i}.jsonl" for i in range(KEEP, 0, -1)), root / f"{name}.jsonl"]:
        try:
            with path.open(encoding="utf-8") as f:
                for line in f:
                    if line[:7] == '{"at":"' and a <= line[7:27] < b:
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue  # cut off by a crash
                        out.append({**rec, "t": epoch(rec["at"])})
        except FileNotFoundError:
            continue
    return out


def failures(recs, bad):
    """Rounds in a row for which `bad` holds. One ends at the next good round, or where the records stop."""
    out, run, last = [], None, None
    for r in recs:
        if last is not None and r["t"] - last > 60 and run:
            out.append(run)
            run = None
        if bad(r):
            run = run or {"from": r["t"], "rounds": 0, "recs": []}
            run["rounds"] += 1
            run["recs"].append(r)
            run["to"] = r["t"] + 10
        elif run:
            run["to"] = r["t"]
            out.append(run)
            run = None
        last = r["t"]
    return [*out, run] if run else out


def probes_file(c):
    recs = c.probes = records(c.root, "probes", c.start, c.end)
    good = [r for r in recs if not r.get("void")]
    c.cover(
        "probes",
        len({int(r["t"] // 60) for r in recs}),
        recs[0]["t"] if recs else None,
        recs[-1]["t"] if recs else None,
    )
    if not good:
        c.find(
            1,
            "the watcher recorded no probes, so nobody knows whether players could reach the site",
            "probes.json",
        )
        return {"about": "NO DATA: the watcher recorded nothing in this period"}
    each = {}
    for n in ("router", "tracker", "net", "udp", "api"):
        rs = [r[n] for r in good if n in r]
        ms = [r["ms"] for r in rs if r["ok"]]
        each[n] = {
            "rounds": len(rs),
            "failed": sum(not r["ok"] for r in rs),
            "p50_ms": quantile(ms, 0.5),
            "p95_ms": quantile(ms, 0.95),
            "max_ms": max(ms, default=None),
        }
    site = failures(good, lambda r: not (r["router"]["ok"] and r["tracker"]["ok"]))
    down = [x for x in site if x["rounds"] >= 2]
    seconds = sum(x["to"] - x["from"] for x in down)
    c.numbers.update(
        site_down_s=round(seconds),
        site_down_periods=len(down),
        router_p95_ms=each["router"]["p95_ms"],
        tracker_probe_p95_ms=each["tracker"]["p95_ms"],
        probe_failures=each["router"]["failed"] + each["tracker"]["failed"],
    )
    if down:
        c.find(
            2,
            f"players could not reach the site for about {seconds:.0f} s in {many(len(down), 'period')}",
            "probes.json",
        )
    api = [x for x in failures(good, lambda r: not r["api"]["ok"]) if x["rounds"] >= 2]
    if api:
        c.find(1, f"the node's apiserver did not answer in {many(len(api), 'period')}", "probes.json")

    def told(x):
        why = Counter(
            f"{n}: {r[n].get('err') or 'failed'}"
            for r in x["recs"]
            for n in ("router", "tracker", "net", "udp", "api")
            if not r[n]["ok"]
        )
        return {"from": iso(x["from"]), "to": iso(x["to"]), "rounds": x["rounds"], "failed": dict(why)}

    return {
        "about": "GETs from WSL through Cloudflare every 10 s (router: /play/table/, tracker: /discord), "
                 "TCP and UDP to "
        "1.1.1.1 (net, udp) and the node's apiserver (api). 2 failures in a row of router or tracker is an "
        "outage. One lost udp packet means little.",
        "probes": each,
        "rounds_voided_by_a_stall_of_wsl": len(recs) - len(good),
        "site_failures": [told(x) for x in sorted(site, key=lambda x: -x["rounds"])],
        "other_failures": [
            told(x)
            for x in sorted(
                failures(good, lambda r: not (r["net"]["ok"] and r["udp"]["ok"] and r["api"]["ok"])),
                key=lambda x: -x["rounds"],
            )
        ],
    }


def rise(recs, key):
    """How much a counter grew over the records, also when the node restarted and it began again."""
    total, last = 0, None
    for r in recs:
        v = r.get(key)
        if v is None:
            continue
        if last is not None:
            total += v - last if v >= last else v
        last = v
    return None if last is None else total


def node_file(c):
    recs = c.node = records(c.root, "node", c.start, c.end)
    checks = [r for r in recs if r["ev"] == "node"]
    good = [r for r in checks if r["ok"]]
    pings = [r for r in recs if r["ev"] == "ping" and "sent" in r]
    unfinished = [r for r in recs if r["ev"] == "ping" and "sent" not in r]
    host = c.host = [r for r in records(c.root, "host", c.start, c.end) if r["ev"] in ("gap", "start")]
    c.cover(
        "node checks",
        len({int(r["t"] // 60) for r in checks}),
        checks[0]["t"] if checks else None,
        checks[-1]["t"] if checks else None,
    )
    scraped = c.stores.metrics(
        "scrape gaps", 'count_over_time((count_over_time(up{job="cadvisor"}[1m]) < 3)[$R:1m])'
    )
    out = {
        "about": "The minikube node, every 30 s from WSL. Stall seconds are time in which every task "
                 "waited (PSI "
        "'full'). Most of its memory is file cache, which it gives back: a full node is normal, stall time "
        "for memory is not. oom_kills counts every process on the node, dev pods too."
    }
    away = [r for r in host if r["ev"] == "start" and r.get("away_s", 0) > 30]
    out["watcher_or_wsl_away"] = [
        {"until": iso(r["t"]), "seconds": r["away_s"], "why": r["why"]} for r in away
    ]
    out["clock_gaps"] = [
        {"at": iso(r["t"]), "lost_s": r["lost_s"], "late_s": r["late_s"], "jump_s": r["jump_s"]}
        for r in sorted((r for r in host if r["ev"] == "gap"), key=lambda r: -r["lost_s"])
    ]
    out["minutes_with_missed_scrapes"] = sum(r["v"] for r in scraped) if scraped is not None else None
    if away:
        c.find(
            1, f"nobody was watching for {sum(r['away_s'] for r in away)} s ({away[0]['why']})", "node.json"
        )
    if not checks:
        return {**out, "checks": "NO DATA: the node was not checked in this period"}
    slow = [r for r in good if r["ms"] > 2000]
    bad = [r for r in checks if not r["ok"]]
    sent, lost = sum(r["sent"] for r in pings), sum(r["lost"] for r in pings)
    stall = {
        k: round(v / 1e6, 1) for k in ("cpu", "memory", "io") if (v := rise(good, f"{k}_full_us")) is not None
    }
    kills = rise(good, "oom_kill")
    c.numbers.update(
        node_checks_failed=len(bad),
        node_checks_slow=len(slow),
        pings_lost_pct=pct(lost, sent),
        node_oom_kills=kills,
        io_stall_s=stall.get("io"),
        memory_stall_s=stall.get("memory"),
    )
    if len(bad) + len(slow) >= 2:  # one alone is a hiccup, as for the watcher
        c.find(1, f"{len(bad)} checks of the node failed and {len(slow)} took over 2 s", "node.json")
    if kills:
        c.find(1, f"the node killed {kills} processes for memory", "node.json")
    out.update(
        {
            "checks": {
                "count": len(checks),
                "failed": len(bad),
                "over_2_s": len(slow),
                "p95_ms": quantile([r["ms"] for r in good], 0.95),
            },
            "pings_from_the_node": {"sent": sent, "lost": lost, "runs_that_never_finished": len(unfinished)},
            "stalled_seconds": stall,
            "oom_kills": kills,
            "times_at_the_memory_cap": rise(good, "max"),
            "memory_mb": {
                "cap": good[-1]["mem_cap"] >> 20,
                "highest": max(r["mem"] for r in good) >> 20,
                "highest_without_file_cache": max(r["mem"] - r["file"] for r in good) >> 20,
            }
            if good
            else None,
            "load": {"node_max": max((r["load"] for r in good), default=None)},
            "wsl_free_memory_mb_lowest": min(
                (r["wsl"]["mem_free_mb"] for r in checks if "mem_free_mb" in r.get("wsl", {})), default=None
            ),
            "bad_checks": [
                {"at": r["at"], "ms": r["ms"], "error": r.get("err", "slow")} for r in [*bad, *slow]
            ],
            "lost_pings": [
                *({"at": r["at"], "error": r["err"]} for r in unfinished),
                *({"at": r["at"], "lost": r["lost"], "of": r["sent"]} for r in pings if r["lost"]),
            ],
        }
    )
    return out


def pod_history(c):
    """What the watcher saw of the pods, from its start: it writes a pod only when something changed."""
    return records(c.root, "pods", 0, c.end)


def pods_file(c):
    ask = c.stores.by_pod
    memory = ask(
        "pod memory", f"max by (pod) (max_over_time(container_memory_working_set_bytes{{{NS_VM}}}[$R]))"
    )
    limits = (
        ask("pod limits", f"max by (pod) (max_over_time(container_spec_memory_limit_bytes{{{NS_VM}}}[$R]))")
        or {}
    )
    oom = ask("pod OOM", f"sum by (pod) (increase(container_oom_events_total{{{NS_VM}}}[$R]))") or {}
    cpu = (
        ask(
            "pod CPU",
            f"max_over_time(sum by (pod) (rate(container_cpu_usage_seconds_total{{{NS_VM}}}[1m]))[$R:1m])",
        )
        or {}
    )
    worst = ask("throttled worst", f"max_over_time(({THROTTLED})[$R:1m])") or {}
    minutes = ask("throttled minutes", f"count_over_time((({THROTTLED}) > 0.25)[$R:1m])") or {}
    first = c.stores.metrics("metrics first", 'tfirst_over_time(up{job="cadvisor"}[$R])')
    last = c.stores.metrics("metrics last", 'tlast_over_time(up{job="cadvisor"}[$R])')
    count = c.stores.metrics("metrics count", 'count_over_time(up{job="cadvisor"}[$R])')
    c.cover(
        "metrics",
        round(count[0]["v"] / 4) if count else 0,
        first[0]["v"] if first else None,
        last[0]["v"] if last else None,
    )

    seen, restarts, exits, spare = {}, Counter(), {}, set()
    for r in c.pods:
        old = seen.get(r["pod"])
        if r["phase"] == "gone":
            continue
        if r["table"] == "playing":
            spare.discard(r["pod"])
        elif r["table"] == "spare":
            spare.add(r["pod"])
        # Of a pod's earlier restarts only the last one has a time.
        new = (
            r["restarts"] - old["restarts"]
            if old
            else int(bool(r["restarts"] and r["last_exit_at"] and epoch(r["last_exit_at"]) >= c.start))
        )
        if r["t"] >= c.start and new > 0:
            restarts[r["pod"]] += new
            exits.setdefault(r["pod"], []).append(f"{r['last_exit']} {r['last_exit_at']}")
        seen[r["pod"]] = r
    rows = []
    for pod in {*(memory or {}), *restarts}:
        limit = limits.get(pod) or quantity((seen.get(pod) or {}).get("mem_limit") or "0")
        used = (memory or {}).get(pod)
        rows.append(
            {
                "pod": pod,
                "memory_mb_highest": used and round(used / 2**20),
                "limit_mb": round(limit / 2**20) or None,
                "memory_pct": pct(used, limit) if used else None,
                "cpu_cores_busiest_minute": cpu.get(pod),
                "throttled_pct_worst_3min": round(100 * worst.get(pod, 0), 1),
                "minutes_throttled_over_25pct": minutes.get(pod, 0),
                "restarts": restarts[pod],
                "exits": exits.get(pod, []),
                "oom_events": round(oom.get(pod) or 0),
            }
        )
        if (rows[-1]["memory_pct"] or 0) > 90:
            c.find(1, f"{pod} reached {rows[-1]['memory_pct']}% of its memory limit", "pods.json")
    rows.sort(key=lambda r: (-r["restarts"] - r["oom_events"], -(r["memory_pct"] or 0)))
    c.pod_rows = {r["pod"]: r for r in rows}
    killed = [r["pod"] for r in rows if r["oom_events"] or any("OOMKilled" in x for x in r["exits"])]
    if sum(restarts.values()):
        c.find(1, "restarted: " + ", ".join(f"{p} ({'; '.join(exits[p])})" for p in restarts), "pods.json")
    elif killed:
        c.find(1, f"killed for memory inside {', '.join(killed)}", "pods.json")
    c.numbers.update(
        pod_restarts=sum(restarts.values()) if c.pods else None,
        pods_oom_killed=len(killed) if memory is not None or c.pods else None,
    )

    events = {}
    for e in records(c.root, "events", c.start, c.end):
        if (
            e.get("last")
            and c.start <= epoch(e["last"]) < c.end
            and e["reason"]
            not in (
                "Scheduled",
                "Pulled",
                "Created",
                "Started",
                "SuccessfulCreate",
                "SuccessfulDelete",
                "ScalingReplicaSet",
                "Pulling",
            )
        ):
            events[e["object"], e["reason"], e["message"][:60]] = {
                k: e[k] for k in ("last", "count", "object", "reason", "message")
            }
    return {
        "about": "Each pod of the site: peak working set against its limit (over it, the kernel kills the "
                 "pod), CPU "
        "throttling (a table has a quota; over 25% for minutes makes it slow), restarts. A table that "
        "waits for a game is throttled while it starts, which hurts nobody."
        + ("" if memory is not None else " NO ANSWER from the metrics store: only restarts are known."),
        "waiting_tables": sorted(spare),
        "pods": rows,
        "kubernetes_events": sorted(events.values(), key=lambda e: -e["count"]),
    }


def deploys_file(c):
    """New versions: the first pod with a new pod template, or for tables, which have none, a new image."""
    versions, out = {}, []
    for r in sorted((r for r in c.pods if r["phase"] != "gone"), key=lambda r: r["made"]):
        version = r["hash"] or r["image_id"]
        known = versions.setdefault(r["app"], {})
        if version not in known:
            if r["made"] >= c.start:
                out.append(
                    {
                        "at": iso(r["made"]),
                        "app": r["app"],
                        "image": r["image"],
                        "before": list(known.values())[-1] if known else "not recorded",
                    }
                )
            known[version] = r["image"]
    c.numbers["deploys"] = len(out) if c.pods else None
    c.deploys = out
    return {
        "about": "Rollouts, from the pods the watcher saw. The same image as before means only the "
                 "configuration "
        "changed. A new router cuts every game's socket; a new tracker doesn't.",
        "deploys": out,
    }


def incidents_file(c):
    out = []
    for path in sorted((c.root / "incidents").glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if epoch(rec["start"]) < c.end and epoch(rec["end"] or rec["start"]) >= c.start:
            out.append(
                {
                    k: v
                    for k, v in rec.items()
                    if k not in ("start_wall", "opened_at") and v not in (None, [], {})
                }
            )
    outages = [r for r in out if r["kind"] == "outage"]
    out.sort(key=lambda r: (r["kind"] != "outage", r["start"]))
    c.numbers.update(outages=len(outages), degraded_periods=len(out) - len(outages))
    c.incidents = out
    for r in outages:
        deploy = f", during a deploy of {', '.join(r['deploy'])}" if r.get("deploy") else ""
        c.find(2, f"outage from {r['start']} to {r['end']} ({r['what']}{deploy})", "incidents.json")
    for what, n in Counter(r["what"] for r in out if r["kind"] == "degraded").items():
        c.find(1, f"the watcher recorded {what}" + (f" ({n} periods)" if n > 1 else ""), "incidents.json")
    return {
        "about": "What the watcher recorded. `what` is the layer that failed, judged from the other "
                 "probes of the same "
        "round; `verdicts` counts the failed rounds by layer. A degraded period's `reasons` are counted "
        "once a minute, so they aren't numbers of events.",
        "incidents": out,
    }


# ---- Games ----------------------------------------------------------------------------------------------


def socket_ends(events, drops):
    """Why each game socket closed, as far as the times show. `events`: rows of one table, oldest first."""
    over = [epoch(e["_time"]) for e in events if e["ev"] == "tm.match" and e.get("end")]
    why = Counter()
    for i, e in enumerate(events):
        if e["ev"] != "tm.ws_close":
            continue
        t = epoch(e["_time"])
        if any(d["t"] - 30 <= t <= d["last"] + 30 for d in drops or []):
            why["at a tunnel drop"] += 1
        elif any(t >= x for x in over):
            why["after the game"] += 1
        elif any(
            x["ev"] == "tm.ws_open" and x["seat"] == e["seat"] and epoch(x["_time"]) - t < 120
            for x in events[i + 1 :]
        ):
            why["came back within 2 min, not the tunnel"] += 1
        else:
            why["did not come back"] += 1
    return dict(why)


def tables_file(c):
    logs = c.stores.logs
    by = f"stats by ({POD})"
    minutes = logs(
        "tm.table",
        f'{TABLES} ev:="tm.table" | {by} count() minutes, max(turn) turn, max(cards) cards, '
        "max(sockets) sockets, max(flush_p95_ms) flush_worst, quantile(0.5, flush_p95_ms) flush_typical, "
        "max(flush_max_ms) flush_max, max(state_max_b) state_max, max(heap_mb) heap, "
        f"max(edt_lag_max_ms) lag, sum(dropped) dropped | sort by ({POD})",
    )
    events = logs(
        "matches and sockets",
        f'{TABLES} ev:in("tm.match","tm.ws_open","tm.ws_close","fe.ws_close","fe.ws_open")'
        f" | fields _time, {POD}, ev, seat, start, end, status, open_s, code, hidden, down_s | sort by "
        "(_time)",
        2000,
    )
    felt = logs(
        "fe.min",
        f'{TABLES} ev:="fe.min" | {by} sum(clicks) clicks, '
        "quantile(0.5, click_p50_ms) if (click_p50_ms:*) p50, "  # a minute without a click has neither
        "quantile(0.5, click_p95_ms) if (click_p95_ms:*) p95_typical, "
        "max(click_p95_ms) p95_worst, sum(no_reply) no_reply, "
        f"max(rtt_p95_ms) rtt, sum(long_ms) long | sort by ({POD})",
    )
    slow = logs(
        "fe.slow",
        f'{TABLES} ev:="fe.slow" | stats by ({POD}, type) count() n, max(ms) worst | sort by (n desc)',
    )
    errors = logs(
        "fe.err", f'{TABLES} ev:="fe.err" | stats by ({POD}, name, at, build) count() n | sort by (n desc)'
    )
    loads = logs(
        "fe.load",
        f'{TABLES} ev:="fe.load" | {by} count() n, max(load_ms) load, max(state_ms) state | sort by ({POD})',
    )
    gc = logs(
        "gc",
        f'{TABLES} "Pause" | extract_regexp "(?P<ms>[0-9.]+)ms[^a-z]*$" | stats by ({POD}, _time:1m)'
        f" sum(ms) minute, max(ms) longest | {by} sum(minute) total, max(longest) longest, max(minute) worst"
        f" | sort by ({POD})",
    )
    about = (
        "One row for each game; a table's match id is in its pod's name. The browser and the server send "
        "percentiles for each minute, so 'worst' is the worst minute's and 'typical' the median minute's, "
        "never the "
        "whole game's. Click-to-state includes the time an AI thinks, and another player's change can end "
        "it early. Memory, CPU and GC cover the pod's whole life in the period, its start-up included."
    )
    if minutes is None and events is None:
        c.games = None
        return {
            "about": "NO ANSWER: the log store could not be read, so nothing is known about games. " + about
        }

    def rows_of(rows):
        out = defaultdict(list)
        for r in rows or []:
            out[r[POD]].append(r)
        return out

    minutes_of, events_of, felt_of, slow_of, errors_of, loads_of, gc_of = map(
        rows_of, (minutes, events, felt, slow, errors, loads, gc)
    )
    playing = sorted(
        {*minutes_of, *(p for p, es in events_of.items() if any(e["ev"] == "tm.match" for e in es))}
    )
    out, lost, by_tunnel = [], 0, 0
    for pod in playing:
        m, f, g = ((x[pod] or [{}])[0] for x in (minutes_of, felt_of, gc_of))
        es, load, p = events_of[pod], (loads_of[pod] or [{}])[0], c.pod_rows.get(pod, {})
        match = {
            k: next((e[k] for e in reversed(es) if e["ev"] == "tm.match" and e.get(k)), None)
            for k in ("start", "end", "status")
        }
        why = socket_ends(es, c.drops)
        lost += sum(n for k, n in why.items() if k != "after the game")
        by_tunnel += why.get("at a tunnel drop", 0)
        closes = [e for e in es if e["ev"] == "fe.ws_close"]
        row = {
            "table": pod,
            **match,
            "minutes": num(m.get("minutes")),
            "turns": num(m.get("turn")),
            "cards_most": num(m.get("cards")),
            "server": {
                "flush_p95_ms_worst": num(m.get("flush_worst")),
                "flush_p95_ms_typical": num(m.get("flush_typical")),
                "flush_max_ms": num(m.get("flush_max")),
                "state_max_kb": num(m.get("state_max")) and round(num(m["state_max"]) / 1024),
                "click_thread_lag_max_ms": num(m.get("lag")),
                "heap_mb_most": num(m.get("heap")),
                "memory_pct": p.get("memory_pct"),
                "throttled_pct_worst_3min": p.get("throttled_pct_worst_3min"),
                "gc_total_ms": num(g.get("total")),
                "gc_longest_ms": num(g.get("longest")),
                "gc_pct_worst_minute": pct(num(g.get("worst")) or 0, 60_000),
            },
            "browser": {
                "clicks": num(f.get("clicks")),
                "click_p50_ms_typical": num(f.get("p50")),
                "click_p95_ms_typical": num(f.get("p95_typical")),
                "click_p95_ms_worst": num(f.get("p95_worst")),
                "no_reply": num(f.get("no_reply")),
                "round_trip_p95_ms_worst": num(f.get("rtt")),
                "main_thread_blocked_ms": num(f.get("long")),
                "slow_clicks": {r["type"]: num(r["n"]) for r in slow_of[pod]},
                "slowest_click_ms": max((num(r["worst"]) for r in slow_of[pod]), default=None),
                "page_load_ms_worst": num(load.get("load")),
                "first_state_ms_worst": num(load.get("state")),
                "events_dropped": num(m.get("dropped")),
            },
            "sockets": {
                "opened": sum(e["ev"] == "tm.ws_open" for e in es),
                "closed": sum(e["ev"] == "tm.ws_close" for e in es),
                "closed_why": why,
                "browser_close_codes": dict(Counter(e.get("code", "?") for e in closes)),
                "closed_while_tab_hidden": sum(e.get("hidden") == "true" for e in closes),
                "longest_down_s": max(
                    (num(e.get("down_s")) or 0 for e in es if e["ev"] == "fe.ws_open"), default=None
                ),
            },
            "js_errors": [
                {"name": r["name"], "at": r.get("at"), "build": r.get("build"), "n": num(r["n"])}
                for r in errors_of[pod]
            ],
        }
        flags = [
            text
            for bad, text in (
                ((row["server"]["throttled_pct_worst_3min"] or 0) > 25, "throttled"),
                ((row["server"]["gc_pct_worst_minute"] or 0) > 10, "GC over 10% of a minute"),
                ((row["server"]["memory_pct"] or 0) > 90, "memory over 90%"),
                ((row["browser"]["click_p95_ms_worst"] or 0) > 2000, "a minute with click p95 over 2 s"),
                (row["browser"]["no_reply"], "clicks without a reply"),
                (why.get("at a tunnel drop"), "sockets lost to the tunnel"),
                (why.get("came back within 2 min, not the tunnel"), "sockets lost, not to the tunnel"),
                (row["js_errors"], "JS errors"),
                (match["status"] in ("failed", "crashed"), f"match {match['status']}"),
            )
            if bad
        ]
        row["flags"] = flags
        out.append(row)
        if flags:
            c.find(1, f"game {pod.removeprefix('forge-table-')}: {', '.join(flags)}", "tables.json")
    out.sort(key=lambda r: (-len(r["flags"]), r["start"] or ""))
    c.games = out
    worst = [
        r["browser"]["click_p95_ms_worst"] for r in out if r["browser"]["click_p95_ms_worst"] is not None
    ]
    typical = [
        r["browser"]["click_p95_ms_typical"] for r in out if r["browser"]["click_p95_ms_typical"] is not None
    ]
    c.numbers.update(
        games=len(out),
        game_minutes=sum(r["minutes"] or 0 for r in out),
        clicks=sum(r["browser"]["clicks"] or 0 for r in out),
        click_p95_ms_worst=max(worst, default=None),
        click_p95_ms_typical=median(typical) if typical else None,
        no_reply=sum(r["browser"]["no_reply"] or 0 for r in out),
        sockets_lost=lost,
        sockets_lost_to_tunnel=by_tunnel,
        table_js_errors=sum(x["n"] for r in out for x in r["js_errors"]),
    )
    seen = c.coverage["router log"]["pct"]  # tables print nothing when nobody plays, so they can't tell
    note = {"warning": f"the log store has only {seen}% of the period: earlier games are missing"}
    return {"about": about, **(note if seen < 90 else {}), "games": out}


# ---- The site -------------------------------------------------------------------------------------------


def tracker_file(c):
    logs = c.stores.logs
    routes = logs(
        "tracker routes",
        f'{TRACKER} ev:="tr.min" route:* | stats by (route) sum(n) n, sum(n5xx) n5xx, '
        "sum(gone) gone, sum(slow) slow, max(p95_ms) worst, "
        # a minute in which every client hung up timed nothing
        "quantile(0.5, p95_ms) if (n:>0) typical, max(max_ms) longest"
        " | sort by (n5xx desc, longest desc)",
    )
    process = logs(
        "tracker process",
        f'{TRACKER} ev:="tr.min" -route:* | stats count() minutes, max(loop_lag_max_ms) lag,'
        " max(rss_mb) rss, sum(fe_dropped) dropped, min(_time) first, max(_time) last",
    )
    slow = logs(
        "tracker slow",
        f'{TRACKER} ev:="tr.slow" | fields _time, route, ms, status | sort by (status desc, ms desc)',
        60,
    )
    pages = logs(
        "pages",
        f'{TRACKER} ev:="fe.page" | stats by (route) count() n, quantile(0.5, load_ms) load_p50, '
        "quantile(0.95, load_ms) load_p95, quantile(0.5, first_byte_ms) first_byte_p50 | sort by "
        "(load_p95 desc)",
    )
    errors = logs(
        "page errors", f'{TRACKER} ev:="fe.err" | stats by (page, name, at) count() n | sort by (n desc)'
    )
    if routes is None:
        c.cover("tracker log", 0, None, None)
        return {
            "about": "NO ANSWER: the log store could not be read, so nothing is known about the tracker's "
                     "pages"
        }
    p = (process or [{}])[0]
    c.cover(
        "tracker log",
        num(p.get("minutes")) or 0,
        *(epoch(p[k]) if p.get(k) else None for k in ("first", "last")),
    )
    rows = [
        {
            "route": r["route"],
            "requests": num(r["n"]),
            "status_5xx": num(r["n5xx"]),
            "client_hung_up": num(r.get("gone")),
            "over_1_s": num(r["slow"]),
            "p95_ms_worst_minute": num(r["worst"]),
            "p95_ms_typical_minute": num(r["typical"]),
            "slowest_ms": num(r["longest"]),
            **({"mostly": "our own probes"} if r["route"] in ("/healthz", "/discord") else {}),
        }
        for r in routes
    ]
    people = [r for r in rows if "mostly" not in r]
    n5xx = sum(r["status_5xx"] for r in rows)
    gone = [r["client_hung_up"] for r in rows if r["client_hung_up"] is not None]
    c.numbers.update(
        tracker_requests=sum(r["requests"] for r in people),
        tracker_5xx=n5xx,
        tracker_client_hung_up=sum(gone) if gone or not rows else None,  # not in lines before 2026-12-28
        tracker_over_1_s=sum(r["over_1_s"] for r in people),
        tracker_rss_mb=num(p.get("rss")),
        page_js_errors=None if errors is None else sum(num(r["n"]) for r in errors),
    )
    if n5xx >= 3:
        c.find(1, f"the tracker answered {n5xx} requests with a 5xx", "tracker.json")
    return {
        "about": "The tracker site's own timing of its requests, by route template, and page loads as "
                 "browsers saw them "
        "(fe.page; the Discord lobby sends none). client_hung_up: the browser left while its "
        "request was read, as a page that navigates away does; not an error, in none of the other counts. "
        "One that leaves later still counts as answered, maybe slowly. "
        "Percentiles are by minute, as in tables.json.",
        "process": {
            "loop_lag_max_ms": num(p.get("lag")),
            "rss_mb_highest": num(p.get("rss")),
            "browser_events_dropped": num(p.get("dropped")),
        },
        "routes": rows,
        "slowest_and_failed": [
            {
                "at": r["_time"][:19] + "Z",
                "route": r.get("route"),
                "ms": num(r.get("ms")),
                "status": num(r.get("status")),
            }
            for r in slow or []
        ],
        "page_loads": [
            {
                "route": r.get("route"),
                "n": num(r["n"]),
                "load_ms_p50": num(r["load_p50"]),
                "load_ms_p95": num(r["load_p95"]),
                "first_byte_ms_p50": num(r["first_byte_p50"]),
            }
            for r in pages or []
        ],
        "js_errors": [
            {"page": r.get("page"), "name": r.get("name"), "at": r.get("at"), "n": num(r["n"])}
            for r in errors or []
        ],
    }


def router_file(c):
    logs = c.stores.logs
    codes = logs(
        "router status",
        f'{ROUTER} ev:="rt.req" | stats by (status, upstream_status) count() n, '
        "max(request_time) longest | sort by (n desc)",
        50,
    )
    dead = logs(
        "dead tables",
        f'{ROUTER} ev:="rt.req" upstream_status:~"50[0-9]" | stats by (uri) count() n, '
        "min(_time) first, max(_time) last | sort by (n desc)",
        50,
    )
    slow = logs(
        "router slow",
        f'{ROUTER} ev:="rt.req" -status:=101 request_time:>1 | fields _time, uri, status, '
        "upstream_status, request_time | sort by (request_time desc)",
        30,
    )
    cover = logs(
        "router cover",
        f'{ROUTER} ev:="rt.req" | stats by (_time:1m) count() n, min(_time) a, max(_time) b'
        " | stats count() minutes, min(a) first, max(b) last",
    )
    p = (cover or [{}])[0]
    c.cover(
        "router log",
        num(p.get("minutes")) or 0,
        *(epoch(p[k]) if p.get(k) else None for k in ("first", "last")),
    )
    if codes is None:
        return {"about": "NO ANSWER: the log store could not be read, so nothing is known about the router"}
    c.numbers["requests_to_dead_tables"] = None if dead is None else sum(num(r["n"]) for r in dead)
    return {
        "about": "Requests to the game tables. The router turns a dead table's 502 or 504 into a "
                 "redirect, so only "
        "upstream_status shows it; somebody opening a finished game's old link does that too. Status 101 "
        "is a game "
        "socket and its time is how long it was open. 6 requests a minute with a 302 and no upstream are "
        "our probe.",
        "by_status": [
            {
                "status": r.get("status"),
                "upstream_status": r.get("upstream_status") or "none",
                "n": num(r["n"]),
                "longest_s": num(r["longest"]),
            }
            for r in codes
        ],
        "dead_tables": [
            {
                "uri": r.get("uri"),
                "n": num(r["n"]),
                "first": r["first"][:19] + "Z",
                "last": r["last"][:19] + "Z",
            }
            for r in dead or []
        ],
        "over_1_s": [
            {
                "at": r["_time"][:19] + "Z",
                "uri": r.get("uri"),
                "status": r.get("status"),
                "s": num(r.get("request_time")),
            }
            for r in slow or []
        ],
    }


STAMP = re.compile(r"^\[?<N>-<N>-<N>[T ]<N>:<N>:<N>(\.<N>)?(Z|\+<N>)?\]? *")


def logs_lines(c):
    hide = "".join(f" | replace_regexp ({json.dumps(p)}, {json.dumps(to)})" for p, to in SECRETS)
    rows = c.stores.logs(
        "error lines",
        f'{NS_VL} -ev:* ~"(?i)error|exception|fatal|killed|panic|traceback|warn|fail"'
        f" | extract_regexp {json.dumps(LOBBY)}{hide} | collapse_nums"
        f" | stats by ({POD}, _msg, lobby) count() n, min(_time) first, max(_time) last | sort by (n desc)",
    )
    if rows is None:
        return ["NO ANSWER: the log store could not be read"]
    out = [
        "# Log lines that mention an error, warning or failure, by how often. <N> stands for any number.",
        "# <lobby-N> stands for a lobby's code: the same N is the same lobby, in every file.",
        "# count | first | last | pod | line",
    ]

    def line(r):
        msg = STAMP.sub("", r["_msg"]).strip()
        if r.get("lobby"):  # the store took the code out of the line and gave it beside it
            msg = msg.replace("/play/lobby/<code>", "/play/lobby/" + lobby_name(r["lobby"], c.lobbies), 1)
        return msg

    return [
        *out,
        *(
            f"{r['n']} | {r['first'][:19]}Z | {r['last'][:19]}Z | {r[POD]} | "
            f"{line(r)}"
            for r in rows
        ),
    ]


def raw_lines(c):
    """What the pods printed around an incident, in order; cloudflared is in tunnel.json."""
    pods = '{kubernetes.pod_namespace=~"forge|mtgtracker", kubernetes.pod_name!~"cloudflared-.*"}'
    rows = c.stores.logs(
        "raw lines",
        f'{pods} -"GC(" -ev:in("rt.req","tr.min") | fields _time, {POD}, _msg, ev, seat, ms, status, route,'
        " code, open_s, down_s, type, turn, flush_p95_ms, edt_lag_max_ms, heap_mb, click_p95_ms, no_reply "
        "| sort by (_time)",
        300,
    )
    if rows is None:
        return ["NO ANSWER: the log store could not be read"]
    out = [
        "# Every line the site's pods printed in the period, oldest first, without cloudflared, GC, requests "
        "and the tracker's minutes."
    ]
    for r in rows:
        more = " ".join(f"{k}={v}" for k, v in r.items() if k not in ("_time", "_msg", POD, "ev") and v)
        out.append(f"{r['_time'][:23]} {r[POD]} {r['_msg'].strip()} {more}".strip())
    return out


# ---- By minute ------------------------------------------------------------------------------------------


def minutes_lines(c, every):
    """One line a minute; without `every`, only the minutes in which something was wrong."""
    rows = defaultdict(Counter)

    def at(t):
        return rows[int(t // 60) * 60]

    for r in c.probes:
        m = at(r["t"])
        m["rounds"] += 1
        m["void"] += bool(r.get("void"))
        for n in ("router", "tracker", "net", "udp", "api"):
            m[f"{n}_failed"] += not r[n]["ok"]
        m["site_ms"] = max(m["site_ms"], r["router"]["ms"], r["tracker"]["ms"])
        m["api_ms"] = max(m["api_ms"], r["api"]["ms"])
    last = None
    for r in c.node:
        m = at(r["t"])
        if r["ev"] == "ping":
            m["pings_lost"] += r.get("lost", 20)  # a run that never finished lost them all
        elif r["ok"]:
            m["node_ms"] = max(m["node_ms"], r["ms"])
            m["node_slow"] += r["ms"] > 2000
            if last and r["io_full_us"] >= last["io_full_us"]:
                m["io_stall_ms"] += (r["io_full_us"] - last["io_full_us"]) // 1000
                m["cpu_stall_ms"] += (r["cpu_full_us"] - last["cpu_full_us"]) // 1000
            last = r
        else:
            m["node_failed"] += 1
    for r in c.host:
        at(r["t"])["gap_s"] += r.get("lost_s") or r.get("away_s") or 0
    for x in c.losses:
        at(x["t"])["tunnel_lost"] += 1
    for a, b in c.zero:
        while a < b:
            upto = min(b, (a // 60 + 1) * 60)
            at(a)["tunnel_none_s"] += upto - a
            a = upto
    wrong = (
        "void",
        "router_failed",
        "tracker_failed",
        "net_failed",
        "udp_failed",
        "api_failed",
        "node_failed",
        "node_slow",
        "pings_lost",
        "gap_s",
        "tunnel_lost",
        "tunnel_none_s",
    )
    columns = ("rounds", *wrong, "site_ms", "api_ms", "node_ms", "io_stall_ms", "cpu_stall_ms")
    first = int(c.start // 60) * 60
    times = (
        range(first, int(c.end), 60)
        if every
        else sorted(t for t, m in rows.items() if any(m[k] for k in wrong))
    )
    head = "# Every minute of the period." if every else "# Only the minutes in which something was wrong."
    out = [
        f"{head} rounds: probe rounds, about 6; 0 means nobody was watching. *_ms: the slowest in that "
        "minute.",
        "minute," + ",".join(columns),
    ]
    for t in times:
        m = rows.get(t, Counter())
        seen = m["rounds"] > 0
        out.append(
            iso(t)[:16]
            + "Z,"
            + ",".join(
                f"{round(m[k], 1):g}" if m[k] or (seen and k != "node_ms") or k == "rounds" else ""
                for k in columns
            )
        )
    return out


# ---- The bundle -----------------------------------------------------------------------------------------

README = """\
{title}
Times are UTC. "null", "NO DATA" and "NO ANSWER" mean not known, never zero or fine. Start with summary.json.

summary.json    the numbers, what stands out, how much of the period each source covers, the queries that failed, and the same numbers of earlier daily reviews
incidents.json  the outages and degraded periods the watcher recorded
probes.json     could players reach the site: probes from outside the node, through Cloudflare
tunnel.json     losses of the tunnel's edge connections, and the time with none
node.json       stalls, memory, OOM kills and lost pings of the node; pauses of WSL and its clock
pods.json       each pod's memory against its limit, CPU throttling, restarts; Kubernetes events
tables.json     one row for each game: server, garbage collection, browsers, sockets, JS errors
tracker.json    the tracker site by route: slow and failed requests, page loads, JS errors
router.json     requests to the tables, and to tables that are gone
deploys.json    what was rolled out
minutes.csv     probes, node and tunnel by minute{minutes}
logs.txt        error and warning lines, counted
{raw}
What normal looks like. Measured 2026-12-27 on the quiet site; there are no numbers from a week yet, and none from a real game:
- probes: router and tracker about 110 ms (p95 130 to 175), net and udp about 11 ms, the apiserver about 5 ms, no failures.
- the node: a check takes about 0.1 s (p95 0.35); memory near its 16 GB cap, two thirds of it file cache; no lost pings.
- the tunnel: 4 connections. Drops are NOT normal but are known: 212 losses in the 4 days to 12-27, cause unknown.
- cloudflared logs 5 to 7 error lines for each lost connection. That is one fault, not many.
- a waiting table: 540 to 790 MB of 2,304, no throttling after its start, 280 to 460 ms of GC while it starts, 143 ms at the longest.
- the tracker: 110 to 130 MB of 512, event loop lag up to 31 ms, /healthz and /discord p95 2 to 3 ms, a deck page 0.9 s.
- thresholds (not measurements): throttled over 25%, GC over 10% of a minute, memory over 90%, click p95 over 2,000 ms.
{cuts}"""  # noqa: E501


class Period:
    """Everything the files share. Each `*_file` reads its part, adds its numbers and what stands out."""

    def __init__(self, root, stores, start, end):
        self.root, self.stores, self.start, self.end = root, stores, start, end
        self.numbers, self.findings, self.coverage = {}, [], {}
        self.lobbies = {}  # {code: number}, for scrub
        self.probes, self.node, self.host, self.pods, self.losses, self.zero = [], [], [], [], [], []
        self.drops, self.pod_rows, self.games, self.deploys, self.incidents = None, {}, None, [], []

    def find(self, level, text, file):
        """`level`: 2 for an outage, 1 for degraded."""
        self.findings.append({"level": level, "what": text, "file": file})

    def cover(self, source, minutes, first, last):
        self.coverage[source] = {
            "pct": min(100, round(100 * minutes * 60 / (self.end - self.start))),
            "first": iso(first) if first else None,
            "last": iso(last) if last else None,
        }


def build(folder, root, stores, start, end, title, incident=None, earlier=()):
    """Writes every file of the bundle and returns the Period and what summary.json says."""
    c = Period(root, stores, start, end)
    b = Bundle(folder, c.lobbies)
    c.pods = pod_history(c)
    # tables_file needs the drops, the pods and the router's coverage, minutes.csv the probes and the node.
    for name, make in (
        ("incidents.json", incidents_file),
        ("probes.json", probes_file),
        ("tunnel.json", tunnel_file),
        ("node.json", node_file),
        ("pods.json", pods_file),
        ("router.json", router_file),
        ("tables.json", tables_file),
        ("tracker.json", tracker_file),
        ("deploys.json", deploys_file),
    ):
        try:
            data = make(c)
        except Exception as e:  # one broken file must not cost the others
            data = {"about": f"NO DATA: this part of review.py failed: {brief(e)}"}
            stores.failed.append({"query": name, "store": "review.py", "why": brief(e)})
        b.json(name, data)
    b.text("minutes.csv", minutes_lines(c, bool(incident)))
    b.text("logs.txt", logs_lines(c))
    if incident:
        b.text("raw.txt", raw_lines(c))
    for store, why in stores.down.items():
        c.find(1, f"the {store} store did not answer: {why}", "summary.json")
    try:
        beat = round(time.time() - (root / "heartbeat").stat().st_mtime)
    except OSError:
        beat = None
    if beat is None or beat > 300:
        c.find(
            1, "the watcher isn't running" + (f": no heartbeat for {beat} s" if beat else ""), "summary.json"
        )
    c.findings.sort(key=lambda f: -f["level"])
    summary = {
        "period": {"from": iso(start), "to": iso(end)},
        "incident": incident,
        "numbers": c.numbers,
        "coverage_of_the_period": c.coverage,
        "about_numbers": "A 0 whose source covers little of the period means nobody was looking.",
        "stands_out": c.findings,
        "failed_queries": stores.failed,
        "watcher_heartbeat_age_s": beat,
        "earlier_daily_numbers": list(earlier),
    }
    b.json("summary.json", summary)
    cuts = summary["cuts"] = [*b.cuts, *stores.cuts]
    b.text(
        "README.txt",
        README.format(
            title=title,
            minutes="" if incident else ", only those in which something was wrong",
            raw="raw.txt         every line the pods printed, in order\n" if incident else "",
            cuts="Cut to stay small: " + ("; ".join(cuts) if cuts else "nothing."),
        ).splitlines(),
    )
    return c, summary


def earlier_days(bundles, before):
    """The numbers of the 7 daily reviews before this one, newest first."""
    out = []
    for path in sorted(bundles.glob("*-daily/summary.json"), reverse=True):
        try:
            s = json.loads(path.read_text(encoding="utf-8"))
            if s["period"]["to"] < iso(before):
                # A day nobody watched has its zeros too: leave those out.
                out.append(
                    {
                        "to": s["period"]["to"],
                        **{k: v for k, v in s["numbers"].items() if seen_pct(s, k) >= 50},
                    }
                )
        except (OSError, ValueError, KeyError):
            continue
    return out[:7]


# ---- The report -----------------------------------------------------------------------------------------


# Which source each number comes from, where that isn't the watcher: a 0 means little if nobody was looking.
SOURCES = {
    "node checks": "node_checks_failed node_checks_slow pings_lost_pct node_oom_kills io_stall_s "
                   "memory_stall_s",
    "tracker log": "tracker_requests tracker_5xx tracker_client_hung_up tracker_over_1_s tracker_rss_mb "
                   "page_js_errors",
    # Tables write nothing while nobody plays, so the router's log says whether the log store was collecting.
    "router log": "requests_to_dead_tables games game_minutes clicks click_p95_ms_worst "
                  "click_p95_ms_typical no_reply "
    "sockets_lost sockets_lost_to_tunnel table_js_errors",
    "": "tunnel_losses tunnel_drops tunnel_zero_windows "
        "tunnel_zero_s",  # its log goes back further than the rest
}
SOURCE = {k: source for source, names in SOURCES.items() for k in names.split()}


def seen_pct(summary, k):
    """How much of the period the source of a number covers."""
    source = SOURCE.get(k, "probes")
    return summary["coverage_of_the_period"].get(source, {}).get("pct", 0) if source else 100


def known(v, unit=""):
    return "not recorded" if v is None else f"{v:,}{unit}"


def five_lines(c, summary, writer):
    """What a session reads at a glance. From the numbers, whoever writes the rest."""
    n, level = c.numbers, max((f["level"] for f in c.findings), default=0)
    seen = c.coverage.get("probes", {}).get("pct", 0)
    top = [f["what"] for f in c.findings if f["level"] == level][:2]
    verdict = {2: "OUTAGE", 1: "DEGRADED"}.get(level) or ("OK" if seen >= 90 else "NOTHING WRONG SEEN")
    more = len(c.findings) - len(top)
    partly = [f"{k} {v['pct']}%" for k, v in c.coverage.items() if v["pct"] < 95]
    failed = Counter(f["store"] for f in summary["failed_queries"])

    def say(k, unit=""):
        seen = seen_pct(summary, k)
        return known(n.get(k), unit) + (
            f" in the {seen}% recorded" if n.get(k) is not None and seen < 90 else ""
        )

    # "down" needs several failed rounds; a shorter failure is said too, so 0 s doesn't hide it
    blips = f", {many(n['probe_failures'], 'probe')} of the site failed" if n.get("probe_failures") else ""
    games = f"games {say('games')}"
    if n.get("games"):
        games += (
            f", clicks {n['clicks']}, worst minute's click p95 {known(n['click_p95_ms_worst'], ' ms')}, "
            "without a "
            f"reply {n['no_reply']}, sockets lost {n['sockets_lost']} ({n['sockets_lost_to_tunnel']} to "
            "the tunnel)"
        )
    return [
        f"1. **{verdict}:** "
        + ("; ".join(top) or "nothing stands out")
        + (f" (and {more} more)" if more > 0 else ""),
        f"2. **Players:** site down {say('site_down_s', ' s')}{blips}; {games}; tracker 5xx "
        f"{say('tracker_5xx')}, clients that hung up {say('tracker_client_hung_up')}",
        f"3. **System:** tunnel losses {say('tunnel_losses')} ({known(n.get('tunnel_zero_s'), ' s')} with "
        "no connection); "
        f"pod restarts {say('pod_restarts')}; OOM kills on the node {say('node_oom_kills')}; deploys "
        f"{say('deploys')}",
        "4. **Missing data:** "
        + (
            "; ".join(
                [
                    *(["covers only part of the period: " + ", ".join(partly)] if partly else []),
                    *(f"{k} queries that failed: {v}" for k, v in failed.items()),
                ]
            )
            or "none"
        ),
        f"5. **Written by:** {writer}",
    ]


def cell(v):
    return "" if v is None else str(v).replace("|", "/")


def numbers_part(c, summary):
    """The rest of the report, without Claude."""
    out = ["## What stands out", ""]
    out += [f"- {f['what']} (`{f['file']}`)" for f in c.findings] or ["- nothing"]
    out += [
        "",
        "## Numbers",
        "",
        "| | This period | Recorded | Median of earlier days |",
        "|---|---|---|---|",
    ]
    for k, v in c.numbers.items():
        old = [d[k] for d in summary["earlier_daily_numbers"] if d.get(k) is not None]
        usual = f"{median(old):g} ({len(old)} days)" if old else ""
        out.append(f"| {k} | {known(v)} | {seen_pct(summary, k)}% | {usual} |")
    if c.games:
        out += [
            "",
            "## Games",
            "",
            "| Table | Start | Minutes | Click p95, worst minute | Flush p95, worst | GC longest "
            "| Memory | Throttled, worst | Flags |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for g in c.games[:20]:
            s, w = g["server"], g["browser"]
            out.append(
                "| "
                + " | ".join(
                    map(
                        cell,
                        (
                            g["table"].removeprefix("forge-table-"),
                            g["start"],
                            g["minutes"],
                            w["click_p95_ms_worst"],
                            s["flush_p95_ms_worst"],
                            s["gc_longest_ms"],
                            s["memory_pct"],
                            s["throttled_pct_worst_3min"],
                            ", ".join(g["flags"]),
                        ),
                    )
                )
                + " |"
            )
        if len(c.games) > 20:
            out.append(f"\n{len(c.games) - 20} more in tables.json.")
    if c.deploys:
        out += [
            "",
            "## Deploys",
            "",
            *(f"- {d['at']} {d['app']}: {d['image']} (before: {d['before']})" for d in c.deploys),
        ]
    out += ["", "## Data", "", "| Source | Covers | From | To |", "|---|---|---|---|"]
    out += [
        f"| {k} | {v['pct']}% | {v['first'] or 'nothing'} | {v['last'] or 'nothing'} |"
        for k, v in c.coverage.items()
    ]
    out += ["", *(f"- failed: {f['query']} ({f['store']}): {f['why']}" for f in summary["failed_queries"])]
    out += [f"- cut: {x}" for x in summary["cuts"]]
    return out


def report(title, c, summary, bundle, writer, review=None):
    parts = [f"# {title}", "", *five_lines(c, summary, writer), ""]
    if review:
        parts += ["## Claude's review", "", review.strip(), ""]
    return scrub("\n".join([*parts, *numbers_part(c, summary), "", f"Bundle: `{bundle}`"])) + "\n"


def write(path, text):
    """Whole or not at all: a crash here leaves the report that was there."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


class ClaudeFailed(Exception):
    pass


def claude_path():
    """A systemd unit's PATH doesn't have ~/.local/bin."""
    found = shutil.which("claude") or Path.home() / ".local/bin/claude"
    if not Path(found).exists():
        raise ClaudeFailed("claude isn't installed")
    return str(found)


def ask_claude(folder, kind, model):
    """Claude's text about the bundle and what it cost. It can read this one folder: no shell, no writing, no
    MCP servers, nobody's settings, and anything that would ask for permission is refused."""
    cmd = [
        claude_path(),
        "-p",
        "--restricted",
        "--strict-mcp-config",
        "--disallowedTools",
        "mcp__*",
        "--tools",
        "Read,Grep,Glob",
        "--permission-mode",
        "dontAsk",
        "--permission-prompts",
        "none",
        "--no-session-persistence",
        "--model",
        model,
        "--max-budget-usd",
        str(BUDGET_USD),
        "--output-format",
        "json",
    ]
    prompt = Path(__file__).with_name("prompt.txt").read_text(encoding="utf-8")
    try:
        got = subprocess.run(
            cmd,
            input=prompt.replace("{KIND}", kind),
            cwd=folder,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=CLAUDE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        raise ClaudeFailed(f"no answer in {CLAUDE_TIMEOUT // 60} minutes") from None
    except OSError as e:
        raise ClaudeFailed(brief(e)) from None
    try:
        answer = json.loads(got.stdout)
        text = answer.get("result") or ""
    except (ValueError, AttributeError):
        answer, text = {}, ""
    if got.returncode or answer.get("is_error") or not text.strip():
        why = (
            text.strip() or got.stderr.strip() or ("" if answer else got.stdout.strip()) or "it said nothing"
        )
        raise ClaudeFailed(scrub(f"exit {got.returncode}: {why.splitlines()[0][:200]}"))
    return text, f"{model}, ${answer.get('total_cost_usd') or 0:.2f}"


def rotate(folder, days, now):
    """Deletes what this script made and is too old; anything else in there stays."""
    for path in folder.iterdir() if folder.exists() else ():
        name = path.name.removesuffix(".tmp").removesuffix(".md")
        m = NAME.fullmatch(name)
        if m and epoch(f"{m[1]}T00:00:00Z") < now - (days + 1) * DAY:
            shutil.rmtree(path) if path.is_dir() else path.unlink()


def review(
    root, out, raw, now, *, incident=None, since=None, until=None, claude=None, again=False, ask=ask_claude
):
    """Makes the bundle and the report, and returns the report's path. `claude` is the model to ask."""
    if incident:
        rec = json.loads((root / "incidents" / f"{incident}.json").read_text(encoding="utf-8"))
        start = epoch(rec["start"]) - BEFORE
        end = min(now, (now if rec["open"] else epoch(rec["end"] or rec["start"])) + AFTER)
        name, kind = incident, "incident"
        title = f"Review of {rec['kind']} {incident}" + (" (still open)" if rec["open"] else "")
    else:
        end = min(now, until or now)
        start = since if since is not None else end - DAY
        kind = "daily" if since is None and until is None else "period"
        name = datetime.fromtimestamp(end, UTC).strftime("%Y%m%d-%H%M-") + kind
        title = f"{kind.capitalize()} review"
    if start >= end:
        raise ValueError("the period is empty or in the future")
    title += f", {iso(start)} to {iso(end)}"
    bundles, reports = out / "bundles", out / "reports"
    path, folder = reports / f"{name}.md", bundles / name
    if path.exists() and not again:
        return path
    building = bundles / f"{name}.tmp"
    shutil.rmtree(building, ignore_errors=True)
    building.mkdir(parents=True)
    reports.mkdir(parents=True, exist_ok=True)
    c, summary = build(
        building, root, Stores(raw, start, end), start, end, title, incident, earlier_days(bundles, end)
    )
    shutil.rmtree(folder, ignore_errors=True)
    building.rename(folder)

    waiting = (
        " (asking Claude; if this line stays, that was interrupted)" if claude else ": Claude wasn't asked"
    )
    write(path, report(title, c, summary, folder, f"numbers only{waiting}"))
    if claude:
        try:
            text, cost = ask(folder, kind, claude)
            write(
                path,
                report(
                    title, c, summary, folder, f"Claude ({cost}), these five lines from the numbers", text
                ),
            )
        except Exception as e:
            why = str(e) if isinstance(e, ClaudeFailed) else brief(e)
            write(path, report(title, c, summary, folder, f"numbers only, because Claude FAILED: {why}"))
    rotate(bundles, KEEP_BUNDLES, now)
    rotate(reports, KEEP_REPORTS, now)
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    what = ap.add_mutually_exclusive_group()
    what.add_argument(
        "--incident", metavar="ID", help="review this incident; does nothing if it has a report"
    )
    what.add_argument(
        "--since", type=epoch, metavar="TIME", help="start of the period (default: 24 h before its end)"
    )
    ap.add_argument("--until", type=epoch, metavar="TIME", help="end of the period (default: now)")
    ap.add_argument("--claude", action="store_true", help="let Claude read the bundle and write the review")
    ap.add_argument("--model", default=MODEL, help="for --claude (%(default)s)")
    ap.add_argument("--again", action="store_true", help="replace the report and bundle if they exist")
    ap.add_argument(
        "--wait",
        type=float,
        default=0,
        metavar="MINUTES",
        help="give the stores this long to come up first, after a boot",
    )
    ap.add_argument("--state-dir", type=Path, default=state_dir(), help="the watcher's folder (%(default)s)")
    ap.add_argument("--out", type=Path, help="where bundles/ and reports/ go (default: the watcher's folder)")
    args = ap.parse_args(argv)
    if args.incident:
        if not INCIDENT.fullmatch(args.incident):
            ap.error(f"--incident: not an incident id: {args.incident}")
        if not (args.state_dir / "incidents" / f"{args.incident}.json").exists():
            ap.error(f"--incident: no such incident: {args.incident}")
        if args.until:
            ap.error("--until goes with --since")

    os.umask(0o077)
    api = Api()
    try:
        api.refresh()
    except Exception as e:  # then the kubeconfig's own port, or every query says why it failed
        print(f"cannot find the apiserver's port: {brief(e)}", file=sys.stderr)
    raw = Cluster(args.state_dir / "kubeconfig", api).raw
    give_up = time.monotonic() + args.wait * 60
    while time.monotonic() < give_up and any(Stores(raw, 0, 0).up(s) for s in STORES):
        time.sleep(20)
        if not api.port:
            try:
                api.refresh()
            except Exception:
                continue
    path = review(
        args.state_dir,
        args.out or args.state_dir,
        raw,
        time.time(),
        incident=args.incident,
        since=args.since,
        until=args.until,
        claude=args.model if args.claude else None,
        again=args.again,
    )
    print(path)


if __name__ == "__main__":
    main()
