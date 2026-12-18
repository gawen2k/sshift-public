"""Mock OpenSSH and inspect the read-only probe only against temporary local files."""

import asyncio
import os
import shlex
import signal
import subprocess
from unittest.mock import AsyncMock, patch

import pytest

from sshift.ssh_diagnostics import (
    ROOT_SCRIPT,
    CommandResult,
    ConnectionRequest,
    DiagnosticError,
    DiagnosticService,
    run_ssh,
    ssh_command,
)


def connection(target="oci-dev", root="/srv/project"):
    return ConnectionRequest.parse({"target": target, "root": root})


@pytest.mark.parametrize(
    "target",
    [
        "",
        "-oProxyCommand=evil",
        "user@-host",
        "host;id",
        "host$(id)",
        "a b",
        "a\nb",
        "user:password@host",
        "a@b@c",
        "ssh://user@host",
        "host:2222",
        "a/host",
        "host\x00",
        "[2001:db8::1",
        "2001:db8::1]",
        "fe80::1%eth0",
        "a" * 321,
    ],
)
def test_invalid_targets_never_reach_ssh(target):
    with pytest.raises(DiagnosticError) as error:
        connection(target=target)
    assert error.value.code == "invalid_target"


@pytest.mark.parametrize(
    "root", ["", "relative", "/a/../b", "/a/./b", "/a\n", "/a\x00b", "/a\u202eb", "/" + "한" * 342]
)
def test_root_validation_rejects_traversal_and_unsafe_text(root):
    with pytest.raises(DiagnosticError) as error:
        connection(root=root)
    assert error.value.code == "invalid_root"


@pytest.mark.parametrize("target", ["oci-dev", "ubuntu@203.0.113.5", "user@2001:db8::1"])
def test_alias_host_and_ipv6_keep_one_destination_argument(target):
    command = ssh_command(connection(target=target))
    assert command[-3:-1] == ["--", target]
    assert command[:3] == ["ssh", "-T", "-n"]
    options = dict(option.split("=", 1) for option in command[4:-3:2])
    assert options["StrictHostKeyChecking"] == "yes"
    assert options["BatchMode"] == "yes"
    assert options["ClearAllForwardings"] == "yes"
    assert options["PermitLocalCommand"] == "no"
    assert options["ForwardAgent"] == "no"
    assert options["UpdateHostKeys"] == "no"
    assert options["AddKeysToAgent"] == "no"
    assert options["ControlPath"] == "none"
    assert options["RemoteCommand"] == "none"
    assert options["SessionType"] == "default"
    assert "UserKnownHostsFile" not in options
    assert "IdentityFile" not in options
    assert "ProxyJump" not in options


def test_input_normalizes_separators_without_hiding_parent_segments():
    assert connection(root="//srv///project/").root == "/srv/project"
    assert connection(root="/").root == "/"
    assert connection(target="ubuntu@[2001:db8::1]").target == "ubuntu@2001:db8::1"


def test_remote_shell_quotes_path_and_leaves_files_unchanged(tmp_path):
    marker = tmp_path / "injected"
    folder = tmp_path / "한글 ' quote; $(touch injected)"
    folder.mkdir()
    contents = folder / "content.txt"
    contents.write_bytes(b"do not modify")
    before = contents.stat()
    request = connection(root=str(folder))
    command = ssh_command(request)
    # Run only the remote shell fragment locally. No SSH process or real server is used.
    result = subprocess.run(
        ["/bin/sh", "-c", command[-1]], cwd=tmp_path, capture_output=True, timeout=2
    )
    assert result.returncode == 0
    assert result.stdout == b"SSHIFT_ROOT_V1\0" + str(folder).encode() + b"\0"
    assert not marker.exists()
    assert contents.read_bytes() == b"do not modify"
    assert contents.stat().st_mtime_ns == before.st_mtime_ns
    assert list(folder.iterdir()) == [contents]
    assert shlex.split(command[-1])[-1] == str(folder)


@pytest.mark.parametrize(
    "kind,code", [("missing", 41), ("file", 41), ("fifo", 41), ("symlink", 44), ("parent_link", 44)]
)
def test_remote_probe_rejects_non_directories_and_symlink_prefixes(tmp_path, kind, code):
    root = tmp_path / "root"
    if kind == "file":
        root.write_text("regular file")
    elif kind == "fifo":
        os.mkfifo(root)
    elif kind in {"symlink", "parent_link"}:
        actual = tmp_path / "actual"
        actual.mkdir()
        (actual / "child").mkdir()
        root.symlink_to(actual, target_is_directory=True)
        if kind == "parent_link":
            root = root / "child"
    result = subprocess.run(
        ["/bin/sh", "-c", ROOT_SCRIPT, "sshift-root", str(root)],
        capture_output=True,
        timeout=2,
    )
    assert result.returncode == code
    assert result.stdout == b""


@pytest.mark.parametrize(
    "returncode,stderr,code",
    [
        (255, b"Host key verification failed: secret-host", "host_key"),
        (255, b"REMOTE HOST IDENTIFICATION HAS CHANGED!", "host_key"),
        (255, b"user@secret-host: Permission denied (publickey)", "authentication"),
        (255, b"Connection timed out on port 22", "timeout"),
        (255, b"Could not resolve hostname secret-host", "unreachable"),
        (255, b"Connection refused", "unreachable"),
        (255, b"unexpected secret error", "ssh_failed"),
        (41, b"secret remote directory", "root_unavailable"),
        (42, b"secret remote permission", "root_permission"),
        (44, b"secret symlink destination", "root_symlink"),
        (43, b"shell failed", "invalid_response"),
    ],
)
def test_failure_classification_never_exposes_raw_output(returncode, stderr, code):
    runner = AsyncMock(return_value=CommandResult(returncode, b"secret stdout", stderr))
    with pytest.raises(DiagnosticError) as error:
        asyncio.run(DiagnosticService(runner).diagnose(connection()))
    assert error.value.code == code
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "stdout",
    [
        b"",
        b"banner\nSSHIFT_ROOT_V1\0/srv/project\0",
        b"SSHIFT_ROOT_V1\0/other\0",
        b"SSHIFT_ROOT_V1\0/srv/project\0trailing",
    ],
)
def test_success_requires_exact_root_protocol(stdout):
    with pytest.raises(DiagnosticError) as error:
        asyncio.run(
            DiagnosticService(AsyncMock(return_value=CommandResult(0, stdout, b""))).diagnose(
                connection()
            )
        )
    assert error.value.code == "invalid_response"


