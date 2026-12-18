"""Use a controlled browser clock; no wall-clock waiting or remote connections."""
import shutil
import subprocess
from pathlib import Path


def test_connection_activity_throttling_and_lifecycle():
    root = Path(__file__).resolve().parents[1]
    node = shutil.which("node")
    assert node, "Node is required for the mock activity check"
    result = subprocess.run(
        [node, str(root / "tests/connection_activity.cjs"),
         str(root / "src/sshift/static/connection-activity.js")],
        capture_output=True, text=True, timeout=15, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
