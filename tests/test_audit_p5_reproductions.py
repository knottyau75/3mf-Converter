"""Verification tests for Priority 5 setup, packaging, UI, and script-safety fixes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from cc2conv.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_m23_and_doc10_local_storage_defaults_and_workers_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("UPLOADS_CONVERTED_DIR", raising=False)
    monkeypatch.delenv("ALLOWED_ROOTS", raising=False)
    monkeypatch.setenv("WORKERS", "100")

    s_high = Settings(data_dir=tmp_path)
    assert s_high.workers == 32
    if not Path("/data/models").exists():
        assert s_high.uploads_converted_dir == tmp_path / "uploads"

    monkeypatch.setenv("WORKERS", "0")
    s_low = Settings(data_dir=tmp_path)
    assert s_low.workers == 1


def test_m25_build_profile_bundle_refuses_empty_overwrite(tmp_path: Path) -> None:
    bundle = REPO_ROOT / "cc2conv" / "profiles" / "data" / "cc2_profiles_bundle.json"
    before_bytes = bundle.read_bytes()

    import os

    env = dict(os.environ)
    env["ELEGOO_KEYS_FILE"] = str(tmp_path / "nonexistent_keys.json")
    env["LOCALAPPDATA"] = str(tmp_path / "empty_localappdata")
    env["APPDATA"] = str(tmp_path / "empty_appdata")
    env["HOME"] = str(tmp_path / "empty_home")
    res = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "build_profile_bundle.py")],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert res.returncode != 0, "M25: build_profile_bundle.py succeeded despite missing profiles"
    assert bundle.read_bytes() == before_bytes, "M25: bundle was overwritten!"


def test_packaging_notices_and_ui_accessibility_and_button_recovery() -> None:
    notices = (REPO_ROOT / "THIRD_PARTY_NOTICES.md").read_text(encoding="utf-8")
    assert "three.js" in notices.lower() and "fflate" in notices.lower() and "MIT" in notices

    dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "COPY LICENSE" in dockerfile and "COPY THIRD_PARTY_NOTICES.md" in dockerfile

    html = (REPO_ROOT / "cc2conv" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert 'id="dropzone"' in html
    assert 'aria-label="Choose or drop files to convert"' not in html
    assert "finally {\n        btn.disabled = false;" in html or "finally {\r\n        btn.disabled = false;" in html
