"""Deterministic reproduction tests for Priority 4 audit findings (M13, M17, M18, M19, M20, M21)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from cc2conv.config import settings
from cc2conv.jobs.store import JobStore
from cc2conv.manyfold.client import ManyfoldClient
from cc2conv.web.app import app


# M13: /api/convert/server ignores dry_run=true
def test_m13_convert_server_dry_run_does_not_submit_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "models"
    root.mkdir()
    (root / "part.3mf").write_bytes(b"PK\x03\x04dummy")
    monkeypatch.setattr(settings, "allowed_roots", [root])
    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    monkeypatch.setattr("cc2conv.web.app.job_store", store)

    client = TestClient(app)
    r = client.post("/api/convert/server", json={"path": str(root), "dry_run": True})
    assert r.status_code == 200
    data = r.json()
    assert data.get("dry_run") is True, f"M13: expected dry_run=True response, got {data}"
    assert "job_id" not in data, f"M13: dry_run=True submitted a job: {data}"
    assert store.list_jobs() == [], f"M13: dry_run=True created DB job(s): {store.list_jobs()}"


# M17: Unescaped Manyfold totalItems reaches innerHTML
def test_m17_manyfold_total_items_coerced_to_int_and_ui_safe(monkeypatch: pytest.MonkeyPatch) -> None:
    client = ManyfoldClient(base_url="http://mf.test", client_id="cid", client_secret="sec")
    client._token = "tok"
    import time

    client._token_expiry = time.time() + 3600

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(
                200,
                json={"totalItems": "<img src=x onerror=alert(1)>"},
                request=httpx.Request("GET", url),
            )

    monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", FakeAsyncClient)
    res = asyncio.run(client.check_connection())
    assert isinstance(res["total_models"], int), f"M17: total_models was not coerced to int: {res['total_models']!r}"

    html = (Path(__file__).resolve().parents[1] / "cc2conv" / "web" / "templates" / "index.html").read_text(encoding="utf-8")
    assert "d.manyfold.total_models} models" not in html, "M17: raw total_models still interpolated into innerHTML"


# M18: Post-create failure loses model_id and encourages duplicates
def test_m18_post_create_failure_preserves_model_id_and_distinguishes_5xx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f1 = tmp_path / "part.3mf"
    f1.write_bytes(b"3mf-bytes")

    mf = ManyfoldClient(base_url="http://mf.test", client_id="cid", client_secret="sec")
    mf._token = "tok"
    import time

    mf._token_expiry = time.time() + 3600

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            return httpx.Response(200, json={"member": [], "totalItems": 0}, request=httpx.Request("GET", url))

        async def post(self, url: str, **kwargs: Any) -> httpx.Response:
            req = httpx.Request("POST", url)
            if url.endswith("/upload"):
                return httpx.Response(201, headers={"Location": "/upload/u1"}, request=req)
            if url.endswith("/models"):
                return httpx.Response(201, headers={"Location": "/models/m42"}, request=req)
            return httpx.Response(404, request=req)

        async def patch(self, url: str, **kwargs: Any) -> httpx.Response:
            req = httpx.Request("PATCH", url)
            if "/upload/" in url:
                return httpx.Response(204, headers={"Upload-Offset": str(f1.stat().st_size)}, request=req)
            if url.endswith("/models/m42"):
                return httpx.Response(500, text="Upstream DB error", request=req)
            return httpx.Response(404, request=req)

    monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", FakeAsyncClient)
    monkeypatch.setattr("cc2conv.web.app.mf_client", mf)
    monkeypatch.setattr(settings, "allowed_roots", [tmp_path])

    client = TestClient(app)
    r = client.post("/api/manyfold/upload", json={"title": "Test", "file_paths": [str(f1)]})
    assert r.status_code in (207, 502), f"M18: expected 207/502 with model_id on upstream 500, got {r.status_code}: {r.text}"
    body = r.json()
    detail = body.get("detail") if isinstance(body.get("detail"), dict) else body
    assert detail.get("model_id") == "m42", f"M18: created model_id='m42' lost on post-create failure: {body}"


# M19: Collection updates are ignored for existing models
def test_m19_existing_model_patch_includes_collection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    mf = ManyfoldClient(base_url="http://mf.test", client_id="cid", client_secret="sec")
    mf._token = "tok"
    import time

    mf._token_expiry = time.time() + 3600
    patch_bodies: list[dict[str, Any]] = []

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def get(self, url: str, **kwargs: Any) -> httpx.Response:
            req = httpx.Request("GET", url)
            if "/collections" in url:
                return httpx.Response(
                    200,
                    json={"member": [{"@id": "/collections/sci-fi", "name": "Sci-Fi"}], "totalItems": 1},
                    request=req,
                )
            return httpx.Response(200, json={"member": [], "totalItems": 0}, request=req)

        async def patch(self, url: str, json: dict[str, Any] | None = None, **kwargs: Any) -> httpx.Response:
            if url.endswith("/models/m42") and json is not None:
                patch_bodies.append(json)
                return httpx.Response(200, json={}, request=httpx.Request("PATCH", url))
            return httpx.Response(404, request=httpx.Request("PATCH", url))

    monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", FakeAsyncClient)
    asyncio.run(
        mf.sync_package_to_manyfold(
            title="Existing",
            file_paths=[],
            existing_model_id="m42",
            collection_name="Sci-Fi",
        )
    )
    assert patch_bodies, "Expected PATCH /models/m42 call"
    assert patch_bodies[0].get("isPartOf") == [{"@id": "/collections/sci-fi", "@type": "Collection"}], (
        f"M19: isPartOf missing from existing-model PATCH: {patch_bodies[0]}"
    )


# M20: Blank public URL stays distinct from effective URL
def test_m20_blank_public_url_not_pinned_to_old_internal_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = settings.snapshot_state()
    try:
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        settings.manyfold_url = "http://old-mf.local:3214"
        settings.manyfold_public_url = ""
        client = TestClient(app)

        cfg1 = client.get("/api/config").json()["config"]
        assert cfg1["manyfold_public_url"] == ""
        assert cfg1["effective_manyfold_public_url"] == "http://old-mf.local:3214"

        settings.save_runtime_config({"manyfold_url": "http://new-mf.local:3214", "manyfold_public_url": ""})
        cfg2 = client.get("/api/config").json()["config"]
        assert cfg2["manyfold_public_url"] == ""
        assert cfg2["effective_manyfold_public_url"] == "http://new-mf.local:3214"
    finally:
        settings.restore_state(snap)


# M21: Potentially expired tokens are reused through Tus/REST without 401 refresh+retry
def test_m21_expired_token_refreshed_and_retried_on_401(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f1 = tmp_path / "part.3mf"
    f1.write_bytes(b"3mf-bytes")

    mf = ManyfoldClient(base_url="http://mf.test", client_id="cid", client_secret="sec")
    mf._token = "STALE-TOKEN"
    import time

    mf._token_expiry = time.time() + 3600

    class FakeAsyncClient:
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> FakeAsyncClient:
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def post(self, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> httpx.Response:
            req = httpx.Request("POST", url)
            if url.endswith("/oauth/token"):
                return httpx.Response(200, json={"access_token": "FRESH-TOKEN", "expires_in": 3600}, request=req)
            auth = (headers or {}).get("Authorization", "")
            if auth == "Bearer STALE-TOKEN":
                return httpx.Response(401, text="Token expired", request=req)
            if url.endswith("/upload") and auth == "Bearer FRESH-TOKEN":
                return httpx.Response(201, headers={"Location": "/upload/u1"}, request=req)
            return httpx.Response(404, request=req)

        async def patch(self, url: str, headers: dict[str, str] | None = None, **kwargs: Any) -> httpx.Response:
            req = httpx.Request("PATCH", url)
            if (headers or {}).get("Authorization") == "Bearer FRESH-TOKEN":
                return httpx.Response(204, headers={"Upload-Offset": str(f1.stat().st_size)}, request=req)
            return httpx.Response(401, request=req)

    monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", FakeAsyncClient)
    res = asyncio.run(mf.tus_upload_file(f1))
    assert res["id"] == "u1"
