"""Accidental overwrite, digest and local-only guards on flat backup staging."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmtools.raw_stage import stage_raw
from vmtools.ui import Fail

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def backup(tmp_path):
    source = tmp_path / "backup.raw"
    target = tmp_path / "new.raw"
    payload = b"local disposable fixture".ljust(1536, b"\x00")
    source.write_bytes(payload)
    source.chmod(0o400)
    return source, target, payload, hashlib.sha256(payload).hexdigest()


def test_actual_cli_stages_raw_once_with_mode_and_no_source_mutation(backup, tmp_path):
    source, target, payload, digest = backup
    env = {**os.environ, "VMTOOLS_HOME": str(tmp_path / "untouched"), "XDG_CONFIG_HOME": str(tmp_path / "config")}
    command = [sys.executable, str(ROOT / "bin/run-tool.py"), "vmtools", "stage-raw",
               str(source), str(target), "--sha256", digest.upper()]
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "schema": 1, "staged": True, "bytes": len(payload), "sha256": digest,
        "verification": "local raw file copy only; no guest, restore or backup authenticity verification",
    }
    assert source.read_bytes() == target.read_bytes() == payload
    assert source.stat().st_mode & 0o777 == 0o400 and target.stat().st_mode & 0o777 == 0o600
    assert source.stat().st_ino != target.stat().st_ino
    result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=10)
    assert result.returncode == 10 and "already exists" in result.stderr
    assert target.read_bytes() == payload and not list(tmp_path.glob(".vmtools-raw-*"))
    assert not (tmp_path / "untouched").exists() and not (tmp_path / "config").exists()


def test_changed_source_digest_and_nonaligned_or_cow_input_publish_nothing(backup, tmp_path):
    source, target, payload, digest = backup
    source.chmod(0o600)
    source.write_bytes(b"!" + payload[1:])
    with pytest.raises(Fail, match="SHA-256 did not match"):
        stage_raw(str(source), str(target), digest)
    source.write_bytes(b"too short")
    with pytest.raises(Fail, match="512-byte raw sectors"):
        stage_raw(str(source), str(target), digest)
    source.write_bytes(b"QFI\xfb" + payload[4:])
    with pytest.raises(Fail, match="not a flat raw image"):
        stage_raw(str(source), str(target), digest)
    assert not target.exists() and not list(tmp_path.glob(".vmtools-raw-*"))


def test_existing_dangling_target_and_non_regular_source_are_rejected(backup, tmp_path):
    source, target, _, digest = backup
    target.symlink_to(tmp_path / "absent.raw")
    with pytest.raises(Fail, match="already exists"):
        stage_raw(str(source), str(target), digest)
    assert target.is_symlink() and not target.exists()
    target.unlink()
    source.unlink()
    os.mkfifo(source)
    with pytest.raises(Fail, match="not a regular file"):
        stage_raw(str(source), str(target), digest)
    assert not target.exists() and not list(tmp_path.glob(".vmtools-raw-*"))


def test_resources_and_destination_parent_fail_closed(backup, tmp_path, monkeypatch):
    source, target, _, digest = backup
    monkeypatch.setattr(os, "fstatvfs", lambda _: SimpleNamespace(f_bavail=0, f_frsize=4096))
    with pytest.raises(Fail, match="insufficient free space"):
        stage_raw(str(source), str(target), digest)
    unsafe = tmp_path / "wide"
    unsafe.mkdir()
    unsafe.chmod(0o777)
    with pytest.raises(Fail, match="not group/world writable"):
        stage_raw(str(source), str(unsafe / target.name), digest)
    assert not target.exists() and not list(tmp_path.glob(".vmtools-raw-*"))


def test_competing_destination_wins_without_being_overwritten(backup, tmp_path, monkeypatch):
    source, target, _, digest = backup
    link = os.link

    def competing_link(src, dst, *, src_dir_fd, dst_dir_fd, follow_symlinks):
        fd = os.open(dst, os.O_CREAT | os.O_WRONLY | os.O_EXCL, 0o600, dir_fd=dst_dir_fd)
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"another writer")
        return link(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", competing_link)
    with pytest.raises(Fail, match="appeared during copying"):
        stage_raw(str(source), str(target), digest)
    assert target.read_bytes() == b"another writer"
    assert not list(tmp_path.glob(".vmtools-raw-*"))


def test_cleanup_failure_preserves_and_reports_the_published_copy(backup, tmp_path, monkeypatch):
    source, target, payload, digest = backup
    unlink = os.unlink

    def fail_staging_cleanup(path, *, dir_fd=None):
        if path == "image.raw" and dir_fd is not None:
            raise PermissionError("simulated filesystem refusal")
        return unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", fail_staging_cleanup)
    report = stage_raw(str(source), str(target), digest)
    assert report["staged"] is True and report["sha256"] == digest
    assert target.read_bytes() == source.read_bytes() == payload
    pending = tmp_path / report["staging_cleanup_pending"]
    assert pending.name.startswith(".vmtools-raw-")
    assert (pending / "image.raw").stat().st_ino == target.stat().st_ino
    monkeypatch.setattr(os, "unlink", unlink)
    (pending / "image.raw").unlink()
    pending.rmdir()
    assert target.read_bytes() == payload


def test_capacity_gate_readonly_and_staging(backup, tmp_path, monkeypatch):
    from vmtools import raw_stage

    source, target, _, digest = backup
    template = tmp_path / "unused.json"
    monkeypatch.setattr(raw_stage, "_template_bytes", lambda path: 1024)
    with pytest.raises(Fail, match="template requires exactly 1024 bytes"):
        raw_stage.verify_raw(str(source), digest, template)
    with pytest.raises(Fail, match="template requires exactly 1024 bytes"):
        raw_stage.stage_raw(str(source), str(target), digest, template)
    assert not target.exists() and not list(tmp_path.glob(".vmtools-raw-*"))

    monkeypatch.setattr(raw_stage, "_template_bytes", lambda path: 1536)
    assert raw_stage.verify_raw(str(source), digest, template)["verified"] is True
    assert not target.exists()
    with pytest.raises(Fail, match="SHA-256 did not match"):
        raw_stage.verify_raw(str(source), "0" * 64, template)
    assert raw_stage.stage_raw(str(source), str(target), digest, template)["template_capacity_bytes"] == 1536
    assert target.read_bytes() == source.read_bytes()
