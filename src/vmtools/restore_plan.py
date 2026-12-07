"""One offline, non-activating gate for a staged cold-recovery set."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from .disk_chain import _chain_root, inspect_disk_chain
from .disk_fingerprint import disk_layer_fingerprint, load_disk_fingerprint, verify_disk_fingerprint
from .ovmf_backup import fingerprint_ovmf, load_ovmf_fingerprint
from .raw_stage import _require_new_destination
from .template_fingerprint import compare_fingerprints, fingerprint_template, load_fingerprint
from .templates import load_template
from .ui import EXIT_STATE, EXIT_USAGE, Fail


def restore_plan(
    template_path: Path, template_record: Path, root: Path, top: str,
    disk_record: Path, ovmf: list[Path] | None,
) -> dict:
    # Validate trusted records before hashing their corresponding artifacts.
    expected_template = load_fingerprint(template_record)
    expected_disk = load_disk_fingerprint(disk_record)
    expected_ovmf = load_ovmf_fingerprint(ovmf[2]) if ovmf else None
    template = load_template(template_path)
    template_check = compare_fingerprints(expected_template, fingerprint_template(template))

    # Enforce relative backings and tie every virtual capacity to the
    # template, not just the capacity of the highest layer.
    layers = inspect_disk_chain(root, top, hash_layers=True, portable=True)["layers"]
    disk_check = verify_disk_fingerprint(expected_disk, disk_layer_fingerprint(layers))
    expected_bytes = template.disk_gib * 1024**3
    wrong_capacity = [number for number, row in enumerate(layers, 1) if row["virtual_bytes"] != expected_bytes]

    firmware = {"status": "not_requested", "changed_roles": []}
    if ovmf:
        current = fingerprint_ovmf(ovmf[0], ovmf[1])
        changed = [role for role in ("code", "variables") if current[role] != expected_ovmf[role]]
        firmware = {"status": "differs" if changed else "matches", "changed_roles": changed}

    ready = bool(template_check["matches"] and disk_check["matches"]
                 and not wrong_capacity and firmware["status"] != "differs")
    return {
        "schema": 1, "kind": "vmtools.cold-restore-plan", "dry_run": True, "ready": ready,
        "template": {"matches": template_check["matches"], "settings_changed": template_check["settings_changed"],
                     "media_changed": template_check["media_changed"], "guest": template.guest, "cpus": template.cpus,
                     "ram_gib": template.ram_gib, "disk_gib": template.disk_gib},
        "disk": {"matches": disk_check["matches"], "changed_layers": disk_check["changed_layers"],
                 "layer_count": len(layers), "wrong_capacity_layers": wrong_capacity},
        "firmware": firmware,
        "verification": "local byte and capacity checks only; unsigned records, no guest boot, compatibility or restore guarantee",
    }


def save_restore_report(destination: Path, report: dict) -> None:
    path = destination.expanduser().absolute()
    if path.suffix.lower() != ".json" or any(not c.isprintable() or c in ":\\" for c in path.name):
        raise Fail("restore report destination must be a new local .json file", EXIT_USAGE)
    if report.get("ready") is not True or report.get("dry_run") is not True:
        raise Fail("refusing to save a failed or non-dry-run restore report", EXIT_STATE)
    try:
        with _chain_root(path.parent) as (_, parent):
            _require_new_destination(parent, path.name)
            with tempfile.TemporaryDirectory(prefix=".vmtools-plan-", dir=f"/proc/self/fd/{parent}",
                                             ignore_cleanup_errors=True) as scratch:
                pending = Path(scratch) / "report.json"
                fd = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    json.dump(report, stream, sort_keys=True, indent=2)
                    stream.write("\n")
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(pending, path.name, dst_dir_fd=parent, follow_symlinks=False)
    except FileExistsError as exc:
        raise Fail("restore report destination appeared; refusing to overwrite", EXIT_STATE) from exc
    except (OSError, ValueError) as exc:
        raise Fail(f"could not save restore report: {exc}", EXIT_STATE) from exc
