"""The pseudo releases on /milestones, from milestones.json (built by scripts/milestones.py)."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

PATH = Path(__file__).with_name("milestones.json")
REPO_NAMES = {"forge": "Forge table", "tracker": "Tracker"}


def short(n: int) -> str:
    """1527651 -> 1.5M, 666853 -> 667k."""
    for size, unit in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if n >= size:
            v = n / size
            return f"{v:.1f}{unit}" if v < 10 else f"{v:.0f}{unit}"
    return str(n)


@lru_cache(maxsize=1)
def load() -> dict:
    data = json.loads(PATH.read_text(encoding="utf-8"))
    for r in data["releases"]:
        ai = r["ai"]
        r["claude_share"] = round(100 * ai["claudeCommits"] / r["commits"]) if r["commits"] else 0
        r["cursor_share"] = round(100 * ai["cursorCommits"] / r["commits"]) if r["commits"] else 0
        r["repo_counts"] = [(REPO_NAMES[k], n) for k, n in r["byRepo"].items()]
        t = ai["transcript"]
        if t:
            t["output_short"] = short(t["outputTokens"])
            t["input_short"] = short(t["inputTokens"])
    total = data["total"]
    total["claude_share"] = round(100 * total["claudeCommits"] / total["commits"]) if total["commits"] else 0
    total["output_short"] = short(total["outputTokens"])
    total["input_short"] = short(total["inputTokens"])
    total["releases"] = len(data["releases"])
    total["transcripts_from"] = min(
        (r["from"] for r in data["releases"] if r["ai"]["transcript"]), default=None
    )
    return data
