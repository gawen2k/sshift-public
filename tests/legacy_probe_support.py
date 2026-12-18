"""Historical probe regression fixtures, excluded from the shipped application."""

import shlex

from legacy_remote_listing import LIST_SCRIPT
from legacy_remote_storage import STORAGE_SCRIPT

from sshift.ssh_diagnostics import run_ssh, ssh_command


def listing_command(connection, path):
    wrapper = (
        "command -v python3 >/dev/null 2>&1 || exit 45\n"
        f'exec python3 -I -B -S -c {shlex.quote(LIST_SCRIPT)} "$1" "$2"'
    )
    remote = (
        f"/bin/sh -c {shlex.quote(wrapper)} sshift-list "
        f"{shlex.quote(connection.root.encode().hex())} {shlex.quote(path.encode().hex())}"
    )
    return ssh_command(connection, remote)


def storage_command(connection):
    wrapper = (
        "command -v python3 >/dev/null 2>&1 || exit 45\n"
        f'exec python3 -I -B -S -c {shlex.quote(STORAGE_SCRIPT)} "$1"'
    )
    remote = (
        f"/bin/sh -c {shlex.quote(wrapper)} sshift-storage "
        f"{shlex.quote(connection.root.encode().hex())}"
    )
    return ssh_command(connection, remote)


async def run_listing(command):
    return await run_ssh(command, stdout_limit=2 * 1024 * 1024)
