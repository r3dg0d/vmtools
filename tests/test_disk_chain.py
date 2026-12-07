"""Small synthetic header fixtures exercise fail-closed disk-chain handling."""

import json
import os
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from vmtools.disk_chain import inspect_disk_chain
from vmtools.ui import Fail

SOURCE = Path(__file__).resolve().parents[1]


def _write_header(path, backing=None, *, format_name=b"qcow2", features=0, size=32 * 1024**2):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = bytearray(512)
    struct.pack_into(">4sI", data, 0, b"QFI\xfb", 3)
    struct.pack_into(">IQ", data, 20, 9, size)
    struct.pack_into(">Q", data, 72, features)
    struct.pack_into(">I", data, 100, 104)
    cursor = 104
    if backing is not None and format_name is not None:
        struct.pack_into(">II", data, cursor, 0xE2792ACA, len(format_name))
        cursor += 8
        data[cursor:cursor + len(format_name)] = format_name
        cursor += (len(format_name) + 7) & ~7
    cursor += 8  # zeroed extension terminator
    if backing is not None:
        payload = backing.encode()
        assert cursor + len(payload) <= len(data)
        struct.pack_into(">QI", data, 8, cursor, len(payload))
        data[cursor:cursor + len(payload)] = payload
    path.write_bytes(data)


