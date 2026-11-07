"""Build mtgtracker/web/milestones.json: the pseudo releases on /milestones, from both repos' git history
and the local Claude Code transcripts.

    python scripts/milestones.py [--forge C:/code/forge] [--tracker .] [--transcripts DIR ...]

Transcripts default to this machine's ~/.claude/projects plus every WSL home's (where the tracker's
sessions ran).

Each release below is curated text plus rules that claim commits: a commit goes to the first release whose
repo, date window and subject pattern match it, and every commit must be claimed. AI usage per release:
commits co-authored by Claude (and by Cursor), distinct Claude sessions, models, and, where a transcript
exists on this machine, tokens and active hours. A transcript message counts toward the release of the next
commit made in the same repo after it (the work it led to).
"""

from __future__ import annotations

import argparse
import contextlib
import json
import re
import subprocess
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime
from itertools import pairwise
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "mtgtracker" / "web" / "milestones.json"

# (repo, first day, last day, subject regex): "tracker" is this repo, "forge" is forge-gui-web in the Forge
# fork (only commits touching forge-gui-web, plus "Engine:" ones). Rules are tried in this order.
RELEASES = [
    {
        "version": "0.1",
        "name": "The ledger",
        "repos": ["tracker"],
        "tagline": "A collection tracker that knows what every card cost.",
        "highlights": [
            "Import Apple Wallet orders; tax and shipping split into each card's cost, to the cent",
            "Precon decklists resolved against Scryfall, one lot per physical card",
            "A web UI with card image grids, a printings picker and a hover panel",
            "Deck breakdowns, shop-style filters, deck versions and decklist import",
        ],
        "rules": [("tracker", "2026-09-27", "2026-09-28", ".")],
    },
    {
        "version": "0.2",
        "name": "Friends at the table",
        "repos": ["tracker"],
        "tagline": "Everyone brings their own collection.",
        "highlights": [
            "Multi-user: Cloudflare Access sign-in, ownership and read-only friend views",
            "Import a collection from ManaBox, Moxfield or Archidekt",
            "See which friends own the cards a deck still needs",
            "Deck colour themes, double-faced cards that flip, and text exports for lists and borrowing",
            "Zero-downtime deploys",
        ],
        "rules": [("tracker", "2026-10-02", "2026-10-05", ".")],
    },
    {
        "version": "0.3",
        "name": "Built to last",
        "repos": ["tracker"],
        "tagline": "The overhaul: a safety net under every change.",
        "highlights": [
            "A write log, restore points, recovery and one-click batch undo",
            "A JSON API under /api/v1 and a Claude Code deckbuilding skill on top of it",
            "An audit log, system users and confirmed dry runs",
            "Record singles bought in person; turn a deck's list into a physical deck",
            "Deck notes, and a cleaner deck page",
        ],
        "rules": [("tracker", "2026-10-09", "2026-10-18", ".")],
    },
    {
        "version": "0.4",
        "name": "Second opinions",
        "repos": ["tracker"],
        "tagline": "Propose a change, then swipe on it.",
        "highlights": [
            "Deck suggestions to compare before changing a deck",
            "Swipe to like or pass on a suggestion, with a note",
            "Scryfall's rate limits honoured; prices from the daily bulk file",
        ],
        "rules": [("tracker", "2026-10-23", "2026-10-29", ".")],
    },
    {
        "version": "1.0",
        "name": "A table of our own",
        "repos": ["forge"],
        "tagline": "Forge's rules engine, played in the browser.",
        "highlights": [
            "A WebSocket server over Forge's GUI interface, projecting the game into a wire protocol",
            "A React table: seats, battlefield, hand, combat lanes and arrows",
            "Its own look: card frames, life shields, keyword rails, phase gems and mana symbols",
            "Hover peeks, and engine-computed help for combat and blockers",
            "A performance bench, and a smoke test that plays a whole game over the wire",
        ],
        "rules": [("forge", "2026-10-25", "2026-10-25", ".")],
    },
    {
        "version": "1.1",
        "name": "Commander night",
        "repos": ["forge"],
        "tagline": "Bring your tracker deck to a Commander game.",
        "highlights": [
            "Commander games, the command zone on every seat",
            "Play a tracker deck against curated AI commanders",
            "A play log of finished games",
        ],
        "rules": [("forge", "2026-10-29", "2026-10-30", ".")],
    },
    {
        "version": "1.2",
        "name": "One table per game",
        "repos": ["forge", "tracker"],
        "tagline": "Every game gets its own server.",
        "highlights": [
            "A control API: the tracker starts and ends matches and gets their results",
            "A game server pod per game on minikube, behind a router, with a warm spare",
            "The tracker's Play page: goldfish a deck against AI commanders",
            "Every game's replay recorded and kept",
            "Skip priority you can't use; a timer when you respond",
        ],
        "rules": [
            ("forge", "2026-10-31", "2026-10-31", "."),
            ("tracker", "2026-10-31", "2026-10-31", r"^(Users|Play|Keep shell|minikube)"),
        ],
    },
    {
        "version": "1.3",
        "name": "Game night on Discord",
        "repos": ["forge", "tracker"],
        "tagline": "Launch it in a voice channel and play together.",
        "highlights": [
            "A Discord Activity: one shared lobby per channel, voice and faces at the table, guests welcome",
            "Shareable lobbies for signed-in friends; decks from a URL",
            "Spectate a game, or take over an AI seat",
            "A turn timeline, board callouts and a land shelf",
            "Pass ahead, coordinated across the table",
            "ship.sh: test, deploy and verify in one step, with a rollback",
        ],
        "rules": [
            ("tracker", "2026-10-31", "2026-11-02", r"^(Discord|Play|deploy|Faster|CLAUDE|Deck|Card art)"),
            ("forge", "2026-11-01", "2026-11-02", "."),
        ],
    },
    {
        "version": "1.4",
        "name": "Instant replay",
        "repos": ["forge", "tracker"],
        "tagline": "Watch any game back, and play on from any turn.",
        "highlights": [
            "A replay viewer that seeks, skips quiet steps, and shows everyone's view or any one seat's",
            "One server-side recording per game, served from the tracker",
            "Play on from the turn you're watching",
            "A stack-order dialog with card art, ability text and targets",
            "One lobby for the web and Discord, with commander art",
        ],
        "rules": [
            (
                "forge",
                "2026-11-03",
                "2026-11-04",
                r"(?i)replay|stack|saved board|stateText|comparison|router|"
                r"big hand|broken-class|IDE-broken|taking over|drawn for any|face up|^Engine",
            ),
            ("tracker", "2026-11-03", "2026-11-04", "."),
        ],
    },
    {
        "version": "1.5",
        "name": "Pass until…",
        "repos": ["forge"],
        "tagline": "Stop clicking OK.",
        "highlights": [
            "Pass until end of turn, your next turn or an opponent's end step",
            "Stops on others' turns that depend on the combat",
            "Hold priority after your own spells; Cancel stops a yield",
            "The headline says what you're passing until, and why it stopped",
        ],
        "rules": [("forge", "2026-11-03", "2026-11-04", ".")],
    },
    {
        "version": "1.6",
        "name": "Dev pods and the combat strip",
        "repos": ["forge", "tracker"],
        "tagline": "Every branch gets a server; every fight gets a story.",
        "highlights": [
            "Dev pods: a branch runs in its own pod that follows each commit",
            "A combat strip that narrates each step of combat",
            "Reveals fan out at the revealer's seat, and every one is in the timeline",
            "An open lobby seat can take an AI with a random precon",
        ],
        "rules": [
            ("forge", "2026-11-05", "2026-11-05", "."),
            ("tracker", "2026-11-05", "2026-11-05", "."),
        ],
    },
    {
        "version": "1.7",
        "name": "Room to grow",
        "repos": ["forge", "tracker"],
        "tagline": "More tables, leaner tables, and cards that show their numbers.",
        "highlights": [
            "Up to 30 games at once, two warm spares, and tables on a smaller memory budget",
            "Card counts: Heliod's 'for each card your opponents have drawn this turn' shows its number",
            "Face-down cards you may look at show their face to you",
            "Searches and reveals that don't repeat themselves",
        ],
        "rules": [
            (
                "forge",
                "2026-11-06",
                "2026-11-06",
                r"(?i)tables run|how many tables|search|reveal|face-down|"
                r"background work|selectors|count",
            ),
            ("tracker", "2026-11-06", "2026-11-06", r"30 games"),
        ],
    },
    {
        "version": "1.8",
        "name": "Eternals",
        "repos": ["forge", "tracker"],
        "tagline": "Every card keeps score.",
        "highlights": [
            "Lifetime stats per card: damage dealt, life gained, kills, casts, games and wins",
            "Built from an event log the tracker folds, so stats can be recomputed",
            "Your totals on the card in game, plus this game's",
            "Milestone banners when a card crosses a tier",
            "A top-cards page, and bot decks that keep their own stats",
        ],
        "rules": [
            ("forge", "2026-11-06", "2026-11-07", "."),
            ("tracker", "2026-11-06", "2026-11-07", "."),
        ],
    },
]