def test_one_diagnostic_at_a_time_and_slot_releases_after_cancellation():
    async def scenario():
        started, finish = asyncio.Event(), asyncio.Event()

        async def runner(command):
            started.set()
            await finish.wait()
            return CommandResult(0, b"SSHIFT_ROOT_V1\0/srv/project\0", b"")

        service = DiagnosticService(runner)
        first = asyncio.create_task(service.diagnose(connection()))
        await started.wait()
        with pytest.raises(DiagnosticError) as error:
            await service.diagnose(connection())
        assert error.value.code == "busy"
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        finish.set()
        assert await service.diagnose(connection()) == "/srv/project"

    asyncio.run(scenario())


class FakeProcess:
    pid = 987654321

    def __init__(self, stdout=b"", stderr=b"", *, stalled=False, parent_exited=False):
        self.stdout = asyncio.StreamReader()
        self.stderr = asyncio.StreamReader()
        self.stdout.feed_data(stdout)
        self.stderr.feed_data(stderr)
        self.returncode = 0 if parent_exited or not stalled else None
        self.finished = asyncio.Event()
        self.waited = False
        if not stalled:
            self.stdout.feed_eof()
            self.stderr.feed_eof()
            self.finished.set()
        elif parent_exited:
            self.finished.set()

    def terminate_group(self, pid, sig):
        assert (pid, sig) == (self.pid, signal.SIGKILL)
        self.returncode = -9
        self.stdout.feed_eof()
        self.stderr.feed_eof()
        self.finished.set()

    async def wait(self):
        await self.finished.wait()
        self.waited = True
        return self.returncode


def test_subprocess_uses_argv_and_inherits_agent_without_askpass():
    async def scenario():
        process = FakeProcess(stdout=b"ok", stderr=b"warning")
        spawn = AsyncMock(return_value=process)
        command = ssh_command(connection())
        with (
            patch("asyncio.create_subprocess_exec", spawn),
            patch("os.killpg") as kill,
            patch.dict(os.environ, {"SSH_AUTH_SOCK": "/tmp/mock-agent"}),
        ):
            result = await run_ssh(command)
        assert result == CommandResult(0, b"ok", b"warning")
        assert spawn.call_args.args == tuple(command)
        options = spawn.call_args.kwargs
        assert options["stdin"] == subprocess.DEVNULL
        assert options["start_new_session"] is True
        assert options["env"]["SSH_AUTH_SOCK"] == "/tmp/mock-agent"
        assert options["env"]["SSH_ASKPASS_REQUIRE"] == "never"
        assert options["env"]["LC_ALL"] == "C"
        assert process.waited
        kill.assert_not_called()

    asyncio.run(scenario())


@pytest.mark.parametrize("parent_exited", [False, True])
def test_timeout_kills_owned_process_group_including_proxy_children(parent_exited):
    async def scenario():
        process = FakeProcess(stalled=True, parent_exited=parent_exited)
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)),
            patch("sshift.ssh_diagnostics.TIMEOUT_SECONDS", 0.01),
            patch("os.killpg", side_effect=process.terminate_group) as kill,
        ):
            with pytest.raises(DiagnosticError) as error:
                await run_ssh(ssh_command(connection()))
        assert error.value.code == "timeout"
        kill.assert_called_once_with(process.pid, signal.SIGKILL)
        assert process.waited

    asyncio.run(scenario())


@pytest.mark.parametrize("stream", ["stdout", "stderr"])
def test_excess_output_is_bounded_and_process_is_reaped(stream):
    async def scenario():
        process = FakeProcess(**{stream: b"x" * 20000}, stalled=True)
        with (
            patch("asyncio.create_subprocess_exec", AsyncMock(return_value=process)),
            patch("os.killpg", side_effect=process.terminate_group) as kill,
        ):
            with pytest.raises(DiagnosticError) as error:
                await run_ssh(ssh_command(connection()))
        assert error.value.code == "output_limit"
        kill.assert_called_once()
        assert process.waited

    asyncio.run(scenario())


def test_cancelled_request_stops_process_and_reaps_it():
    async def scenario():
        process = FakeProcess(stalled=True)
        started = asyncio.Event()

        async def spawn(*args, **kwargs):
            started.set()
            return process

        with (
            patch("asyncio.create_subprocess_exec", spawn),
            patch("os.killpg", side_effect=process.terminate_group) as kill,
        ):
            request = asyncio.create_task(run_ssh(ssh_command(connection())))
            await started.wait()
            request.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request
        kill.assert_called_once()
        assert process.waited

    asyncio.run(scenario())


def test_missing_ssh_is_a_safe_error():
    with patch(
        "asyncio.create_subprocess_exec", AsyncMock(side_effect=FileNotFoundError("secret path"))
    ):
        with pytest.raises(DiagnosticError) as error:
            asyncio.run(run_ssh(ssh_command(connection())))
    assert error.value.code == "ssh_unavailable"
    assert "secret" not in str(error.value)
