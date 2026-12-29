# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""The skill over the API (GET /api/v1/skill, /skill.zip) and the skill's own
update.py: a downloaded copy brings itself up to date and keeps its token."""

import hashlib
import io
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from mtgtracker import skillpack

SCRIPTS = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "mtg-deckbuilding" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import _api  # noqa: E402
import update  # noqa: E402

from tests.test_api import API, CLIENT_ID, person, snapshot, system, two_users, world  # noqa: E402, F401

ENV = "MTG_BASE_URL=https://mtg.example\nCF_ACCESS_CLIENT_SECRET=keep-me\n"


@pytest.fixture(autouse=True)
def _reset_client():
    yield
    _api.set_client(None, None)


@pytest.fixture
def copy(tmp_path):
    """A downloaded copy of the skill, with a token beside SKILL.md."""
    with zipfile.ZipFile(io.BytesIO(skillpack.build())) as zf:
        zf.extractall(tmp_path)
    skill = tmp_path / skillpack.NAME
    (skill / ".env").write_text(ENV)
    (skill / "scripts" / ".scryfall_cache").mkdir()
    (skill / "scripts" / ".scryfall_cache" / "x.json").write_text("[]")
    return skill


def _use(world):
    _api.set_client(system(world), _api.Config("http://testserver", "", "", "1", CLIENT_ID))


def test_the_manifest_lists_every_file_and_the_zip_matches_it(world):
    client = system(world)
    client.get(f"{API}/me")
    before = snapshot(world, skip=("service_credentials",))
    manifest = client.get(f"{API}/skill").json()
    assert (manifest["name"], manifest["version"]) == ("mtg-deckbuilding", skillpack.version())
    assert manifest["download"] == "/api/v1/skill.zip"
    assert manifest["earlier"] == skillpack.earlier()
    past = client.get(f"{API}/skill/history", params={"path": "scripts/decks.py"}).json()
    assert {v["sha256"] for v in past["versions"]} == set(manifest["earlier"]["scripts/decks.py"])
    assert all(hashlib.sha256(v["text"].encode()).hexdigest() == v["sha256"] for v in past["versions"])
    assert client.get(f"{API}/skill/history", params={"path": "../.env"}).status_code == 404
    paths = [f["path"] for f in manifest["files"]]
    assert {"SKILL.md", "requirements.txt", "scripts/update.py",
            "scripts/mtgtracker/scryfall.py"} <= set(paths)
    assert not any(".env" in p for p in paths)

    resp = client.get(f"{API}/skill.zip")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["x-skill-version"] == manifest["version"]
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        assert sorted(zf.namelist()) == sorted(f"mtg-deckbuilding/{p}" for p in paths)
        for entry in manifest["files"]:
            data = zf.read(f"mtg-deckbuilding/{entry['path']}")
            assert (hashlib.sha256(data).hexdigest(), len(data)) == (entry["sha256"], entry["size"])
    # A friend's own token gets it too, and reading it writes nothing.
    assert person(world, world["friend"].id).get(f"{API}/skill").json()["version"] == manifest["version"]
    assert snapshot(world, skip=("service_credentials",)) == before
    spec = client.get(f"{API}/openapi.json").json()
    assert {"/api/v1/skill", "/api/v1/skill.zip"} <= set(spec["paths"])


def test_the_version_changes_when_a_file_does(monkeypatch):
    before = skillpack.version()
    real = skillpack.files
    monkeypatch.setattr(skillpack, "files", lambda env_text=None: [
        (name, data + b"\n# changed" if name.endswith("decks.py") else data) for name, data in real()])
    assert skillpack.version() != before


def _git(copy, *args):
    done = subprocess.run(["git", "-C", str(copy), *args], capture_output=True, text=True, check=True)
    return done.stdout.strip()


def _site_changes(monkeypatch, name, change):
    """The site's skill from now on: `change(text)` applied to one script."""
    real = skillpack.files

    def files(env_text=None):
        return [(path, change(data.decode()).encode() if path.endswith("/" + name) else data)
                for path, data in real(env_text)]
    monkeypatch.setattr(skillpack, "files", files)


