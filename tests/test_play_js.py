"""The lobby's scripts, tested by Node's own test runner (tests/js/lobby.test.mjs): no packages, no build."""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
STATIC = {
    "lobby.mjs": ROOT / "mtgtracker" / "discord" / "static" / "lobby.js",
    "play-lobby.mjs": ROOT / "mtgtracker" / "web" / "static" / "play-lobby.js",
    "activity.mjs": ROOT / "mtgtracker" / "discord" / "static" / "activity.js",
}
LOBBY_IMPORT = {
    "play-lobby.mjs": (
        "import(`/discord/static/lobby.js?v=${document.getElementById('lobby').dataset.lobby}`)"
    ),
    "activity.mjs": "import(`./lobby.js?v=${document.body.dataset.lobby}`)",
}
SDK_IMPORT = "'./discord-sdk.js?v=2.5.0'"  # the test stands in for Discord


def test_the_lobby_scripts(tmp_path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("needs Node")
    for name, source in STATIC.items():
        text = source.read_text(encoding="utf-8")
        if name in LOBBY_IMPORT:
            assert LOBBY_IMPORT[name] in text
            text = text.replace(LOBBY_IMPORT[name], "import('./lobby.mjs')")
        if name == "activity.mjs":
            assert SDK_IMPORT in text
            text = text.replace(SDK_IMPORT, "'./discord-sdk.mjs'")
        (tmp_path / name).write_text(text, encoding="utf-8")
    for name in ("lobby.test.mjs", "discord-sdk.mjs"):
        shutil.copy(ROOT / "tests" / "js" / name, tmp_path)
    run = subprocess.run(
        [node, "--test", "lobby.test.mjs"], cwd=tmp_path, capture_output=True, encoding="utf-8", timeout=60
    )
    assert run.returncode == 0, run.stdout + run.stderr
