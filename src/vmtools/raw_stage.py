"""Stage a verified flat image as a new local file, never as a guest."""

from __future__ import annotations

import hashlib
import os
import re
import secrets
from pathlib import Path

from .disk_chain import _chain_root, _directory, _image
from .ui import EXIT_STATE, EXIT_USAGE, Fail

_BLOCK = 1024 * 1024


def _raw_path(name: str) -> Path:
    if not name or ":" in name or "\\" in name or any(not char.isprintable() for char in name):
        raise Fail("use ordinary local .raw paths", EXIT_USAGE)
    path = Path(name).expanduser().absolute()
    if name.endswith(("/", "/.")) or path.suffix.lower() != ".raw" or ".." in path.parts:
        raise Fail("use explicit .raw file paths without '..' or directory suffixes", EXIT_USAGE)
    return path


def _require_new_destination(directory: int, name: str) -> None:
    info = os.fstat(directory)
    if info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("destination directory must be user-owned and not group/world writable")
    try:
        os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return
    raise ValueError("destination already exists; refusing to overwrite")


def _check_geometry(size: int, expected_bytes: int | None) -> None:
    if size < 512 or size % 512:
        raise ValueError("source must be nonempty and aligned to 512-byte raw sectors")
    if expected_bytes is not None and size != expected_bytes:
        raise ValueError(f"source has {size} bytes but the template requires exactly {expected_bytes} bytes")


def _stream(source, size: int, expected: str, target=None) -> None:
    digest = hashlib.sha256()
    remaining = size
    while remaining:
        block = source.read(min(remaining, _BLOCK))
        if not block:
            raise ValueError("source ended before the recorded size")
        if remaining == size and block.startswith(b"QFI\xfb"):
            raise ValueError("QCOW2 input is not a flat raw image")
        digest.update(block)
        if target is not None:
            target.write(block)
        remaining -= len(block)
    if source.read(1):
        raise ValueError("source grew during copying")
    if digest.hexdigest() != expected:
        raise ValueError("source SHA-256 did not match")
    if target is not None:
        target.flush()
        os.fsync(target.fileno())


def _stage_copy(source: Path, destination: Path, expected: str, expected_bytes: int | None) -> tuple[int, str | None]:
    with _chain_root(source.parent) as (_, source_dir), _chain_root(destination.parent) as (_, destination_dir):
        _require_new_destination(destination_dir, destination.name)
        pending = f".vmtools-raw-{secrets.token_hex(12)}"
        os.mkdir(pending, mode=0o700, dir_fd=destination_dir)
        published = False
        cleanup_pending = None
        try:
            with _directory(destination_dir, (pending,)) as scratch:
                try:
                    with _image(source_dir, Path(source.name)) as (input_file, info):
                        size = info.st_size
                        _check_geometry(size, expected_bytes)
                        space = os.fstatvfs(destination_dir)
                        if size > space.f_bavail * space.f_frsize:
                            raise ValueError("insufficient free space for the full raw copy")
                        fd = os.open(
                            "image.raw", os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                            0o600, dir_fd=scratch,
                        )
                        with os.fdopen(fd, "wb") as output_file:
                            os.fchmod(output_file.fileno(), 0o600)
                            _stream(input_file, size, expected, output_file)
                    # The source context has rechecked its inode metadata. Publish
                    # only now, and never follow or replace a destination entry.
                    try:
                        os.link(
                            "image.raw", destination.name, src_dir_fd=scratch,
                            dst_dir_fd=destination_dir, follow_symlinks=False,
                        )
                    except FileExistsError as exc:
                        raise ValueError("destination appeared during copying; refusing to overwrite") from exc
                    published = True
                finally:
                    try:
                        os.unlink("image.raw", dir_fd=scratch)
                    except FileNotFoundError:
                        pass
                    except OSError:
                        if not published:
                            raise
                        cleanup_pending = pending
        finally:
            try:
                os.rmdir(pending, dir_fd=destination_dir)
            except FileNotFoundError:
                pass
            except OSError:
                if not published:
                    raise
                cleanup_pending = pending
    return size, cleanup_pending


def _expected_digest(sha256: str) -> str:
    if re.fullmatch(r"[0-9A-Fa-f]{64}", sha256) is None:
        raise Fail("--sha256 must be exactly 64 hex digits from a trusted copy", EXIT_USAGE)
    return sha256.lower()


def _template_bytes(template: Path | None) -> int | None:
    if template is None:
        return None
    from .templates import load_template

    return load_template(template).disk_gib * 1024**3


def verify_raw(source: str, sha256: str, template: Path) -> dict:
    expected = _expected_digest(sha256)
    source_path = _raw_path(source)
    expected_bytes = _template_bytes(template)
    try:
        with _chain_root(source_path.parent) as (_, source_dir):
            with _image(source_dir, Path(source_path.name)) as (input_file, info):
                size = info.st_size
                _check_geometry(size, expected_bytes)
                _stream(input_file, size, expected)
    except (OSError, ValueError) as exc:
        raise Fail(f"raw backup verification failed: {exc}", EXIT_STATE) from exc
    return {
        "schema": 1, "verified": True, "bytes": size, "sha256": expected,
        "template_capacity_bytes": expected_bytes,
        "verification": "local raw bytes and template capacity only; no guest or backup authenticity verification",
    }


def stage_raw(source: str, destination: str, sha256: str, template: Path | None = None) -> dict:
    expected = _expected_digest(sha256)
    source_path, target_path = _raw_path(source), _raw_path(destination)
    expected_bytes = _template_bytes(template)
    try:
        size, cleanup_pending = _stage_copy(source_path, target_path, expected, expected_bytes)
    except (OSError, ValueError) as exc:
        raise Fail(f"raw staging failed: {exc}", EXIT_STATE) from exc
    report = {
        "schema": 1, "staged": True, "bytes": size, "sha256": expected,
        "verification": "local raw file copy only; no guest, restore or backup authenticity verification",
    }
    if expected_bytes is not None:
        report["template_capacity_bytes"] = expected_bytes
    if cleanup_pending is not None:
        report["staging_cleanup_pending"] = cleanup_pending
    return report
