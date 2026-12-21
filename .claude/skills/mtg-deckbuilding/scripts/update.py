"""Bring this copy of the skill up to date from the site, keeping your own
edits: the site's version is merged into your files with git, on your machine.

    python3 scripts/update.py            # say what would change (writes nothing)
    python3 scripts/update.py --apply    # merge the site's version into this copy
    python3 scripts/update.py --json     # the same report as JSON
    python3 NEW/scripts/update.py --apply --dir OLD   # update another copy (one too old to have this script)

Nothing is ever uploaded: the site only hands out its current skill (GET
/api/v1/skill and /skill.zip), and your edits stay on your machine.

--apply makes this folder a git repository of its own (if it isn't one) with
two branches: `upstream` holds the site's versions, untouched, and your
branch holds your copy. A folder that already is a git repository keeps its
history and branches: `upstream` is added beside them and merged into the
branch you are on. Each update commits your current files, commits the
site's version on `upstream`, and merges it into your branch:
- a file you never changed is simply replaced;
- a file you edited is merged, your edits kept;
- where both changed the same lines, git leaves conflict markers
  (<<<<<<< yours, ======= , >>>>>>> upstream) and this script lists the files
  and exits with status 3. Ask the person which side they want for each
  conflict, edit the files, then `git add -A && git commit` in this folder.
  `git merge --abort` puts everything back as it was before the update.

Your .env (the token) and .scryfall_cache are never read, committed or
changed. Without git installed, --apply replaces only the files you never
edited and lists the rest; --overwrite replaces those too, losing your edits.

Inside the mtgtracker repo the skill is tracked by that repo: update it with
`git pull` there. This script refuses to write in that case.
"""
import argparse
import difflib
import hashlib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path, PurePosixPath

import _api
from _common import emit_json

KEEP = (".env", ".scryfall_cache")  # never replaced, never removed, never committed
EXCLUDE = ".env\n.env.*\n.scryfall_cache/\n__pycache__/\n*.pyc\n*.part\n"
MAX_BYTES = 5_000_000  # the skill is well under 1 MB
UPSTREAM = "upstream"
CONFLICTS = 3  # exit status when the merge needs the person


class UpdateError(Exception):
    """The update can't go on; the message is safe to show."""


def in_repo(skill_dir: Path) -> bool:
    """Whether this copy is the one in the tracker's repo (that repo's git owns it)."""
    real = skill_dir.resolve()
    return (len(real.parts) >= 3 and real.parts[-3:-1] == (".claude", "skills")
            and (real.parents[2] / "pyproject.toml").is_file())


def safe_path(rel: str) -> PurePosixPath:
    """A manifest or zip path as a path inside the skill folder, or
    ValueError: nothing absolute, no '..', and never the token or the cache."""
    path = PurePosixPath(rel)
    if path.is_absolute() or not path.parts or ".." in path.parts or "\\" in rel or ":" in rel:
        raise ValueError(f"unsafe path from the site: {rel!r}")
    if path.parts[0] in KEEP or path.name == ".env" or ".git" in path.parts:
        raise ValueError(f"the site's skill names a file this script never writes: {rel!r}")
    return path


def _lf(data: bytes) -> bytes:
    """Unix line endings. The site's skill has them; a copy unpacked or
    checked out on Windows may not, and that alone is not an edit."""
    return data.replace(b"\r\n", b"\n")


def _hash(data: bytes) -> str:
    return hashlib.sha256(_lf(data)).hexdigest()


def _sha(path: Path) -> str | None:
    try:
        return _hash(path.read_bytes())
    except OSError:
        return None


def shipped_here(skill_dir: Path) -> set[str]:
    """The files of this copy the site could have shipped: SKILL.md,
    requirements.txt, and the .py files under scripts/."""
    found = {name for name in ("SKILL.md", "requirements.txt") if (skill_dir / name).is_file()}
    for path in (skill_dir / "scripts").rglob("*.py"):
        if "__pycache__" not in path.parts and ".scryfall_cache" not in path.parts:
            found.add(path.relative_to(skill_dir).as_posix())
    return found


