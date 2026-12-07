"""Recreate a portable local VM template from a trusted settings fingerprint."""

from __future__ import annotations

import os
from pathlib import Path

from .disk_chain import _chain_root, _image
from .raw_stage import _require_new_destination
from .template_fingerprint import _iso_digest, load_fingerprint
from .templates import Template, save_template
from .ui import EXIT_STATE, EXIT_USAGE, Fail


def _plain_filename(name: str, suffix: str) -> bool:
    return (
        bool(name) and not name.startswith("~")
        and not any(char in "/\\:" or not char.isprintable() for char in name)
        and Path(name).suffix.lower() == suffix
    )


def rebind_template(fingerprint: Path, destination: Path, iso: str) -> dict:
    """Publish a new relative-path template after checking a colocated regular ISO."""
    target = destination.expanduser().absolute()
    if not _plain_filename(target.name, ".json") or not _plain_filename(iso, ".iso"):
        raise Fail("use a new .json destination and an ISO basename ending in .iso", EXIT_USAGE)
    expected = load_fingerprint(fingerprint)
    try:
        with _chain_root(target.parent) as (_, parent):
            _require_new_destination(parent, target.name)
            with _image(parent, Path(iso)) as (stream, info):
                if info.st_size != expected["media"]["bytes"] or _iso_digest(stream) != expected["media"]["sha256"]:
                    raise ValueError("recovered ISO bytes do not match the trusted fingerprint")
            named = os.stat(iso, dir_fd=parent, follow_symlinks=False)
            if (named.st_dev, named.st_ino, named.st_size, named.st_mtime_ns, named.st_ctime_ns) != (
                info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
            ):
                raise ValueError("recovered ISO changed before template publication")
            # Use the pinned parent for publication; the saved JSON never contains
            # either input path or a Linux descriptor path.
            template = Template(schema=1, iso=iso, **expected["settings"])
            save_template(Path(f"/proc/self/fd/{parent}") / target.name, template)
    except (OSError, ValueError) as exc:
        raise Fail(f"template rebind failed: {exc}", EXIT_STATE) from exc
    return {
        "schema": 1, "rebound": True, "portable": True,
        "verification": "local settings and ISO bytes matched an unsigned fingerprint; no guest or boot validation",
    }
