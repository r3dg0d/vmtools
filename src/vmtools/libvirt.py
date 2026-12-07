"""Thin wrappers around virsh / virt-install / virt-viewer / qemu-img."""

from __future__ import annotations

import glob
import os
import re
import shlex
import subprocess
import time
import xml.etree.ElementTree as ET
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .layout import DEFAULTS
from .layout import config as load_config
from .proc import run, which
from .ui import EXIT_NOT_FOUND, EXIT_PREREQ, EXIT_STATE, OUT, Fail


def uri() -> str:
    return str(load_config().get("libvirt_uri", DEFAULTS["libvirt_uri"]))


def _virsh(
    *args: str,
    check: bool = True,
    timeout: float | None = None,
    connection: str | None = None,
    readonly: bool = False,
) -> subprocess.CompletedProcess[str]:
    cmd = ["virsh"]
    if readonly:
        cmd.append("--readonly")
    cmd.extend(("-c", uri() if connection is None else connection, *args))
    # dominfo is parsed by their English field labels.
    # Pin the child locale without losing PATH, authentication, or session variables.
    return run(cmd, check=check, env={**os.environ, "LC_ALL": "C"}, timeout=timeout)


def domain_exists(name: str) -> bool:
    r = _virsh("dominfo", name, check=False)
    return r.returncode == 0


def require_domain(name: str) -> None:
    if not domain_exists(name):
        raise Fail(f"VM not found: {name}", EXIT_NOT_FOUND, "run `list` to see defined VMs")


@dataclass
class DomInfo:
    name: str
    state: str
    cpu: str = ""
    memory_kib: int = 0
    uuid: str = ""


def list_domains(*, strict: bool = False, timeout: float | None = None) -> list[DomInfo]:
    deadline = time.monotonic() + timeout if timeout is not None else None

    def remaining() -> float | None:
        if deadline is None:
            return None
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise Fail("libvirt inventory timed out", EXIT_STATE)
        return budget

    r = _virsh("list", "--all", "--name", check=False, timeout=remaining())
    if r.returncode != 0:
        raise Fail("virsh list failed", EXIT_PREREQ, r.stderr.strip() or "is libvirtd running?")
    names = [n.strip() for n in r.stdout.splitlines() if n.strip()]
    out: list[DomInfo] = []
    for name in names:
        info = domain_info(name, timeout=remaining())
        if info:
            out.append(info)
        elif strict:
            raise Fail(f"could not read state for {name}", EXIT_STATE, "retry the inventory")
    return out


def domain_info(name: str, *, timeout: float | None = None) -> DomInfo | None:
    r = _virsh("dominfo", name, check=False, timeout=timeout)
    if r.returncode != 0:
        return None
    return _parse_domain_info(name, r.stdout)


def _parse_domain_info(name: str, output: str) -> DomInfo:
    data: dict[str, str] = {}
    for line in output.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            data[k.strip()] = v.strip()
    mem = 0
    raw = data.get("Max memory", "0")
    m = re.match(r"(\d+)", raw.replace(",", ""))
    if m:
        mem = int(m.group(1))
    return DomInfo(
        name=data.get("Name", name),
        state=data.get("State", "unknown").lower(),
        cpu=data.get("CPU(s)", ""),
        memory_kib=mem,
        uuid=data.get("UUID", ""),
    )


_STATE_TIMEOUT = 5
_START_TIMEOUT = 60
_RUNNING_STATES = {"running", "blocked"}


def start(name: str) -> None:
    connection = uri()
    read = {"check": False, "timeout": _STATE_TIMEOUT, "connection": connection, "readonly": True}
    try:
        result = _virsh("dominfo", "--domain", name, **read)
    except Fail as exc:
        raise Fail(f"could not check {name}: {exc}", EXIT_PREREQ, "run `doctor` to check libvirt access") from exc
    if result.returncode != 0:
        reason = result.stderr.strip()
        missing_messages = {
            f"error: failed to get domain '{name}'",
            f"error: Domain not found: no domain with matching name '{name}'",
        }
        if reason and set(reason.splitlines()) <= missing_messages:
            raise Fail(f"VM not found: {name}", EXIT_NOT_FOUND, "run `list` to see defined VMs")
        if connection:
            reason = reason.replace(connection, "[configured libvirt URI]")
        detail = f": {reason}" if reason else ""
        raise Fail(f"could not check {name}{detail}", EXIT_PREREQ, "run `doctor` to check libvirt access")

    info = _parse_domain_info(name, result.stdout)
    if info.state in _RUNNING_STATES:
        OUT.warn(f"{name} is already running")
        return
    if info.state == "paused":
        raise Fail(f"{name} is paused", EXIT_STATE, f"run `resume {name}` to continue it")
    if info.state not in {"shut off", "crashed"} or not info.uuid:
        raise Fail(f"could not start {name} from state {info.state!r}", EXIT_STATE,
                   "check the guest state and definition with `info` before retrying")

    # Reuse the same connection and guest identity after a transport failure.
    # A timed-out client does not establish whether the daemon started the guest.
    try:
        result = _virsh("start", "--domain", info.uuid, check=False, timeout=_START_TIMEOUT, connection=connection)
    except Fail as exc:
        reason = str(exc)
    else:
        if result.returncode == 0:
            OUT.ok(f"started {name}")
            return
        reason = result.stderr.strip() or f"virsh exited with status {result.returncode}"
    if connection:
        reason = reason.replace(connection, "[configured libvirt URI]")

    current = ""
    try:
        result = _virsh("domstate", "--domain", info.uuid, **read)
        if result.returncode == 0:
            current = result.stdout.strip().lower()
    except Fail:
        pass
    if current in _RUNNING_STATES:
        OUT.warn(f"virsh did not confirm the start of {name}, but libvirt now reports it running")
        return

    state = f"current state: {current}" if current else "current state could not be confirmed"
    raise Fail(f"could not start {name} ({state}): {reason}", EXIT_STATE,
               "check the guest and the reported error before retrying")


