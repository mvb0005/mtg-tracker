"""The deckbuilding skill, packaged for someone else's agent.

/profile offers .claude/skills/mtg-deckbuilding as a zip that runs outside
this repo: SKILL.md and scripts/, plus the few tracker modules the scripts
import (stdlib + httpx only) vendored as scripts/mtgtracker/. Unzip it into
~/.claude/skills/ and put the agent credential's .env beside SKILL.md.

Only the listed files go in: never a .env, caches or bytecode.
"""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent  # mtgtracker/
SKILL_DIR = PACKAGE.parent / ".claude" / "skills" / "mtg-deckbuilding"
NAME = "mtg-deckbuilding"
FILENAME = f"{NAME}-skill.zip"

# The tracker modules the scripts import, as paths inside the package.
VENDORED = ("scryfall.py", "money.py", "importers/decklist_text.py")
_STAMP = (2026, 1, 1, 0, 0, 0)  # fixed timestamps: the same files make the same zip


def files() -> list[tuple[str, bytes]]:
    """(path inside the zip, content) for everything that goes in."""
    if not (SKILL_DIR / "SKILL.md").is_file():
        raise FileNotFoundError(f"the skill isn't at {SKILL_DIR}")
    out = [(f"{NAME}/SKILL.md", (SKILL_DIR / "SKILL.md").read_bytes())]
    for script in sorted((SKILL_DIR / "scripts").glob("*.py")):
        out.append((f"{NAME}/scripts/{script.name}", script.read_bytes()))
    vendored = f"{NAME}/scripts/mtgtracker"
    out.append((f"{vendored}/__init__.py", b'"""Vendored from mtgtracker for the skill\'s scripts."""\n'))
    out.append((f"{vendored}/importers/__init__.py", b""))
    for rel in VENDORED:
        out.append((f"{vendored}/{rel}", (PACKAGE / rel).read_bytes()))
    return out


def build() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files():
            info = zipfile.ZipInfo(name, date_time=_STAMP)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, data)
    return buffer.getvalue()
