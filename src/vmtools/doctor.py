"""Shared host doctor checks for QEMU/KVM/libvirt stack."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from . import libvirt as lv
from .layout import DEFAULTS, config
from .proc import which
from .ui import OUT, STYLE, SYM_BAD, SYM_OK, SYM_WARN


def _row(name: str, ok: bool | None, detail: str, *, json_mode: bool) -> dict:
    if ok is True:
        mark = STYLE.green(SYM_OK)
        status = "OK"
    elif ok is False:
        mark = STYLE.red(SYM_BAD)
        status = "FAIL"
    else:
        mark = STYLE.yellow(SYM_WARN)
        status = "WARN"
    if not json_mode:
        OUT.say(f"{mark} {name:<22} {status:<6} {detail}")
    return {"name": name, "ok": ok, "status": status, "detail": detail}


PROBE_TIMEOUT = 5


def _probe(virsh: str, uri: str, *args: str) -> tuple[str, str | None]:
    # Keep the connection URI and raw virsh errors out of diagnostics.
    try:
        result = subprocess.run(
            [virsh, "--readonly", "--connect", uri, *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            text=True,
            errors="replace",
            env={**os.environ, "LC_ALL": "C"},
            timeout=PROBE_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "", f"virsh timed out after {PROBE_TIMEOUT}s"
    except OSError:
        return "", "could not run virsh"

    if result.returncode == 0:
        return result.stdout, None
    error = result.stderr.lower()
    if any(reason in error for reason in ("permission denied", "access denied", "authorization", "authentication")):
        return "", "permission denied or authentication failed"
    if "network not found" in error:
        return "", "network is not defined"
    if any(reason in error for reason in ("failed to connect socket", "connection refused", "no such file or directory")):
        return "", "libvirt socket or service is unavailable"
    return "", "virsh could not complete the request"


def doctor_libvirt(*, json_mode: bool = False) -> tuple[list[dict], bool]:
    rows: list[dict] = []

    def add(name: str, ok: bool | None, detail: str) -> None:
        rows.append(_row(name, ok, detail, json_mode=json_mode))

    cfg = config()
    uri = str(cfg.get("libvirt_uri", DEFAULTS["libvirt_uri"]))
    try:
        parsed = urlsplit(uri)
    except ValueError:
        parsed = None
    mode = ""
    if parsed and parsed.scheme in ("qemu", "qemu+unix") and not parsed.netloc:
        mode = parsed.path
    if parsed and mode in ("/session", "/system"):
        add("Libvirt URI", True, f"{parsed.scheme}://{mode}")
    else:
        add("Libvirt URI", None, "using configured connection")
    if mode == "/system":
        add("Home path access", None, "the system QEMU service needs access to the disk and its parent directories")

    kvm = Path("/dev/kvm")
    if kvm.exists() and os.access(kvm, os.R_OK | os.W_OK):
        add("KVM", True, str(kvm))
    elif kvm.exists():
        add("KVM", False, f"{kvm} exists but is not readable and writable by this user")
    else:
        add("KVM", False, "/dev/kvm is missing; check virtualization support and the host KVM modules")

    virsh = which("virsh")
    if not uri.strip() or parsed is None:
        connection_error = "invalid or empty libvirt URI"
    elif not virsh:
        connection_error = "virsh not on PATH"
    else:
        _, connection_error = _probe(virsh, uri, "uri")
    if connection_error:
        if mode == "/system":
            connection_error += "; check the host libvirt service and socket authorization"
        elif mode == "/session":
            connection_error += "; check the user libvirt service and session runtime directory"
        add("Libvirt connection", False, connection_error)
    else:
        add("Libvirt connection", True, "read-only connection accepted")

    for tool in ("virt-manager", "virt-install", "virt-viewer"):
        path = which(tool)
        add(tool, True if path else None, path or "not found")
    qemu = which("qemu-system-x86_64")
    add("QEMU", bool(qemu), qemu or "not found")

    code, vars_ = lv.find_ovmf()
    add(
        "UEFI firmware", bool(code and vars_),
        f"CODE {code}, VARS {vars_}" if code and vars_ else "OVMF CODE/VARS pair not found. Install QEMU UEFI firmware.",
    )
    swtpm = which("swtpm")
    add("swtpm", True if swtpm else None, swtpm or "missing (needed for Win11 TPM)")

    if mode == "/session":
        add("Default network", True, "session URI uses user networking by default")
    elif mode == "/system" and virsh and not connection_error:
        output, network_error = _probe(virsh, uri, "net-info", "--network", "default")
        fields = dict(line.split(":", 1) for line in output.splitlines() if ":" in line)
        active = fields.get("Active", "").strip()
        if network_error:
            add("Default network", False, f"default: {network_error}")
        elif active == "yes":
            add("Default network", True, "default active")
        elif active == "no":
            add("Default network", False, "default defined but inactive")
        else:
            add("Default network", False, "virsh did not report whether default is active")
    elif mode == "/system":
        add("Default network", None, "skipped until the connection succeeds")

    blocking = any(row["ok"] is False for row in rows)
    if blocking and not json_mode:
        OUT.say()
        OUT.warn("Resolve the failed checks above. See docs/NIXOS.md for local host setup.")
    return rows, blocking
