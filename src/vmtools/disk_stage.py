"""Copy a stopped relative-backed QCOW2 chain in a no-clobber transaction."""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import tempfile
from pathlib import Path

from .disk_chain import _chain_root, _directory, _image, _walk_chain, _within_root
from .disk_fingerprint import disk_layer_fingerprint, load_disk_fingerprint
from .raw_stage import _require_new_destination
from .ui import EXIT_STATE, Fail


def _publish(parent: int, staged: str, name: str) -> None:
    # Linux atomically refuses *all* existing destination entries, including
    # empty directories. Plain rename() can replace an empty directory.
    try:
        rename = ctypes.CDLL(None, use_errno=True).renameat2
    except AttributeError as exc:
        raise ValueError("filesystem publication requires Linux renameat2 support") from exc
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    if rename(parent, os.fsencode(staged), parent, os.fsencode(name), 1) != 0:  # RENAME_NOREPLACE
        code = ctypes.get_errno()
        if code == errno.EEXIST:
            raise ValueError("destination appeared during staging; refusing to overwrite")
        raise OSError(code, os.strerror(code))


def _copy_layer(source: int, relative: Path, size: int, private: Path) -> None:
    target = private / relative
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _copy_exact_file(source, relative, size, target)


def _copy_exact_file(source: int, relative: Path, size: int, target: Path) -> None:
    """Copy one pinned regular file, preserving bytes and no destination entry."""
    with _image(source, relative) as (input_file, info):
        if info.st_size != size:
            raise ValueError("source file size changed before staging")
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as output:
            remaining = size
            while remaining:
                block = input_file.read(min(1024 * 1024, remaining))
                if not block:
                    raise ValueError("source file ended during staging")
                output.write(block)
                remaining -= len(block)
            if input_file.read(1):
                raise ValueError("source file grew during staging")
            output.flush()
            os.fsync(output.fileno())


def stage_disk_chain(root: Path, image: str, fingerprint: Path, destination: Path) -> dict:
    expected = load_disk_fingerprint(fingerprint)
    target = destination.expanduser().absolute()
    try:
        with _chain_root(root) as (source_root, source), _chain_root(target.parent) as (parent_path, parent):
            if target.is_relative_to(source_root):
                raise ValueError("destination must be outside the source root")
            _within_root(parent_path, Path(), target.name)
            _require_new_destination(parent, target.name)
            relative_top = _within_root(source_root, Path(), image)
            layers = _walk_chain(source_root, source, image, portable=True)
            sizes = [(layer["file_bytes"], layer["virtual_bytes"]) for layer in layers]
            if sizes != [(layer["file_bytes"], layer["virtual_bytes"]) for layer in expected["layers"]]:
                raise ValueError("source layer count or sizes do not match the trusted fingerprint")
            space = os.fstatvfs(parent)
            if sum(size for size, _ in sizes) > space.f_bavail * space.f_frsize:
                raise ValueError("insufficient free space for the full chain copy")

            # Create private scratch through the pinned parent, not through a
            # pathname that could subsequently refer to another directory.
            scratch = Path(tempfile.mkdtemp(prefix=".vmtools-chain-", dir=f"/proc/self/fd/{parent}"))
            published = False
            try:
                for layer in layers:
                    _copy_layer(source, Path(layer["path"]), layer["file_bytes"], scratch)
                with _directory(parent, (scratch.name,)) as copied:
                    verified = _walk_chain(parent_path / scratch.name, copied, relative_top.as_posix(),
                                           hash_layers=True, portable=True)
                if disk_layer_fingerprint(verified) != expected:
                    raise ValueError("copied chain does not match the trusted fingerprint")
                _publish(parent, scratch.name, target.name)
                published = True
            finally:
                if not published:
                    shutil.rmtree(scratch, ignore_errors=True)
    except (OSError, ValueError) as exc:
        raise Fail(f"disk-chain staging failed: {exc}", EXIT_STATE) from exc
    return {
        "schema": 1, "staged": True, "layer_count": len(layers), "top": relative_top.as_posix(),
        "verification": "copied QCOW2 files and backing order only; no guest, restore or backup authenticity verification",
    }
