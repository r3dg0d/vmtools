"""Publish one portable cold restore set only after independent re-verification."""

from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path

from .disk_chain import _chain_root, _directory, _walk_chain, _within_root
from .disk_fingerprint import load_disk_fingerprint
from .disk_stage import _copy_exact_file, _publish, stage_disk_chain
from .ovmf_backup import load_ovmf_fingerprint, stage_ovmf_vars
from .raw_stage import _require_new_destination
from .restore_plan import restore_plan, save_restore_report
from .template_fingerprint import load_fingerprint
from .template_rebind import rebind_template
from .templates import _SETTINGS_KEYS, load_template
from .ui import EXIT_STATE, Fail


def _record(path: Path, document: dict) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        json.dump(document, stream, indent=2, sort_keys=True)
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _copy_aux(source: Path, target: Path, size: int) -> None:
    source = source.expanduser().absolute()
    with _chain_root(source.parent) as (_, parent):
        _copy_exact_file(parent, Path(source.name), size, target)


def _same_directory(path: Path, fd: int) -> None:
    named, opened = path.stat(follow_symlinks=False), os.fstat(fd)
    if (named.st_dev, named.st_ino) != (opened.st_dev, opened.st_ino):
        raise ValueError("staging directory path changed")


def stage_restore_set(
    template_path: Path, template_record: Path, root: Path, top: str, disk_record: Path,
    destination: Path, ovmf: list[Path] | None,
) -> dict:
    expected_template = load_fingerprint(template_record)
    expected_disk = load_disk_fingerprint(disk_record)
    expected_ovmf = load_ovmf_fingerprint(ovmf[2]) if ovmf else None
    template = load_template(template_path)
    if expected_template["settings"] != {key: getattr(template, key) for key in _SETTINGS_KEYS}:
        raise Fail("restore set template settings do not match the trusted fingerprint", EXIT_STATE)
    target = destination.expanduser().absolute()
    try:
        with _chain_root(root) as (source_root, source_fd), _chain_root(target.parent) as (parent_path, parent):
            if target.is_relative_to(source_root):
                raise ValueError("destination must be outside the source disk root")
            _within_root(parent_path, Path(), target.name)
            _require_new_destination(parent, target.name)
            _walk_chain(source_root, source_fd, top, template.disk_gib * 1024**3, portable=True)

            total = expected_template["media"]["bytes"] + sum(row["file_bytes"] for row in expected_disk["layers"])
            if expected_ovmf:
                total += expected_ovmf["code"]["bytes"] + expected_ovmf["variables"]["bytes"]
            space = os.fstatvfs(parent)
            if total > space.f_bavail * space.f_frsize:
                raise ValueError("insufficient free space for the full restore set")

            pinned_scratch = Path(tempfile.mkdtemp(prefix=".vmtools-set-", dir=f"/proc/self/fd/{parent}"))
            scratch = parent_path / pinned_scratch.name
            published = False
            try:
                with _directory(parent, (scratch.name,)) as scratch_fd:
                    _same_directory(scratch, scratch_fd)
                    records = scratch / "checks"
                    records.mkdir(mode=0o700)
                    known_template, known_disk = records / "template.json", records / "disks.json"
                    _record(known_template, expected_template)
                    _record(known_disk, expected_disk)
                    _copy_aux(Path(template.iso), scratch / "installation.iso", expected_template["media"]["bytes"])
                    rebind_template(known_template, scratch / "template.json", "installation.iso")
                    disks = stage_disk_chain(source_root, top, known_disk, scratch / "disks")
                    local_ovmf = None
                    if ovmf and expected_ovmf is not None:
                        known_ovmf = records / "ovmf.json"
                        _record(known_ovmf, expected_ovmf)
                        _copy_aux(ovmf[0], scratch / "CODE.fd", expected_ovmf["code"]["bytes"])
                        stage_ovmf_vars(scratch / "CODE.fd", ovmf[1], known_ovmf, scratch / "VARS.fd")
                        local_ovmf = [scratch / "CODE.fd", scratch / "VARS.fd", known_ovmf]

                    # Reopen independent staged files through the same packaged
                    # dry-run used by operators; never trust copy success alone.
                    verified = restore_plan(scratch / "template.json", known_template, scratch / "disks",
                                            disks["top"], known_disk, local_ovmf)
                    if not verified["ready"]:
                        raise ValueError("independent staged restore plan did not pass")
                    save_restore_report(scratch / "restore-check.json", verified)
                    _same_directory(scratch, scratch_fd)
                    _publish(parent, scratch.name, target.name)
                    published = True
            finally:
                if not published:
                    shutil.rmtree(pinned_scratch, ignore_errors=True)
    except (OSError, ValueError) as exc:
        raise Fail(f"restore set staging failed: {exc}", EXIT_STATE) from exc
    return {
        "schema": 1, "staged": True, "template": "template.json",
        "top": "disks/" + disks["top"], "report": "restore-check.json",
        "firmware": verified["firmware"]["status"],
        "verification": "staged copies and trusted local records only; no guest boot, compatibility or recovery guarantee",
    }
