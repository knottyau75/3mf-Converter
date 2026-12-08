"""Deterministic reproduction tests for Priority 1 audit findings (H8, H9, M14, M15, M16, M22)."""

from __future__ import annotations

import asyncio
import io
import json
import threading
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from cc2conv.config import settings
from cc2conv.jobs.store import JobStore
from cc2conv.manyfold.client import ManyfoldClient
from cc2conv.web.app import app


# ---------------------------------------------------------------------------
# H8: OAuth refresh race can send an old token to a new Manyfold origin
# ---------------------------------------------------------------------------
def test_h8_oauth_refresh_race_cross_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    snap = settings.snapshot_state()
    try:
        settings.manyfold_url = "http://old-origin.local:3214"
        settings.manyfold_client_id = "cid-1"
        settings.manyfold_client_secret = "sec-old"
        settings.manyfold_secret_origin = "http://old-origin.local:3214"

        client = ManyfoldClient()
        old_started = asyncio.Event()
        old_release = asyncio.Event()

        class FakeAsyncClient:
            def __init__(self, *args: Any, **kwargs: Any) -> None:
                pass

            async def __aenter__(self) -> FakeAsyncClient:
                return self

            async def __aexit__(self, *args: Any) -> None:
                return None

            async def post(self, url: str, **kwargs: Any) -> httpx.Response:
                req = httpx.Request("POST", url)
                if "old-origin.local" in url:
                    old_started.set()
                    await old_release.wait()
                    return httpx.Response(
                        200,
                        json={"access_token": "OLD-SERVER-TOKEN", "expires_in": 3600},
                        request=req,
                    )
                if "new-origin.local" in url:
                    return httpx.Response(
                        200,
                        json={"access_token": "NEW-SERVER-TOKEN", "expires_in": 3600},
                        request=req,
                    )
                raise AssertionError(f"Unexpected token URL: {url}")

        monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", FakeAsyncClient)

        async def scenario() -> tuple[str, str]:
            t1 = asyncio.create_task(client.get_token())
            await old_started.wait()

            # Admin changes Manyfold origin & credentials while old token request is in flight
            settings.manyfold_url = "http://new-origin.local:3214"
            settings.manyfold_client_secret = "sec-new"
            settings.manyfold_secret_origin = "http://new-origin.local:3214"
            client.reload_from_settings()

            old_release.set()
            try:
                tok1 = await t1
            except RuntimeError:
                tok1 = ""
            tok2 = await client.get_token()
            return tok1, tok2

        _, tok2 = asyncio.run(scenario())
        assert tok2 == "NEW-SERVER-TOKEN", f"Expected NEW-SERVER-TOKEN for new origin, got {tok2!r}"
    finally:
        settings.restore_state(snap)