def git_log(repo: Path, paths: list[str]) -> list[dict]:
    trailer = "%(trailers:key={},valueonly,separator=%x3b)"
    keys = ("Co-Authored-By", "Claude-Session")
    fmt = "%x1e%H%x1f%aI%x1f%s%x1f" + "%x1f".join(trailer.format(k) for k in keys)
    out = subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "log",
            "--no-merges",
            "--since=2026-09-01",
            f"--format={fmt}",
            "--numstat",
            "HEAD",
            "--",
            *paths,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    ).stdout
    commits = []
    for chunk in out.split("\x1e"):
        chunk = chunk.strip("\n")
        if not chunk.strip():
            continue
        head, _, stat = chunk.partition("\n")
        sha, when, subject, coauthors, sessions = (head.split("\x1f") + [""] * 5)[:5]
        added = removed = files = 0
        for line in stat.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                files += 1
                added += int(parts[0]) if parts[0].isdigit() else 0
                removed += int(parts[1]) if parts[1].isdigit() else 0
        commits.append(
            {
                "sha": sha,
                "when": datetime.fromisoformat(when),
                "subject": subject,
                "claude": "claude" in coauthors.lower(),
                "cursor": "cursor" in coauthors.lower(),
                "models": re.findall(r"Claude ([\w. ]+?) <", coauthors),
                "sessions": [s.strip() for s in sessions.split(";") if s.strip()],
                "added": added,
                "removed": removed,
                "files": files,
            }
        )
    return commits