def _knows(monkeypatch, path, *contents):
    """The site remembers these as earlier versions of `path`."""
    real = skillpack.history()
    known = {hashlib.sha256(c.encode()).hexdigest(): c for c in contents}
    monkeypatch.setattr(skillpack, "history", lambda: {**real, path: {**real.get(path, {}), **known}})


def test_the_report_writes_nothing_and_says_which_files_are_the_persons(world, copy, monkeypatch, capsys):
    _use(world)
    update.main([], skill_dir=copy)
    assert capsys.readouterr().out == f"up to date (version {skillpack.version()})\n"

    _knows(monkeypatch, "scripts/decks.py", "# an old version\n")
    _knows(monkeypatch, "scripts/retired.py", "# the site dropped this\n")
    (copy / "scripts" / "decks.py").write_text("# an old version\n")
    (copy / "scripts" / "cards.py").write_text("# my own rewrite\n")
    (copy / "scripts" / "analyze.py").unlink()
    (copy / "scripts" / "retired.py").write_text("# the site dropped this\n")
    update.main([], skill_dir=copy)
    out = capsys.readouterr().out
    assert "  changed: scripts/cards.py (you edited it)\n" in out
    assert "  changed: scripts/decks.py\n" in out
    assert "  new: scripts/analyze.py\n" in out
    assert "  no longer shipped: scripts/retired.py\n" in out
    assert "4 file(s) differ" in out
    assert "1 of them hold your own edits" in out
    assert (copy / "scripts" / "decks.py").read_text() == "# an old version\n"
    assert not (copy / ".git").exists()
    update.main(["--json"], skill_dir=copy)
    assert json.loads(capsys.readouterr().out)["edited"] == ["scripts/cards.py"]


def test_first_update_of_an_unedited_old_copy_just_takes_the_new_version(world, copy, monkeypatch, capsys):
    _use(world)
    current = (copy / "scripts" / "decks.py").read_bytes()
    _knows(monkeypatch, "scripts/decks.py", "# an old version\n")
    _knows(monkeypatch, "scripts/retired.py", "# the site dropped this\n")
    (copy / "scripts" / "decks.py").write_text("# an old version\n")
    (copy / "scripts" / "analyze.py").unlink()
    (copy / "scripts" / "retired.py").write_text("# the site dropped this\n")
    (copy / "my-notes.txt").write_text("mine")

    update.main(["--apply"], skill_dir=copy)
    out = capsys.readouterr().out
    assert f"updated to version {skillpack.version()} (merged into your copy)" in out
    assert (copy / "scripts" / "decks.py").read_bytes() == current
    assert (copy / "scripts" / "analyze.py").is_file()
    assert not (copy / "scripts" / "retired.py").exists()
    # The person's own file is kept (and committed on their branch); the token and cache never are.
    assert (copy / "my-notes.txt").read_text() == "mine"
    assert (copy / ".env").read_text() == ENV
    assert (copy / "scripts" / ".scryfall_cache" / "x.json").read_text() == "[]"
    tracked = _git(copy, "ls-files").splitlines()
    assert "my-notes.txt" in tracked
    assert "scripts/decks.py" in tracked
    assert not [f for f in tracked if ".env" in f or ".scryfall_cache" in f]
    assert "keep-me" not in _git(copy, "log", "-p", "--all")
    assert set(_git(copy, "branch", "--format=%(refname:short)").split()) == {"main", "upstream"}
    assert _git(copy, "status", "--porcelain") == ""
    # upstream is exactly the site's skill.
    assert sorted(_git(copy, "ls-tree", "-r", "--name-only", "upstream").splitlines()) == sorted(
        entry["path"] for entry in skillpack.manifest())
    update.main(["--apply"], skill_dir=copy)
    assert capsys.readouterr().out.startswith("up to date")


