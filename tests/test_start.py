"""Check guest start failure handling without contacting a real daemon."""

import json
import os
import shutil
import subprocess
import sys
from subprocess import CompletedProcess

import pytest

from vmtools import libvirt
from vmtools.ui import EXIT_NOT_FOUND, EXIT_PREREQ, EXIT_STATE, Fail

GUEST = "fixture"
UUID = "b438b1d8-922e-4cf8-a48e-701553f4429b"
URI = "test:///default"


def guest_info(state):
    return f"Name: {GUEST}\nUUID: {UUID}\nState: {state}\n"


@pytest.mark.parametrize(
    "error,code,message",
    [
        ("error: failed to get domain 'fixture'", EXIT_NOT_FOUND, "VM not found"),
        (
            "error: failed to get domain 'fixture'\nerror: Domain not found: no domain with matching name 'fixture'",
            EXIT_NOT_FOUND,
            "VM not found",
        ),
        ("error: failed to connect to the hypervisor", EXIT_PREREQ, "could not check"),
        ("error: failed to get domain 'fixture'\nerror: access denied", EXIT_PREREQ, "access denied"),
    ],
)
def test_start_reports_preflight_failure_without_write(monkeypatch, error, code, message):
    monkeypatch.setattr(libvirt, "uri", lambda: URI)

    def virsh(*args, **kwargs):
        assert args == ("dominfo", "--domain", GUEST)
        assert kwargs == {"check": False, "timeout": 5, "connection": URI, "readonly": True}
        return CompletedProcess(args, 1, "", error)

    monkeypatch.setattr(libvirt, "_virsh", virsh)
    with pytest.raises(Fail, match=message) as caught:
        libvirt.start(GUEST)
    assert caught.value.code == code


@pytest.mark.parametrize("state", ["running", "paused", "in shutdown", "no state"])
def test_start_does_not_mutate_guest_in_another_state(monkeypatch, capsys, state):
    monkeypatch.setattr(libvirt, "uri", lambda: URI)
    monkeypatch.setattr(libvirt.OUT, "json", False)
    monkeypatch.setattr(libvirt.OUT, "quiet", False)

    def virsh(*args, **kwargs):
        assert args == ("dominfo", "--domain", GUEST)
        return CompletedProcess(args, 0, guest_info(state), "")

    monkeypatch.setattr(libvirt, "_virsh", virsh)
    if state == "running":
        libvirt.start(GUEST)
        assert "already running" in capsys.readouterr().out
    else:
        with pytest.raises(Fail, match=state) as caught:
            libvirt.start(GUEST)
        assert caught.value.code == EXIT_STATE
        command = "resume" if state == "paused" else "info"
        assert command in caught.value.hint


@pytest.mark.parametrize(
    "outcome,observed",
    [("success", None), ("timeout", "running"), ("error", "shut off"), ("timeout", ""), ("error", "paused")],
)
def test_start_reconciles_failure_by_uuid_without_retry(monkeypatch, capsys, outcome, observed):
    configs = iter([URI])
    monkeypatch.setattr(libvirt, "uri", lambda: next(configs))
    monkeypatch.setattr(libvirt.OUT, "json", False)
    monkeypatch.setattr(libvirt.OUT, "quiet", False)
    calls = []

    def virsh(*args, **kwargs):
        calls.append(args)
        assert kwargs["connection"] == URI
        if len(calls) == 1:
            assert args == ("dominfo", "--domain", GUEST)
            assert kwargs["readonly"]
            return CompletedProcess(args, 0, guest_info("shut off"), "")
        if len(calls) == 2:
            assert args == ("start", "--domain", UUID)
            assert not kwargs.get("readonly")
            assert kwargs["timeout"] == 60
            if outcome == "timeout":
                raise Fail("virsh: timed out after 60s")
            if outcome == "error":
                return CompletedProcess(args, 1, "", "cannot access guest disk")
            return CompletedProcess(args, 0, "", "")
        assert args == ("domstate", "--domain", UUID)
        assert kwargs["readonly"] and kwargs["timeout"] == 5
        if not observed:
            raise Fail("virsh: timed out after 5s")
        return CompletedProcess(args, 0, f"{observed}\n", "")

    monkeypatch.setattr(libvirt, "_virsh", virsh)
    if outcome == "success":
        libvirt.start(GUEST)
        assert "started fixture" in capsys.readouterr().out
        assert len(calls) == 2
        return
    if observed == "running":
        libvirt.start(GUEST)
        assert "but libvirt now reports it running" in capsys.readouterr().out
    else:
        with pytest.raises(Fail) as caught:
            libvirt.start(GUEST)
        detail = str(caught.value)
        assert caught.value.code == EXIT_STATE
        assert (f"current state: {observed}" if observed else "state could not be confirmed") in detail
        assert ("cannot access guest disk" if outcome == "error" else "timed out after 60s") in detail
    assert [call[0] for call in calls] == ["dominfo", "start", "domstate"]


@pytest.mark.parametrize("tool", ["linuxvm", "windowsvm"])
def test_start_cli_in_libvirt_test_driver(tmp_path, tool):
    if not shutil.which("virsh"):
        pytest.skip("virsh not installed")

    node = tmp_path / "node.xml"
    node.write_text(f"""<node>
      <domain type="test" xmlns:test="http://libvirt.org/schemas/domain/test/1.0">
        <name>{GUEST}</name>
        <uuid>{UUID}</uuid>
        <memory unit="KiB">65536</memory>
        <vcpu>1</vcpu>
        <os><type>hvm</type></os>
        <test:runstate>5</test:runstate>
      </domain>
    </node>
    """)
    config = tmp_path / "config" / "vmtools" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"libvirt_uri": f"test://{node}"}))

    def start(name):
        return subprocess.run(
            [sys.executable, "-m", f"{tool}.cli", "start", name],
            capture_output=True,
            text=True,
            env={**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(config.parent.parent)},
            timeout=15,
        )

    result = start(GUEST)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().endswith("started fixture")
    result = start("absent-fixture")
    assert result.returncode == EXIT_NOT_FOUND, result.stderr
    assert "VM not found: absent-fixture" in result.stderr


@pytest.mark.parametrize("tool", ["linuxvm", "windowsvm"])
def test_start_cli_reconciles_live_state_after_virsh_error(tmp_path, tool):
    virsh = tmp_path / "virsh"
    virsh.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--readonly" ]; then shift; fi\n'
        'test "$1 $2" = "-c test:///default" || exit 8\n'
        'printf "%s\\n" "$3" >> "$CALLS"\n'
        'case "$3" in\n'
        f"  dominfo) printf 'Name: {GUEST}\\nUUID: {UUID}\\nState: shut off\\n' ;;\n"
        '  start) printf "lost libvirt response\\n" >&2; exit 1 ;;\n'
        '  domstate) printf "running\\n" ;;\n'
        '  *) exit 8 ;;\n'
        'esac\n'
    )
    virsh.chmod(0o755)
    calls = tmp_path / "calls"
    config = tmp_path / "config" / "vmtools" / "config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"libvirt_uri": URI}))
    result = subprocess.run(
        [sys.executable, "-m", f"{tool}.cli", "start", GUEST],
        capture_output=True,
        text=True,
        env={
            **os.environ,
            "HOME": str(tmp_path),
            "XDG_CONFIG_HOME": str(config.parent.parent),
            "PATH": str(tmp_path),
            "CALLS": str(calls),
        },
        timeout=15,
    )
    assert result.returncode == 0, result.stderr
    assert "libvirt now reports it running" in result.stdout
    assert calls.read_text().splitlines() == ["dominfo", "start", "domstate"]