def test_actual_cli_reads_layers_from_top_to_base(tmp_path):
    root = tmp_path / "chain"
    base = root / "base.qcow2"
    _write_header(base)
    _write_header(root / "snapshots/old.qcow2", "../base.qcow2")
    top = root / "snapshots/top.qcow2"
    _write_header(top, str(root / "snapshots/old.qcow2"))
    watched = {path: path.read_bytes() for path in root.rglob("*.qcow2")}
    env = {**os.environ, "VMTOOLS_HOME": str(tmp_path / "untouched"), "XDG_CONFIG_HOME": str(tmp_path / "config")}
    result = subprocess.run(
        [sys.executable, str(SOURCE / "bin/run-tool.py"), "vmtools", "inspect-disk-chain", str(root), str(top)],
        env=env, capture_output=True, text=True, timeout=8,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    assert [layer["path"] for layer in report["layers"]] == ["snapshots/top.qcow2", "snapshots/old.qcow2", "base.qcow2"]
    assert report["layers"][0]["virtual_bytes"] == 32 * 1024**2
    assert str(tmp_path) not in result.stdout
    assert all(path.read_bytes() == original for path, original in watched.items())
    assert not (tmp_path / "untouched").exists() and not (tmp_path / "config").exists()


@pytest.mark.parametrize("name,message", [
    ("../outside.qcow2", "leaves the selected root"),
    ("maybe-a-symlink/../base.qcow2", "only allowed at the start"),
    ("base.qcow2/", "must not end in a directory component"),
    ("base.qcow2/.", "must not end in a directory component"),
    ("http://example.invalid/base.qcow2", "ordinary local file"),
    ("json:{some-image}", "ordinary local file"),
    ("missing.qcow2", "No such file"),
])
def test_escaping_protocol_and_missing_backings_fail(tmp_path, name, message):
    root = tmp_path / "chain"
    _write_header(tmp_path / "outside.qcow2")
    _write_header(root / "top.qcow2", name)
    with pytest.raises(Fail, match=message):
        inspect_disk_chain(root, "top.qcow2")


def test_symlinks_fifos_and_inode_cycle_are_rejected(tmp_path):
    root = tmp_path / "chain"
    top = root / "top.qcow2"
    other = tmp_path / "outside.qcow2"
    _write_header(other)
    _write_header(top, "base.qcow2")
    symlink = root / "base.qcow2"
    symlink.symlink_to(other)
    with pytest.raises(Fail, match="regular file"):
        inspect_disk_chain(root, "top.qcow2")
    symlink.unlink()
    os.mkfifo(symlink)
    with pytest.raises(Fail, match="regular file"):
        inspect_disk_chain(root, "top.qcow2")
    symlink.unlink()
    os.link(top, symlink)
    with pytest.raises(Fail, match="inode cycle"):
        inspect_disk_chain(root, "top.qcow2")
    alias = tmp_path / "root-alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(Fail, match="preflight failed"):
        inspect_disk_chain(alias, "top.qcow2")


@pytest.mark.parametrize("backing,fmt,features,match", [
    ("base.qcow2", None, 0, "undeclared"),
    ("base.qcow2", b"raw", 0, "declared QCOW2"),
    (None, None, 1 << 2, "incompatible-feature"),
])
def test_undeclared_non_qcow_backing_and_external_data_refused(tmp_path, backing, fmt, features, match):
    root = tmp_path / "chain"
    _write_header(root / "top.qcow2", backing, format_name=fmt, features=features)
    with pytest.raises(Fail, match=match):
        inspect_disk_chain(root, "top.qcow2")


def test_truncated_extension_and_chain_depth_fail(tmp_path):
    root = tmp_path / "chain"
    _write_header(root / "truncated.qcow2")
    with (root / "truncated.qcow2").open("r+b") as stream:
        stream.truncate(170)
    with pytest.raises(Fail, match="truncated"):
        inspect_disk_chain(root, "truncated.qcow2")
    for index in range(17):
        _write_header(root / f"layer-{index}.qcow2", f"layer-{index + 1}.qcow2" if index != 16 else None)
    with pytest.raises(Fail, match="16-layer"):
        inspect_disk_chain(root, "layer-0.qcow2")


def test_template_capacity_checks_all_layers_and_keeps_plain_inspection(tmp_path):
    root = tmp_path / "chain"
    capacity = 1024**3
    _write_header(root / "top.qcow2", "base.qcow2", size=capacity)
    _write_header(root / "base.qcow2", size=2 * capacity)
    iso = tmp_path / "media.iso"
    iso.write_bytes(bytes(16 * 2048) + b"\x01CD001\x01")
    template = tmp_path / "template.json"
    template.write_text(json.dumps({
        "schema": 1, "name": "synthetic", "guest": "linux", "cpus": 1,
        "ram_gib": 2, "disk_gib": 1, "iso": "media.iso",
    }))
    assert "template_capacity_bytes" not in inspect_disk_chain(root, "top.qcow2")
    with pytest.raises(Fail, match=r"layer 2 .* requires exactly 1073741824"):
        inspect_disk_chain(root, "top.qcow2", template)
    _write_header(root / "base.qcow2", size=capacity)
    result = inspect_disk_chain(root, "top.qcow2", template)
    assert result["template_capacity_bytes"] == capacity
    assert [x["virtual_bytes"] for x in result["layers"]] == [capacity, capacity]


def test_fingerprint_identifies_same_size_base_change_without_paths(tmp_path):
    from vmtools.disk_fingerprint import fingerprint_disk_chain, load_disk_fingerprint, verify_disk_fingerprint

    root = tmp_path / "chain"
    base = root / "base.qcow2"
    _write_header(base)
    _write_header(root / "top.qcow2", "base.qcow2")
    base.write_bytes(base.read_bytes() + b"content")
    baseline = fingerprint_disk_chain(root, "top.qcow2")
    serialized = json.dumps(baseline)
    assert "base.qcow2" not in serialized and str(root) not in serialized
    saved = tmp_path / "known.json"
    saved.write_text(serialized)
    assert load_disk_fingerprint(saved) == baseline
    base.write_bytes(base.read_bytes()[:-1] + b"!")
    result = verify_disk_fingerprint(baseline, fingerprint_disk_chain(root, "top.qcow2"))
    assert result["matches"] is False
    assert result["expected_layers"] == result["observed_layers"] == 2
    assert result["changed_layers"] == [2]
    saved.write_text(serialized.replace('"kind":', '"kind": "duplicate", "kind":'))
    with pytest.raises(Fail, match="duplicate JSON field"):
        load_disk_fingerprint(saved)


def test_stage_verified_chain_refuses_mismatch_and_never_overwrites(tmp_path, monkeypatch):
    from vmtools import disk_stage
    from vmtools.disk_fingerprint import fingerprint_disk_chain

    root = tmp_path / "source"
    _write_header(root / "base.qcow2")
    _write_header(root / "nested/top.qcow2", "../base.qcow2")
    record = tmp_path / "record.json"
    record.write_text(json.dumps(fingerprint_disk_chain(root, "nested/top.qcow2")))
    target = tmp_path / "recovered"

    assert disk_stage.stage_disk_chain(root, "nested/top.qcow2", record, target)["staged"]
    assert sorted(p.relative_to(target).as_posix() for p in target.rglob("*.qcow2")) == ["base.qcow2", "nested/top.qcow2"]
    assert not list(tmp_path.glob(".vmtools-chain-*"))
    assert (target / "base.qcow2").stat().st_ino != (root / "base.qcow2").stat().st_ino
    assert (target / "base.qcow2").stat().st_mode & 0o777 == 0o600
    with pytest.raises(Fail, match="destination already exists"):
        disk_stage.stage_disk_chain(root, "nested/top.qcow2", record, target)

    real_publish = disk_stage._publish

    def competing_publish(parent, staged, name):
        os.mkdir(name, dir_fd=parent)
        real_publish(parent, staged, name)

    monkeypatch.setattr(disk_stage, "_publish", competing_publish)
    raced = tmp_path / "raced"
    with pytest.raises(Fail, match="destination appeared"):
        disk_stage.stage_disk_chain(root, "nested/top.qcow2", record, raced)
    assert raced.is_dir() and not list(raced.iterdir())
    assert not list(tmp_path.glob(".vmtools-chain-*"))

    wrong = json.loads(record.read_text())
    wrong["layers"][1]["sha256"] = "0" * 64
    record.write_text(json.dumps(wrong))
    missing = tmp_path / "missing"
    with pytest.raises(Fail, match="copied chain does not match"):
        disk_stage.stage_disk_chain(root, "nested/top.qcow2", record, missing)
    assert not missing.exists() and not list(tmp_path.glob(".vmtools-chain-*"))


def test_stage_refuses_absolute_backing_even_inside_source_root(tmp_path):
    from vmtools.disk_fingerprint import fingerprint_disk_chain
    from vmtools.disk_stage import stage_disk_chain

    root = tmp_path / "source"
    _write_header(root / "base.qcow2")
    _write_header(root / "top.qcow2", str(root / "base.qcow2"))
    record = tmp_path / "record.json"
    record.write_text(json.dumps(fingerprint_disk_chain(root, "top.qcow2")))
    with pytest.raises(Fail, match="absolute backing paths"):
        stage_disk_chain(root, "top.qcow2", record, tmp_path / "out")
    assert not (tmp_path / "out").exists()
