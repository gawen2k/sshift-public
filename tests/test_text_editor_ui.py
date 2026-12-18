"""Exercise the shipped text editor through both explorers with mock DOM and HTTP."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("mode", ["local", "hosted"])
def test_text_editor_ui(mode: str) -> None:
    node = shutil.which("node")
    assert node, "Node is required for the mock text editor regression check"
    root = Path(__file__).resolve().parents[1]
    static = root / "src/sshift/static"
    html = (static / ("index.html" if mode == "local" else "web.html")).read_text()
    assert html.index("/static/text-editor.js") < html.index("/static/file-management.js")
    assert '/static/text-editor.css' in html
    paths = (
        [root / "tests/browser_ui.cjs", static / "connection.js", static / "browser.js"]
        if mode == "local"
        else [root / "tests/hosted_ui.cjs", static / "web.html", static / "web.js"]
    )
    result = subprocess.run(
        [node, *map(str, paths), "--scenario", "text-editor"],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, f"Text editor ({mode}):\n{result.stdout}{result.stderr}"
