# The outage watcher

Probes the public site every 10 s, watches the minikube node, and writes a record for every outage or degraded
period. It runs in WSL (Ubuntu) as a systemd user service, outside the node, so it keeps going when the node stalls.
Python standard library only; it uses about 27 MB.

```
bash deploy/telemetry/watch/install.sh               # in WSL: install or update, and start
bash deploy/telemetry/watch/install.sh --uninstall   # its records stay
systemctl --user status mtg-watch                    # and journalctl --user -u mtg-watch
```

It runs from a copy in `~/.local/share/mtg-watch/`, so run `install.sh` again after changing anything here. It is a user
service with lingering on: it starts with WSL, not with a login, and needs no root. A service doesn't keep WSL itself
running; the existing "WSL Keepalive" task does.

## Being told

**It pages nobody**, by choice: no push, toast, mail or message. `notify_matt()` in `watch.py` is empty. An outage is told
by its incident record and its report.

A Claude session that looks after the site waits for the next incident instead:

```
python3 ~/.local/share/mtg-watch/wait_incident.py [--since INCIDENT_ID] [--timeout HOURS]
```

It prints nothing until an incident opens, then one line for each, and exits. Run it in the background, then start it
again with `--since` and the last id it printed. Exit status: 0 incidents, 2 bad arguments, 3 the watcher isn't running
(no heartbeat for 90 s), 4 timeout. An outage that comes back within 30 minutes is the same incident: it is reported again
if that happens during the wait, but not if it happened between two runs, so look at the last record's `open` first. A
stalled node often wakes it twice: as `stall:node`, then as an outage.

## The review

`review.py` collects a period's numbers into a folder, a **bundle**, and writes a **report** from it. A report starts with
five lines: the verdict, players, system, missing data, and who wrote it.

- **Every morning at 09:00** (`mtg-review.timer`): the last 24 hours. A morning when WSL was off is made up for when it
  starts, after up to 15 minutes' wait for the stores.
- **Once for each outage**, when it closes or has been open for 30 minutes, in a unit of its own (`mtg-review-<id>`). Not for
  one during a deploy, nor past 3 a day; those, and degraded periods, are only in the daily.
- **By hand**, for any period or incident:

```
cd ~/.local/share/mtg-watch
python3 review.py [--since 2026-12-27T03:00 --until 2026-12-27T04:00] [--claude [--model haiku]]
python3 review.py --incident INCIDENT_ID [--again]    # without --again, an incident that has a report is left alone
systemctl --user start mtg-review.service             # the daily one, now
```

With `--claude` (both automatic ones), headless Claude Code reads the bundle and adds its judgement: `prompt.txt`, Opus, at
most $2. It has only Read, Grep and Glob, in that one folder; `review.py` writes the report. The numbers are written
first, so if Claude fails they stay, and the fifth line says why.

**Signing in.** It uses the normal login of `claude` in WSL, which expires. For one that lasts, run `claude setup-token` and put
`CLAUDE_CODE_OAUTH_TOKEN=...` in `~/.local/state/mtg-watch/claude.env` (mode 600).

**What leaves this machine:** the bundle, to Anthropic. Tickets, tokens, cookies, emails, query strings and lobby codes are
taken out of everything written; a lobby is `<lobby-1>`, `<lobby-2>`..., the same one throughout a bundle. It is at most
200 KB; what a cap cut is listed in its `README.txt` and the report.

**Read a 0 with its coverage.** Each number comes with how much of the period its source recorded, and "not recorded" is never
0. A store that doesn't answer is a finding. Lost tunnel connections are followed one by one through cloudflared's log, so
they don't equal the count of its "Connection terminated" lines, which it also prints for failed retries.

## Files, in `~/.local/state/mtg-watch/`

| File | What |
|---|---|
| `incidents/<id>.json` | one for each outage or degraded period, kept up to date while it is open; the newest 1,000 |
| `probes.jsonl` | every round: `router`, `tracker`, `net`, `udp`, `api`. `void` marks a round in which WSL itself stalled |
| `node.jsonl` | every 30 s: the node's memory, pressure and load, WSL's own, and a run of 20 pings from inside the node |
| `pods.jsonl`, `events.jsonl` | pods when they change, Kubernetes events |
| `host.jsonl` | starts (with how long nobody was watching), clock gaps, outages, and checks that began or stopped working |
| `heartbeat`, `state.json` | touched every round; what a restart picks up |
| `reports/<UTC date and time>-daily.md`, `reports/<incident id>.md` | the reviews, kept 90 days |
| `bundles/`, same names | the numbers behind each, kept 30 days |
| `claude.env` | optional, you put it here: Claude's token for the reviews |
| `kubeconfig` | **you put it here** (mode 600): the `telemetry-reader` account's. Without it, pods, events and the stores say "not configured" in `host.jsonl` and only the probes and the node are watched |

A `.jsonl` file rotates at 10 MB and keeps 4 old ones: over two weeks of probes, at most 250 MB in all.

## What counts

- **Outage:** the router or tracker probe fails twice in a row, or the node's apiserver three times. It closes after 5
  clean minutes; a failure within 30 minutes of the last one reopens it. `what` is the layer that failed.
- **Degraded:** two failed or slow node checks within 2 minutes (`stall:node`; a run of pings that lost any is one), two
  stalls of WSL itself within 2 minutes (`stall:wsl`), a tracker restart, and what the stores show about tables, clicks and the tunnel (`RULES`). Periods within 30 minutes are one.
  The tracker's rule is 3 or more 5xx in 5 minutes. A browser that hung up while its request was read (`gone` in `tr.min`) is not one;
  the review shows those beside the 5xx.
- Nothing opens in the first 10 minutes after WSL starts, or in the first 2 after a pause of a minute or more.
- A rollout in the 2 minutes before an outage marks it `deploy`, and it gets no review.

The probes use `/play/table/` and `/discord` because those reach our pods without a sign-in. `/` and `/healthz` are answered
by Cloudflare's sign-in page and look fine with the tunnel down. They don't cover the sign-in or the database.

## What it cannot see

- **WSL or Windows down, asleep or restarting: nothing is recorded until it is back.** Then `host.jsonl` gets the gap:
  `away_s` and "WSL restarted" on a start, or a `gap` line after a pause. Players may have been locked out all that time,
  and no incident says so. `wait_incident.py` runs in WSL too, so it can't report it either.
- **Whether a network failure is Matt's internet, Windows or WSL.** From inside they look the same, so all are `internet`.
- **Windows running out of ports** (Tcpip events 4231 and 4266), which only Windows logs.
- An outage under 10 s, and some of 10 to 20 s.

## Testing it

`pytest tests/test_watch.py tests/test_review.py`; the `install.sh` test only runs on Linux. By hand, in WSL, with a scratch folder:
`python3 watch.py --state-dir /tmp/w --seconds 60 --router-path /healthz` makes one outage, and
`python3 review.py --out /tmp/r` a daily review that touches no real report.
