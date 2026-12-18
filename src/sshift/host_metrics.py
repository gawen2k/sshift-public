"""Read-only host metrics through one fixed remote command.

The command is a constant. Callers never append user paths, shells, or
arguments. CPU and transfer rates come from two samples inside that command.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from sshift.ssh_diagnostics import (
    CommandResult,
    ConnectionRequest,
    DiagnosticError,
    run_ssh,
    ssh_command,
    ssh_failure,
)

METRICS_STDOUT_LIMIT = 16384
_MAX_LINES = 160
_MAX_SERIES = 32
_INT = re.compile(r"0|[1-9][0-9]{0,19}")
_LOAD = re.compile(r"(?:0|[1-9][0-9]{0,6})(?:\.[0-9]{1,6})?")
_UPTIME = re.compile(r"(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,6})?")
_NAME = re.compile(r"[A-Za-z0-9_.:-]{1,32}")
CommandRunner = Callable[[list[str]], Awaitable[CommandResult]]

_SCRIPT_LINES = [
    "set -f",
    "unset CDPATH",
    "LC_ALL=C",
    "export LC_ALL",
    "command -v awk >/dev/null 2>&1 || exit 40",
    "[ -r /proc/stat ] && [ -r /proc/meminfo ] && [ -r /proc/loadavg ] || exit 40",
    "[ -r /proc/uptime ] && [ -r /proc/net/dev ] && [ -r /proc/diskstats ] || exit 40",
    "awk '",
    "function num(value) { return value + 0 }",
    "function safe(name) { return name ~ /^[A-Za-z0-9_.:-]{1,32}$/ }",
    "function wholedisk(name) {",
    "  if (name ~ /^(loop|ram|fd|sr|dm-|md|zram|nbd)/) return 0",
    "  if (name ~ /^nvme[0-9]+n[0-9]+$/) return 1",
    "  if (name ~ /^mmcblk[0-9]+$/) return 1",
    "  if (name ~ /^(sd|vd|xvd|hd)[a-z]+$/) return 1",
    "  return 0",
    "}",
    "function sample(tag,    line, n, f, cores, got, total, avail, swaps, swapf, name, count) {",
    "  got = 0",
    "  cores = 0",
    "  while ((getline line < \"/proc/stat\") > 0) {",
    "    sub(/^[ ]+/, \"\", line)",
    "    n = split(line, f, /[ ]+/)",
    "    if (f[1] == \"cpu\") {",
    "      if (n < 5) exit 40",
    "      printf \"cpu %s %.0f %.0f %.0f %.0f %.0f %.0f %.0f %.0f\\n\", tag, num(f[2]), \\",
    "        num(f[3]), num(f[4]), num(f[5]), (n >= 6 ? num(f[6]) : 0), \\",
    "        (n >= 7 ? num(f[7]) : 0), (n >= 8 ? num(f[8]) : 0), (n >= 9 ? num(f[9]) : 0)",
    "      got = 1",
    "    } else if (f[1] ~ /^cpu[0-9]+$/) cores++",
    "  }",
    "  close(\"/proc/stat\")",
    "  if (!got) exit 40",
    "  printf \"cores %s %.0f\\n\", tag, cores",
    "  total = -1",
    "  avail = -1",
    "  swaps = 0",
    "  swapf = 0",
    "  while ((getline line < \"/proc/meminfo\") > 0) {",
    "    sub(/^[ ]+/, \"\", line)",
    "    n = split(line, f, /[: ]+/)",
    "    if (f[1] == \"MemTotal\") total = num(f[2])",
    "    else if (f[1] == \"MemAvailable\") avail = num(f[2])",
    "    else if (f[1] == \"MemFree\" && avail < 0) avail = num(f[2])",
    "    else if (f[1] == \"SwapTotal\") swaps = num(f[2])",
    "    else if (f[1] == \"SwapFree\") swapf = num(f[2])",
    "  }",
    "  close(\"/proc/meminfo\")",
    "  if (total <= 0 || avail < 0 || avail > total || swapf > swaps) exit 40",
    "  printf \"mem %s %.0f %.0f %.0f %.0f\\n\", tag, total, avail, swaps, swapf",
    "  if ((getline line < \"/proc/loadavg\") <= 0) exit 40",
    "  close(\"/proc/loadavg\")",
    "  sub(/^[ ]+/, \"\", line)",
    "  n = split(line, f, /[ ]+/)",
    "  if (n < 3) exit 40",
    "  printf \"load %s %s %s %s\\n\", tag, f[1], f[2], f[3]",
    "  if ((getline line < \"/proc/uptime\") <= 0) exit 40",
    "  close(\"/proc/uptime\")",
    "  sub(/^[ ]+/, \"\", line)",
    "  n = split(line, f, /[ ]+/)",
    "  if (n < 1) exit 40",
    "  printf \"uptime %s %s\\n\", tag, f[1]",
    "  count = 0",
    "  while ((getline line < \"/proc/net/dev\") > 0 && count < 32) {",
    "    if (line ~ /\\|/) continue",
    "    sub(/^[ ]+/, \"\", line)",
    "    n = split(line, f, /[ ]+/)",
    "    name = f[1]",
    "    sub(/:$/, \"\", name)",
    "    if (name == \"lo\" || !safe(name) || n < 10) continue",
    "    printf \"net %s %s %.0f %.0f\\n\", tag, name, num(f[2]), num(f[10])",
    "    count++",
    "  }",
    "  close(\"/proc/net/dev\")",
    "  count = 0",
    "  while ((getline line < \"/proc/diskstats\") > 0 && count < 32) {",
    "    sub(/^[ ]+/, \"\", line)",
    "    n = split(line, f, /[ ]+/)",
    "    if (n < 10) continue",
    "    name = f[3]",
    "    if (!wholedisk(name) || !safe(name)) continue",
    "    printf \"disk %s %s %.0f %.0f\\n\", tag, name, num(f[6]), num(f[10])",
    "    count++",
    "  }",
    "  close(\"/proc/diskstats\")",
    "}",
    "BEGIN {",
    "  print \"SSHIFT_METRICS_V1\"",
    "  sample(\"a\")",
    "  system(\"sleep 1\")",
    "  sample(\"b\")",
    "  print \"SSHIFT_METRICS_END\"",
    "}",
    "'",
]
METRICS_SCRIPT = "\n".join(_SCRIPT_LINES) + "\n"


def metrics_command(connection: ConnectionRequest) -> list[str]:
    """SSH argv whose remote command does not include the caller's folder."""
    remote = f"/bin/sh -c {shlex.quote(METRICS_SCRIPT)} sshift-metrics"
    return ssh_command(connection, remote)