def compare(skill_dir: Path, manifest: dict) -> dict:
    """This copy against the site's manifest, as paths inside the skill
    folder: {version, changed, added, removed, edited, up_to_date}. `edited`
    are the changed or removed files whose content here is no version the
    site ever shipped, so they hold the person's own edits."""
    wanted = {safe_path(f["path"]).as_posix(): f["sha256"] for f in manifest["files"]}
    earlier = manifest.get("earlier") or {}
    changed, added, edited = [], [], []
    for rel, sha in sorted(wanted.items()):
        have = _sha(skill_dir / rel)
        if have is None:
            added.append(rel)
        elif have != sha:
            changed.append(rel)
            if have not in earlier.get(rel, ()):
                edited.append(rel)
    removed = sorted(shipped_here(skill_dir) - set(wanted))
    edited += [rel for rel in removed if _sha(skill_dir / rel) not in earlier.get(rel, ())]
    return {"version": manifest["version"], "changed": changed, "added": added, "removed": removed,
            "edited": sorted(edited), "up_to_date": not (changed or added or removed)}


def read_archive(archive: bytes, manifest: dict) -> dict[str, bytes]:
    """path -> content of every file of the site's skill, each checked
    against the manifest's hash."""
    if len(archive) > MAX_BYTES:
        raise UpdateError("the download is far larger than the skill should be")
    prefix = manifest["name"] + "/"
    files = {}
    with zipfile.ZipFile(io.BytesIO(archive)) as zf:
        for entry in manifest["files"]:
            rel = safe_path(entry["path"]).as_posix()
            data = zf.read(prefix + rel)
            if hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise UpdateError(f"{rel} in the download doesn't match the site's list; try again")
            files[rel] = data
    return files


def _write(skill_dir: Path, rel: str, data: bytes) -> None:
    target = skill_dir / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_name(target.name + ".part")
    part.write_bytes(data)
    part.replace(target)


def replace_files(skill_dir: Path, plan: dict, files: dict[str, bytes], *, overwrite: bool) -> list[str]:
    """Without git: replace the files the person never edited and remove the
    dropped ones; edited files are left alone unless `overwrite`. Returns the
    files left for the person."""
    skip = set() if overwrite else set(plan["edited"])
    for rel in (*plan["changed"], *plan["added"]):
        if rel not in skip:
            _write(skill_dir, rel, files[rel])
    for rel in plan["removed"]:
        if rel not in skip:
            (skill_dir / safe_path(rel)).unlink(missing_ok=True)
    return sorted(skip)


# --- the merge, with git ----------------------------------------------------------------------

class Git:
    """git in the skill folder's own repository, never a parent one."""

    def __init__(self, skill_dir: Path):
        self.dir = skill_dir
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env |= {"GIT_DIR": str(skill_dir / ".git"), "GIT_WORK_TREE": str(skill_dir),
                     "GIT_TERMINAL_PROMPT": "0"}

    def __call__(self, *args: str, data: bytes | None = None, check: bool = True, index: Path | None = None):
        env = {**self.env, "GIT_INDEX_FILE": str(index)} if index else self.env
        done = subprocess.run(
            ["git", "-c", "core.autocrlf=false", "-c", "user.name=mtg-deckbuilding update",
             "-c", "user.email=update@skill.invalid", "-c", "commit.gpgsign=false", *args],
            cwd=self.dir, env=env, input=data, capture_output=True,
        )
        if check and done.returncode:
            raise UpdateError(f"git {args[0]} failed: {done.stderr.decode(errors='replace').strip()[:300]}")
        return done

    def out(self, *args: str, **kwargs) -> str:
        return self(*args, **kwargs).stdout.decode().strip()

    def has(self, ref: str) -> bool:
        return self("rev-parse", "--verify", "-q", ref, check=False).returncode == 0

    def tree_of(self, files: dict[str, bytes]) -> str:
        """A tree object holding exactly these files; the work tree and the
        real index are not touched."""
        with tempfile.TemporaryDirectory() as tmp:
            index = Path(tmp) / "index"
            for rel, data in sorted(files.items()):
                blob = self.out("hash-object", "-w", "--stdin", data=_lf(data))
                self("update-index", "--add", "--cacheinfo", f"100644,{blob},{rel}", index=index)
            if not files:
                self("read-tree", "--empty", index=index)
            return self.out("write-tree", index=index)

    def commit_tree(self, tree: str, message: str, *parents: str) -> str:
        args = [arg for parent in parents for arg in ("-p", parent)]
        return self.out("commit-tree", tree, *args, "-m", message)

    def merge_from_base(self, base_tree: str, theirs: str, message: str) -> None:
        """Merge commit `theirs` into HEAD with `base_tree` as their common
        ancestor. Used instead of `git merge` for two reasons: a person's own
        repository shares no commit with `upstream` on its first update, and
        their files may be committed with Windows line endings, which must
        not make every line a conflict (the three sides are compared with
        Unix ones). Leaves the same state as `git merge`: a merge commit, or
        conflicts with markers and MERGE_HEAD (so `git commit` finishes it
        and `git merge --abort` undoes it)."""
        git_dir = self.dir / ".git"
        self("update-index", "-q", "--refresh", check=False)  # so unchanged files count as up to date
        self("read-tree", "-m", "-u", "--aggressive", base_tree, "HEAD", theirs)
        stages: dict[str, dict[int, str]] = {}
        for line in filter(None, self("ls-files", "-u", "-z").stdout.decode().split("\0")):
            meta, rel = line.split("\t", 1)
            _mode, blob, stage = meta.split()
            stages.setdefault(rel, {})[int(stage)] = blob
        with tempfile.TemporaryDirectory() as tmp:
            for rel, blobs in stages.items():
                if 2 not in blobs or 3 not in blobs:
                    continue  # changed on one side, deleted on the other: the person decides
                parts = []
                for stage in (2, 1, 3):
                    part = Path(tmp) / f"stage{stage}"
                    blob = self("cat-file", "blob", blobs[stage]).stdout if stage in blobs else b""
                    part.write_bytes(_lf(blob))
                    parts.append(str(part))
                done = self("merge-file", "-p", "-L", "HEAD", "-L", "base", "-L", UPSTREAM, *parts,
                            check=False)
                if done.returncode < 0 or done.returncode > 127:
                    raise UpdateError(f"git merge-file failed on {rel}")
                _write(self.dir, rel, done.stdout)
                if done.returncode == 0:
                    self("add", "--", rel)
        (git_dir / "MERGE_HEAD").write_bytes((self.out("rev-parse", theirs) + "\n").encode())
        (git_dir / "MERGE_MSG").write_bytes((message + "\n").encode())
        if not self.unmerged():
            self("commit", "-q", "--no-edit")

    def unmerged(self) -> list[str]:
        return [line for line in self.out("diff", "--name-only", "--diff-filter=U").splitlines() if line]


