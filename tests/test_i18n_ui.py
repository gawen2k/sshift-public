"""Verify English-default i18n dictionary, HTML wiring, and language switching."""

import shutil
import subprocess
from pathlib import Path


def test_i18n_ui_english_default_and_korean_switch() -> None:
    node = shutil.which("node")
    assert node, "Node is required for the mock UI regression check"
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            node,
            str(root / "tests/i18n_ui.cjs"),
            str(root / "src/sshift/static/i18n.js"),
            str(root / "src/sshift/static/metrics.js"),
            str(root / "src/sshift/static/index.html"),
            str(root / "src/sshift/static/web.html"),
        ],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert result.returncode == 0, f"i18n UI check failed:\n{result.stdout}{result.stderr}"
