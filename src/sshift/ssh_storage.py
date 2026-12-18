"""Validate capacity metadata from an untrusted remote filesystem probe."""

from __future__ import annotations

import json
import re
import unicodedata
from typing import TypedDict

STORAGE_OUTPUT_LIMIT = 262144


class Storage(TypedDict):
    path: str
    filesystem: str
    status: str
    total: int | None
    used: int | None
    available: int | None


class StorageSnapshot(TypedDict):
    context: str
    root: str
    storages: list[Storage]
    partial: bool


def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate storage field")
        result[key] = value
    return result


def parse_storage(output: bytes) -> tuple[list[Storage], bool]:
    try:
        marker = b"SSHIFT_STORAGE_V1\0"
        if (len(output) > STORAGE_OUTPUT_LIMIT or not output.startswith(marker)
                or not output.endswith(b"\0")):
            raise ValueError("Invalid storage protocol")
        data = json.loads(output[len(marker):-1].decode("ascii"), object_pairs_hook=unique_fields)
        if (not isinstance(data, dict) or set(data) != {"version", "storages", "partial"}
                or type(data["version"]) is not int or data["version"] != 1
                or type(data["partial"]) is not bool or not isinstance(data["storages"], list)
                or not 1 <= len(data["storages"]) <= 128):
            raise ValueError("Invalid storage response")
        entries: list[Storage] = []
        seen: set[str] = set()
        for item in data["storages"]:
            if not isinstance(item, dict) or set(item) != {
                "path_hex", "filesystem", "status", "total", "used", "available"
            }:
                raise ValueError("Invalid storage fields")
            raw = item["path_hex"]
            if (not isinstance(raw, str) or not re.fullmatch(r"(?:[0-9a-f]{2}){0,1024}", raw)):
                raise ValueError("Invalid storage path")
            path = bytes.fromhex(raw).decode("utf-8")
            if (path in seen or (path and any(p in {"", ".", ".."} for p in path.split("/")))
                    or any(unicodedata.category(c) in {"Cc", "Cf", "Cs"} for c in path)):
                raise ValueError("Invalid storage path")
            seen.add(path)
            filesystem = item["filesystem"]
            if not isinstance(filesystem, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{0,64}", filesystem):
                raise ValueError("Invalid filesystem")
            status = item["status"]
            total, used, available = item["total"], item["used"], item["available"]
            if status == "ok":
                if (any(type(v) is not int or not 0 <= v <= 2**63-1 for v in (total, used, available))
                        or total == 0 or used + available > total):
                    raise ValueError("Invalid capacity")
            elif status != "unavailable" or any(v is not None for v in (total, used, available)):
                raise ValueError("Invalid capacity status")
            entries.append({"path": path, "filesystem": filesystem, "status": status,
                            "total": total, "used": used, "available": available})
        if entries[0]["path"] != "" or (any(e["status"] != "ok" for e in entries) and not data["partial"]):
            raise ValueError("Missing root storage or partial status")
        return entries, data["partial"]
    except (ValueError, TypeError, RecursionError, OverflowError):
        raise ValueError("Invalid storage response") from None
