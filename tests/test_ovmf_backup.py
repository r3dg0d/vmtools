"""Synthetic offline pflash byte preservation and no-clobber checks."""
import hashlib
import json
import os

import pytest

from vmtools import ovmf_backup as ovmf
from vmtools.ui import Fail


def test_firmware_pair_staging_is_private_and_requires_exact_code(tmp_path):
    code, variables, record, target = (tmp_path / name for name in ("CODE.fd", "VARS.fd", "pair.json", "out.fd"))
    code.write_bytes(b"c" * 8192)
    variables.write_bytes(b"v" * 4096)
    expected = ovmf.fingerprint_ovmf(code, variables)
    assert str(tmp_path) not in json.dumps(expected)
    assert expected["variables"]["sha256"] == hashlib.sha256(variables.read_bytes()).hexdigest()
    record.write_text(json.dumps(expected))
    assert ovmf.stage_ovmf_vars(code, variables, record, target)["staged"]
    assert target.read_bytes() == variables.read_bytes()
    assert target.stat().st_mode & 0o777 == 0o600
    with pytest.raises(Fail, match="already exists"):
        ovmf.stage_ovmf_vars(code, variables, record, target)
    target.unlink()
    code.write_bytes(b"d" * 8192)
    with pytest.raises(Fail, match="CODE bytes do not match"):
        ovmf.stage_ovmf_vars(code, variables, record, target)
    code.write_bytes(b"c" * 8192)
    variables.write_bytes(b"x" * 4096)
    with pytest.raises(Fail, match="VARS bytes do not match"):
        ovmf.stage_ovmf_vars(code, variables, record, target)
    assert not target.exists() and not list(tmp_path.glob(".vmtools-vars-*"))


def test_ovmf_rejects_identical_files_bad_size_and_symlink(tmp_path):
    code = tmp_path / "CODE.fd"
    alias = tmp_path / "alias.fd"
    code.write_bytes(b"c" * 4096)
    with pytest.raises(Fail, match="identical"):
        ovmf.fingerprint_ovmf(code, code)
    alias.symlink_to(code.name)
    with pytest.raises(Fail, match="not a regular file"):
        ovmf.fingerprint_ovmf(code, alias)
    alias.unlink()
    alias.write_bytes(b"v" * 8191)
    with pytest.raises(Fail, match="4 KiB"):
        ovmf.fingerprint_ovmf(code, alias)


def test_ovmf_publication_cannot_overwrite_competing_file(tmp_path, monkeypatch):
    code, variables, record, target = (tmp_path / name for name in ("CODE.fd", "VARS.fd", "pair.json", "out.fd"))
    code.write_bytes(b"c" * 8192)
    variables.write_bytes(b"v" * 4096)
    record.write_text(json.dumps(ovmf.fingerprint_ovmf(code, variables)))
    original = os.link

    def race(source, name, *, dst_dir_fd, follow_symlinks):
        target.write_bytes(b"peer")
        return original(source, name, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", race)
    with pytest.raises(Fail, match="appeared during copy"):
        ovmf.stage_ovmf_vars(code, variables, record, target)
    assert target.read_bytes() == b"peer" and not list(tmp_path.glob(".vmtools-vars-*"))
