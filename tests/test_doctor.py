"""Exercise the Windows and Linux doctor commands without a real daemon."""

import json
import os
import shutil
import subprocess
import sys

import pytest

from vmtools import doctor, libvirt


@pytest.fixture
def host_checks(monkeypatch):
    class Kvm:
        def exists(self):
            return True

        def __str__(self):
            return "/dev/kvm"

    monkeypatch.setattr(doctor, "Path", lambda _: Kvm())
    monkeypatch.setattr(doctor.os, "access", lambda *_: True)
    monkeypatch.setattr(doctor, "which", lambda tool: f"/fixture/{tool}")
    monkeypatch.setattr(libvirt, "find_ovmf", lambda: ("/fixture/OVMF_CODE.fd", "/fixture/OVMF_VARS.fd"))


@pytest.mark.parametrize(
    "uri,expected_network",
    [
        ("qemu:///session", "session URI uses user networking by default"),
        ("qemu+unix:///system?socket=/run/example", "default active"),
        ("qemu+ssh://session/system", None),
    ],
)
def test_probe_uses_configured_uri_and_local_network_mode(monkeypatch, host_checks, uri, expected_network):
    monkeypatch.setattr(doctor, "config", lambda: {"libvirt_uri": uri})
    calls = []

    def run(argv, **kwargs):
        calls.append(argv[4:])
        assert argv[:4] == ["/fixture/virsh", "--readonly", "--connect", uri]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] == 5
        assert kwargs["env"]["LC_ALL"] == "C"
        return subprocess.CompletedProcess(argv, 0, "Name: default\nActive: yes\n", "")

    monkeypatch.setattr(doctor.subprocess, "run", run)

    rows, blocking = doctor.doctor_libvirt(json_mode=True)
    assert not blocking
    assert calls[0] == ["uri"]
    by_name = {row["name"]: row for row in rows}
    assert by_name["Libvirt connection"]["ok"] is True
    if expected_network == "default active":
        assert calls[1:] == [["net-info", "--network", "default"]]
    else:
        assert len(calls) == 1
        assert "Home path access" not in by_name
    if expected_network:
        assert by_name["Default network"]["detail"] == expected_network
    else:
        assert "Default network" not in by_name


def test_permission_failure_skips_network_probe(monkeypatch, host_checks, capsys):
    monkeypatch.setattr(doctor, "config", lambda: {"libvirt_uri": "qemu:///system?token=example"})

    def denied(argv, **kwargs):
        assert argv[-1] == "uri"
        return subprocess.CompletedProcess(argv, 1, "", "Permission denied (example)")

    monkeypatch.setattr(doctor.subprocess, "run", denied)

    rows, blocking = doctor.doctor_libvirt()
    assert blocking
    by_name = {row["name"]: row for row in rows}
    assert "socket authorization" in by_name["Libvirt connection"]["detail"]
    assert by_name["Default network"]["status"] == "WARN"
    assert "example" not in capsys.readouterr().out


@pytest.mark.parametrize("network_error", ["inactive", "missing"])
def test_system_network_failure_is_reported(monkeypatch, host_checks, network_error):
    monkeypatch.setattr(doctor, "config", lambda: {"libvirt_uri": "qemu:///system"})

    def run(argv, **kwargs):
        if argv[-1] == "uri":
            return subprocess.CompletedProcess(argv, 0, "qemu:///system\n", "")
        if network_error == "missing":
            return subprocess.CompletedProcess(argv, 1, "", "error: Network not found")
        return subprocess.CompletedProcess(argv, 0, "Active: no\n", "")

    monkeypatch.setattr(doctor.subprocess, "run", run)

    rows, blocking = doctor.doctor_libvirt(json_mode=True)
    assert blocking
    row = next(row for row in rows if row["name"] == "Default network")
    assert row["status"] == "FAIL"
    assert ("is not defined" if network_error == "missing" else "inactive") in row["detail"]


def test_connection_times_out(monkeypatch, host_checks):
    monkeypatch.setattr(doctor, "config", lambda: {})

    def timeout(argv, **kwargs):
        assert argv[-2:] == ["qemu:///session", "uri"]
        raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

    monkeypatch.setattr(doctor.subprocess, "run", timeout)

    rows, blocking = doctor.doctor_libvirt(json_mode=True)
    assert blocking
    row = next(row for row in rows if row["name"] == "Libvirt connection")
    assert "timed out after 5s" in row["detail"]
    assert "session runtime directory" in row["detail"]


@pytest.mark.parametrize("tool", ["linuxvm", "windowsvm"])
def test_doctor_cli_emits_json_on_blocked_host(tmp_path, tool):
    virsh = tmp_path / "virsh"
    virsh.write_text(
        "#!/bin/sh\n"
        'test "$1 $2 $3 $4" = "--readonly --connect qemu:///session uri" || exit 4\n'
        'printf "Permission denied\\n" >&2\nexit 1\n'
    )
    virsh.chmod(0o755)
    result = subprocess.run(
        [sys.executable, "-m", f"{tool}.cli", "--debug", "--json", "doctor"],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "PATH": str(tmp_path),
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
        },
        timeout=10,
    )
    assert result.returncode == 3, result.stderr
    rows = {row["name"]: row for row in json.loads(result.stdout)}
    assert "permission denied or authentication failed" in rows["Libvirt connection"]["detail"]
    assert result.stderr == ""


def test_readonly_probe_with_libvirt_test_driver():
    virsh = shutil.which("virsh")
    if not virsh:
        pytest.skip("virsh not installed")

    output, error = doctor._probe(virsh, "test:///default", "uri")
    assert error is None
    assert output.strip() == "test:///default"
    output, error = doctor._probe(virsh, "test:///default", "net-info", "--network", "default")
    assert error is None
    fields = dict(line.split(":", 1) for line in output.splitlines() if ":" in line)
    assert fields["Active"].strip() == "yes"

def test_doctor_blocks_on_incomplete_uefi_firmware(monkeypatch, host_checks):
    monkeypatch.setattr(doctor, "config", lambda: {"libvirt_uri": "qemu:///session"})
    monkeypatch.setattr(doctor, "_probe", lambda *_: ("qemu:///session", None))
    monkeypatch.setattr(libvirt, "find_ovmf", lambda: ("/fixture/OVMF_CODE.fd", None))

    rows, blocking = doctor.doctor_libvirt(json_mode=True)

    firmware = next(row for row in rows if row["name"] == "UEFI firmware")
    assert blocking
    assert firmware["ok"] is False
    assert "CODE/VARS pair not found" in firmware["detail"]
