# ruff: noqa: F811  (pytest fixtures imported from other test modules)
"""The skill over the API (GET /api/v1/skill, /skill.zip) and the skill's own
update.py: a downloaded copy brings itself up to date and keeps its token."""

import hashlib
import io
import json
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


def test_update_reports_then_replaces_only_what_differs(world, copy, capsys):
    _use(world)
    update.main([], skill_dir=copy)
    assert capsys.readouterr().out == f"up to date (version {skillpack.version()})\n"

    current = (copy / "scripts" / "decks.py").read_bytes()
    (copy / "scripts" / "decks.py").write_text("# an old version\n")
    (copy / "scripts" / "analyze.py").unlink()
    (copy / "scripts" / "retired.py").write_text("# the site dropped this\n")
    (copy / "my-notes.txt").write_text("mine")
    untouched = (copy / "SKILL.md").stat().st_mtime_ns

    update.main([], skill_dir=copy)  # the default only reports
    out = capsys.readouterr().out
    assert "  changed: scripts/decks.py\n" in out
    assert "  new: scripts/analyze.py\n" in out
    assert "  no longer shipped: scripts/retired.py\n" in out
    assert "3 file(s) differ" in out
    assert (copy / "scripts" / "decks.py").read_text() == "# an old version\n"

    update.main(["--apply", "--json"], skill_dir=copy)
    report = json.loads(capsys.readouterr().out)
    assert report == {"version": skillpack.version(), "changed": ["scripts/decks.py"],
                      "added": ["scripts/analyze.py"], "removed": ["scripts/retired.py"],
                      "up_to_date": False, "applied": True}
    assert (copy / "scripts" / "decks.py").read_bytes() == current
    assert (copy / "scripts" / "analyze.py").is_file()
    assert not (copy / "scripts" / "retired.py").exists()
    # The token, the cache and the person's own files are left alone.
    assert (copy / ".env").read_text() == ENV
    assert (copy / "scripts" / ".scryfall_cache" / "x.json").read_text() == "[]"
    assert (copy / "my-notes.txt").read_text() == "mine"
    assert (copy / "SKILL.md").stat().st_mtime_ns == untouched
    assert not list(copy.rglob("*.part"))
    update.main(["--apply"], skill_dir=copy)
    assert capsys.readouterr().out.startswith("up to date")


def test_update_refuses_the_repos_own_copy_and_unsafe_paths(world, copy, capsys):
    _use(world)
    assert update.in_repo(update.SKILL_DIR) is True
    assert update.in_repo(copy) is False
    # The repo's copy differs from what the site says: it reports, but never writes.
    manifest = _api.get("/skill")
    manifest["files"][0]["sha256"] = "0" * 64
    _api.set_client(_Fixed(manifest), _api.Config("http://testserver", "", "", "1", ""))
    update.main([])
    out = capsys.readouterr().out  # the repo has no vendored scripts/mtgtracker/, so those show as new
    assert "  changed: SKILL.md\n" in out
    assert "file(s) differ" in out
    with pytest.raises(SystemExit, match="git pull"):
        update.main(["--apply"])
    for bad in ("../outside.py", "/etc/passwd", ".env", "scripts/.env", ".scryfall_cache/x", "a\\b", "c:x"):
        with pytest.raises(ValueError, match=r"unsafe path|never writes"):
            update.safe_path(bad)
    assert update.safe_path("scripts/mtgtracker/importers/decklist_text.py").parts[0] == "scripts"


def test_a_download_that_doesnt_match_the_manifest_writes_nothing(world, copy):
    _use(world)
    manifest = _api.get("/skill")
    (copy / "scripts" / "decks.py").write_text("# old\n")
    (copy / "scripts" / "cards.py").write_text("# old\n")
    plan = update.compare(copy, manifest)
    assert plan["changed"] == ["scripts/cards.py", "scripts/decks.py"]
    next(f for f in manifest["files"] if f["path"] == "scripts/decks.py")["sha256"] = "0" * 64
    with pytest.raises(ValueError, match="doesn't match"):
        update.apply(copy, plan, skillpack.build(), manifest)
    assert (copy / "scripts" / "cards.py").read_text() == "# old\n"  # checked before the first write


class _Fixed:
    """A client that answers every request with one JSON body."""

    def __init__(self, body):
        self.body = body

    def request(self, method, url, **kwargs):
        import httpx
        return httpx.Response(200, json=self.body)

    def get(self, url, **kwargs):
        return self.request("GET", url)
