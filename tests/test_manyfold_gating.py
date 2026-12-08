"""Tests for disabling the Upload to Manyfold page & buttons when unconfigured or disabled via checkbox."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import cc2conv.web.app as app_module
from cc2conv.config import settings
from cc2conv.web.app import app


def test_manyfold_disabled_when_unconfigured(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    snap = settings.snapshot_state()
    try:
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        monkeypatch.setattr(settings, "allowed_roots", [tmp_path])
        monkeypatch.setattr(settings, "manyfold_enabled", True)
        monkeypatch.setattr(settings, "manyfold_url", "http://127.0.0.1:3214")
        monkeypatch.setattr(settings, "manyfold_client_id", "")
        monkeypatch.setattr(settings, "manyfold_client_secret", "")
        monkeypatch.setattr(settings, "manyfold_secret_origin", "")

        probe_calls = 0

        async def _unexpected_probe() -> dict[str, Any]:
            nonlocal probe_calls
            probe_calls += 1
            return {"online": True, "total_models": 1}

        monkeypatch.setattr(app_module.mf_client, "check_connection", _unexpected_probe)

        sample = tmp_path / "widget.stl"
        sample.write_text("solid w\nendsolid w\n", encoding="utf-8")

        client = TestClient(app)

        # 1. Server-rendered HTML disables Tab 3 and Send to Manyfold button
        html = client.get("/").text
        assert 'id="tab-btn-manyfold"' in html
        tab_line = next(line for line in html.splitlines() if 'id="tab-btn-manyfold"' in line)
        send_line = next(line for line in html.splitlines() if 'id="btn-send-to-manyfold"' in line)
        assert "disabled" in tab_line and 'aria-disabled="true"' in tab_line
        assert "not configured" in tab_line.lower()
        assert "disabled" in send_line and 'aria-disabled="true"' in send_line

        # 2. /api/status reports unconfigured and makes zero outbound network calls to Manyfold
        st = client.get("/api/status").json()
        assert st["manyfold"]["status"] == "unconfigured"
        assert st["manyfold"]["enabled"] is True
        assert st["manyfold"]["configured"] is False
        assert st["manyfold"]["active"] is False
        assert probe_calls == 0

        # 3. /api/manyfold/prepare and /api/manyfold/upload reject with HTTP 400
        r_prep = client.post("/api/manyfold/prepare", json={"paths": [str(sample)], "use_ai": False})
        assert r_prep.status_code == 400
        assert "not configured" in r_prep.json()["detail"].lower()

        r_up = client.post("/api/manyfold/upload", json={"title": "Widget", "file_paths": [str(sample)]})
        assert r_up.status_code == 400
        assert "not configured" in r_up.json()["detail"].lower()
    finally:
        settings.restore_state(snap)


def test_manyfold_checkbox_disables_even_when_all_settings_filled_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = settings.snapshot_state()
    try:
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        monkeypatch.setattr(settings, "allowed_roots", [tmp_path])
        monkeypatch.setattr(settings, "manyfold_enabled", True)
        monkeypatch.setattr(settings, "manyfold_url", "http://127.0.0.1:3214")
        monkeypatch.setattr(settings, "manyfold_client_id", "cid-filled")
        monkeypatch.setattr(settings, "manyfold_client_secret", "sec-filled")
        monkeypatch.setattr(settings, "manyfold_secret_origin", "http://127.0.0.1:3214")

        probe_calls = 0

        async def _fake_probe() -> dict[str, Any]:
            nonlocal probe_calls
            probe_calls += 1
            return {"online": True, "url": "http://127.0.0.1:3214", "total_models": 42}

        async def _no_list(*args: Any, **kwargs: Any) -> list[Any]:
            return []

        async def _fake_ai_status() -> dict[str, Any]:
            return {"online": False, "models": []}

        monkeypatch.setattr(app_module.mf_client, "check_connection", _fake_probe)
        monkeypatch.setattr(app_module.mf_client, "list_collections", _no_list)
        monkeypatch.setattr(app_module.mf_client, "list_creators", _no_list)
        monkeypatch.setattr(app_module.mf_client, "list_tags", _no_list)
        monkeypatch.setattr(app_module, "check_ai_server_status", _fake_ai_status)

        sample = tmp_path / "widget.stl"
        sample.write_text("solid w\nendsolid w\n", encoding="utf-8")

        client = TestClient(app)

        # Initially enabled + configured => active!
        html_active = client.get("/").text
        tab_line = next(line for line in html_active.splitlines() if 'id="tab-btn-manyfold"' in line)
        send_line = next(line for line in html_active.splitlines() if 'id="btn-send-to-manyfold"' in line)
        assert "disabled" not in tab_line
        assert "disabled" not in send_line

        st_active = client.get("/api/status").json()
        assert st_active["manyfold"]["active"] is True
        assert st_active["manyfold"]["status"] == "online"
        assert probe_calls == 1

        r_prep_ok = client.post("/api/manyfold/prepare", json={"paths": [str(sample)], "use_ai": False})
        assert r_prep_ok.status_code == 200

        # Now uncheck "Enable Manyfold integration" via POST /api/config while keeping all credentials filled out
        probe_calls = 0
        r_cfg = client.post("/api/config", json={"manyfold_enabled": False})
        assert r_cfg.status_code == 200, r_cfg.text
        cfg_body = r_cfg.json()
        assert cfg_body["config"]["manyfold_enabled"] is False
        assert cfg_body["config"]["manyfold_configured"] is True
        assert cfg_body["config"]["manyfold_active"] is False
        assert cfg_body["manyfold"]["status"] == "disabled"
        assert probe_calls == 0

        # Persisted to app_config.json
        saved_json = json.loads((tmp_path / "app_config.json").read_text(encoding="utf-8"))
        assert saved_json["manyfold_enabled"] is False

        # HTML now renders Tab 3 and Send to Manyfold disabled with disabled reason
        html_dis = client.get("/").text
        tab_line_dis = next(line for line in html_dis.splitlines() if 'id="tab-btn-manyfold"' in line)
        send_line_dis = next(line for line in html_dis.splitlines() if 'id="btn-send-to-manyfold"' in line)
        assert "disabled" in tab_line_dis and "disabled in settings" in tab_line_dis.lower()
        assert "disabled" in send_line_dis

        # /api/status skips probing Manyfold
        st_dis = client.get("/api/status").json()
        assert st_dis["manyfold"]["status"] == "disabled"
        assert st_dis["manyfold"]["active"] is False
        assert probe_calls == 0

        # /api/manyfold/prepare and /api/manyfold/upload reject with HTTP 400
        r_prep_dis = client.post("/api/manyfold/prepare", json={"paths": [str(sample)], "use_ai": False})
        assert r_prep_dis.status_code == 400
        assert "disabled" in r_prep_dis.json()["detail"].lower()

        r_up_dis = client.post("/api/manyfold/upload", json={"title": "Widget", "file_paths": [str(sample)]})
        assert r_up_dis.status_code == 400
        assert "disabled" in r_up_dis.json()["detail"].lower()

        # Test Connection inside Settings modal still works while disabled
        r_test = client.post("/api/manyfold/test")
        assert r_test.status_code == 200
        assert r_test.json()["online"] is True
        assert probe_calls == 1

        # Re-checking the box re-enables everything
        r_re = client.post("/api/config", json={"manyfold_enabled": True})
        assert r_re.status_code == 200
        assert r_re.json()["config"]["manyfold_active"] is True
    finally:
        settings.restore_state(snap)
