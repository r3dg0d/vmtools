"""Actual built-in libvirt test driver only; production URIs are never opened."""

import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from vmtools import rehearsal
from vmtools.templates import Template
from vmtools.ui import Fail

ROOT = Path(__file__).resolve().parents[1]


def test_actual_cli_rehearses_and_rolls_back_on_builtin_test_driver(tmp_path):
    virsh = shutil.which("virsh")
    if virsh is None:
        pytest.skip("virsh unavailable")
    baseline = subprocess.run(
        [virsh, "--quiet", "--connect", "test:///default", "list --all --name"],
        capture_output=True, text=True, timeout=10,
    )
    if baseline.returncode:
        pytest.skip("builtin test driver unavailable")
    assert baseline.stdout.strip() == "test"

    image = tmp_path / "media.iso"
    image.write_bytes(bytes(16 * 2048) + b"\x01CD001\x01" + bytes(2041))
    raw = tmp_path / "input.json"
    raw.write_text(json.dumps({
        "schema": 1, "name": "test", "guest": "linux", "cpus": 2, "ram_gib": 3, "disk_gib": 10, "iso": image.name,
    }))
    normalized = tmp_path / "normalized.json"
    config = tmp_path / "config/vmtools"
    config.mkdir(parents=True)
    must_not_connect = f"qemu+unix:///system?socket={tmp_path}/intentionally-absent"
    cfg = config / "config.json"
    cfg.write_text(json.dumps({"libvirt_uri": must_not_connect}))
    env = {
        **os.environ, "VMTOOLS_HOME": str(tmp_path / "storage"), "XDG_CONFIG_HOME": str(config.parent),
        "LIBVIRT_DEFAULT_URI": must_not_connect, "VIRSH_DEFAULT_CONNECT_URI": must_not_connect,
    }
    program = [sys.executable, str(ROOT / "bin/run-tool.py"), "vmtools"]

    def run(*args):
        return subprocess.run(
            [*program, *args], env=env, capture_output=True, text=True, timeout=30,
        )

    result = run("plan", str(raw), "--save-template", str(normalized))
    assert result.returncode == 0, result.stderr
    applied = run("test-apply", str(normalized))
    assert applied.returncode == 0, applied.stderr
    report = json.loads(applied.stdout)
    ephemeral = report.pop("temporary_domain")
    assert re.fullmatch("vmtools-rehearsal-[0-9a-f]{32}", ephemeral)
    assert report == {
        "schema": 1, "backend": "test:///default", "template_name": "test", "defined": True,
        "verified_resources": {"cpus": 2, "ram_gib": 3}, "rolled_back": True,
        "guest_started": False, "storage_or_network_created": False,
    }
    assert not (tmp_path / "storage").exists()
    assert cfg.read_text() == json.dumps({"libvirt_uri": must_not_connect})
    forbidden = run("test-apply", str(normalized), "--connect", must_not_connect)
    assert forbidden.returncode != 0 and "unrecognized arguments" in forbidden.stderr
    after = subprocess.check_output(
        [virsh, "--quiet", "--connect", "test:///default", "list --all --name"],
        text=True, timeout=10,
    )
    assert after == baseline.stdout


@pytest.mark.parametrize("inventory,reason", [
    ("test\nvmtools-rehearsal-0123456789abcdef0123456789abcdef\n", "name collision"),
    ("unexpected-fixture\n", "unexpected default libvirt test inventory"),
])
def test_collision_or_unexpected_inventory_fails_before_defining(monkeypatch, inventory, reason):
    template = Template(1, "test", "windows", 1, 2, 4, "/fixture/media.iso")
    monkeypatch.setattr(rehearsal, "build_plan", lambda _: {})
    monkeypatch.setattr(rehearsal.uuid, "uuid4", lambda: uuid.UUID(hex="0123456789abcdef0123456789abcdef"))
    calls = []

    def mock_virsh(command, xml=None):
        calls.append((command, xml))
        return inventory

    monkeypatch.setattr(rehearsal, "_test_virsh", mock_virsh)
    with pytest.raises(Fail, match=reason):
        rehearsal.rehearse_template(template)
    assert calls == [("list --all --name", None)]


def test_rehearsal_does_not_accept_incomplete_rollback_report(monkeypatch):
    template = Template(1, "test", "linux", 1, 2, 4, "/fixture/media.iso")
    monkeypatch.setattr(rehearsal, "build_plan", lambda _: {})
    monkeypatch.setattr(rehearsal, "_test_virsh", lambda command, xml=None: "test\n")
    with pytest.raises(Fail, match="could not verify"):
        rehearsal.rehearse_template(template)
