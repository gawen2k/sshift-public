"""Session doubles preserving historical metadata fixtures; never execute SSH."""

import json

from legacy_probe_support import listing_command, storage_command

from sshift.sftp import SftpError
from sshift.ssh_browser import parse_listing
from sshift.ssh_diagnostics import ssh_failure
from sshift.ssh_storage import parse_storage


class ScriptedSession:
    def __init__(self, connection, runner):
        self.connection, self.runner = connection, runner
        self.alive = True
        self.closed = 0

    async def result(self, command):
        result = await self.runner(command)
        if result.returncode:
            code = {45: "remote_unsupported", 46: "directory_changed", 47: "listing_limit",
                    48: "storage_unavailable", 127: "remote_unsupported"}.get(result.returncode)
            raise SftpError(code or ssh_failure(result).code)
        return result.stdout

    async def list(self, root, path):
        assert root == self.connection.root
        try:
            output = await self.result(listing_command(self.connection, path))
            parse_listing(output, path)
            return json.loads(output[15:-1])["entries"]
        except BaseException:
            # Protocol errors and cancellation would destroy a real channel.
            # Expected remote path/status failures are simulated by SftpError.
            raise

    async def storage(self, root):
        assert root == self.connection.root
        output = await self.result(storage_command(self.connection))
        try:
            return parse_storage(output)
        except ValueError:
            raise SftpError("storage_unavailable") from None

    def close(self):
        if self.alive:
            self.closed += 1
            self.alive = False

    async def aclose(self):
        self.close()


class SessionFactory:
    def __init__(self, runner):
        self.runner = runner
        self.sessions = []
        self.connections = []

    async def __call__(self, connection):
        self.connections.append(connection)
        session = ScriptedSession(connection, self.runner)
        self.sessions.append(session)
        return session
