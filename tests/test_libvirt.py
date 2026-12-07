"""Exercise the non-interactive virsh boundary without a libvirt daemon."""

import json
import os
import shutil
import subprocess
from subprocess import CompletedProcess

import pytest

from vmtools import cli, libvirt
from vmtools.ui import Fail


def test_domain_status_in_non_english_locale(tmp_path, monkeypatch):
    virsh = tmp_path / "virsh"
    virsh.write_text(
        "#!/bin/sh\n"
        'test "$1" = "-c" && test "$2" = "test:///default" || exit 3\n'
        'test "$VIRSH_TEST_SESSION" = "preserved" || exit 4\n'
        'if [ "$3" = "list" ]; then printf "guest\\n"; exit; fi\n'
        'test "$3" = "dominfo" && test "$4" = "guest" || exit 5\n'
        'if [ "$LC_ALL" = "C" ]; then\n'
        '  printf "Name: guest\\nState: running\\nCPU(s): 4\\nMax memory: 1048576 KiB\\nUUID: fixture\\n"\n'
        "else\n"
        '  printf "Name: guest\\nZustand: laufend\\nCPU(s): 4\\nMax Speicher: 1048576 KiB\\nUUID: fixture\\n"\n'
        "fi\n"
    )
    virsh.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("LC_ALL", "de_DE.UTF-8")
    monkeypatch.setenv("VIRSH_TEST_SESSION", "preserved")
    monkeypatch.setattr(libvirt, "uri", lambda: "test:///default")

    assert libvirt.list_domains() == [
        libvirt.DomInfo(name="guest", state="running", cpu="4", memory_kib=1048576, uuid="fixture")
    ]
    assert os.environ["LC_ALL"] == "de_DE.UTF-8"


def test_snapshot_failure_does_not_fall_back(monkeypatch):
    calls = []
    monkeypatch.setattr(libvirt, "require_domain", lambda name: None)

    def run(*args, check):
        calls.append(args)
        return CompletedProcess(args, 1, "", "guest agent not connected")

    monkeypatch.setattr(libvirt, "_virsh", run)
    with pytest.raises(Fail, match="guest agent not connected"):
        libvirt.snapshot_create("guest", "before update", "patch & reboot", disk_only=True, quiesce=True)
    assert calls == [(
        "snapshot-create-as", "guest", "--name=before update", "--description=patch & reboot",
        "--disk-only", "--atomic", "--quiesce",
    )]
    calls.clear()
    with pytest.raises(Fail, match="could not create snapshot"):
        libvirt.snapshot_create("guest", "before update")
    assert calls == [("snapshot-create-as", "guest", "--name=before update")]
    calls.clear()
    with pytest.raises(Fail, match="requires --disk-only"):
        libvirt.snapshot_create("guest", "before update", quiesce=True)
    assert not calls


def test_snapshot_list_reads_description_from_xml(monkeypatch):
    monkeypatch.setattr(libvirt, "require_domain", lambda name: None)

    def run(*args):
        if args == ("snapshot-list", "guest", "--name"):
            return CompletedProcess(args, 0, "\nbefore update\n\n", "")
        assert args == ("snapshot-dumpxml", "guest", "--snapshotname=before update")
        return CompletedProcess(args, 0, (
            "<domainsnapshot><name>before update</name><creationTime>1</creationTime>"
            "<state>disk-snapshot</state><description>patch &amp; reboot</description></domainsnapshot>"
        ), "")

    monkeypatch.setattr(libvirt, "_virsh", run)
    assert libvirt.snapshot_list("guest") == [{
        "name": "before update", "created": "1970-01-01T00:00:01+00:00",
        "state": "disk-snapshot", "description": "patch & reboot",
    }]


