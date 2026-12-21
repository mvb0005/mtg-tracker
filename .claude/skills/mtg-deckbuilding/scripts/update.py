"""Bring this copy of the skill up to date from the site, with the token it
already has.

    python3 scripts/update.py            # say what would change (writes nothing)
    python3 scripts/update.py --apply    # replace the changed files
    python3 scripts/update.py --json     # the same report as JSON

It compares every file here with the site's current skill (GET /api/v1/skill)
and, with --apply, downloads the zip (GET /api/v1/skill.zip) and replaces
SKILL.md, requirements.txt and the scripts that differ, and removes scripts
the site no longer ships. Your .env (the token) and .scryfall_cache are never
touched, and nothing outside this skill's folder is written.

Inside the mtgtracker repo the skill is tracked by git: update it with
`git pull` there. This script refuses to write in that case.
"""
import argparse
import hashlib
import io
import sys
import zipfile
from pathlib import Path, PurePosixPath

import _api
from _common import emit_json

SKILL_DIR = _api.SKILL_DIR
KEEP = (".env", ".scryfall_cache")  # never replaced, never removed
MAX_BYTES = 5_000_000  # the skill is well under 1 MB


def in_repo(skill_dir: Path) -> bool:
    """Whether this copy is the one in the tracker's repo (git owns it)."""
    parts = skill_dir.resolve().parts
    return (len(parts) >= 3 and parts[-3:-1] == (".claude", "skills")
            and (skill_dir.resolve().parents[2] / "pyproject.toml").is_file())


def safe_path(rel: str) -> PurePosixPath:
    """A manifest or zip path as a path inside the skill folder, or
    ValueError: nothing absolute, no '..', and never the token or the cache."""
    path = PurePosixPath(rel)
    if path.is_absolute() or not path.parts or ".." in path.parts or "\\" in rel or ":" in rel:
        raise ValueError(f"unsafe path from the site: {rel!r}")
    if path.parts[0] in KEEP or path.name == ".env":
        raise ValueError(f"the site's skill names a file this script never writes: {rel!r}")
    return path


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def shipped_here(skill_dir: Path) -> set[str]:
    """The files of this copy the site could have shipped: SKILL.md,
    requirements.txt, and the .py files under scripts/."""
    found = {name for name in ("SKILL.md", "requirements.txt") if (skill_dir / name).is_file()}
    scripts = skill_dir / "scripts"
    for path in scripts.rglob("*.py"):
        rel = path.relative_to(skill_dir).as_posix()
        if "__pycache__" not in path.parts and ".scryfall_cache" not in path.parts:
            found.add(rel)
    return found


def compare(skill_dir: Path, manifest: dict) -> dict:
    """{version, changed, added, removed, up_to_date}: this copy against the
    site's manifest, as paths inside the skill folder."""
    wanted = {safe_path(f["path"]).as_posix(): f["sha256"] for f in manifest["files"]}
    changed, added = [], []
    for rel, sha in sorted(wanted.items()):
        have = _sha(skill_dir / rel)
        if have is None:
            added.append(rel)
        elif have != sha:
            changed.append(rel)
    removed = sorted(shipped_here(skill_dir) - set(wanted))
    return {"version": manifest["version"], "changed": changed, "added": added, "removed": removed,
            "up_to_date": not (changed or added or removed)}


def apply(skill_dir: Path, plan: dict, archive: bytes, manifest: dict) -> None:
    """Write the plan's changed and added files from the zip, checked against
    the manifest's hashes first, then remove the dropped ones. Everything is
    read and checked before the first write."""
    if len(archive) > MAX_BYTES:
        raise ValueError("the download is far larger than the skill should be")
    wanted = {safe_path(f["path"]).as_posix(): f["sha256"] for f in manifest["files"]}
    prefix = manifest["name"] + "/"
    new: dict[str, bytes] = {}
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for rel in (*plan["changed"], *plan["added"]):
            data = zf.read(prefix + rel)
            if hashlib.sha256(data).hexdigest() != wanted[rel]:
                raise ValueError(f"{rel} in the download doesn't match the site's list; try again")
            new[rel] = data
    for rel, data in new.items():
        target = skill_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        part = target.with_name(target.name + ".part")
        part.write_bytes(data)
        part.replace(target)
    for rel in plan["removed"]:
        (skill_dir / safe_path(rel)).unlink(missing_ok=True)


def main(argv: list[str], skill_dir: Path | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true", help="replace the changed files (default: only report)")
    ap.add_argument("--json", action="store_true", help="the report as JSON")
    args = ap.parse_args(argv)
    skill_dir = skill_dir or SKILL_DIR
    manifest = _api.get("/skill")
    try:
        plan = compare(skill_dir, manifest)
        plan["applied"] = False
        if args.apply and not plan["up_to_date"]:
            if in_repo(skill_dir):
                sys.exit("update: this copy is in the mtgtracker repo; update it with git pull there")
            apply(skill_dir, plan, _api.download("/skill.zip"), manifest)
            plan["applied"] = True
    except (ValueError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit(f"update: {exc}")
    if args.json:
        emit_json(plan)
        return
    if plan["up_to_date"]:
        print(f"up to date (version {plan['version']})")
        return
    for word, key in (("changed", "changed"), ("new", "added"), ("no longer shipped", "removed")):
        for rel in plan[key]:
            print(f"  {word}: {rel}")
    n = len(plan["changed"]) + len(plan["added"]) + len(plan["removed"])
    if plan["applied"]:
        print(f"updated {n} file(s) to version {plan['version']}; your .env was not touched")
        if "requirements.txt" in (*plan["changed"], *plan["added"]):
            print("requirements.txt changed: run python3 -m pip install -r requirements.txt")
    else:
        print(f"{n} file(s) differ from the site's version {plan['version']}; --apply updates them")


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"update: {exc}")