def test_later_updates_merge_the_sites_changes_with_the_persons_edits(world, copy, monkeypatch, capsys):
    _use(world)
    (copy / "scripts" / "decks.py").write_text("# an older decks.py\n")
    _knows(monkeypatch, "scripts/decks.py", "# an older decks.py\n")
    update.main(["--apply"], skill_dir=copy)  # sets up the repository
    capsys.readouterr()

    decks = copy / "scripts" / "decks.py"
    decks.write_text(decks.read_text() + "\n# my own helper, at the end\n")
    _site_changes(monkeypatch, "decks.py", lambda text: "# a new first line from the site\n" + text)
    update.main(["--apply"], skill_dir=copy)
    assert "(merged into your copy)" in capsys.readouterr().out
    merged = decks.read_text()
    assert merged.startswith("# a new first line from the site\n")  # the site's change...
    assert merged.endswith("\n# my own helper, at the end\n")  # ...and the person's, both kept
    assert "<<<<<<<" not in merged
    assert _git(copy, "status", "--porcelain") == ""
    assert "My changes before updating to" in _git(copy, "log", "--format=%s")


def test_a_conflict_is_left_for_the_person_and_can_be_undone(world, copy, monkeypatch, capsys):
    _use(world)
    (copy / "scripts" / "cards.py").write_text("# an older cards.py\n")
    _knows(monkeypatch, "scripts/cards.py", "# an older cards.py\n")
    update.main(["--apply"], skill_dir=copy)
    capsys.readouterr()

    decks = copy / "scripts" / "decks.py"
    decks.write_text("MY FIRST LINE\n" + decks.read_text().split("\n", 1)[1])
    mine = decks.read_text()
    _site_changes(monkeypatch, "decks.py", lambda text: "THE SITE'S FIRST LINE\n" + text.split("\n", 1)[1])
    with pytest.raises(SystemExit) as stopped:
        update.main(["--apply"], skill_dir=copy)
    assert stopped.value.code == update.CONFLICTS
    out = capsys.readouterr().out
    assert "MERGE CONFLICTS in 1 file(s)" in out
    assert "  conflict: scripts/decks.py\n" in out
    assert "Ask the person which side they want" in out
    text = decks.read_text()
    assert "<<<<<<< HEAD\nMY FIRST LINE\n=======\nTHE SITE'S FIRST LINE\n>>>>>>> upstream\n" in text
    assert (copy / ".env").read_text() == ENV
    # A second run doesn't pile on: it says the merge is unfinished.
    with pytest.raises(SystemExit, match=r"unfinished here: scripts/decks\.py"):
        update.main(["--apply"], skill_dir=copy)
    _git(copy, "merge", "--abort")
    assert decks.read_text() == mine
    # Resolved by the person: taking their line, the update completes.
    with pytest.raises(SystemExit):
        update.main(["--apply"], skill_dir=copy)
    capsys.readouterr()
    decks.write_text(mine)
    _git(copy, "add", "-A")
    _git(copy, "-c", "user.name=t", "-c", "user.email=t@t.invalid", "commit", "--no-edit")
    update.main(["--apply"], skill_dir=copy)
    assert capsys.readouterr().out == (
        f"up to date (version {skillpack.version()}; your own edits are kept in scripts/decks.py)\n")
    assert _git(copy, "status", "--porcelain") == ""


def _own_repo(copy):
    """The person made their copy a git repository themselves, with their own history."""
    _git(copy, "init", "-q", "-b", "trunk")
    (copy / ".gitignore").write_text(".env\n.scryfall_cache/\n")
    _git(copy, "add", "-A")
    _git(copy, "-c", "user.name=Ion", "-c", "user.email=ion@t.invalid", "commit", "-q", "-m", "my skill")


