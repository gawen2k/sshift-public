"""Verify local startup and the static file boundary without an SSH connection."""

from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from sshift.__main__ import main
from sshift.app import app


def test_start_page_and_assets_are_served():
    with TestClient(app) as client:
        page = client.get("/")
        assert page.status_code == 200
        assert "SSHIFT" in page.text
        assert client.get("/api/health").json()["status"] == "ok"
        assert client.get("/static/style.css").headers["content-type"].startswith("text/css")


def test_static_paths_cannot_read_application_source():
    with TestClient(app) as client:
        assert client.get("/static/%2e%2e/app.py").status_code == 404


def test_cli_binds_only_loopback():
    with patch("sys.argv", ["sshift", "--port", "9000"]), patch("uvicorn.run") as run:
        main()
    run.assert_called_once_with("sshift.app:app", host="127.0.0.1", port=9000)


@pytest.mark.parametrize("port", ["0", "65536"])
def test_cli_rejects_invalid_port_without_starting_server(port):
    with patch("sys.argv", ["sshift", "--port", port]), patch("uvicorn.run") as run:
        with pytest.raises(SystemExit) as result:
            main()
    assert result.value.code == 2
    run.assert_not_called()
