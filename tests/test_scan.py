"""The on-device card scanner prototype (web/routes/scan.py): off by default, and it takes no pictures."""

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
def scanner(db_path, tmp_path, monkeypatch):
    folder = tmp_path / "scan"
    folder.mkdir()
    (folder / "embed.onnx").write_bytes(b"model")
    (folder / "secret.txt").write_text("no")
    monkeypatch.setenv("MTG_SCAN_ASSETS", str(folder))
    return TestClient(create_app(db_path))


def test_it_is_off_by_default(db_path, monkeypatch):
    monkeypatch.delenv("MTG_SCAN_ASSETS", raising=False)
    client = TestClient(create_app(db_path))
    assert client.get("/dev/scan").status_code == 404
    assert client.get("/dev/scan/assets/embed.onnx").status_code == 404


def test_the_page_says_what_is_missing_and_is_not_in_the_nav(scanner):
    page = scanner.get("/dev/scan")
    assert page.status_code == 200
    assert "ort.wasm.min.mjs" in page.text
    assert "embed.onnx" not in page.text.split("Missing")[1].split("</p>")[0]
    assert "/dev/scan" not in re.search(r"<nav>.*?</nav>", page.text, re.S)[0]
    assert page.headers["content-security-policy"] == scan.CSP


def test_only_the_named_files_are_served(scanner):
    assert scanner.get("/dev/scan/assets/embed.onnx").content == b"model"
    assert scanner.get("/dev/scan/assets/secret.txt").status_code == 404
    assert scanner.get("/dev/scan/assets/gallery.bin").status_code == 404  # allowed, but not built
    assert scanner.get("/dev/scan/assets/..%2Fsecret.txt").status_code == 404


def test_there_is_nothing_to_send_a_picture_to(scanner):
    assert {m for r in scan.router.routes for m in r.methods} == {"GET"}
    assert scanner.post("/dev/scan", content=b"jpeg").status_code == 405
    source = (STATIC / "scan.js").read_text(encoding="utf-8")
    ways_out = ("method:", "XMLHttpRequest", "sendBeacon", "WebSocket", "toBlob", "toDataURL", "FormData")
    for way_out in ways_out:
        assert way_out not in source


def test_the_arithmetic(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node")
    shutil.copy(STATIC / "scan-core.js", tmp_path / "scan-core.mjs")
    shutil.copy(ROOT / "tests" / "js" / "scan-core.test.mjs", tmp_path)
    run = subprocess.run(
        [node, "--test", "scan-core.test.mjs"],
        cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60,
    )
    assert run.returncode == 0, run.stdout + run.stderr
