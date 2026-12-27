Input for `tests/test_review.py`: what the stores answered to each query of `deploy/telemetry/watch/review.py`, by the query's
name, and the watcher's own files.

- `live.json`: the live stores, 2026-12-27 06:25 to 07:05 UTC, and in `state/` what the watcher had written by then (it
  started at 06:53). No game was played.
- `game.json`: 02:50 to 03:10 UTC. The tunnel lines are real, from the live store. **The two games are made up** from
  the events in the Forge repo's `forge-gui-web/PROTOCOL.md`, because none had been played with telemetry yet; the
  answers are a real VictoriaLogs v1.57.0's, filled with those lines.

Raw lines are cut to the first 12, events to the first 14. No tickets, tokens, addresses of people or names of players.