def test_a_copy_that_is_already_a_git_repository_keeps_its_history(world, copy, monkeypatch, capsys):
    _use(world)
    current = (copy / "scripts" / "cards.py").read_bytes()
    _knows(monkeypatch, "scripts/cards.py", "# an older cards.py\n")
    (copy / "scripts" / "cards.py").write_text("# an older cards.py\n")  # old, never edited
    decks = copy / "scripts" / "decks.py"
    decks.write_text(decks.read_text() + "\n# Ion's helper\n")  # the current version plus an edit
    _own_repo(copy)
    (copy / "scripts" / "extra.py").write_text("# Ion's own script, not committed yet\n")

    update.main(["--apply"], skill_dir=copy)
    assert "(merged into your copy)" in capsys.readouterr().out
    assert (copy / "scripts" / "cards.py").read_bytes() == current  # replaced, no conflict
    assert decks.read_text().endswith("\n# Ion's helper\n")  # the edit is kept
    assert (copy / "scripts" / "extra.py").is_file()
    log = _git(copy, "log", "--format=%s", "trunk").splitlines()
    assert "my skill" in log  # their history is still there, on their branch
    assert log[0].startswith("Update to the site's version")
    assert _git(copy, "rev-parse", "--abbrev-ref", "HEAD") == "trunk"
    assert set(_git(copy, "branch", "--format=%(refname:short)").split()) == {"trunk", "upstream"}
    assert _git(copy, "status", "--porcelain") == ""
    assert "keep-me" not in _git(copy, "log", "-p", "--all")
    update.main([], skill_dir=copy)
    assert "up to date" in capsys.readouterr().out
    # From here on it is an ordinary merge: a later site change merges with the edit.
    _site_changes(monkeypatch, "decks.py", lambda text: "# a new first line from the site\n" + text)
    update.main(["--apply"], skill_dir=copy)
    assert decks.read_text().startswith("# a new first line from the site\n")
    assert decks.read_text().endswith("\n# Ion's helper\n")


def test_conflicts_in_an_existing_repository_wait_for_the_person(world, copy, monkeypatch, capsys):
    _use(world)
    decks = copy / "scripts" / "decks.py"
    site = decks.read_text()
    _knows(monkeypatch, "scripts/cards.py", "# an older cards.py\n")
    (copy / "scripts" / "cards.py").write_text("# an older cards.py\n")
    # Ion edited the first line of an older version; the site has since changed that line too.
    old = "THE OLD FIRST LINE\n" + site.split("\n", 1)[1] + "# a line the site later dropped\n"
    _knows(monkeypatch, "scripts/decks.py", old)
    decks.write_text("ION'S FIRST LINE\n" + old.split("\n", 1)[1])
    mine = decks.read_text()
    _own_repo(copy)
    with pytest.raises(SystemExit) as stopped:
        update.main(["--apply"], skill_dir=copy)
    assert stopped.value.code == update.CONFLICTS
    assert "  conflict: scripts/decks.py\n" in capsys.readouterr().out
    first = site.split("\n", 1)[0]
    assert f"<<<<<<< HEAD\nION'S FIRST LINE\n=======\n{first}\n>>>>>>> upstream\n" in decks.read_text()
    with pytest.raises(SystemExit, match=r"unfinished here: scripts/decks\.py"):
        update.main(["--apply"], skill_dir=copy)
    # Undo puts their files back; resolving and committing finishes the update.
    _git(copy, "merge", "--abort")
    assert decks.read_text() == mine
    assert (copy / "scripts" / "cards.py").read_text() == "# an older cards.py\n"
    with pytest.raises(SystemExit) as again:
        update.main(["--apply"], skill_dir=copy)
    assert again.value.code == update.CONFLICTS  # the same conflict, from the same base
    decks.write_text(mine)
    _git(copy, "add", "-A")
    _git(copy, "-c", "user.name=Ion", "-c", "user.email=ion@t.invalid", "commit", "-q", "--no-edit")
    assert len(_git(copy, "log", "-1", "--format=%P").split()) == 2  # a real merge commit
    capsys.readouterr()
    update.main([], skill_dir=copy)
    assert "up to date" in capsys.readouterr().out


