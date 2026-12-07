"""Explicit file-only backup of an OVMF variable store tied to exact CODE bytes."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .disk_chain import _chain_root, _image
from .raw_stage import _require_new_destination
from .templates import _read_json
from .ui import EXIT_STATE, EXIT_USAGE, Fail

_KIND = "vmtools.ovmf-pair"
_LIMIT = 64 * 1024**2


def _flash_size(size: int) -> bool:
    return 4096 <= size <= _LIMIT and size % 4096 == 0


def _fd_path(path: Path) -> Path:
    result = path.expanduser().absolute()
    if result.suffix.lower() != ".fd" or any(not c.isprintable() or c in ":\\" for c in result.name):
        raise Fail("select an explicit local .fd file", EXIT_USAGE)
    return result


@contextmanager
def _flash_input(path: Path):
    with _chain_root(path.parent) as (_, parent), _image(parent, Path(path.name)) as (stream, info):
        if not _flash_size(info.st_size):
            raise ValueError("firmware file must be 4 KiB-aligned and between 4 KiB and 64 MiB")
        yield stream, info.st_size


def _measure(source, size: int, output=None) -> dict:
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        chunk = source.read(min(remaining, 1024 * 1024))
        if not chunk:
            raise ValueError("firmware file ended during verification")
        if remaining == size and chunk.startswith(b"QFI\xfb"):
            raise ValueError("QCOW2 is not a raw firmware file")
        remaining -= len(chunk)
        digest.update(chunk)
        if output is not None:
            output.write(chunk)
    if source.read(1):
        raise ValueError("firmware file grew during verification")
    return {"bytes": size, "sha256": digest.hexdigest()}


def _validate_distinct(code: dict, variables: dict) -> None:
    if code == variables:
        raise ValueError("CODE and VARS are identical; separate firmware files are required")


def fingerprint_ovmf(code_path: Path, vars_path: Path) -> dict:
    code_path, vars_path = _fd_path(code_path), _fd_path(vars_path)
    try:
        with _flash_input(code_path) as (source, size):
            code = _measure(source, size)
        with _flash_input(vars_path) as (source, size):
            variables = _measure(source, size)
        _validate_distinct(code, variables)
    except (OSError, ValueError) as exc:
        raise Fail(f"OVMF fingerprint failed: {exc}", EXIT_STATE) from exc
    return {"schema": 1, "kind": _KIND, "code": code, "variables": variables}


def load_ovmf_fingerprint(path: Path) -> dict:
    record = _read_json(path, "OVMF fingerprint")
    if (
        not isinstance(record, dict) or set(record) != {"schema", "kind", "code", "variables"}
        or type(record["schema"]) is not int or record["schema"] != 1 or record["kind"] != _KIND
    ):
        raise Fail("invalid or unsupported OVMF fingerprint", EXIT_USAGE)
    for role in ("code", "variables"):
        image = record[role]
        if (
            not isinstance(image, dict) or set(image) != {"bytes", "sha256"}
            or type(image["bytes"]) is not int or not _flash_size(image["bytes"])
            or not isinstance(image["sha256"], str) or re.fullmatch(r"[a-f0-9]{64}", image["sha256"]) is None
        ):
            raise Fail(f"invalid {role} in OVMF fingerprint", EXIT_USAGE)
    if record["code"] == record["variables"]:
        raise Fail("OVMF fingerprint must describe distinct CODE and VARS files", EXIT_USAGE)
    return record


def stage_ovmf_vars(code_path: Path, vars_path: Path, fingerprint: Path, destination: Path) -> dict:
    expected = load_ovmf_fingerprint(fingerprint)
    code_path, vars_path, target = _fd_path(code_path), _fd_path(vars_path), _fd_path(destination)
    try:
        with _chain_root(target.parent) as (_, parent):
            _require_new_destination(parent, target.name)
            with _flash_input(code_path) as (source, size):
                if size != expected["code"]["bytes"] or _measure(source, size) != expected["code"]:
                    raise ValueError("selected CODE bytes do not match the trusted fingerprint")
            with tempfile.TemporaryDirectory(prefix=".vmtools-vars-", dir=f"/proc/self/fd/{parent}", ignore_cleanup_errors=True) as private:
                pending = Path(private) / "vars.fd"
                with _flash_input(vars_path) as (source, size):
                    if size != expected["variables"]["bytes"]:
                        raise ValueError("selected VARS bytes do not match the trusted fingerprint")
                    fd = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                    with os.fdopen(fd, "wb") as output:
                        if _measure(source, size, output) != expected["variables"]:
                            raise ValueError("selected VARS bytes do not match the trusted fingerprint")
                        output.flush()
                        os.fsync(output.fileno())
                os.link(pending, target.name, dst_dir_fd=parent, follow_symlinks=False)
    except FileExistsError as exc:
        raise Fail("OVMF staging failed: destination appeared during copy; refusing to overwrite", EXIT_STATE) from exc
    except (OSError, ValueError) as exc:
        raise Fail(f"OVMF staging failed: {exc}", EXIT_STATE) from exc
    return {
        "schema": 1, "staged": True, "vars_bytes": expected["variables"]["bytes"],
        "verification": "matched exact CODE and VARS bytes only; unsigned, no firmware compatibility or guest validation",
    }
