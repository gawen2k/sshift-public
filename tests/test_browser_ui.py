"""Run the shipped JavaScript with mock DOM/HTTP; no browser dependency or network."""

import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.parametrize("scenario", ["connection", "listing", "navigation", "errors", "state", "management", "management-flow", "folder-permissions", "management-create-upload", "context-interactions", "file-selection", "drop-upload", "multi-download", "multi-delete", "folder-download", "activity", "preferences"])
def test_browser_ui_behavior(scenario: str):
    node = shutil.which("node")
    assert node, "Node is required for the mock UI regression check"
    project = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [node, str(project / "tests/browser_ui.cjs"),
         str(project / "src/sshift/static/connection.js"), str(project / "src/sshift/static/browser.js"),
         "--scenario", scenario],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, f"Local UI scenario {scenario}:\n{result.stdout}{result.stderr}"
