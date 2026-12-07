"""Unsigned fingerprints of complete files in a stopped local QCOW2 chain."""

from __future__ import annotations

import re
from itertools import zip_longest
from pathlib import Path

from .disk_chain import _MAX_DEPTH, inspect_disk_chain
from .templates import _read_json
from .ui import EXIT_USAGE, Fail

_KIND = "vmtools.qcow2-chain"
_KEYS = {"file_bytes", "virtual_bytes", "sha256"}


def fingerprint_disk_chain(root: Path, image: str) -> dict:
    return disk_layer_fingerprint(inspect_disk_chain(root, image, hash_layers=True)["layers"])


def disk_layer_fingerprint(layers: list[dict]) -> dict:
    # Layer names, roots, host inode numbers and times are not portable.
    return {"schema": 1, "kind": _KIND, "layers": [
        {key: layer[key] for key in sorted(_KEYS)} for layer in layers
    ]}


def load_disk_fingerprint(path: Path) -> dict:
    record = _read_json(path, "disk-chain fingerprint")
    if (
        not isinstance(record, dict) or set(record) != {"schema", "kind", "layers"}
        or type(record["schema"]) is not int or record["schema"] != 1 or record["kind"] != _KIND
        or not isinstance(record["layers"], list) or not 1 <= len(record["layers"]) <= _MAX_DEPTH
    ):
        raise Fail("invalid or unsupported disk-chain fingerprint", EXIT_USAGE)
    for layer in record["layers"]:
        if (
            not isinstance(layer, dict) or set(layer) != _KEYS
            or any(type(layer[key]) is not int or not 0 < layer[key] <= 2**64 - 1 for key in ("file_bytes", "virtual_bytes"))
            or not isinstance(layer["sha256"], str) or re.fullmatch(r"[a-f0-9]{64}", layer["sha256"]) is None
        ):
            raise Fail("invalid disk-chain fingerprint layer", EXIT_USAGE)
    return record


def verify_disk_fingerprint(expected: dict, current: dict) -> dict:
    changed = [number for number, (before, after) in enumerate(zip_longest(expected["layers"], current["layers"]), 1)
               if before != after]
    return {
        "schema": 1, "matches": not changed, "changed_layers": changed,
        "expected_layers": len(expected["layers"]), "observed_layers": len(current["layers"]),
        "verification": "local QCOW2 files and backing order only; unsigned, no guest or restore validation",
    }
