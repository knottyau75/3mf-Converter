"""Regression tests for security, Windows path handling, XML validity, WAL tags, atomic config, and CLI."""

import asyncio
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
import zipfile

from fastapi.testclient import TestClient
from lxml import etree
import pytest

import cc2conv.metadata.ai as ai
from cc2conv.config import _parse_roots, settings, validate_outbound_url
from cc2conv.jobs.store import JobStore
from cc2conv.manyfold.client import ManyfoldClient
from cc2conv.web.app import app, mf_client, sanitize_upload_relative_path
from cc2conv.writer.elegoo3mf import _rewrite_submodel_object_ids
from cc2conv.writer.structure_check import validate_elegoo_3mf


def test_manyfold_secret_not_exfiltrated_on_url_change(tmp_path: Path, monkeypatch):
    """Changing manyfold_url without re-entering secret must clear secret and NOT probe the new host."""
    received: list[dict] = []

    class _TrapHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8", errors="ignore")
            received.append({"method": "POST", "path": self.path, "body": body})
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            received.append({"method": "GET", "path": self.path, "body": ""})
            self.send_response(200)
            self.end_headers()

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), _TrapHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    snap = settings.snapshot_state()
    try:
        monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
        monkeypatch.delenv("CC2_ADMIN_TOKEN", raising=False)
        settings.manyfold_url = "http://127.0.0.1:19991"
        settings.manyfold_client_id = "uid-orig"
        settings.manyfold_client_secret = "TOP-SECRET-VALUE"
        settings.manyfold_secret_origin = "http://127.0.0.1:19991"
        mf_client.reload_from_settings()

        client = TestClient(app)
        resp = client.post(
            "/api/config",
            json={"manyfold_url": f"http://127.0.0.1:{port}"},
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()
        assert data["manyfold_credentials_required"] is True
        assert data["manyfold"]["credentials_required"] is True
        assert data["config"]["has_manyfold_secret"] is False
        assert received == [], f"Mock server must NOT receive any request: {received}"
    finally:
        server.shutdown()
        server.server_close()
        settings.restore_state(snap)
        mf_client.reload_from_settings()


def test_outbound_url_validation_and_allowlist(monkeypatch):
    monkeypatch.delenv("CC2_ALLOWED_OUTBOUND_HOSTS", raising=False)
    assert validate_outbound_url("http://127.0.0.1:3214/", "manyfold_url") == "http://127.0.0.1:3214"
    assert validate_outbound_url("http://host.docker.internal:11434", "ollama_url") == "http://host.docker.internal:11434"
    assert validate_outbound_url("http://nas.local:8080", "openwebui_url") == "http://nas.local:8080"

    with pytest.raises(ValueError):
        validate_outbound_url("http://user:pass@127.0.0.1:3214", "manyfold_url")
    with pytest.raises(ValueError):
        validate_outbound_url("http://127.0.0.1:3214/#frag", "manyfold_url")
    with pytest.raises(ValueError):
        validate_outbound_url("ftp://127.0.0.1:3214", "manyfold_url")
    with pytest.raises(ValueError):
        validate_outbound_url("https://attacker.example.com", "manyfold_url")

    monkeypatch.setenv("CC2_ALLOWED_OUTBOUND_HOSTS", "manyfold, manyfold.example.com")
    assert validate_outbound_url("http://manyfold:3214", "manyfold_url") == "http://manyfold:3214"
    assert validate_outbound_url("https://manyfold.example.com", "manyfold_url") == "https://manyfold.example.com"


def test_admin_token_enforced_when_configured(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("CC2_ADMIN_TOKEN", "strong-admin-token-42")
    monkeypatch.setattr(settings, "allowed_roots", [tmp_path])

    client = TestClient(app)
    # Health & UI HTML stay accessible
    assert client.get("/healthz").status_code == 200
    assert client.get("/").status_code == 200

    # Unauthenticated API endpoints are rejected
    assert client.get("/api/config").status_code == 401
    assert client.post("/api/config", json={"workers": 2}).status_code == 401
    assert client.get("/api/fs/list").status_code == 401
    assert client.delete("/api/jobs").status_code == 401

    # Header auth succeeds
    assert client.get("/api/config", headers={"X-Admin-Token": "strong-admin-token-42"}).status_code == 200
    assert client.get("/api/config", headers={"Authorization": "Bearer strong-admin-token-42"}).status_code == 200

    # Session cookie login succeeds and authenticates subsequent calls
    assert client.post("/api/auth/session", json={"token": "wrong"}).status_code == 401
    r_login = client.post("/api/auth/session", json={"token": "strong-admin-token-42"})
    assert r_login.status_code == 200
    assert client.get("/api/config").status_code == 200


def test_openwebui_token_non_replay_and_explicit_clear(tmp_path: Path, monkeypatch):
    snap = settings.snapshot_state()
    try:
        monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
        monkeypatch.setattr(settings, "openwebui_url", "http://127.0.0.1:8080")
        monkeypatch.setattr(settings, "ollama_url", "http://127.0.0.1:11434")
        monkeypatch.setattr(settings, "openwebui_api_key", "ENV-SECRET-TOKEN")
        ai._invalidate_ai_status_cache()

        # 1. Env token works for env origin
        cfg = ai._get_ai_runtime_config()
        assert ai._openwebui_headers(cfg) == {"Authorization": "Bearer ENV-SECRET-TOKEN"}

        # 2. Changing OpenWebUI URL drops env token and persists explicit cleared state
        ai.save_ai_runtime_config({"openwebui_url": "http://127.0.0.1:8081"})
        reloaded = ai._get_ai_runtime_config()
        assert reloaded["api_key"] == ""
        assert ai._openwebui_headers(reloaded) == {}

        # 3. Setting a key for new URL binds ONLY to new URL
        ai.save_ai_runtime_config({"api_key": "NEW-HOST-TOKEN"})
        reloaded2 = ai._get_ai_runtime_config()
        assert ai._openwebui_headers(reloaded2) == {"Authorization": "Bearer NEW-HOST-TOKEN"}
        assert ai._openwebui_headers({**reloaded2, "openwebui_url": "http://127.0.0.1:8080"}) == {}

        # 4. Changing URL again clears saved token and stays cleared on reload
        ai.save_ai_runtime_config({"openwebui_url": "http://127.0.0.1:8082"})
        assert ai._openwebui_headers(ai._get_ai_runtime_config()) == {}

        # 5. Explicitly clearing key stays cleared after reload
        ai.save_ai_runtime_config({"api_key": "TEMP-TOKEN"})
        assert ai._openwebui_headers(ai._get_ai_runtime_config()) == {"Authorization": "Bearer TEMP-TOKEN"}
        ai.save_ai_runtime_config({"api_key": ""})
        assert ai._openwebui_headers(ai._get_ai_runtime_config()) == {}

        # 6. app_config.json never stores openwebui_api_key
        monkeypatch.delenv("CC2_ADMIN_TOKEN", raising=False)
        client = TestClient(app)
        r = client.post(
            "/api/config",
            json={"openwebui_url": "http://127.0.0.1:8082", "openwebui_api_key": "API-KEY-SINGLE-STORE"},
        )
        assert r.status_code == 200
        app_cfg_text = (tmp_path / "data" / "app_config.json").read_text(encoding="utf-8")
        assert "openwebui_api_key" not in app_cfg_text
        assert "API-KEY-SINGLE-STORE" not in app_cfg_text
    finally:
        settings.restore_state(snap)
        ai._invalidate_ai_status_cache()


@pytest.mark.parametrize(
    "bad_rel",
    [
        r"\\server\share\evil.3mf",
        r"C:\evil.3mf",
        r"..\evil.3mf",
        "/etc/evil.3mf",
        r"sub\..\..\evil.3mf",
        "nested/../escape/evil.3mf",
    ],
)
def test_upload_rejects_unc_absolute_and_traversal_paths(tmp_path: Path, monkeypatch, bad_rel: str):
    base = tmp_path / "stage"
    base.mkdir()
    with pytest.raises(ValueError):
        sanitize_upload_relative_path(bad_rel, base, "fallback.3mf")

    monkeypatch.delenv("CC2_ADMIN_TOKEN", raising=False)
    monkeypatch.setattr(settings, "uploads_converted_dir", tmp_path / "uploads")
    client = TestClient(app)
    resp = client.post(
        "/api/convert/upload",
        data={"relative_paths": json.dumps([bad_rel])},
        files=[("files", ("model.stl", b"solid s\nendsolid s\n", "application/octet-stream"))],
    )
    assert resp.status_code == 400


def test_upload_accepts_valid_nested_relative_path(tmp_path: Path):
    base = tmp_path / "stage"
    base.mkdir()
    dest = sanitize_upload_relative_path("folder/sub/model.3mf", base, "fallback.3mf")
    assert dest.is_relative_to(base.resolve())
    assert dest.name == "model.3mf"
    assert dest.parent.name == "sub"


def test_windows_and_posix_allowed_roots_parsing():
    assert _parse_roots(r"C:\models", platform_is_windows=True) == [Path(r"C:\models")]
    assert _parse_roots(r"C:\models;D:\other", platform_is_windows=True) == [Path(r"C:\models"), Path(r"D:\other")]
    assert _parse_roots(r"C:\models;", platform_is_windows=True) == [Path(r"C:\models")]
    assert _parse_roots(r"C:\Users\demo\3mf converter", platform_is_windows=True) == [
        Path(r"C:\Users\demo\3mf converter")
    ]
    assert _parse_roots("/data/models:/libraries:", platform_is_windows=False) == [
        Path("/data/models"),
        Path("/libraries"),
    ]


def test_submodel_p_namespace_declared_and_validator_parses_submodel_xml(tmp_path: Path):
    core_only_xml = (
        b'<?xml version="1.0" encoding="UTF-8"?>\n'
        b'<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        b" <resources>\n"
        b'  <object id="7" type="model"><mesh><vertices>'
        b'<vertex x="0" y="0" z="0"/><vertex x="1" y="0" z="0"/><vertex x="0" y="1" z="0"/>'
        b"</vertices><triangles><triangle v1=\"0\" v2=\"1\" v3=\"2\"/></triangles></mesh></object>\n"
        b" </resources>\n"
        b"</model>\n"
    )
    rewritten = _rewrite_submodel_object_ids(core_only_xml, {7: 1})
    # Must parse cleanly with lxml (no undeclared prefix p)
    root = etree.fromstring(rewritten, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    assert root.nsmap.get("p") == "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
    assert "p" in (root.get("requiredextensions") or "").split()

    # Validator must catch an archive whose submodel has undeclared p:UUID
    bad_3mf = tmp_path / "broken_ns.3mf"
    with zipfile.ZipFile(bad_3mf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr(
            "_rels/.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"/>',
        )
        z.writestr(
            "3D/_rels/3dmodel.model.rels",
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Target="/3D/Objects/object_1.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
            "</Relationships>",
        )
        z.writestr(
            "3D/3dmodel.model",
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
            'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06">'
            '<resources><object id="2" type="model"><components>'
            '<component p:path="/3D/Objects/object_1.model" objectid="1"/>'
            "</components></object></resources></model>",
        )
        z.writestr(
            "3D/Objects/object_1.model",
            '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
            '<resources><object id="1" p:UUID="abc" type="model"/></resources></model>',
        )
        z.writestr("Metadata/model_settings.config", "<config/>")
        z.writestr("Metadata/slice_info.config", "<config/>")
        z.writestr("Metadata/plate_1.png", b"\x89PNG\r\n\x1a\n")
        z.writestr("Metadata/cc2_conversion_report.json", "{}")
        z.writestr(
            "Metadata/project_settings.config",
            json.dumps(
                {
                    "printer_model": "Elegoo Centauri Carbon 2",
                    "filament_colour": ["#FFFFFF"],
                    "filament_settings_id": ["Elegoo PLA Basic @ECC2"],
                    "filament_type": ["PLA"],
                    "filament_max_volumetric_speed": ["20"],
                    "filament_vendor": ["Elegoo"],
                }
            ),
        )
    errs = validate_elegoo_3mf(bad_3mf)
    assert any("Invalid XML in 3D/Objects/object_1.model" in e for e in errs)


def test_job_store_reconfigure_workers_preserves_running_jobs(tmp_path: Path):
    js = JobStore(db_path=tmp_path / "jobs.sqlite3")
    js.reconfigure_workers(2)
    assert js._max_workers == 2

    started = threading.Event()
    release = threading.Event()
    results: list[str] = []

    def _slow():
        started.set()
        release.wait(timeout=5.0)
        results.append("old_done")

    fut_old = js._executor.submit(_slow)
    assert started.wait(timeout=2.0)

    js.reconfigure_workers(5)
    assert js._max_workers == 5

    fut_new = js._executor.submit(lambda: results.append("new_done"))
    fut_new.result(timeout=5.0)
    release.set()
    fut_old.result(timeout=5.0)

    assert "old_done" in results and "new_done" in results


def test_manyfold_wal_mode_tag_lookup(tmp_path: Path, monkeypatch):
    db_file = tmp_path / "manyfold.sqlite3"
    writer = sqlite3.connect(db_file)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("CREATE TABLE tags (id INTEGER PRIMARY KEY, name TEXT, taggings_count INTEGER)")
    writer.execute("INSERT INTO tags (name, taggings_count) VALUES ('articulated', 12), ('planter', 5)")
    writer.commit()
    # Keep writer open (WAL file active and uncheckpointed)
    try:
        monkeypatch.setattr(settings, "manyfold_db_path", db_file)
        mfc = ManyfoldClient(base_url="http://127.0.0.1:3214")
        tags = mfc._list_tags_blocking()
        assert [t["name"] for t in tags] == ["articulated", "planter"]
        filtered = mfc._list_tags_blocking("plant")
        assert [t["name"] for t in filtered] == ["planter"]
    finally:
        writer.close()


def test_upload_model_package_uses_effective_public_url_when_blank(tmp_path: Path, monkeypatch):
    snap = settings.snapshot_state()
    try:
        settings.manyfold_url = "http://127.0.0.1:3214"
        settings.manyfold_public_url = ""
        stl = tmp_path / "cube.stl"
        stl.write_bytes(b"solid c\nendsolid c\n")

        class _FakeResp:
            def __init__(self, status_code=200, data=None, headers=None):
                self.status_code = status_code
                self._data = data or {}
                self.headers = headers or {}
                self.text = json.dumps(self._data)

            def raise_for_status(self):
                if self.status_code >= 400:
                    raise RuntimeError(self.text)

            def json(self):
                return self._data

        class _FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def post(self, url, **kwargs):
                if url.endswith("/models"):
                    return _FakeResp(201, {"@id": "/models/abc123"})
                return _FakeResp(200, {})

            async def patch(self, url, **kwargs):
                return _FakeResp(200, {})

        mfc = ManyfoldClient(base_url="http://127.0.0.1:3214", client_id="cid", client_secret="csec")

        async def _fake_token():
            return "tok"

        async def _fake_tus(fp, filename=None):
            return {"id": "up1", "name": Path(fp).name, "type": "model/stl", "size": 16}

        monkeypatch.setattr(mfc, "get_token", _fake_token)
        monkeypatch.setattr(mfc, "tus_upload_file", _fake_tus)
        monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", lambda **kw: _FakeClient())

        res = asyncio.run(mfc.sync_package_to_manyfold(title="Cube", file_paths=[stl]))
        assert res["model_url"] == "http://127.0.0.1:3214/models/abc123"
    finally:
        settings.restore_state(snap)


def test_api_config_is_atomic_on_validation_error(tmp_path: Path, monkeypatch):
    snap = settings.snapshot_state()
    try:
        monkeypatch.delenv("CC2_ADMIN_TOKEN", raising=False)
        monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
        settings.workers = 4
        settings.manyfold_url = "http://127.0.0.1:3214"
        settings.openwebui_url = "http://127.0.0.1:8080"

        client = TestClient(app)
        # 1. Invalid AI URL with valid workers -> 400 and NO files/settings changed
        r_bad_ai = client.post(
            "/api/config",
            json={"workers": 8, "openwebui_url": "https://evil.example.com"},
        )
        assert r_bad_ai.status_code == 400
        assert settings.workers == 4
        assert not (tmp_path / "data" / "app_config.json").exists()
        assert not (tmp_path / "data" / "ai_config.json").exists()

        # 2. Invalid workers with valid URL -> 400 and NO partial save
        r_bad_w = client.post(
            "/api/config",
            json={"workers": 99, "manyfold_url": "http://127.0.0.1:3299"},
        )
        assert r_bad_w.status_code == 400
        assert settings.manyfold_url == "http://127.0.0.1:3214"
        assert not (tmp_path / "data" / "app_config.json").exists()

        # 3. Valid request persists all fields
        r_ok = client.post(
            "/api/config",
            json={"workers": 6, "ollama_url": "http://127.0.0.1:11434"},
        )
        assert r_ok.status_code == 200
        assert settings.workers == 6
        assert (tmp_path / "data" / "app_config.json").exists()
    finally:
        settings.restore_state(snap)
        mf_client.reload_from_settings()


def test_cli_help_and_dry_run_smoke(tmp_path: Path):
    r_help = subprocess.run(
        [sys.executable, "-m", "cc2conv.cli", "convert", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_help.returncode == 0
    assert "--no-recursive" in r_help.stdout
    assert "--dry-run" in r_help.stdout

    sample_stl = tmp_path / "part.stl"
    sample_stl.write_bytes(b"solid p\nendsolid p\n")
    r_dry = subprocess.run(
        [sys.executable, "-m", "cc2conv.cli", "convert", str(tmp_path), "--dry-run", "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert r_dry.returncode == 0, r_dry.stderr
    parsed = json.loads(r_dry.stdout)
    assert len(parsed) == 1
    assert parsed[0]["name"] == "part.stl"
