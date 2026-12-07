"""Bounded, read-only inspection of a local QCOW2 v3 backing chain."""

from __future__ import annotations

import hashlib
import os
import posixpath
import stat
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .ui import EXIT_STATE, Fail

_MAX_DEPTH = 16
_HEADER_SIZE = 104
_BACKING_FORMAT = 0xE2792ACA
_EXTERNAL_DATA_FILE = 0x44415441
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
_FILE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW


@contextmanager
def _directory(anchor: int, parts: tuple[str, ...]) -> Iterator[int]:
    directory = os.dup(anchor)
    try:
        for part in parts:
            child = os.open(part, _DIR_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def _chain_root(raw: Path) -> Iterator[tuple[Path, int]]:
    root = raw.expanduser().absolute()
    if root == Path(root.anchor) or ".." in root.parts:
        raise ValueError("chain root must be an explicit local directory, without '..'")
    anchor = os.open(root.anchor, _DIR_FLAGS)
    try:
        with _directory(anchor, root.parts[1:]) as directory:
            yield root, directory
    finally:
        os.close(anchor)


def _within_root(root: Path, parent: Path, name: str) -> Path:
    # QEMU can interpret colon-prefixed names as protocols or image options.
    # Accept ordinary local paths only and resolve them beneath our open root.
    if not name or ":" in name or "\\" in name or any(not char.isprintable() for char in name):
        raise ValueError("unsupported backing or disk path: use an ordinary local file path")
    if name.endswith(("/", "/.")):
        raise ValueError("disk paths must not end in a directory component")
    path = Path(name)
    # A leading ../ on a relative backing name walks the already-pinned
    # containing path. Never normalize away a named component just before
    # '..': QEMU could resolve that component as a symlink with different semantics.
    parts = path.parts
    leading_parents = 0
    if not path.is_absolute():
        for part in parts:
            if part != "..":
                break
            leading_parents += 1
    if ".." in parts[leading_parents:]:
        raise ValueError("'..' is only allowed at the start of a relative backing path")
    candidate = Path(posixpath.normpath(root / parent / path))
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError("backing or disk path leaves the selected root") from exc
    if not relative.parts:
        raise ValueError("disk path must name a file below the selected root")
    return relative


@contextmanager
def _image(anchor: int, path: Path):
    with _directory(anchor, path.parts[:-1]) as directory:
        entry = os.stat(path.name, dir_fd=directory, follow_symlinks=False)
        if not stat.S_ISREG(entry.st_mode):
            raise ValueError("disk layer is not a regular file (symlinks are not followed)")
        fd = os.open(path.name, _FILE_FLAGS, dir_fd=directory)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or (entry.st_dev, entry.st_ino) != (info.st_dev, info.st_ino):
                raise ValueError("disk layer changed while opening")
            yield stream, info
            current = os.fstat(stream.fileno())
            if (info.st_size, info.st_mtime_ns, info.st_ctime_ns) != (
                current.st_size, current.st_mtime_ns, current.st_ctime_ns,
            ):
                raise ValueError("disk layer changed while inspecting its header")


def _header(stream) -> tuple[int, str | None]:
    header = stream.read(_HEADER_SIZE)
    if len(header) != _HEADER_SIZE or header[:4] != b"QFI\xfb" or struct.unpack_from(">I", header, 4)[0] != 3:
        raise ValueError("expected a QCOW2 version 3 header")
    offset, length, bits, size, encryption = struct.unpack_from(">QIIQI", header, 8)
    incompatible = struct.unpack_from(">Q", header, 72)[0]
    header_size = struct.unpack_from(">I", header, 100)[0]
    if encryption or incompatible:
        raise ValueError("encrypted, dirty, corrupt, external-data or other incompatible-feature images are not supported")
    if not 9 <= bits <= 21 or not size:
        raise ValueError("invalid QCOW2 cluster size or virtual disk size")
    cluster = 1 << bits
    if not _HEADER_SIZE <= header_size <= cluster or header_size % 8:
        raise ValueError("invalid QCOW2 header length")
    if bool(offset) != bool(length) or (
        offset and (offset < header_size or length > 1023 or offset + length > cluster)
    ):
        raise ValueError("invalid QCOW2 backing name bounds")
    data = header + stream.read(cluster - len(header))
    if len(data) != cluster:
        raise ValueError("truncated QCOW2 header cluster")

    boundary = offset or cluster
    cursor = header_size
    format_seen = False
    while cursor + 8 <= boundary:
        kind, payload_len = struct.unpack_from(">II", data, cursor)
        cursor += 8
        if kind == 0 and payload_len == 0:
            break
        padded_end = cursor + ((payload_len + 7) & ~7)
        if not kind or padded_end > boundary:
            raise ValueError("invalid QCOW2 extension bounds")
        if kind == _EXTERNAL_DATA_FILE:
            raise ValueError("external data files are not supported")
        if kind == _BACKING_FORMAT:
            if format_seen or data[cursor:cursor + payload_len] != b"qcow2":
                raise ValueError("expected exactly one declared QCOW2 backing format")
            format_seen = True
        cursor = padded_end
    else:
        raise ValueError("missing QCOW2 header extension terminator")
    if not offset:
        if format_seen:
            raise ValueError("backing format declared without a backing file")
        return size, None
    if not format_seen:
        raise ValueError("backing format is undeclared; refusing to guess")
    try:
        return size, data[offset:offset + length].decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("backing name must be UTF-8") from exc


def _layer_digest(stream, size: int) -> str:
    stream.seek(0)
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = stream.read(min(1024 * 1024, remaining))
        if not block:
            raise ValueError("disk layer ended during fingerprinting")
        digest.update(block)
        remaining -= len(block)
    if stream.read(1):
        raise ValueError("disk layer grew during fingerprinting")
    return digest.hexdigest()


def _walk_chain(
    root: Path, anchor: int, image_name: str, capacity: int | None = None, *,
    hash_layers: bool = False, portable: bool = False,
) -> list[dict]:
    layers = []
    visited = set()
    path = _within_root(root, Path(), image_name)
    while True:
        if len(layers) == _MAX_DEPTH:
            raise ValueError("backing chain exceeds the 16-layer limit")
        with _image(anchor, path) as (stream, info):
            identity = (info.st_dev, info.st_ino)
            if identity in visited:
                raise ValueError("backing chain contains an inode cycle")
            visited.add(identity)
            size, backing = _header(stream)
            if portable and backing is not None and Path(backing).is_absolute():
                raise ValueError("absolute backing paths cannot be staged in a relocated chain")
            digest = _layer_digest(stream, info.st_size) if hash_layers else None
        if capacity is not None and size != capacity:
            raise ValueError(
                f"layer {len(layers) + 1} (top to base) has {size} virtual bytes, "
                f"but the template requires exactly {capacity}"
            )
        layer = {"path": path.as_posix(), "file_bytes": info.st_size, "virtual_bytes": size}
        if digest is not None:
            layer["sha256"] = digest
        layers.append(layer)
        if backing is None:
            return layers
        path = _within_root(root, path.parent, backing)


def inspect_disk_chain(
    root_path: Path, image_name: str, template: Path | None = None, *, hash_layers: bool = False, portable: bool = False,
) -> dict:
    """Inspect at most 16 local layers; only the explicit fingerprint path reads full files."""
    capacity = None
    if template is not None:
        from .templates import load_template

        capacity = load_template(template).disk_gib * 1024**3
    try:
        with _chain_root(root_path) as (root, anchor):
            layers = _walk_chain(root, anchor, image_name, capacity, hash_layers=hash_layers, portable=portable)
    except (OSError, ValueError) as exc:
        raise Fail(f"disk-chain preflight failed: {exc}", EXIT_STATE) from exc
    report = {
        "schema": 1,
        "layers": layers,
        "verification": "QCOW2 headers and local backing paths only; no integrity or restore verification",
    }
    if capacity is not None:
        report["template_capacity_bytes"] = capacity
    return report