def claim(commits: dict[str, list[dict]]) -> dict[str, dict[str, list[dict]]]:
    claimed: dict[str, dict[str, list[dict]]] = {r["version"]: defaultdict(list) for r in RELEASES}
    unclaimed = []
    for repo, cs in commits.items():
        for c in cs:
            day = c["when"].date().isoformat()
            for r in RELEASES:
                if any(
                    rr == repo and lo <= day <= hi and re.search(rx, c["subject"])
                    for rr, lo, hi, rx in r["rules"]
                ):
                    claimed[r["version"]][repo].append(c)
                    break
            else:
                unclaimed.append(f"{repo} {day} {c['subject']}")
    if unclaimed:
        raise SystemExit("No release claims:\n  " + "\n  ".join(unclaimed))
    return claimed


WSL_HOMES = Path(r"\\wsl.localhost\Ubuntu\home")


def transcript_roots() -> list[Path]:
    """This machine's Claude Code projects, and each WSL home's."""
    roots = [Path.home() / ".claude" / "projects"]
    with contextlib.suppress(OSError):
        roots += [p for h in WSL_HOMES.iterdir() if (p := h / ".claude" / "projects").is_dir()]
    return roots


def transcripts(root: Path) -> list[dict]:
    """Assistant messages with usage, once per message id: when, which repo (from the cwd), tokens, model."""
    seen = set()
    out = []
    for f in root.rglob("*.jsonl"):
        try:
            lines = f.open(encoding="utf-8")
        except OSError:
            continue
        with lines:
            for line in lines:
                if '"usage"' not in line:
                    continue
                try:
                    d = json.loads(line)
                except ValueError:
                    continue
                m = d.get("message") or {}
                u = m.get("usage")
                if d.get("type") != "assistant" or not u or m.get("id") in seen:
                    continue
                seen.add(m.get("id"))
                cwd = (d.get("cwd") or "").replace("\\", "/").lower()
                repo = "tracker" if "/mtg-tracker" in cwd else "forge" if "/forge" in cwd else None
                if repo is None or not d.get("timestamp"):
                    continue
                out.append(
                    {
                        "when": datetime.fromisoformat(d["timestamp"].replace("Z", "+00:00")),
                        "repo": repo,
                        "session": d.get("sessionId"),
                        "model": m.get("model"),
                        "input": (u.get("input_tokens") or 0)
                        + (u.get("cache_creation_input_tokens") or 0)
                        + (u.get("cache_read_input_tokens") or 0),
                        "output": u.get("output_tokens") or 0,
                    }
                )
    return out


