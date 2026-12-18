"""Select mock UI behaviors independently; no real browser, SSH, accounts or network."""

import shutil
import subprocess
from pathlib import Path

import pytest


def run_scenario(scenario: str, storage_mode: str | None = None) -> None:
    node = shutil.which("node")
    assert node, "Node is required for the mock UI regression check"
    root = Path(__file__).resolve().parents[1]
    command = [
        node,
        str(root / "tests/hosted_ui.cjs"),
        str(root / "src/sshift/static/web.html"),
        str(root / "src/sshift/static/web.js"),
        "--scenario",
        scenario,
    ]
    if storage_mode is not None:
        command.extend(["--storage-mode", storage_mode])
    result = subprocess.run(command, capture_output=True, text=True, timeout=15, check=False)
    assert result.returncode == 0, (
        f"Hosted UI scenario {scenario} ({storage_mode or 'normal'}):\n"
        f"{result.stdout}{result.stderr}"
    )


@pytest.mark.parametrize(
    "scenario",
    [
        "local-files",
        "local-vault",
        "terminal-ui",
        "auth",
        "site",
        "navigation",
        "storage",
        "tree",
        "tree-navigation",
        "tree-persistence",
        "tree-location",
        "expiry",
        "connection",
        "state",
        "restart",
        "remember",
        "mobile",
        "folder-picker",
        "pages",
        "management",
        "management-flow", "folder-permissions",
        "management-create-upload",
        "context-interactions",
        "file-selection",
        "drop-upload",
        "multi-download", "multi-delete",
        "folder-download",
        "tree-context",
        "tree-change-navigation",
        "settings",
        "preferences",
        "activity",
    ],
)
def test_hosted_ui_behavior(scenario: str) -> None:
    run_scenario(scenario)


@pytest.mark.parametrize("storage_mode", ["normal", "malformed", "wrong-types", "blocked"])
def test_hosted_ui_storage_visibility(storage_mode: str) -> None:
    run_scenario("filter", storage_mode)
