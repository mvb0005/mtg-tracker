"""The deckbuilding skill, packaged for someone else's agent.

/profile offers .claude/skills/mtg-deckbuilding as a zip that runs outside
this repo: SKILL.md, requirements.txt and scripts/, plus the few tracker modules the scripts
import (stdlib + httpx only) vendored as scripts/mtgtracker/. Unzip it into
~/.claude/skills/ and put the token's .env beside SKILL.md.

Only the listed files go in, never caches or bytecode, and a .env only when
build() is given one: the one-time page right after a token is created offers
the skill with that token inside, built in memory and never stored.
"""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent  # mtgtracker/
SKILL_DIR = PACKAGE.parent / ".claude" / "skills" / "mtg-deckbuilding"
NAME = "mtg-deckbuilding"
FILENAME = f"{NAME}-skill.zip"

# The tracker modules the scripts import, as paths inside the package.
VENDORED = ("scryfall.py", "money.py", "efficiency.py", "importers/decklist_text.py")
_STAMP = (2026, 1, 1, 0, 0, 0)  # fixed timestamps: the same files make the same zip


def _lf(data: bytes) -> bytes:
    """Unix line endings, whatever the checkout has (a Windows clone can hold
    either), so the skill and its hashes are the same from every build."""
    return data.replace(b"\r\n", b"\n")


def files(env_text: str | None = None) -> list[tuple[str, bytes]]:
    """(path inside the zip, content) for everything that goes in, plus
    mtg-deckbuilding/.env when `env_text` is given."""
    return [(name, data if name.endswith("/.env") else _lf(data)) for name, data in _files(env_text)]


def _files(env_text: str | None) -> list[tuple[str, bytes]]:
    if not (SKILL_DIR / "SKILL.md").is_file():
        raise FileNotFoundError(f"the skill isn't at {SKILL_DIR}")
    out = [(f"{NAME}/SKILL.md", (SKILL_DIR / "SKILL.md").read_bytes()),
           (f"{NAME}/requirements.txt", (SKILL_DIR / "requirements.txt").read_bytes())]
    for script in sorted((SKILL_DIR / "scripts").glob("*.py")):
        out.append((f"{NAME}/scripts/{script.name}", script.read_bytes()))
    vendored = f"{NAME}/scripts/mtgtracker"
    out.append((f"{vendored}/__init__.py", b'"""Vendored from mtgtracker for the skill\'s scripts."""\n'))
    out.append((f"{vendored}/importers/__init__.py", b""))
    for rel in VENDORED:
        out.append((f"{vendored}/{rel}", (PACKAGE / rel).read_bytes()))
    if env_text is not None:
        out.append((f"{NAME}/.env", env_text.encode()))
    return out


def manifest() -> list[dict]:
    """[{path, sha256, size}] of the skill's files, as paths inside the skill
    folder ("SKILL.md", "scripts/decks.py"). Never a .env."""
    prefix = f"{NAME}/"
    return [{"path": name.removeprefix(prefix), "sha256": hashlib.sha256(data).hexdigest(),
             "size": len(data)} for name, data in files()]


def history() -> dict[str, dict[str, str]]:
    """path -> {sha256: text} of every version of that file the skill has
    ever shipped (skill_history.json, rebuilt by scripts/skill_history.py)."""
    try:
        return json.loads((PACKAGE / "skill_history.json").read_text(encoding="utf-8"))
    except OSError:
        return {}


def earlier() -> dict[str, list[str]]:
    """path -> the sha256 of every version of that file. A copy whose file
    matches one of these was never edited by its person."""
    return {path: sorted(versions) for path, versions in history().items()}


def version() -> str:
    """A short id of the skill's content: it changes when any file does."""
    digest = hashlib.sha256()
    for entry in manifest():
        digest.update(f"{entry['path']}\0{entry['sha256']}\n".encode())
    return digest.hexdigest()[:12]


def build(env_text: str | None = None) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files(env_text):
            info = zipfile.ZipInfo(name, date_time=_STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = (0o600 if name.endswith("/.env") else 0o644) << 16
            zf.writestr(info, data)
    return buffer.getvalue()
