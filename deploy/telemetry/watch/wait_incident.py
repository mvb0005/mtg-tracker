#!/usr/bin/env python3
"""Waits until the watcher records an incident, then prints it and exits. Prints nothing while it waits.

Run it in the background: its exit is the wake-up call. Then run it again with --since and the last id
printed, which also reports, at once, anything opened in between. Without --since it reports the incidents
that are still open, or else waits for the next one.

An outage that comes back within 30 minutes is the same incident. It is reported again if that happens while
this waits, but not if it happened between two runs: check the last record's "open" before waiting again. A
degradation that goes on is not reported again.

One line for each incident, oldest first, on stdout: ID KIND START WHAT RECORD
  KIND    outage or degraded
  START   the first failure (UTC)
  WHAT    the layer that failed and the probes that saw it (tunnel:router,tracker), or what is degraded
          (stall:node, stall:wsl, tunnel, tracker, table:POD, feel:POD)
  RECORD  the path of the incident's JSON file

exit status:
  0  one or more incidents
  2  bad arguments
  3  the watcher isn't running: its heartbeat is missing or has stopped (so nobody is watching the site)
  4  --timeout passed without an incident
"""

import argparse
import json
import re
import sys
import time
from pathlib import Path

from watch import state_dir

POLL = 2
STALE_POLLS = 45  # 90 s without a heartbeat, which comes every 10 to 15 s
CONFIRM_POLLS = 15  # one that is already old gets this long: after a pause of WSL the watcher needs a moment
STALE, TIMEOUT = 3, 4
ID = re.compile(r"\d{8}-\d{6}-[\w.:-]+")


def stamp(incident_id):
    return incident_id[:15]


def read(paths):
    """The records at `paths`, oldest first. One pruned meanwhile is skipped."""
    out = []
    for path in sorted(paths):
        try:
            out.append((path, json.loads(path.read_text(encoding="utf-8"))))
        except FileNotFoundError:
            continue
    return out


def line(path, rec):
    what = rec["what"] if rec["kind"] == "degraded" else f"{rec['what']}:{','.join(rec['failed'])}"
    return f"{rec['id']} {rec['kind']} {rec['start']} {what} {path}"


def wait(root, since=None, timeout=None, sleep=time.sleep, mono=time.monotonic, wall=time.time):
    """Returns (exit status, lines)."""
    incidents, heartbeat = root / "incidents", root / "heartbeat"
    begin = mono()
    if since is None:
        known = list(incidents.glob("*.json"))
        still_open = [line(p, r) for p, r in read(known) if r["open"]]
        if still_open:
            return 0, still_open
        since = max((p.name for p in known), default="")
    # The latest outage, and how often it had come back: that isn't a new record.
    latest = sorted(incidents.glob("*-outage.json"))[-1:]
    before = [r["reopened"] for _, r in read(latest)]
    last = None
    # Counted in polls, not by a clock: while WSL is paused neither this nor the watcher runs.
    quiet = STALE_POLLS - CONFIRM_POLLS
    while True:
        new = read(p for p in incidents.glob("*.json") if stamp(p.name) > stamp(since))
        if new:
            return 0, [line(p, r) for p, r in new]
        back = [(p, r) for p, r in read(latest) if r["open"] and [r["reopened"]] > before]
        if back:
            return 0, [line(p, r) for p, r in back]
        try:
            beat = heartbeat.stat().st_mtime
        except FileNotFoundError:
            beat = None
        if beat is not None and beat != last:
            fresh = last is not None or wall() - beat < STALE_POLLS * POLL
            quiet = 0 if fresh else quiet
            last = beat
        else:
            quiet += 1
        if quiet >= STALE_POLLS:
            return STALE, []
        if timeout is not None and mono() - begin >= timeout:
            return TIMEOUT, []
        sleep(POLL)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--since", metavar="INCIDENT_ID", help="report only incidents opened after this one")
    ap.add_argument("--timeout", metavar="HOURS", type=float, help="give up after this long (default: never)")
    ap.add_argument("--state-dir", type=Path, default=state_dir(), help="the watcher's folder (%(default)s)")
    args = ap.parse_args(argv)
    if args.since and not ID.fullmatch(args.since):
        ap.error(f"--since: not an incident id: {args.since}")
    if args.timeout is not None and not args.timeout > 0:
        ap.error("--timeout must be more than 0")
    status, lines = wait(args.state_dir, args.since, args.timeout and args.timeout * 3600)
    for text in lines:
        print(text)
    if status == STALE:
        print(f"the watcher isn't running: no heartbeat in {args.state_dir}", file=sys.stderr)
    elif status == TIMEOUT:
        print("no incident before the timeout", file=sys.stderr)
    return status


if __name__ == "__main__":
    sys.exit(main())