def model_name(model_id: str | None) -> str | None:
    """claude-opus-5-5 -> Opus 5.5; None for placeholders like <synthetic>."""
    m = re.fullmatch(r"claude-([a-z]+)-(\d+)-(\d+)(?:-\d{8})?", model_id or "")
    return f"{m.group(1).capitalize()} {m.group(2)}.{m.group(3)}" if m else None


def active_hours(times: list[datetime]) -> float:
    """Time between consecutive messages, counting gaps up to 15 minutes as work."""
    times = sorted(times)
    secs = sum(gap for a, b in pairwise(times) if (gap := (b - a).total_seconds()) <= 900)
    return round(secs / 3600, 1)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--forge", default="C:/code/forge")
    ap.add_argument("--tracker", default=str(ROOT))
    ap.add_argument("--transcripts", nargs="*", default=None)
    args = ap.parse_args()

    forge = [
        c
        for c in git_log(Path(args.forge), ["forge-gui-web", "forge-game"])
        if re.match(r"(Web|Engine|Docs)", c["subject"])
    ]
    commits = {"forge": forge, "tracker": git_log(Path(args.tracker), ["."])}
    claimed = claim(commits)

    # each transcript message goes to the release of its repo's next commit
    release_of = {}
    for v, by_repo in claimed.items():
        for cs in by_repo.values():
            for c in cs:
                release_of[c["sha"]] = v
    timeline = {repo: sorted(cs, key=lambda c: c["when"]) for repo, cs in commits.items()}
    keys = {repo: [c["when"] for c in cs] for repo, cs in timeline.items()}
    usage: dict[str, list[dict]] = defaultdict(list)
    roots = [Path(t) for t in args.transcripts] if args.transcripts is not None else transcript_roots()
    for m in (m for root in roots for m in transcripts(root)):
        i = bisect_left(keys[m["repo"]], m["when"])
        if i < len(keys[m["repo"]]):
            usage[release_of[timeline[m["repo"]][i]["sha"]]].append(m)

    releases = []
    for r in RELEASES:
        cs = [c for repo in ("forge", "tracker") for c in claimed[r["version"]].get(repo, [])]
        when = sorted(c["when"] for c in cs)
        msgs = usage.get(r["version"], [])
        models = sorted(
            {m for c in cs for m in c["models"]}
            | {model_name(m["model"]) for m in msgs if model_name(m["model"])}
        )
        releases.append(
            {
                "version": r["version"],
                "name": r["name"],
                "tagline": r["tagline"],
                "highlights": r["highlights"],
                "repos": r["repos"],
                "from": when[0].date().isoformat(),
                "to": when[-1].date().isoformat(),
                "commits": len(cs),
                "byRepo": {
                    repo: len(claimed[r["version"]].get(repo, []))
                    for repo in ("forge", "tracker")
                    if claimed[r["version"]].get(repo)
                },
                "added": sum(c["added"] for c in cs),
                "removed": sum(c["removed"] for c in cs),
                "files": sum(c["files"] for c in cs),
                "ai": {
                    "claudeCommits": sum(c["claude"] for c in cs),
                    "cursorCommits": sum(c["cursor"] for c in cs),
                    "sessions": len({s for c in cs for s in c["sessions"]} | {m["session"] for m in msgs}),
                    "models": models,
                    "transcript": {
                        "messages": len(msgs),
                        "inputTokens": sum(m["input"] for m in msgs),
                        "outputTokens": sum(m["output"] for m in msgs),
                        "activeHours": active_hours([m["when"] for m in msgs]),
                    }
                    if msgs
                    else None,
                },
            }
        )
    releases.reverse()  # newest first
    total = {
        "commits": sum(r["commits"] for r in releases),
        "claudeCommits": sum(r["ai"]["claudeCommits"] for r in releases),
        "added": sum(r["added"] for r in releases),
        "outputTokens": sum((r["ai"]["transcript"] or {}).get("outputTokens", 0) for r in releases),
        "inputTokens": sum((r["ai"]["transcript"] or {}).get("inputTokens", 0) for r in releases),
        "from": releases[-1]["from"],
        "to": releases[0]["to"],
    }
    OUT.write_text(json.dumps({"releases": releases, "total": total}, indent=1) + "\n", encoding="utf-8")
    print(
        f"{len(releases)} releases, {total['commits']} commits"
        f" ({total['claudeCommits']} with Claude) -> {OUT}"
    )


if __name__ == "__main__":
    main()