def closest_version(mine: bytes, versions: list[dict]) -> bytes | None:
    """Of the versions the site shipped of a file, the one most like the
    person's edited copy: the best guess at what their edit started from."""
    try:
        lines = _lf(mine).decode().splitlines()
    except UnicodeDecodeError:
        return None
    best, best_ratio = None, 0.0
    for version in versions:
        ratio = difflib.SequenceMatcher(None, lines, version["text"].splitlines(), autojunk=False).ratio()
        if ratio > best_ratio:
            best, best_ratio = version["text"].encode(), ratio
    return best


def base_files(mine: dict[str, bytes], manifest: dict) -> dict[str, bytes]:
    """What this copy looked like before its person touched it, as far as the
    site can tell: a file that is some shipped version is itself; an edited
    one is the shipped version closest to it (asked from the site); a file
    the skill never had isn't in the base."""
    earlier = manifest.get("earlier") or {}
    base = {}
    for rel, data in mine.items():
        if rel not in earlier:
            continue
        if _hash(data) in earlier[rel]:
            base[rel] = data
            continue
        try:
            versions = _api.request("GET", "/skill/history", params={"path": rel})["versions"]
        except _api.ApiError:
            continue  # an older site: no base, so differences show as conflicts
        guess = closest_version(data, versions)
        if guess is not None:
            base[rel] = guess
    return base


