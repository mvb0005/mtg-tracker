"""Rebuild mtgtracker/skill_history.json: every version of every file the
deckbuilding skill has shipped (sha256 -> text), from git history plus the
working tree.

    .venv/bin/python scripts/skill_history.py

The skill's update.py uses it to tell a file that is merely old from one its
person edited (GET /api/v1/skill, `earlier`), and to find the version an
edited file started from (GET /api/v1/skill/history), so the first update of
an old copy is a real three-way merge: a copy has no record of its origin.
Run this after changing any file of the skill; tests/test_skill_update.py fails
until the current files are in it.
Versions only ever get added.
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
    history: dict[str, dict[str, str]] = skillpack.history()
    contents = dict(skillpack.files())
    # Every path the skill ever had, not only today's: a dropped script is still in old copies.
    paths = {entry["path"] for entry in skillpack.manifest()}
    for line in git("log", "--format=", "--name-only", "--", SKILL).decode().splitlines():
        if line.startswith(SKILL) and (line.endswith(".py") or line.endswith(("SKILL.md", ".txt"))):
            paths.add(line.removeprefix(SKILL))
    current = {entry["path"]: entry["sha256"] for entry in skillpack.manifest()}
    for path in sorted(paths):
        found = history.setdefault(path, {})
        if path in current:
            found[current[path]] = contents[f"{skillpack.NAME}/{path}"].decode()
        source = repo_path(path)
        if source is None:
            continue
        for commit in git("log", "--format=%H", "--", source).decode().split():
            shown = subprocess.run(["git", "-C", str(REPO), "show", f"{commit}:{source}"],
                                   capture_output=True)
            if shown.returncode == 0:  # not the commit that deleted it
                text = shown.stdout.replace(b"\r\n", b"\n")
                found[hashlib.sha256(text).hexdigest()] = text.decode()
    OUT.write_text(json.dumps({p: dict(sorted(h.items())) for p, h in sorted(history.items())},
                              indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")
    total = sum(len(h) for h in history.values())
    print(f"{OUT.relative_to(REPO)}: {total} versions of {len(history)} files")


if __name__ == "__main__":
    main()