# ---------------------------------------------------------------------------
# H9: Manyfold cleanup can delete live inputs and unselected files
# ---------------------------------------------------------------------------
def test_h9_cleanup_protects_running_job_and_unselected_obj(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_root = tmp_path / "uploads"
    uploads_root.mkdir()
    monkeypatch.setattr(settings, "uploads_converted_dir", uploads_root)

    store = JobStore(db_path=tmp_path / "jobs.sqlite3")

    # Part A: running job must not have its staged files or batch dir deleted
    batch_run = uploads_root / "2026-12-08" / "batch_run1"
    batch_run.mkdir(parents=True)
    run_src = batch_run / "live.3mf"
    run_out = batch_run / "live - CC2.3mf"
    run_src.write_bytes(b"src")
    run_out.write_bytes(b"out")

    store.create_job("running-job", "upload", str(run_src), total_items=1)
    store.remove_uploaded_files([str(run_out)])

    assert run_out.exists(), "H9: cleanup deleted output belonging to a running job"
    assert run_src.exists(), "H9: cleanup deleted source belonging to a running job"

    # Part B: cleaning one selected .obj must not delete an unselected .obj or README in the same batch
    batch_obj = uploads_root / "2026-12-08" / "batch_obj2"
    batch_obj.mkdir(parents=True)
    obj_a = batch_obj / "selected.obj"
    obj_b = batch_obj / "unselected.obj"
    readme = batch_obj / "README.md"
    obj_a.write_text("v 0 0 0\n", encoding="utf-8")
    obj_b.write_text("v 1 1 1\n", encoding="utf-8")
    readme.write_text("Notes\n", encoding="utf-8")

    jid = store.create_job("obj-job", "upload", str(obj_a), total_items=2)
    store.update_job_progress(
        jid,
        [
            {"source_file": str(obj_a), "output_file": str(obj_a), "status": "converted"},
            {"source_file": str(obj_b), "output_file": str(obj_b), "status": "converted"},
        ],
        done=True,
    )
    store.remove_uploaded_files([str(obj_a)])

    assert not obj_a.exists()
    assert obj_b.exists(), "H9: unselected .obj was recursively deleted"
    assert readme.exists(), "H9: companion README.md for unselected .obj was recursively deleted"


# ---------------------------------------------------------------------------
# M14: Worker resizing can strand a permanent running job
# ---------------------------------------------------------------------------
def test_m14_worker_resize_race_does_not_strand_running_job(tmp_path: Path) -> None:
    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    orig_executor = store._executor

    class InterleavedExecutor:
        """Simulates reconfigure_workers() shutting down the captured executor before submit()."""

        def submit(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
            store.reconfigure_workers(2)
            return orig_executor.submit(fn, *args, **kwargs)

        def shutdown(self, wait: bool = True) -> None:
            orig_executor.shutdown(wait=wait)

    store._executor = InterleavedExecutor()  # type: ignore[assignment]
    missing_target = tmp_path / "nonexistent.3mf"

    try:
        jid = store.submit_batch("raced-job", "upload", [missing_target])
    except RuntimeError:
        # If submit_batch didn't handle shutdown, any created job must not remain 'running'
        jobs = store.list_jobs()
        running = [j for j in jobs if j["status"] == "running"]
        assert not running, f"M14: stranded permanent running job(s): {running}"
        return

    # If submit_batch succeeded on the new executor, wait briefly for completion and check not stuck
    import time

    for _ in range(50):
        j = store.get_job(jid)
        if j and j["status"] != "running":
            break
        time.sleep(0.05)
    j = store.get_job(jid)
    assert j is not None and j["status"] != "running"


# ---------------------------------------------------------------------------
# M15: Concurrent configuration saves are not transaction-safe
# ---------------------------------------------------------------------------
def test_m15_concurrent_config_saves_preserve_both_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    snap = settings.snapshot_state()
    try:
        monkeypatch.setattr(settings, "data_dir", tmp_path)
        (tmp_path / "app_config.json").write_text("{}", encoding="utf-8")

        orig_read_text = Path.read_text
        barrier = threading.Barrier(2, timeout=2.0)

        def gated_read_text(self: Path, *args: Any, **kwargs: Any) -> str:
            res = orig_read_text(self, *args, **kwargs)
            if self == settings.runtime_config_path:
                try:
                    barrier.wait()
                except threading.BrokenBarrierError:
                    pass
            return res

        monkeypatch.setattr(Path, "read_text", gated_read_text)

        errors: list[Exception] = []

        def save_a() -> None:
            try:
                settings.save_runtime_config({"ollama_text_model": "model-alpha"})
            except Exception as exc:
                errors.append(exc)

        def save_b() -> None:
            try:
                settings.save_runtime_config({"ollama_vision_model": "model-beta"})
            except Exception as exc:
                errors.append(exc)

        t1 = threading.Thread(target=save_a)
        t2 = threading.Thread(target=save_b)
        t1.start()
        t2.start()
        t1.join(timeout=5)
        t2.join(timeout=5)

        assert not errors, f"Concurrent save raised: {errors}"
        saved = json.loads(settings.runtime_config_path.read_text(encoding="utf-8"))
        assert saved.get("ollama_text_model") == "model-alpha", f"Lost text model: {saved}"
        assert saved.get("ollama_vision_model") == "model-beta", f"Lost vision model: {saved}"
    finally:
        settings.restore_state(snap)


# ---------------------------------------------------------------------------
# M16: Download Batch can create duplicate, stale, or partial ZIPs
# ---------------------------------------------------------------------------
def test_m16_download_batch_rejects_running_stale_and_dedups_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    monkeypatch.setattr("cc2conv.web.app.job_store", store)
    client = TestClient(app)

    # Case 1: running job must not return a partial/empty 200 ZIP
    run_id = store.create_job("running", "upload", str(tmp_path / "a.3mf"), total_items=1)
    r_run = client.get(f"/api/jobs/{run_id}/download-all")
    assert r_run.status_code in (400, 409), f"M16: running job returned {r_run.status_code}"

    # Case 2 & 3: duplicate basenames and stale output on failed report
    d1 = tmp_path / "sub1"
    d2 = tmp_path / "sub2"
    d1.mkdir()
    d2.mkdir()
    f1 = d1 / "part - CC2.3mf"
    f2 = d2 / "part - CC2.3mf"
    stale = d2 / "failed_stale - CC2.3mf"
    f1.write_bytes(b"first-content")
    f2.write_bytes(b"second-content")
    stale.write_bytes(b"stale-content")

    done_id = store.create_job("done", "upload", str(f1), total_items=3)
    store.update_job_progress(
        done_id,
        [
            {"source_file": str(d1 / "part.3mf"), "output_file": str(f1), "status": "converted"},
            {"source_file": str(d2 / "part.3mf"), "output_file": str(f2), "status": "converted"},
            {"source_file": str(d2 / "bad.3mf"), "output_file": str(stale), "status": "failed"},
        ],
        done=True,
    )

    r_done = client.get(f"/api/jobs/{done_id}/download-all")
    assert r_done.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_done.content), "r") as zf:
        names = zf.namelist()
        assert len(names) == len(set(names)), f"M16: duplicate ZIP entries: {names}"
        assert not any("failed_stale" in n for n in names), f"M16: stale failed output included: {names}"
        contents = {zf.read(n) for n in names}
        assert contents == {b"first-content", b"second-content"}, f"M16: unexpected contents: {contents}"


# ---------------------------------------------------------------------------
# M22: Clear Completed deletes failed and interrupted jobs too
# ---------------------------------------------------------------------------
def test_m22_clear_completed_preserves_failed_and_interrupted(tmp_path: Path) -> None:
    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    j_comp = store.create_job("completed-job", "folder", str(tmp_path), total_items=1)
    store.update_job_progress(j_comp, [{"status": "converted"}], done=True)

    j_fail = store.create_job("failed-job", "folder", str(tmp_path), total_items=1)
    store._mark_job_failed(j_fail, [{"status": "failed", "error": "boom"}])

    j_int = store.create_job("interrupted-job", "folder", str(tmp_path), total_items=1)
    with store._connect() as conn:
        conn.execute("UPDATE jobs SET status = 'interrupted' WHERE job_id = ?", (j_int,))
        conn.commit()

    res = store.clear_completed_jobs()
    assert res["cleared"] == 1
    assert store.get_job(j_comp) is None
    assert store.get_job(j_fail) is not None, "M22: failed job was deleted by clear_completed_jobs"
    assert store.get_job(j_int) is not None, "M22: interrupted job was deleted by clear_completed_jobs"