def _local_files(git: Git) -> dict[str, bytes]:
    """Every file of this copy git would track (the token and caches are excluded)."""
    listed = git("ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout.decode()
    files = {}
    for rel in filter(None, listed.split("\0")):
        path = git.dir / rel
        if path.is_file() and not path.is_symlink():
            files[rel] = path.read_bytes()
    return files


def merge(skill_dir: Path, manifest: dict, files: dict[str, bytes]) -> dict:
    """Commit this copy, put the site's version on `upstream`, merge it in.
    Returns {merged, conflicts}."""
    git = Git(skill_dir)
    version = manifest["version"]
    if not (skill_dir / ".git").exists():
        git("init", "-q", "-b", "main")
        # Line endings are not edits: store Unix ones, whatever the files on disk have.
        attributes = skill_dir / ".git" / "info" / "attributes"
        attributes.parent.mkdir(parents=True, exist_ok=True)
        attributes.write_bytes(b"* text=auto eol=lf\n")
    exclude = skill_dir / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    if EXCLUDE not in (exclude.read_text() if exclude.exists() else ""):
        with exclude.open("a", newline="\n") as f:
            f.write(EXCLUDE)
    if (skill_dir / ".git" / "MERGE_HEAD").exists():
        raise UpdateError("an earlier update's merge is unfinished here: " + ", ".join(git.unmerged())
                          + ". Resolve those and `git add -A && git commit`, or `git merge --abort`")

    mine = _local_files(git)
    if not git.has("HEAD"):
        # First update of a copy with no history. The base is this copy as
        # the site shipped it (base_files); the person's own edits are a
        # commit on top, so the merge sees exactly what they changed.
        known = base_files(mine, manifest)
        base = git.commit_tree(git.tree_of(known),
                               "The site's skill, as this copy had it before its first update")
        head = base
        if mine != known:
            head = git.commit_tree(git.tree_of(mine), "My copy before the first update", base)
        git("update-ref", "HEAD", head)
        git("read-tree", head)  # the index now matches the files on disk
        if not git.has(UPSTREAM):
            git("update-ref", f"refs/heads/{UPSTREAM}", base)
    else:
        git("add", "-A")
        if git("diff", "--cached", "--quiet", check=False).returncode:
            git("commit", "-q", "-m", f"My changes before updating to {version}")
    message = f"Update to the site's version {version}"
    if not git.has(UPSTREAM):
        # The person made this a repository themselves: keep their history
        # and add `upstream` beside it. Nothing in their history is the site's
        # version, so the first merge names its base (base_files), kept as
        # the first commit of `upstream`.
        base = git.commit_tree(git.tree_of(base_files(_local_files(git), manifest)),
                               "The site's skill, as this copy had it before its first update")
        git("update-ref", f"refs/heads/{UPSTREAM}", base)

    tree = git.tree_of(files)
    tip = git.out("rev-parse", UPSTREAM)
    if git.out("rev-parse", f"{UPSTREAM}^{{tree}}") != tree:
        tip = git.commit_tree(tree, f"The site's skill, version {version}", tip)
        git("update-ref", f"refs/heads/{UPSTREAM}", tip)
    if git("merge-base", "--is-ancestor", UPSTREAM, "HEAD", check=False).returncode == 0:
        return {"merged": True, "conflicts": []}  # already merged
    common = git("merge-base", "HEAD", UPSTREAM, check=False)
    if common.returncode == 0:
        base = common.stdout.decode().strip()
    else:
        # Their own history, not yet joined to `upstream` (a first update, or
        # one that was aborted): merge from upstream's first commit, the base.
        base = git.out("rev-list", "--max-parents=0", UPSTREAM).splitlines()[-1]
    git.merge_from_base(git.out("rev-parse", f"{base}^{{tree}}"), tip, message)
    conflicts = git.unmerged()
    return {"merged": not conflicts, "conflicts": conflicts}


def parent_repo(skill_dir: Path) -> str | None:
    """The git repository this folder is a subfolder of, when it has no .git
    of its own (say, a whole ~/.claude kept in git). That repository is the
    person's; this script doesn't commit to it or nest another inside it."""
    if (skill_dir / ".git").exists() or shutil.which("git") is None:
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=skill_dir, env=env,
                          capture_output=True)
    top = done.stdout.decode().strip() if done.returncode == 0 else ""
    return str(Path(top)) if top else None


def already_merged(skill_dir: Path, version: str) -> bool:
    """Whether this copy's repository has the site's `version` on `upstream`
    and merged into the person's branch (their own edits may still differ)."""
    if not (skill_dir / ".git").exists() or shutil.which("git") is None:
        return False
    git = Git(skill_dir)
    if not git.has(UPSTREAM) or (skill_dir / ".git" / "MERGE_HEAD").exists():
        return False
    subject = git.out("log", "-1", "--format=%s", UPSTREAM, check=False)
    return (subject.endswith(f"version {version}")
            and git("merge-base", "--is-ancestor", UPSTREAM, "HEAD", check=False).returncode == 0)


# --- command line -----------------------------------------------------------------------------

def run(skill_dir: Path, *, apply: bool, overwrite: bool = False) -> dict:
    manifest = _api.get("/skill")
    plan = compare(skill_dir, manifest)
    plan |= {"applied": False, "conflicts": [], "left": [], "method": None}
    if not plan["up_to_date"] and already_merged(skill_dir, plan["version"]):
        plan["up_to_date"] = True  # what still differs is the person's own edits, kept by the merge
    if not apply or plan["up_to_date"]:
        return plan
    if in_repo(skill_dir):
        raise UpdateError("this copy is in the mtgtracker repo; update it with git pull there")
    files = read_archive(_api.download("/skill.zip"), manifest)
    plan["inside_repo"] = None if overwrite else parent_repo(skill_dir)
    if overwrite or shutil.which("git") is None or plan["inside_repo"]:
        plan["left"] = replace_files(skill_dir, plan, files, overwrite=overwrite)
        plan |= {"applied": True, "method": "overwrite" if overwrite else "replace-unedited"}
    else:
        result = merge(skill_dir, manifest, files)
        plan |= {"applied": True, "method": "git-merge", "conflicts": result["conflicts"]}
    return plan