def shutdown(name: str, *, force: bool = False) -> None:
    require_domain(name)
    if force:
        _virsh("destroy", name)
        OUT.ok(f"forced stop {name}")
    else:
        r = _virsh("shutdown", name, check=False)
        if r.returncode != 0:
            OUT.warn("ACPI shutdown failed; try stop --force")
            raise Fail(r.stderr.strip() or "shutdown failed", EXIT_STATE)
        OUT.ok(f"shutdown requested for {name}")


def reboot(name: str) -> None:
    require_domain(name)
    _virsh("reboot", name)
    OUT.ok(f"reboot requested for {name}")


def pause(name: str) -> None:
    require_domain(name)
    _virsh("suspend", name)
    OUT.ok(f"paused {name}")


def resume(name: str) -> None:
    require_domain(name)
    _virsh("resume", name)
    OUT.ok(f"resumed {name}")


def undefine(name: str, *, remove_storage: bool = True, keep_disk: bool = False) -> None:
    require_domain(name)
    info = domain_info(name)
    if info and "running" in info.state:
        _virsh("destroy", name, check=False)
    args = ["undefine", name, "--nvram"]
    if remove_storage and not keep_disk:
        args.append("--remove-all-storage")
    _virsh(*args)
    OUT.ok(f"deleted {name}")


def add_snapshot_options(parser) -> None:
    parser.add_argument("--description", default="", help="snapshot description")
    parser.add_argument("--disk-only", action="store_true", help="explicitly create an external disk snapshot (no RAM)")
    parser.add_argument("--quiesce", action="store_true", help="require guest-agent filesystem freeze with --disk-only")


def snapshot_create(
    name: str, snap: str, description: str = "", *, disk_only: bool = False, quiesce: bool = False
) -> None:
    if quiesce and not disk_only:
        raise Fail("--quiesce requires --disk-only", EXIT_STATE)
    require_domain(name)
    args = ["snapshot-create-as", name, f"--name={snap}"]
    if description:
        args.append(f"--description={description}")
    if disk_only:
        args.extend(["--disk-only", "--atomic"])
    if quiesce:
        args.append("--quiesce")

    # Do not change snapshot type or downgrade quiesce after a failure.
    r = _virsh(*args, check=False)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()
        hint = "inspect the existing snapshot list and backing chain before retrying"
        if not disk_only:
            hint += "; if you need an external snapshot, explicitly select --disk-only"
        raise Fail(f"could not create snapshot {snap}: {detail or 'virsh failed'}", EXIT_STATE, hint)
    OUT.ok(f"{'disk-only snapshot' if disk_only else 'snapshot'} {snap} created for {name}")


def _snapshot_xml(name: str, snap: str) -> ET.Element:
    r = _virsh("snapshot-dumpxml", name, f"--snapshotname={snap}")
    try:
        return ET.fromstring(r.stdout)
    except ET.ParseError as exc:
        raise Fail(f"invalid snapshot metadata for {snap}", EXIT_STATE) from exc


def snapshot_list(name: str) -> list[dict[str, str]]:
    require_domain(name)
    r = _virsh("snapshot-list", name, "--name")
    rows = []
    for sn in r.stdout.splitlines():
        if not sn.strip():
            continue
        info = _snapshot_xml(name, sn)
        raw = info.findtext("creationTime", "")
        try:
            created = datetime.fromtimestamp(int(raw), UTC).isoformat(timespec="seconds")
        except (ValueError, OverflowError, OSError):
            created = raw
        rows.append({
            "name": sn,
            "created": created,
            "state": info.findtext("state", ""),
            "description": info.findtext("description", ""),
        })
    return rows


