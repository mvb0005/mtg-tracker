"""The lobby's scripts, tested by Node's own test runner (tests/js/lobby.test.mjs): no packages, no build."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = {
    "lobby.mjs": ROOT / "mtgtracker" / "discord" / "static" / "lobby.js",
    "play-lobby.mjs": ROOT / "mtgtracker" / "web" / "static" / "play-lobby.js",
}
LOBBY_IMPORT = "import(`/discord/static/lobby.js?v=${document.getElementById('lobby').dataset.lobby}`)"


def test_the_lobby_scripts(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node")
    for name, source in STATIC.items():
        text = source.read_text(encoding="utf-8")
        if name == "play-lobby.mjs":
            assert LOBBY_IMPORT in text
            text = text.replace(LOBBY_IMPORT, "import('./lobby.mjs')")
        (tmp_path / name).write_text(text, encoding="utf-8")
    shutil.copy(ROOT / "tests" / "js" / "lobby.test.mjs", tmp_path)
    run = subprocess.run(
        [node, "--test", "lobby.test.mjs"], cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60
    )
    assert run.returncode == 0, run.stdout + run.stderr