def render(plan: dict) -> str:
    if plan["up_to_date"]:
        mine = sorted({*plan["changed"], *plan["removed"]})
        kept = f"; your own edits are kept in {', '.join(mine)}" if mine else ""
        return f"up to date (version {plan['version']}{kept})"
    out = []
    for word, key in (("changed", "changed"), ("new", "added"), ("no longer shipped", "removed")):
        out += [f"  {word}: {rel}{' (you edited it)' if rel in plan['edited'] else ''}" for rel in plan[key]]
    n = len(plan["changed"]) + len(plan["added"]) + len(plan["removed"])
    version = plan["version"]
    if not plan["applied"]:
        out.append(f"{n} file(s) differ from the site's version {version}; --apply merges it in")
        if plan["edited"]:
            out.append(f"{len(plan['edited'])} of them hold your own edits: --apply keeps those and merges")
    elif plan["conflicts"]:
        out += ["", f"MERGE CONFLICTS in {len(plan['conflicts'])} file(s): your edits and the site's version"
                " changed the same lines.", *[f"  conflict: {rel}" for rel in plan["conflicts"]],
                "Each has markers: <<<<<<< (yours) ======= (the site's) >>>>>>> upstream.",
                "Ask the person which side they want for each one (or how to combine them), edit the",
                "files so no markers are left, then run in the skill folder:",
                "  git add -A && git commit --no-edit",
                "To go back to how it was before the update: git merge --abort"]
    elif plan["left"] and plan.get("inside_repo"):
        out += ["", f"updated to version {version}, except these, which hold your own edits:",
                *[f"  kept yours: {rel}" for rel in plan["left"]],
                f"This folder is part of your git repository at {plan['inside_repo']}, so this script",
                "doesn't commit or merge here. Review the update with git diff there. For the files above,",
                "ask the person: keep theirs, or take the site's (--apply --overwrite) and redo the edit."]
    elif plan["left"]:
        out += ["", f"updated to version {version}, except these, which hold your own edits (git isn't"
                " installed, so they can't be merged):", *[f"  kept yours: {rel}" for rel in plan["left"]],
                "Install git and run --apply again to merge them, or --overwrite to take the site's version."]
    else:
        how = "merged into your copy" if plan["method"] == "git-merge" else "files replaced"
        out.append(f"updated to version {version} ({how}); your .env was not touched")
    if plan["applied"] and "requirements.txt" in (*plan["changed"], *plan["added"]):
        out.append("requirements.txt changed: run python3 -m pip install -r requirements.txt")
    return "\n".join(out)


def main(argv: list[str], skill_dir: Path | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--apply", action="store_true",
                    help="merge the site's version in (default: only report)")
    ap.add_argument("--overwrite", action="store_true",
                    help="with --apply: replace every file with the site's, losing your edits")
    ap.add_argument("--dir",
                    help="the skill folder to update, with its .env (default: the one this script is in)")
    ap.add_argument("--json", action="store_true", help="the report as JSON")
    args = ap.parse_args(argv)
    if args.overwrite and not args.apply:
        ap.error("--overwrite goes with --apply")
    if args.dir:
        skill_dir = Path(args.dir).expanduser()
        if not (skill_dir / "SKILL.md").is_file():
            sys.exit(f"update: {skill_dir} doesn't look like the skill's folder (no SKILL.md)")
        if _api._config is None:  # that copy's own token, not this script's folder's
            _api.set_client(None, _api.load_config(env_file=skill_dir / ".env"))
    skill_dir = skill_dir or _api.SKILL_DIR
    try:
        plan = run(skill_dir, apply=args.apply, overwrite=args.overwrite)
    except (UpdateError, ValueError, KeyError, zipfile.BadZipFile) as exc:
        sys.exit(f"update: {exc}")
    if args.json:
        emit_json(plan)
    else:
        print(render(plan))
    if plan["conflicts"]:
        sys.exit(CONFLICTS)


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except _api.ApiError as exc:
        sys.exit(f"update: {exc}")