def snapshot_revert(name: str, snap: str) -> None:
    require_domain(name)
    r = _virsh("snapshot-revert", name, f"--snapshotname={snap}", check=False)
    if r.returncode != 0:
        detail = (r.stderr or r.stdout).strip()
        hint = "verify the snapshot and guest state; keep the backing chain intact"
        raise Fail(f"could not restore {name} to snapshot {snap}: {detail or 'virsh failed'}", EXIT_STATE, hint)
    OUT.ok(f"restored {name} to snapshot {snap}")


def open_gui(name: str | None = None) -> None:
    import subprocess as sp
    if name:
        info = domain_info(name)
        if info and "running" in info.state:
            sp.Popen(["virt-viewer", "--connect", uri(), "--attach", name], start_new_session=True)
            OUT.ok(f"opened virt-viewer for {name}")
            return
        sp.Popen(
            ["virt-manager", "--connect", uri(), "--show-domain-console", name],
            start_new_session=True,
        )
        OUT.ok(f"opened virt-manager for {name}")
        return
    sp.Popen(["virt-manager", "--connect", uri()], start_new_session=True)
    OUT.ok("opened virt-manager")


def console(name: str) -> int:
    require_domain(name)
    # interactive
    return subprocess.call(["virsh", "-c", uri(), "console", name])


def qemu_img_create(path: Path, size_gib: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    run(["qemu-img", "create", "-f", "qcow2", str(path), f"{size_gib}G"])
    OUT.ok(f"created disk {path} ({size_gib} GiB)")


def find_ovmf() -> tuple[Path | None, Path | None]:
    """Locate a complete OVMF CODE/VARS pair from one firmware directory."""
    qemu = which("qemu-system-x86_64")
    candidates = []
    if qemu:
        candidates.append(Path(qemu).resolve().parent.parent / "share/qemu")
    candidates.extend((
        Path("/run/current-system/sw/share/qemu"),
        Path("/usr/share/OVMF"),
        Path("/usr/share/edk2/ovmf"),
    ))

    patterns = ("/nix/store/*-qemu-*/share/qemu", "/nix/store/*-OVMF*/FV")
    candidates.extend(Path(path) for pattern in patterns for path in sorted(glob.glob(pattern)))
    firmware_names = (
        ("edk2-x86_64-code.fd", "edk2-i386-vars.fd"),
        ("OVMF_CODE.fd", "OVMF_VARS.fd"),
        ("OVMF_CODE.secboot.fd", "OVMF_VARS.fd"),
    )
    for base in candidates:
        for code_name, vars_name in firmware_names:
            code, vars_ = base / code_name, base / vars_name
            if code.is_file() and vars_.is_file():
                return code, vars_
    return None, None


def network_list() -> list[dict[str, str]]:
    r = _virsh("net-list", "--all")
    rows = []
    for line in r.stdout.splitlines()[2:]:
        parts = line.split()
        if len(parts) >= 2:
            rows.append({"name": parts[0], "state": parts[1], "autostart": parts[2] if len(parts) > 2 else ""})
    return rows


def ensure_lab_network() -> None:
    """Create isolated vm-lab network if missing."""
    name = str(load_config().get("network_lab", "vm-lab"))
    r = _virsh("net-info", name, check=False)
    if r.returncode == 0:
        OUT.ok(f"network {name} already exists")
        return
    xml = f"""<network>
  <name>{name}</name>
  <bridge name="virbr-vmlab" stp="on" delay="0"/>
  <ip address="192.168.200.1" netmask="255.255.255.0">
    <dhcp>
      <range start="192.168.200.10" end="192.168.200.200"/>
    </dhcp>
  </ip>
</network>
"""
    # no forward mode = isolated
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".xml", delete=False) as fh:
        fh.write(xml)
        path = fh.name
    try:
        _virsh("net-define", path)
        _virsh("net-start", name)
        _virsh("net-autostart", name)
        OUT.ok(f"created isolated network {name}")
    finally:
        Path(path).unlink(missing_ok=True)


def clone_domain(source: str, dest: str) -> None:
    require_domain(source)
    if domain_exists(dest):
        raise Fail(f"destination already exists: {dest}", EXIT_STATE)
    # virt-clone handles new UUID/MAC
    run(["virt-clone", "--connect", uri(), "--original", source, "--name", dest, "--auto-clone"])
    OUT.ok(f"cloned {source} -> {dest}")


def virt_install(args: Sequence[str]) -> None:
    cmd = ["virt-install", "--connect", uri(), *args]
    OUT.vsay(" ".join(shlex.quote(a) for a in cmd))
    run(cmd)
