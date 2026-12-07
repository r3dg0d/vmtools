"""Bounded local template validation and dry-run planning for libvirt guests."""

from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import validate_name
from .layout import LAYOUT
from .ui import EXIT_STATE, EXIT_USAGE, Fail

_MAX_TEMPLATE_BYTES = 16 * 1024
_GIB = 1024**3


@dataclass(frozen=True)
class Template:
    schema: int
    name: str
    guest: str
    cpus: int
    ram_gib: int
    disk_gib: int
    iso: str


def _unique_keys(pairs):
    data = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicate JSON field")
        data[key] = value
    return data


def _regular_read(path: Path):
    # O_NONBLOCK stops a race or a mistaken FIFO from hanging preflight.
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError("not a regular file")
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_identity(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _stable_read(path: Path, *, changed: str = "file changed during inspection"):
    with _regular_read(path) as stream:
        initial = _read_identity(os.fstat(stream.fileno()))
        yield stream
        if initial != _read_identity(os.fstat(stream.fileno())) or initial != _read_identity(path.stat()):
            raise ValueError(changed)


_SETTINGS_KEYS = ("name", "guest", "cpus", "ram_gib", "disk_gib")


def _read_json(path: Path, label: str):
    try:
        with _stable_read(path) as stream:
            payload = stream.read(_MAX_TEMPLATE_BYTES + 1)
        if len(payload) > _MAX_TEMPLATE_BYTES:
            raise ValueError(f"{label} exceeds 16 KiB")
        return json.loads(payload, object_pairs_hook=_unique_keys)
    except (OSError, ValueError, RecursionError) as exc:
        raise Fail(f"could not read {label}: {exc}", EXIT_USAGE) from exc


def _validate_settings(fields: dict) -> None:
    if not isinstance(fields["name"], str):
        raise Fail("template name must be a string", EXIT_USAGE)
    validate_name(fields["name"])
    if fields["guest"] not in ("linux", "windows"):
        raise Fail("template guest must be linux or windows", EXIT_USAGE)
    for key, minimum, maximum in (("cpus", 1, 256), ("ram_gib", 1, 1024), ("disk_gib", 1, 16384)):
        value = fields[key]
        if type(value) is not int or not minimum <= value <= maximum:
            raise Fail(f"{key} must be an integer between {minimum} and {maximum}", EXIT_USAGE)


def _require_iso_descriptor(stream) -> None:
    # Recognize ISO 9660/UDF metadata; this is not a bootability or signature check.
    stream.seek(16 * 2048)
    descriptors = stream.read(64 * 2048)
    headers = [descriptors[i:i + 7] for i in range(0, len(descriptors), 2048)]
    iso9660 = any(header == b"\x01CD001\x01" for header in headers)
    udf = any(header in (b"\x00NSR02\x01", b"\x00NSR03\x01") for header in headers)
    if not (iso9660 or udf):
        raise ValueError("no ISO 9660 or UDF volume descriptor")


def load_template(path: Path) -> Template:
    fields = _read_json(path, "template")
    if not isinstance(fields, dict) or set(fields) != set(Template.__dataclass_fields__):
        raise Fail("template requires exactly schema, name, guest, cpus, ram_gib, disk_gib and iso", EXIT_USAGE)
    if type(fields["schema"]) is not int or fields["schema"] != 1:
        raise Fail("template schema must be 1", EXIT_USAGE)
    _validate_settings(fields)
    raw = fields["iso"]
    if not isinstance(raw, str) or not raw or "://" in raw or "\0" in raw:
        raise Fail("iso must be a local file path, not a URL", EXIT_USAGE)
    try:
        iso = (path.absolute().parent / Path(raw).expanduser()).resolve(strict=True)
        with _stable_read(iso) as stream:
            _require_iso_descriptor(stream)
    except (OSError, ValueError, RuntimeError) as exc:
        raise Fail(f"invalid local installation media: {exc}", EXIT_USAGE) from exc
    return Template(**{**fields, "iso": str(iso)})


def _storage_root(directory: Path) -> Path:
    while not directory.exists():
        if directory.is_symlink() or directory == directory.parent:
            raise ValueError("missing or broken storage directory")
        directory = directory.parent
    if not directory.is_dir() or not os.access(directory, os.W_OK | os.X_OK):
        raise ValueError("storage directory is not accessible for writing")
    return directory


def build_plan(template: Template) -> dict:
    disk = LAYOUT.data.absolute() / "disks" / f"{template.name}.qcow2"
    metadata = LAYOUT.data.absolute() / "metadata" / f"vm-{template.name}.json"
    for output in (disk, metadata):
        if os.path.lexists(output):
            raise Fail(f"planned output already exists: {output}", EXIT_STATE)
    try:
        available = shutil.disk_usage(_storage_root(disk.parent)).free
        _storage_root(metadata.parent)
    except (OSError, ValueError) as exc:
        raise Fail(f"storage preflight failed: {exc}", EXIT_STATE) from exc

    logical = template.disk_gib * _GIB
    warnings = []
    if logical > available:
        warnings.append("Free space is below the requested disk capacity; a sparse disk may exhaust it as it grows.")
    available_cpus = len(os.sched_getaffinity(0)) if hasattr(os, "sched_getaffinity") else (os.cpu_count() or 1)
    if template.cpus > available_cpus:
        warnings.append("Requested CPUs exceed the CPUs available to this process.")
    return {
        "schema": 1,
        "dry_run": True,
        "template": asdict(template),
        "storage": {
            "disk_path": str(disk), "metadata_path": str(metadata),
            "logical_bytes": logical, "free_bytes": available,
        },
        "available_cpus": available_cpus,
        "warnings": warnings,
        "not_checked": [
            "libvirt connectivity or domain-name availability",
            "guest OS, media bootability, or cryptographic verification",
            "guest memory availability, firmware, networking, or hypervisor capabilities",
        ],
    }


def save_template(path: Path, template: Template) -> None:
    """Atomically publish a normalized, new template without replacing any file."""
    temporary = None
    try:
        fd, name = tempfile.mkstemp(prefix=".vmtools-template.", dir=path.parent)
        temporary = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(asdict(template), stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, path)
    except FileExistsError as exc:
        raise Fail(f"template destination already exists: {path}", EXIT_STATE) from exc
    except OSError as exc:
        raise Fail(f"could not save template: {exc}", EXIT_STATE) from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
