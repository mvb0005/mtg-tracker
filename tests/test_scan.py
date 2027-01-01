"""The scanner's pages (web/routes/scan.py) and its scripts. The table is test_scan_table.py's, saving is
test_scans.py's."""

import re
import shutil
import sqlite3
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mtgtracker import scantable
from mtgtracker.web.api.v1 import scan as api
from mtgtracker.web.app import create_app
from mtgtracker.web.routes import scan

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "mtgtracker" / "web" / "static"


@pytest.fixture
def client(db_path, cache_dir):
    return TestClient(create_app(db_path))


@pytest.fixture
def table(db_path):
    path = scantable.path_for(db_path)
    path.parent.mkdir()
    conn = sqlite3.connect(path)
    conn.executescript(scantable.SCHEMA)
    conn.close()


def test_without_a_table_nothing_links_to_it(client):
    page = client.get("/scan")
    assert page.status_code == 200
    assert "no table of cards" in page.text
    assert "scan.js" not in page.text
    for path in ("/cards", "/decks/1", "/people/1"):
        assert 'href="/scan' not in client.get(path).text


def test_the_page(client, table):
    page = client.get("/scan?deck=2")
    for name in ("core", "camera", "outline", "session", "signal", "api"):
        assert f'data-{name}="/static/scan-{name}.js?v=' in page.text
    assert 'src="/static/scan.js?v=' in page.text
    assert "data-start disabled>" in page.text  # scan.js enables it: a tap before that would do nothing
    assert page.headers["content-security-policy"] == scan.CSP == (
        "connect-src 'self'; form-action 'none'; img-src 'self' https://cards.scryfall.io https://svgs.scryfall.io")
    assert re.findall(r'<option value="deck-(\d+)" selected>', page.text) == ["2"]
    assert 'href="/scan"' in client.get("/cards").text
    assert 'href="/scan?deck=1"' in client.get("/decks/1").text
    assert client.get("/dev/scan", follow_redirects=False).headers["location"] == "/scan"


def test_there_is_nothing_to_send_a_picture_to(client, table):
    """The page can only reach this site (its CSP), only one of its scripts sends anything, and what the site
    takes is fingerprints (at most 3,840 bytes: test_scan_table.py) and JSON with no field for a picture.
    telemetry.js, which every page loads, sends load times and script errors (test_telemetry.py)."""
    assert {m for r in scan.router.routes for m in r.methods if "scan" in r.path} == {"GET"}
    assert {r.path for r in api.router.routes if "POST" in r.methods} == {"/scan/lookup", "/scan/sessions"}
    assert scantable.MOST * scantable.PRINT < 4_000
    assert set(api.CardIn.model_fields) == {"name", "scryfall_id", "finish", "like"}
    ways_out = ("XMLHttpRequest", "sendBeacon", "WebSocket", "toBlob", "toDataURL", "FormData", "RTCPeer")
    for script in STATIC.glob("scan*.js"):
        source = script.read_text(encoding="utf-8")
        for way_out in ways_out:
            assert way_out not in source, script.name
        if script.name != "scan-api.js":
            assert "fetch(" not in source, script.name
            assert "method:" not in source, script.name


@pytest.mark.parametrize("module", ["scan-core", "scan-camera", "scan-outline", "scan-session"])
def test_the_scripts(module, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node")
    for script in STATIC.glob("scan-*.js"):
        shutil.copy(script, tmp_path / f"{script.stem}.mjs")
    shutil.copy(ROOT / "tests" / "js" / f"{module}.test.mjs", tmp_path)
    run = subprocess.run(
        [node, "--test", f"{module}.test.mjs"],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
