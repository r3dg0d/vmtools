"""Test the real local planner CLI and guarantee there is no VM creation."""

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from vmtools import templates
from vmtools.ui import Fail

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def local_plan(tmp_path):
    media = tmp_path / "fixture.iso"
    media.write_bytes(bytes(16 * 2048) + b"\x01CD001\x01" + bytes(2041))
    template = tmp_path / "input.json"
    spec = {"schema": 1, "name": "offline-test", "guest": "linux", "cpus": 2, "ram_gib": 2, "disk_gib": 8, "iso": media.name}
    template.write_text(json.dumps(spec))
    storage = tmp_path / "never-created"
    env = {**os.environ, "VMTOOLS_HOME": str(storage), "XDG_CONFIG_HOME": str(tmp_path / "config")}

    def plan(*args, source=None):
        return subprocess.run(
            [sys.executable, str(ROOT / "bin/run-tool.py"), "vmtools", "plan", str(source or template), *map(str, args)],
            capture_output=True, text=True, timeout=8, env=env,
        )

    return storage, template, spec, media, plan


def test_valid_plan_is_read_only_and_round_trips_atomic_template(local_plan, tmp_path):
    storage, template, spec, media, plan = local_plan
    output = tmp_path / "normalized.json"
    first = plan("--save-template", output, "--json")
    assert first.returncode == 0, first.stderr
    payload = json.loads(first.stdout)
    assert payload["dry_run"] is True
    assert payload["template"] == {**spec, "iso": str(media)}
    assert payload["storage"]["disk_path"] == str(storage / "disks/offline-test.qcow2")
    assert payload["storage"]["logical_bytes"] == 8 * 1024**3
    assert "libvirt connectivity or domain-name availability" in payload["not_checked"]
    assert json.loads(output.read_text()) == payload["template"]
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    assert not storage.exists()
    assert not (tmp_path / "config").exists()
    again = plan(source=output)
    assert again.returncode == 0, again.stderr
    assert json.loads(again.stdout)["template"] == payload["template"]
    conflict = plan("--save-template", output)
    assert conflict.returncode != 0 and "already exists" in conflict.stderr
    assert json.loads(output.read_text()) == payload["template"]
    assert json.loads(template.read_text()) == spec
    assert not list(tmp_path.glob(".vmtools-template.*"))


@pytest.mark.parametrize("edit,diagnostic", [
    ({"guest": "other"}, "guest must be"),
    ({"schema": True}, "schema must be 1"),
    ({"cpus": True}, "cpus must be an integer"),
    ({"ram_gib": 0}, "ram_gib must be an integer"),
    ({"disk_gib": 2.5}, "disk_gib must be an integer"),
    ({"name": "../escape"}, "invalid VM name"),
    ({"network": "default"}, "requires exactly"),
    ({"iso": "https://example.org/foo.iso"}, "local file path"),
    ({"iso": "missing.iso"}, "invalid local installation media"),
])
def test_invalid_templates_do_not_save(local_plan, tmp_path, edit, diagnostic):
    storage, template, spec, _, plan = local_plan
    template.write_text(json.dumps({**spec, **edit}))
    output = tmp_path / "reject.json"
    result = plan("--save-template", output)
    assert result.returncode != 0
    assert diagnostic in result.stderr
    assert not result.stdout and not output.exists() and not storage.exists()


def test_unreadable_or_non_iso_inputs_fail_without_hanging(local_plan, tmp_path):
    _, _, _, media, plan = local_plan
    media.write_text("a filename suffix is not a real ISO")
    result = plan()
    assert result.returncode != 0 and "no ISO 9660 or UDF volume descriptor" in result.stderr
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    result = plan(source=fifo)
    assert result.returncode != 0 and "not a regular file" in result.stderr


def test_duplicate_or_oversized_template_fails(local_plan):
    _, template, spec, _, plan = local_plan
    template.write_text(json.dumps(spec)[:-1] + ', "name": "another"}')
    result = plan()
    assert result.returncode != 0 and "duplicate JSON field" in result.stderr
    template.write_text(" " * (16 * 1024 + 1))
    result = plan()
    assert result.returncode != 0 and "exceeds 16 KiB" in result.stderr


def test_collision_includes_broken_link_and_reserved_save_path(local_plan):
    storage, _, _, _, plan = local_plan
    (storage / "disks").mkdir(parents=True)
    disk = storage / "disks/offline-test.qcow2"
    disk.symlink_to("missing-image")
    result = plan()
    assert result.returncode != 0 and "planned output already exists" in result.stderr
    assert disk.is_symlink()
    disk.unlink()
    metadata = storage / "metadata/vm-offline-test.json"
    metadata.parent.mkdir()
    result = plan("--save-template", metadata)
    assert result.returncode != 0 and "planned guest output path" in result.stderr
    assert not metadata.exists()


@pytest.mark.parametrize("kind,change", [("template", "edit"), ("media", "replace")])
def test_inputs_changing_during_read_do_not_produce_a_template(local_plan, monkeypatch, kind, change):
    storage, template, _, media, _ = local_plan
    target = template if kind == "template" else media
    original = target.read_bytes()
    regular_read = templates._regular_read

    def open_changing(path):
        stream = regular_read(path)
        if path == target:
            read = stream.read

            def read_and_change(*args):
                contents = read(*args)
                if change == "edit":
                    with target.open("ab") as writer:
                        writer.write(b" ")
                else:
                    replacement = target.with_suffix(".replacement")
                    replacement.write_bytes(original)
                    replacement.replace(target)
                return contents

            stream.read = read_and_change
        return stream

    monkeypatch.setattr(templates, "_regular_read", open_changing)
    with pytest.raises(Fail, match="file changed during inspection"):
        templates.load_template(template)
    assert not storage.exists()
