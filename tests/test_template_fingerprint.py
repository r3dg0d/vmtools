"""Run the actual CLI against synthetic local template and media files."""

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def inputs(tmp_path):
    payload = bytes(16 * 2048) + b"\x01CD001\x01" + bytes(2041)
    iso = tmp_path / "private-named.iso"
    iso.write_bytes(payload)
    settings = {"name": "offline", "guest": "linux", "cpus": 2, "ram_gib": 4, "disk_gib": 20}

    def make_template(path, media, **overrides):
        path.write_text(json.dumps({"schema": 1, **settings, **overrides, "iso": media}))
        return path

    template = make_template(tmp_path / "template.json", iso.name)
    env = {
        **os.environ, "VMTOOLS_HOME": str(tmp_path / "untouched"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
    }

    def cli(*args):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin/run-tool.py"), "vmtools", *map(str, args)],
            env=env, capture_output=True, text=True, timeout=8,
        )

    return cli, template, iso, payload, settings, make_template


def test_fingerprint_detects_replacements_and_matches_a_relocated_iso(inputs, tmp_path):
    cli, original, iso, payload, settings, make_template = inputs
    result = cli("fingerprint-template", original)
    assert result.returncode == 0, result.stderr
    expected = {
        "schema": 1, "settings": settings,
        "media": {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()},
    }
    assert json.loads(result.stdout) == expected
    assert str(tmp_path) not in result.stdout and iso.name not in result.stdout
    record = tmp_path / "expected.json"
    record.write_text(result.stdout)

    moved = tmp_path / "another"
    moved.mkdir()
    relocated = moved / "other.iso"
    relocated.write_bytes(payload)
    new = make_template(moved / "template.json", relocated.name)
    result = cli("verify-template", new, record)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "schema": 1, "matches": True, "settings_changed": [], "media_changed": False,
        "verification": "local settings and ISO bytes only; unsigned fingerprint",
    }

    # Replace bytes in place without changing the ISO descriptor or file length.
    relocated.write_bytes(b"\x01" + payload[1:])
    result = cli("verify-template", new, record)
    assert result.returncode == 10 and not result.stderr
    assert json.loads(result.stdout)["media_changed"] is True

    make_template(new, relocated.name, cpus=6, disk_gib=21)
    result = cli("verify-template", new, record)
    assert result.returncode == 10 and not result.stderr
    assert json.loads(result.stdout)["settings_changed"] == ["cpus", "disk_gib"]
    assert json.loads(record.read_text()) == expected
    assert iso.read_bytes() == payload
    assert not (tmp_path / "untouched").exists() and not (tmp_path / "config").exists()


@pytest.mark.parametrize("edit", [
    {"schema": True},
    {"settings": {"name": "offline", "guest": "linux", "cpus": True, "ram_gib": 4, "disk_gib": 20}},
    {"media": {"bytes": -1, "sha256": "0" * 64}},
    {"media": {"bytes": 100, "sha256": "this-is-not-sha256"}},
    {"iso": "/other/local.iso"},
])
def test_malformed_or_unexpected_manifest_fields_refused(inputs, tmp_path, edit):
    cli, template, _, payload, settings, _ = inputs
    record = tmp_path / "invalid.json"
    record.write_text(json.dumps({
        "schema": 1, "settings": settings,
        "media": {"bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest()},
        **edit,
    }))
    result = cli("verify-template", template, record)
    assert result.returncode == 2 and not result.stdout


def test_rebind_checks_colocated_media_and_publishes_portable_template(inputs, tmp_path):
    cli, original, _, payload, _, _ = inputs
    known = tmp_path / "known.json"
    known.write_text(cli("fingerprint-template", original).stdout)
    folder = tmp_path / "recovered"
    folder.mkdir(mode=0o700)
    iso = folder / "renamed media.iso"
    iso.write_bytes(payload)
    template = folder / "ready.json"
    result = cli("rebind-template", known, template, "--iso", iso.name)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["rebound"]
    assert json.loads(template.read_text())["iso"] == iso.name
    assert str(tmp_path) not in template.read_text()
    assert template.stat().st_mode & 0o777 == 0o600
    assert cli("verify-template", template, known).returncode == 0

    assert cli("rebind-template", known, template, "--iso", iso.name).returncode == 10
    missing = folder / "no.json"
    assert cli("rebind-template", known, missing, "--iso", "../private-named.iso").returncode == 2
    symlink = folder / "alias.iso"
    symlink.symlink_to(iso.name)
    assert cli("rebind-template", known, missing, "--iso", symlink.name).returncode == 10
    iso.write_bytes(b"!" + payload[1:])
    assert cli("rebind-template", known, missing, "--iso", iso.name).returncode == 10
    assert not missing.exists() and not list(folder.glob(".vmtools-template.*"))


def test_rebind_refuses_media_replaced_between_hash_and_publication(inputs, tmp_path, monkeypatch):
    from vmtools import template_rebind
    from vmtools.ui import Fail

    cli, original, iso, payload, _, _ = inputs
    known = tmp_path / "known.json"
    known.write_text(cli("fingerprint-template", original).stdout)
    target = tmp_path / "fresh.json"
    checksum = template_rebind._iso_digest

    def swap(stream):
        digest = checksum(stream)
        iso.rename(tmp_path / "old.iso")
        iso.write_bytes(payload)
        return digest

    monkeypatch.setattr(template_rebind, "_iso_digest", swap)
    with pytest.raises(Fail, match="changed"):
        template_rebind.rebind_template(known, target, iso.name)
    assert not target.exists()


def test_fingerprint_rejects_path_replacement_during_digest(inputs, tmp_path, monkeypatch):
    from vmtools import template_fingerprint
    from vmtools.templates import load_template
    from vmtools.ui import EXIT_STATE, Fail

    _, _, iso, payload, _, make_template = inputs
    media = tmp_path / "media"
    media.mkdir()
    target = media / iso.name
    target.write_bytes(payload)
    template = load_template(make_template(tmp_path / "replaced-media.json", str(target)))
    original_digest = template_fingerprint._iso_digest
    retired = tmp_path / "retired"

    def digest_after_rename(stream):
        before = os.fstat(stream.fileno())
        digest = original_digest(stream)
        # The original inode remains unchanged when only its parent moves.
        media.rename(retired)
        media.mkdir()
        target.write_bytes(b"X" + payload[1:])
        after = os.fstat(stream.fileno())
        assert (before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns) == (
            after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns,
        )
        return digest

    monkeypatch.setattr(template_fingerprint, "_iso_digest", digest_after_rename)
    with pytest.raises(Fail, match="installation media changed during fingerprinting") as error:
        template_fingerprint.fingerprint_template(template)
    assert error.value.code == EXIT_STATE
    assert (retired / iso.name).read_bytes() == payload
    assert target.read_bytes() == b"X" + payload[1:]