def test_a_copy_inside_someone_elses_repository_is_not_committed_to(world, copy, monkeypatch, capsys):
    _use(world)
    home = copy.parent
    _knows(monkeypatch, "scripts/cards.py", "# an older cards.py\n")
    (copy / "scripts" / "cards.py").write_text("# an older cards.py\n")
    (copy / "scripts" / "decks.py").write_text("# Ion's rewrite\n")
    _git(home, "init", "-q", "-b", "main")
    update.main(["--apply"], skill_dir=copy)
    out = capsys.readouterr().out
    assert "  kept yours: scripts/decks.py\n" in out
    assert "part of your git repository at " in out
    assert home.name in out
    assert (copy / "scripts" / "decks.py").read_text() == "# Ion's rewrite\n"
    assert (copy / "scripts" / "cards.py").read_text() != "# an older cards.py\n"
    assert not (copy / ".git").exists()
    assert _git(home, "rev-list", "--all") == ""  # no commit was made in their repository


def test_windows_line_endings_are_not_edits(world, copy, monkeypatch, capsys):
    _use(world)
    site = (copy / "scripts" / "decks.py").read_bytes()
    # The site's skill has Unix line endings, from any checkout. (Read the files: compressed bytes can
    # hold a CRLF by chance.)
    zipped = zipfile.ZipFile(io.BytesIO(skillpack.build()))
    assert [name for name in zipped.namelist() if b"\r\n" in zipped.read(name)] == []
    for name in ("decks.py", "cards.py"):
        path = copy / "scripts" / name
        path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    update.main([], skill_dir=copy)
    assert capsys.readouterr().out.startswith("up to date")
    # An old version with Windows line endings is still just an old version.
    _knows(monkeypatch, "scripts/decks.py", "# an old version\n")
    (copy / "scripts" / "decks.py").write_bytes(b"# an old version\r\n")
    update.main([], skill_dir=copy)
    assert "you edited it" not in capsys.readouterr().out
    update.main(["--apply"], skill_dir=copy)
    assert "(merged into your copy)" in capsys.readouterr().out
    assert (copy / "scripts" / "decks.py").read_bytes() == site
    assert _git(copy, "status", "--porcelain") == ""


def test_first_update_finds_the_version_an_edit_started_from(world, copy, monkeypatch, capsys):
    """An old copy has no history, so the site's past versions stand in for
    it: the closest one to an edited file is the base of a three-way merge."""
    _use(world)
    decks = copy / "scripts" / "decks.py"
    site = decks.read_text()
    old = "# what the site shipped back then\n" + site.split("\n", 1)[1]
    _knows(monkeypatch, "scripts/decks.py", old)
    decks.write_text(old + "\n# my helper, added to the old version\n")
    update.main(["--apply"], skill_dir=copy)
    assert "(merged into your copy)" in capsys.readouterr().out
    assert decks.read_text() == site + "\n# my helper, added to the old version\n"


def test_first_update_of_a_rewritten_file_is_a_conflict_not_an_overwrite(world, copy, capsys):
    _use(world)
    (copy / "scripts" / "cards.py").write_text("# my own rewrite of cards.py\n")
    with pytest.raises(SystemExit) as stopped:
        update.main(["--apply"], skill_dir=copy)
    assert stopped.value.code == update.CONFLICTS
    assert "  conflict: scripts/cards.py\n" in capsys.readouterr().out
    assert "# my own rewrite of cards.py\n" in (copy / "scripts" / "cards.py").read_text()


