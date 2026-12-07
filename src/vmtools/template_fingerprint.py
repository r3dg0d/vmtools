"""Portable unsigned fingerprints for templates and local installation media."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path

from .templates import _SETTINGS_KEYS, Template, _read_json, _require_iso_descriptor, _stable_read, _validate_settings
from .ui import EXIT_STATE, EXIT_USAGE, Fail


def _iso_digest(stream) -> str:
    _require_iso_descriptor(stream)
    stream.seek(0)
    return hashlib.file_digest(stream, "sha256").hexdigest()


def _media_fingerprint(path: Path) -> dict:
    try:
        with _stable_read(path, changed="installation media changed during fingerprinting") as stream:
            size = os.fstat(stream.fileno()).st_size
            digest = _iso_digest(stream)
    except (OSError, ValueError) as exc:
        raise Fail(f"could not fingerprint installation media: {exc}", EXIT_STATE) from exc
    return {"bytes": size, "sha256": digest}


def fingerprint_template(template: Template) -> dict:
    return {
        "schema": 1,
        "settings": {key: getattr(template, key) for key in _SETTINGS_KEYS},
        "media": _media_fingerprint(Path(template.iso)),
    }


def load_fingerprint(path: Path) -> dict:
    record = _read_json(path, "template fingerprint")
    if (
        not isinstance(record, dict) or set(record) != {"schema", "settings", "media"}
        or type(record["schema"]) is not int or record["schema"] != 1
    ):
        raise Fail("invalid or unsupported template fingerprint", EXIT_USAGE)
    settings, media = record["settings"], record["media"]
    if not isinstance(settings, dict) or set(settings) != set(_SETTINGS_KEYS):
        raise Fail("invalid settings in template fingerprint", EXIT_USAGE)
    _validate_settings(settings)
    if (
        not isinstance(media, dict) or set(media) != {"bytes", "sha256"}
        or type(media["bytes"]) is not int or not 0 < media["bytes"] <= 2**63 - 1
        or not isinstance(media["sha256"], str) or re.fullmatch(r"[a-f0-9]{64}", media["sha256"]) is None
    ):
        raise Fail("invalid media fingerprint", EXIT_USAGE)
    return record


def compare_fingerprints(expected: dict, current: dict) -> dict:
    settings_changed = [key for key in _SETTINGS_KEYS if expected["settings"][key] != current["settings"][key]]
    media_changed = expected["media"] != current["media"]
    return {
        "schema": 1,
        "matches": not settings_changed and not media_changed,
        "settings_changed": settings_changed,
        "media_changed": media_changed,
        "verification": "local settings and ISO bytes only; unsigned fingerprint",
    }
