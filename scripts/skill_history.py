"""Rebuild mtgtracker/skill_history.json: the sha256 of every version of every
file the deckbuilding skill has shipped, from git history plus the working tree.

    .venv/bin/python scripts/skill_history.py

The skill's update.py uses it (through GET /api/v1/skill, `earlier`) to tell a
file that is merely old from one its person edited: an old copy has no record
of which version it started from. Run this after changing any file of the
skill; tests/test_skill_update.py fails until the current files are in it.
Hashes only ever get added.
"""
import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from mtgtracker import skillpack  # noqa: E402

OUT = REPO / "mtgtracker" / "skill_history.json"
SKILL = ".claude/skills/mtg-deckbuilding/"


def repo_path(skill_path: str) -> str | None:
    """Where a file of the packaged skill lives in the repo (None: generated)."""
    vendored = "scripts/mtgtracker/"
    if skill_path.startswith(vendored):
        rel = skill_path.removeprefix(vendored)
        return f"mtgtracker/{rel}" if rel in skillpack.VENDORED else None
    return SKILL + skill_path


def git(*args: str) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], check=True, capture_output=True).stdout


def main() -> None:
    history: dict[str, set[str]] = {k: set(v) for k, v in skillpack.earlier().items()}
    # Every path the skill ever had, not only today's: a dropped script is still in old copies.
    paths = {entry["path"] for entry in skillpack.manifest()}
    for line in git("log", "--format=", "--name-only", "--", SKILL).decode().splitlines():
        if line.startswith(SKILL) and (line.endswith(".py") or line.endswith(("SKILL.md", ".txt"))):
            paths.add(line.removeprefix(SKILL))
    current = {entry["path"]: entry["sha256"] for entry in skillpack.manifest()}
    for path in sorted(paths):
        found = history.setdefault(path, set())
        if path in current:
            found.add(current[path])
        source = repo_path(path)
        if source is None:
            continue
        for commit in git("log", "--format=%H", "--", source).decode().split():
            shown = subprocess.run(["git", "-C", str(REPO), "show", f"{commit}:{source}"],
                                   capture_output=True)
            if shown.returncode == 0:  # not the commit that deleted it
                found.add(hashlib.sha256(shown.stdout).hexdigest())
    OUT.write_text(json.dumps({p: sorted(h) for p, h in sorted(history.items())}, indent=1) + "\n")
    total = sum(len(h) for h in history.values())
    print(f"{OUT.relative_to(REPO)}: {total} versions of {len(history)} files")


if __name__ == "__main__":
    main()