def test_without_git_edited_files_are_kept_unless_overwrite(world, copy, monkeypatch, capsys):
    _use(world)
    monkeypatch.setattr(update.shutil, "which", lambda name: None)
    current = {name: (copy / "scripts" / name).read_bytes() for name in ("decks.py", "cards.py")}
    _knows(monkeypatch, "scripts/decks.py", "# an old version\n")
    (copy / "scripts" / "decks.py").write_text("# an old version\n")
    (copy / "scripts" / "cards.py").write_text("# my own rewrite\n")
    update.main(["--apply"], skill_dir=copy)
    out = capsys.readouterr().out
    assert "  kept yours: scripts/cards.py\n" in out
    assert "Install git" in out
    assert (copy / "scripts" / "decks.py").read_bytes() == current["decks.py"]
    assert (copy / "scripts" / "cards.py").read_text() == "# my own rewrite\n"
    assert not (copy / ".git").exists()
    update.main(["--apply", "--overwrite"], skill_dir=copy)
    assert "(files replaced)" in capsys.readouterr().out
    assert (copy / "scripts" / "cards.py").read_bytes() == current["cards.py"]
    assert (copy / ".env").read_text() == ENV
    assert not list(copy.rglob("*.part"))


def test_update_refuses_the_repos_own_copy_and_unsafe_paths(world, copy, capsys):
    _use(world)
    assert update.in_repo(_api.SKILL_DIR) is True
    assert update.in_repo(copy) is False
    # The repo's copy differs from what the site says: it reports, but never writes.
    manifest = _api.get("/skill")
    manifest["files"][0]["sha256"] = "0" * 64
    _api.set_client(_Fixed(manifest), _api.Config("http://testserver", "", "", "1", ""))
    update.main([])
    out = capsys.readouterr().out  # the repo has no vendored scripts/mtgtracker/, so those show as new
    assert "  changed: SKILL.md" in out
    assert "file(s) differ" in out
    with pytest.raises(SystemExit, match="git pull"):
        update.main(["--apply"])
    for bad in ("../outside.py", "/etc/passwd", ".env", "scripts/.env", ".scryfall_cache/x", "a\\b", "c:x",
                ".git/hooks/pre-commit"):
        with pytest.raises(ValueError, match=r"unsafe path|never writes"):
            update.safe_path(bad)
    assert update.safe_path("scripts/mtgtracker/importers/decklist_text.py").parts[0] == "scripts"
    with pytest.raises(SystemExit, match="doesn't look like the skill's folder"):
        update.main(["--dir", str(copy / "scripts")])


def test_a_download_that_doesnt_match_the_manifest_writes_nothing(world, copy):
    _use(world)
    manifest = _api.get("/skill")
    next(f for f in manifest["files"] if f["path"] == "scripts/decks.py")["sha256"] = "0" * 64
    with pytest.raises(update.UpdateError, match="doesn't match"):
        update.read_archive(skillpack.build(), manifest)


def test_the_history_file_knows_every_current_file():
    """scripts/skill_history.py must be re-run after any change to the skill,
    so that when a file changes again its old version is recognised."""
    earlier = skillpack.earlier()
    stale = [e["path"] for e in skillpack.manifest() if e["sha256"] not in earlier.get(e["path"], ())]
    assert not stale, f"run .venv/bin/python scripts/skill_history.py ({', '.join(stale)})"


def test_the_history_is_written_in_utf8_whatever_the_systems_encoding(tmp_path):
    """On Windows, Python writes text files in the ANSI code page and with CRLF unless told not to."""
    out = tmp_path / "history.json"
    code = """if True:
        import runpy, sys
        from pathlib import Path
        out = Path(sys.argv[1])
        script = runpy.run_path("scripts/skill_history.py")["main"].__globals__
        script.update(OUT=out, REPO=out.parent, git=lambda *args: b"")  # the working tree's files only
        script["main"]()"""
    repo = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, "-X", "utf8=0", "-c", code, str(out)], cwd=repo, check=True,
                   env={**os.environ, "PYTHONUTF8": "0", "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0"})
    data = out.read_bytes()
    assert b"\r" not in data
    text = json.loads(data.decode("utf-8"))["SKILL.md"]
    assert (skillpack.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8") in text.values()


class _Fixed:
    """A client that answers every request with one JSON body."""

    def __init__(self, body):
        self.body = body

    def request(self, method, url, **kwargs):
        import httpx
        return httpx.Response(200, json=self.body)

    def get(self, url, **kwargs):
        return self.request("GET", url)
