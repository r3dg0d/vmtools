"""Cold restore plan combination and atomic saved evidence."""

import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from vmtools import restore_plan
from vmtools.ui import Fail


def test_plan_release_is_positive_only_and_no_clobber(tmp_path, monkeypatch):
    path = tmp_path / "plan.json"
    ready = {"schema": 1, "dry_run": True, "ready": True}
    with pytest.raises(Fail, match="refusing"):
        restore_plan.save_restore_report(path, {**ready, "ready": False})
    assert not path.exists()
    restore_plan.save_restore_report(path, ready)
    assert json.loads(path.read_text()) == ready
    assert path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(Fail, match="already exists"):
        restore_plan.save_restore_report(path, ready)
    path.unlink()
    original = os.link

    def competing_writer(source, name, *, dst_dir_fd, follow_symlinks):
        path.write_text("competing")
        return original(source, name, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", competing_writer)
    with pytest.raises(Fail, match="appeared"):
        restore_plan.save_restore_report(path, ready)
    assert path.read_text() == "competing"
    assert not list(tmp_path.glob(".vmtools-plan-*"))


def test_report_distinguishes_unchecked_firmware_and_wrong_disk_geometry(monkeypatch):
    template = Path("dummy")
    expected = {"guest": "linux", "cpus": 2, "ram_gib": 4, "disk_gib": 1, "name": "hidden"}
    monkeypatch.setattr(restore_plan, "load_fingerprint", lambda p: {"settings": expected, "media": {}})
    monkeypatch.setattr(restore_plan, "load_template", lambda p: SimpleNamespace(**expected))
    monkeypatch.setattr(restore_plan, "fingerprint_template", lambda t: {"settings": expected, "media": {}})
    records = [{"file_bytes": 4096, "virtual_bytes": 2 * 1024**3, "sha256": "0" * 64}]
    monkeypatch.setattr(restore_plan, "inspect_disk_chain", lambda *a, **k: {"layers": records})
    monkeypatch.setattr(restore_plan, "load_disk_fingerprint", lambda p: {"layers": records})
    report = restore_plan.restore_plan(template, template, template, "dummy", template, None)
    assert not report["ready"] and report["disk"]["matches"]
    assert report["disk"]["wrong_capacity_layers"] == [1] and report["firmware"]["status"] == "not_requested"
    assert "hidden" not in json.dumps(report)