def test_snapshot_revert_never_forces_a_failed_restore(monkeypatch):
    monkeypatch.setattr(libvirt, "require_domain", lambda name: None)

    def run(*args, check):
        assert not check
        assert args == ("snapshot-revert", "guest", "--snapshotname=before update")
        return CompletedProcess(args, 1, "", "unsupported configuration")

    monkeypatch.setattr(libvirt, "_virsh", run)
    with pytest.raises(Fail, match="unsupported configuration") as failure:
        libvirt.snapshot_revert("guest", "before update")
    assert "keep the backing chain intact" in failure.value.hint


@pytest.mark.skipif(shutil.which("virsh") is None, reason="virsh not installed")
def test_inventory_real_libvirt_test_driver(monkeypatch, capsys):
    probe = subprocess.run(
        ["virsh", "-c", "test:///default", "list"],
        capture_output=True, text=True, timeout=10,
    )
    if probe.returncode:
        pytest.skip("builtin libvirt test driver unavailable")
    monkeypatch.setattr(libvirt, "uri", lambda: "test:///default")
    assert cli.main(["inventory", "--json"]) == 0
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["schema"] == 1
    guest = next(row for row in inventory["domains"] if row["name"] == "test")
    assert guest["state"] == "running"
    assert guest["memory_kib"] > 0


def test_inventory_failure_does_not_report_empty_list(monkeypatch, capsys):
    def run(*args, check, timeout):
        assert 0 < timeout <= 6
        if args == ("list", "--all", "--name"):
            return CompletedProcess(args, 0, "guest\n", "")
        return CompletedProcess(args, 1, "", "guest disappeared")

    monkeypatch.setattr(libvirt, "_virsh", run)
    assert cli.main(["inventory"]) != 0
    captured = capsys.readouterr()
    assert not captured.out
    assert "could not read state for guest" in captured.err


@pytest.mark.parametrize("module", ("linuxvm.cli", "windowsvm.cli"))
def test_snapshot_json_is_emitted_by_cli(module, monkeypatch, capsys):
    from importlib import import_module

    rows = [{
        "name": "checkpoint",
        "created": "2026-12-03T04:00:00+00:00",
        "state": "disk-snapshot",
        "description": "disposable fixture",
    }]
    monkeypatch.setattr(libvirt.OUT, "json", libvirt.OUT.json)
    monkeypatch.setattr(libvirt, "snapshot_list", lambda name: rows if name == "fixture" else [])
    assert import_module(module).main(["--json", "snapshots", "fixture"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == rows
    assert not captured.err


def test_firmware_prefers_qemu_pair_and_ignores_incomplete_directories(tmp_path, monkeypatch):
    qemu = tmp_path / "qemu/bin/qemu-system-x86_64"
    qemu.parent.mkdir(parents=True)
    qemu.touch()
    selected = qemu.parent.parent / "share/qemu"
    selected.mkdir(parents=True)
    fallback = tmp_path / "fallback"
    fallback.mkdir()
    # Even a nearby VARS file from a different naming convention is not a pair.
    code = selected / "edk2-x86_64-code.fd"
    code.touch()
    (selected / "OVMF_VARS.fd").touch()
    (fallback / "OVMF_CODE.fd").touch()
    original_is_file = type(selected).is_file

    def fixture_is_file(path):
        return path.is_relative_to(tmp_path) and original_is_file(path)

    monkeypatch.setattr(type(selected), "is_file", fixture_is_file)
    monkeypatch.setattr(libvirt, "which", lambda _: str(qemu))
    monkeypatch.setattr(libvirt.glob, "glob", lambda pattern: [str(fallback)] if "qemu" in pattern else [])

    assert libvirt.find_ovmf() == (None, None)

    fallback_vars = fallback / "OVMF_VARS.fd"
    fallback_vars.touch()
    assert libvirt.find_ovmf() == (fallback / "OVMF_CODE.fd", fallback_vars)

    vars_ = selected / "edk2-i386-vars.fd"
    vars_.touch()
    assert libvirt.find_ovmf() == (code, vars_)
