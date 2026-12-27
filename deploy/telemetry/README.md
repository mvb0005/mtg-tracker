# Telemetry: the stores

Metrics and logs of the live game and site, kept after the pods are gone. Everything runs in namespace `telemetry` on the
`mtg` cluster:

| Pod | What it does | Memory limit | Keeps |
|---|---|---|---|
| `victoria-metrics` | scrapes the node (cAdvisor: every pod's CPU, throttling, memory, pressure) and cloudflared every 15 s (`scrape.yaml`) | 200 Mi | 90 days |
| `victoria-logs` | stores log lines | 200 Mi | 30 days, at most 2 GiB |
| `vlagent` | follows every pod's log on the node, sends each line within seconds | 64 Mi | read positions and up to 512 MiB of unsent lines, on the node in `/var/lib/vlagent` |

```
deploy/ship.sh --telemetry             # from Git Bash: deploy, write the watcher's kubeconfig, check both stores
deploy/minikube.sh telemetry           # the same from WSL, without the committed-changes check
deploy/minikube.sh telemetry-down      # stop the pods, keep the data
```

A site ship never touches any of this, and this never touches the site. The outage watcher is in `watch/`.

## Addresses

The stores have no port outside the cluster. Everything goes through the apiserver's service proxy, as the read-only account
`telemetry-reader`:

| Store | Path on the apiserver | Inside the cluster |
|---|---|---|
| VictoriaMetrics | `/api/v1/namespaces/telemetry/services/victoria-metrics:8428/proxy/api/v1/query?query=` (and `query_range`) | `http://victoria-metrics.telemetry:8428` |
| VictoriaLogs | `/api/v1/namespaces/telemetry/services/victoria-logs:9428/proxy/select/logsql/query?query=` | `http://victoria-logs.telemetry:9428` |

The port is part of the service's name: without it the account gets a 403. Queries go in the URL, percent-encoded; the account
can't POST.

**From WSL**, where the watcher runs, use the kubeconfig that the deploy writes to `~/.local/state/mtg-watch/kubeconfig`
(mode 600, JSON, holds the token):

```
q() { python3 -c 'import sys, urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$1"; }
S=/api/v1/namespaces/telemetry/services
reader() { kubectl --kubeconfig ~/.local/state/mtg-watch/kubeconfig get --raw "$1"; }
reader "$S/victoria-metrics:8428/proxy/api/v1/query?query=$(q 'up')"
reader "$S/victoria-logs:9428/proxy/select/logsql/query?query=$(q '_time:5m | count() n')"
```

**From Windows**, the same calls work with Windows' own `kubectl`, because the apiserver's port is published on
`127.0.0.1`. Give it a copy of the file, from Git Bash: `wsl -d Ubuntu -- bash deploy/minikube.sh telemetry-kubeconfig > <file>`. There, also
set `MSYS_NO_PATHCONV=1`, or it rewrites the `/api/…` path.

The apiserver's port changes when the minikube container is recreated. `docker port mtg 8443/tcp` prints the current one; pass
`--server=https://127.0.0.1:PORT`, or run `deploy/minikube.sh telemetry` again.

**To browse** the built-in query pages (from WSL, with your own kubectl; open the address in Windows):

```
kubectl --context mtg -n telemetry port-forward svc/victoria-metrics 8428   # http://127.0.0.1:8428/vmui
kubectl --context mtg -n telemetry port-forward svc/victoria-logs 9428      # http://127.0.0.1:9428/select/vmui
```

**What the account can do:** query the two stores; get and list pods and events in every namespace. No Secrets, `exec`, pod logs
or writes. Delete the Secret `telemetry-reader-token` to revoke the token; the next deploy makes a new one.

## Example queries

Real output from the test namespace on 2026-12-27, run from Windows as `telemetry-reader`. There the metrics came from copies of
the live node's and cloudflared's pages, so `instance` and `pod` on the cloudflared series will differ.

How close is each table to its memory limit?
```
max by (pod) (container_memory_working_set_bytes{pod=~"forge-table-.*"})
  / max by (pod) (container_spec_memory_limit_bytes{pod=~"forge-table-.*"})

{"status":"success","data":{"resultType":"vector","result":[
 {"metric":{"pod":"forge-table-a07039411460f0aa"},"value":[1798353232,"0.3409474690755208"]},
 {"metric":{"pod":"forge-table-a9125317d2f06991"},"value":[1798353232,"0.2551795111762153"]}]}, …}
```

How long did each table spend in garbage collection in the last hour?
```
_time:1h {kubernetes.pod_name=~"forge-table-.*"} "Pause" | extract_regexp "(?P<ms>[0-9.]+)ms[^a-z]*$"
  | stats by (kubernetes.pod_name) sum(ms) total, max(ms) worst

{"kubernetes.pod_name":"forge-table-a9125317d2f06991","total":"339.517","worst":"60.693"}
{"kubernetes.pod_name":"forge-table-a07039411460f0aa","total":"456.537","worst":"142.652"}
```

How many tunnel connections were lost each day?
```
_time:7d {kubernetes.pod_name=~"cloudflared-.*"} "Connection terminated" | stats by (_time:1d) count() n

{"_time":"2026-12-22T00:00:00Z","n":"34"}
{"_time":"2026-12-27T00:00:00Z","n":"28"}
{"_time":"2026-12-25T00:00:00Z","n":"13"}
{"_time":"2026-12-23T00:00:00Z","n":"130"}
```

VictoriaMetrics answers one JSON object. VictoriaLogs answers one JSON object a line, in no order unless the query sorts, and
every value is a string.

## Good to know

- **`_msg` ends with a newline.** Docker's log format keeps it, so a regular expression ending in `ms$` matches nothing; use
  `ms[^a-z]*$`. Lines that are JSON are split into fields and don't have this.
- **Metrics are per pod, not per container.** `container` is always empty, so `container!=""` finds nothing. The whole node is
  the series with `id="/"`. Network counters exist only for the node.
- **Pod labels are not stored.** The match id is in the pod's name: `forge-table-<match id>`.
- A Java stack trace is one entry per line. Sort by `_time` to read it.
- **Not collected:** namespace `forge-dev`, and `coredns` and `storage-provisioner`, which write about 85,000 lines a day that answer
  none of our questions.
- **The router's log has a switch:** `SKIP_APP` in `vlagent.yaml`. `none` collects it, `forge-router` leaves it out. It was left out
  while it still held seat tickets.
- **Don't remove `GOMEMLIMIT` or `-remoteWrite.queues=1`.** The first start reads in every log on the node, many days at once, and
  without them that got VictoriaLogs OOM-killed in a loop. With both, that peak was 111 to 132 Mi of its 200.