def default_metrics_runner(connection: ConnectionRequest) -> CommandRunner:
    del connection

    async def run(command: list[str]) -> CommandResult:
        return await run_ssh(command, stdout_limit=METRICS_STDOUT_LIMIT)

    return run


def blocked_metrics_runner(connection: ConnectionRequest) -> CommandRunner:
    """Refuse an unscoped shell. Hosted calls pass an isolated runner instead."""
    del connection

    async def run(command: list[str]) -> CommandResult:
        del command
        raise DiagnosticError("ssh_failed")

    return run


def _u64(token: str) -> int:
    if not _INT.fullmatch(token):
        raise ValueError("int")
    value = int(token)
    if value > 2**64 - 1:
        raise ValueError("range")
    return value


def _load(token: str) -> float:
    if not _LOAD.fullmatch(token):
        raise ValueError("load")
    return float(token)


def _uptime(token: str) -> float:
    if not _UPTIME.fullmatch(token):
        raise ValueError("uptime")
    return float(token)


def _kibibytes(value: int) -> int:
    if value > (2**63 - 1) // 1024:
        raise ValueError("memory")
    return value * 1024


def _percent(part: int, total: int) -> float:
    return ((part * 1000) // total) / 10


def _rate(before: int, after: int, interval: float | None) -> int | None:
    if interval is None or after < before:
        return None
    return int((after - before) / interval)


@dataclass
class _Sample:
    cpu: tuple[int, ...] | None = None
    cores: int | None = None
    mem: tuple[int, int, int, int] | None = None
    load: tuple[float, float, float] | None = None
    uptime: float | None = None
    network: list[tuple[str, int, int]] = field(default_factory=list)
    disks: list[tuple[str, int, int]] = field(default_factory=list)
    net_names: set[str] = field(default_factory=set)
    disk_names: set[str] = field(default_factory=set)


def _series(sample: _Sample, kind: str, parts: list[str]) -> None:
    if len(parts) != 5 or not _NAME.fullmatch(parts[2]):
        raise ValueError(kind)
    name, first, second = parts[2], _u64(parts[3]), _u64(parts[4])
    if kind == "net":
        if name in sample.net_names or len(sample.network) >= _MAX_SERIES:
            raise ValueError("net")
        sample.net_names.add(name)
        sample.network.append((name, first, second))
        return
    if name in sample.disk_names or len(sample.disks) >= _MAX_SERIES:
        raise ValueError("disk")
    sample.disk_names.add(name)
    sample.disks.append((name, first, second))


def _fill(sample: _Sample, parts: list[str]) -> None:
    kind = parts[0]
    if kind == "cpu":
        if sample.cpu is not None or len(parts) != 10:
            raise ValueError("cpu")
        sample.cpu = tuple(_u64(part) for part in parts[2:])
    elif kind == "cores":
        if sample.cores is not None or len(parts) != 3:
            raise ValueError("cores")
        cores = _u64(parts[2])
        if cores > 4096:
            raise ValueError("cores")
        sample.cores = int(cores)
    elif kind == "mem":
        if sample.mem is not None or len(parts) != 6:
            raise ValueError("mem")
        total, avail, swap_total, swap_free = (_u64(part) for part in parts[2:])
        if total <= 0 or avail > total or swap_free > swap_total:
            raise ValueError("mem")
        sample.mem = (int(total), int(avail), int(swap_total), int(swap_free))
    elif kind == "load":
        if sample.load is not None or len(parts) != 5:
            raise ValueError("load")
        sample.load = (_load(parts[2]), _load(parts[3]), _load(parts[4]))
    elif kind == "uptime":
        if sample.uptime is not None or len(parts) != 3:
            raise ValueError("uptime")
        sample.uptime = _uptime(parts[2])
    elif kind in {"net", "disk"}:
        _series(sample, kind, parts)
    else:
        raise ValueError("kind")


def _require(sample: _Sample) -> tuple[tuple[int, ...], int, tuple[int, int, int, int],
                                     tuple[float, float, float], float]:
    if (sample.cpu is None or sample.cores is None or sample.mem is None
            or sample.load is None or sample.uptime is None):
        raise ValueError("sample")
    return sample.cpu, sample.cores, sample.mem, sample.load, sample.uptime


def parse_metrics(stdout: bytes) -> dict[str, object]:
    if len(stdout) > METRICS_STDOUT_LIMIT or b"\0" in stdout:
        raise ValueError("limit")
    try:
        text = stdout.decode("ascii")
    except UnicodeError:
        raise ValueError("ascii") from None
    lines = text.splitlines()
    if (not lines or len(lines) > _MAX_LINES or lines[0] != "SSHIFT_METRICS_V1"
            or lines[-1] != "SSHIFT_METRICS_END"):
        raise ValueError("marker")
    samples = {"a": _Sample(), "b": _Sample()}
    for line in lines[1:-1]:
        if not line or len(line) > 180 or "\t" in line:
            raise ValueError("line")
        parts = line.split(" ")
        if len(parts) < 3 or parts[1] not in samples:
            raise ValueError("tag")
        _fill(samples[parts[1]], parts)
    cpu_a, _, mem_a, _, up_a = _require(samples["a"])
    cpu_b, cores, mem_b, load, up_b = _require(samples["b"])
    del mem_a
    delta = up_b - up_a
    interval = delta if 0 < delta < 30 else None
    usable = interval if interval is not None and 0.2 <= interval <= 5 else None
    cpu_delta = [after - before for before, after in zip(cpu_a, cpu_b, strict=True)]
    if any(item < 0 for item in cpu_delta) or sum(cpu_delta) <= 0:
        cpu_percent: float | None = None
        iowait_percent: float | None = None
    else:
        total_ticks = sum(cpu_delta)
        cpu_percent = _percent(total_ticks - cpu_delta[3] - cpu_delta[4], total_ticks)
        iowait_percent = _percent(cpu_delta[4], total_ticks)
    total, avail, swap_total, swap_free = (_kibibytes(item) for item in mem_b)
    previous_net = {name: (rx, tx) for name, rx, tx in samples["a"].network}
    previous_disk = {name: (read, write) for name, read, write in samples["a"].disks}
    network = [{
        "name": name,
        "rx_bps": _rate(previous_net[name][0], rx, usable) if name in previous_net else None,
        "tx_bps": _rate(previous_net[name][1], tx, usable) if name in previous_net else None,
    } for name, rx, tx in samples["b"].network]
    disks = [{
        "name": name,
        "read_bps": _rate(previous_disk[name][0] * 512, rx * 512, usable)
        if name in previous_disk else None,
        "write_bps": _rate(previous_disk[name][1] * 512, wx * 512, usable)
        if name in previous_disk else None,
    } for name, rx, wx in samples["b"].disks]
    return {
        "interval_ms": None if interval is None else int(round(interval * 1000)),
        "cores": cores,
        "cpu": {"percent": cpu_percent, "iowait_percent": iowait_percent},
        "load": {"m1": load[0], "m5": load[1], "m15": load[2]},
        "memory": {
            "total": total, "available": avail, "used": total - avail,
            "swap_total": swap_total, "swap_free": swap_free,
            "swap_used": swap_total - swap_free,
        },
        "uptime_seconds": int(up_b),
        "network": network,
        "disks": disks,
    }


def interpret_metrics(result: CommandResult) -> dict[str, object]:
    if result.returncode == 40 or (result.returncode not in {0, 255}):
        raise DiagnosticError("metrics_unavailable")
    if result.returncode == 255:
        raise ssh_failure(result)
    if len(result.stdout) > METRICS_STDOUT_LIMIT:
        raise DiagnosticError("output_limit")
    try:
        return parse_metrics(result.stdout)
    except ValueError:
        raise DiagnosticError("metrics_unavailable") from None
