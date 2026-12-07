"""Release only a complete, verified cold restore set."""

import json
import os
import struct

import pytest

from vmtools import restore_set
from vmtools.disk_fingerprint import fingerprint_disk_chain
from vmtools.template_fingerprint import fingerprint_template
from vmtools.templates import load_template
from vmtools.ui import Fail


@pytest.fixture
def sources(tmp_path):
    disk = tmp_path / "source"
    disk.mkdir(mode=0o700)
    header = bytearray(512)
    struct.pack_into(">4sI", header, 0, b"QFI\xfb", 3)
    struct.pack_into(">IQ", header, 20, 9, 1024**3)
    struct.pack_into(">I", header, 100, 104)
    (disk / "top.qcow2").write_bytes(header)
    (tmp_path / "source.iso").write_bytes(bytes(16 * 2048) + b"\x01CD001\x01")
    template = tmp_path / "input.json"
    template.write_text(json.dumps({
        "schema": 1, "name": "synthetic", "guest": "linux", "cpus": 1,
        "ram_gib": 2, "disk_gib": 1, "iso": "source.iso",
    }))
    template_record = tmp_path / "template-record.json"
    template_record.write_text(json.dumps(fingerprint_template(load_template(template))))
    disk_record = tmp_path / "disk-record.json"
    disk_record.write_text(json.dumps(fingerprint_disk_chain(disk, "top.qcow2")))
    return template, template_record, disk, "top.qcow2", disk_record


def test_restore_set_does_not_publish_failed_independent_plan(tmp_path, sources, monkeypatch):
    out = tmp_path / "out"
    original = restore_set.restore_plan

    def fail_last_check(*args):
        staged = original(*args)
        assert staged["ready"]
        return {**staged, "ready": False}

    monkeypatch.setattr(restore_set, "restore_plan", fail_last_check)
    with pytest.raises(Fail, match="independent staged"):
        restore_set.stage_restore_set(*sources, out, None)
    assert not out.exists() and not list(tmp_path.glob(".vmtools-set-*"))


def test_restore_set_competing_empty_directory_wins(tmp_path, sources, monkeypatch):
    out = tmp_path / "out"
    original = restore_set._publish

    def race(parent, staged, name):
        os.mkdir(name, dir_fd=parent)
        original(parent, staged, name)

    monkeypatch.setattr(restore_set, "_publish", race)
    with pytest.raises(Fail, match="destination appeared"):
        restore_set.stage_restore_set(*sources, out, None)
    assert out.is_dir() and not list(out.iterdir())
    assert not list(tmp_path.glob(".vmtools-set-*"))
