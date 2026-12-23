"""The on-device card scanner prototype (web/routes/scan.py): off by default, and it takes no pictures."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from mtgtracker.web.app import create_app
from mtgtracker.web.routes import scan

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "mtgtracker" / "web" / "static"


@pytest.fixture
def scanner(db_path, monkeypatch):
    monkeypatch.setenv("MTG_SCAN_PROTOTYPE", "1")
    return TestClient(create_app(db_path))


def test_it_is_off_by_default(db_path, monkeypatch):
    monkeypatch.delenv("MTG_SCAN_PROTOTYPE", raising=False)
    client = TestClient(create_app(db_path))
    assert client.get("/dev/scan").status_code == 404
    assert client.get("/dev/scan/gallery.json").status_code == 404


def test_the_page_uses_the_sample_and_is_not_in_the_nav(scanner):
    page = scanner.get("/dev/scan")
    assert page.status_code == 200
    for start in ('data-core="/static/scan-core.js?v=', 'data-camera="/static/scan-camera.js?v=',
                  'data-outline="/static/scan-outline.js?v=',
                  'data-gallery="/static/scan-sample"',
                  'src="/static/scan.js?v='):  # root-relative, so they work behind an HTTPS tunnel
        assert start in page.text
    assert "/dev/scan" not in re.search(r"<nav>.*?</nav>", page.text, re.S)[0]
    assert page.headers["content-security-policy"] == scan.CSP
    assert scanner.get("/dev/scan/gallery.json").status_code == 404


def test_a_folder_serves_its_own_gallery_and_nothing_else(db_path, tmp_path, monkeypatch):
    folder = tmp_path / "scan"
    folder.mkdir()
    (folder / "gallery.json").write_text("{}")
    (folder / "secret.txt").write_text("no")
    monkeypatch.setenv("MTG_SCAN_PROTOTYPE", str(folder))
    client = TestClient(create_app(db_path))
    assert 'data-gallery="/dev/scan/gallery"' in client.get("/dev/scan").text
    assert client.get("/dev/scan/gallery.json").json() == {}
    assert client.get("/dev/scan/gallery.bin").status_code == 404  # allowed, but not built
    assert client.get("/dev/scan/secret.txt").status_code == 404
    assert client.get("/dev/scan/..%2Fsecret.txt").status_code == 404


def test_the_sample_gallery_is_whole():
    cards = json.loads((STATIC / "scan-sample.json").read_text(encoding="utf-8"))["cards"]
    assert (STATIC / "scan-sample.bin").stat().st_size == len(cards) * 96


def test_there_is_nothing_to_send_a_picture_to(scanner):
    assert {m for r in scan.router.routes for m in r.methods} == {"GET"}
    assert scanner.post("/dev/scan", content=b"jpeg").status_code == 405
    ways_out = ("method:", "XMLHttpRequest", "sendBeacon", "WebSocket", "toBlob", "toDataURL", "FormData")
    for script in STATIC.glob("scan*.js"):
        source = script.read_text(encoding="utf-8")
        for way_out in ways_out:
            assert way_out not in source, script.name


@pytest.mark.parametrize("module", ["scan-core", "scan-camera", "scan-outline"])
def test_the_scripts(module, tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node")
    shutil.copy(STATIC / f"{module}.js", tmp_path / f"{module}.mjs")
    shutil.copy(ROOT / "tests" / "js" / f"{module}.test.mjs", tmp_path)
    run = subprocess.run(
        [node, "--test", f"{module}.test.mjs"],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
