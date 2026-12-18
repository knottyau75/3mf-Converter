"""Integration tests for PrintHopper API contract, structured warning codes, downloads, and upload TTL pruning."""

from __future__ import annotations

import io
import json
import os
from pathlib import Path
import time
import zipfile

from fastapi.testclient import TestClient
import pytest

from cc2conv.config import settings
from cc2conv.ingest.discover import convert_single_3mf
from cc2conv.jobs.store import JobStore
from cc2conv.mapping.filament import parse_material_and_subtype_detailed
from cc2conv.model.project import ConversionReport, FilamentSlot, ProjectIR
from cc2conv.model.warnings import WARNING_CATALOG, WARNING_CODES_VERSION
from cc2conv.safety.validator import validate_and_clamp
from cc2conv.web.app import app

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"


def _make_3mf(path: Path, files: dict[str, bytes | str]) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Target="/3D/3dmodel.model" Id="rel0" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
            "</Relationships>",
        )
        for name, data in files.items():
            zf.writestr(name, data.encode("utf-8") if isinstance(data, str) else data)
    return path


def _box_obj(oid: int, sx: float = 20.0, sy: float = 20.0, sz: float = 20.0) -> str:
    return (
        f'<object id="{oid}" type="model"><mesh><vertices>'
        f'<vertex x="0" y="0" z="0"/><vertex x="{sx}" y="0" z="0"/>'
        f'<vertex x="0" y="{sy}" z="0"/><vertex x="0" y="0" z="{sz}"/>'
        "</vertices><triangles>"
        '<triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/>'
        "</triangles></mesh></object>"
    )


def test_healthz_capabilities_and_warning_codes_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CC2_ADMIN_TOKEN", raising=False)
    client = TestClient(app)

    r_open = client.get("/healthz")
    assert r_open.status_code == 200
    body_open = r_open.json()
    assert body_open["status"] == "ok"
    assert body_open["auth_required"] is False
    assert body_open["warning_codes_version"] == WARNING_CODES_VERSION
    for cap in (
        "warning_codes",
        "warning_codes_catalog",
        "download_include_skipped",
        "report_direct_download",
        "upload_retention_ttl",
    ):
        assert cap in body_open["capabilities"]

    monkeypatch.setenv("CC2_ADMIN_TOKEN", "printhopper-secret-token")
    r_locked = client.get("/healthz")
    assert r_locked.status_code == 200
    assert r_locked.json()["auth_required"] is True

    # Catalog endpoint requires auth when CC2_ADMIN_TOKEN is active
    assert client.get("/api/warning-codes").status_code == 401
    r_cat = client.get("/api/warning-codes", headers={"X-Admin-Token": "printhopper-secret-token"})
    assert r_cat.status_code == 200
    cat = r_cat.json()
    assert cat["version"] == WARNING_CODES_VERSION
    assert set(cat["severities"].keys()) == {"info", "hold"}
    assert set(cat["codes"].keys()) == set(WARNING_CATALOG.keys())


def test_all_ten_warning_codes_and_legacy_compatibility(tmp_path: Path) -> None:
    # 1 & 2 & 6 & 7 & 8 & 9: Clamped setting, 0.6mm nozzle rescale, >4 actively used filaments, unknown material, support, and TPU
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{''.join(_box_obj(i) for i in range(1, 6))}</resources>"
        "<build>"
        + "".join(f'<item objectid="{i}" transform="1 0 0 0 1 0 0 0 1 {30 + (i - 1) * 35} 128 0"/>' for i in range(1, 6))
        + "</build></model>"
    )
    ms_xml = (
        '<?xml version="1.0" encoding="UTF-8"?><config>'
        + "".join(f'<object id="{i}"><metadata key="extruder" value="{i}"/></object>' for i in range(1, 6))
        + "</config>"
    )
    proj_cfg = {
        "printer_model": "Bambu Lab X1 Carbon",
        "nozzle_diameter": ["0.6"],
        "layer_height": "0.36",
        "line_width": "1.20",  # clamped to CC2 max line width -> triggers SETTINGS_CLAMPED
        "filament_type": ["PLA", "PVA", "PP", "TPU", "PLA"],
        "filament_settings_id": [
            "Generic PLA",
            "Bambu Support PVA",
            "Generic PP",
            "Bambu TPU for AMS",
            "Generic PLA #5",
        ],
        "filament_colour": ["#FF0000", "#FFFFFF", "#00FF00", "#0000FF", "#FFFF00"],
    }
    src = _make_3mf(
        tmp_path / "kitchen_sink.3mf",
        {
            "3D/3dmodel.model": root_xml,
            "Metadata/model_settings.config": ms_xml,
            "Metadata/project_settings.config": json.dumps(proj_cfg),
        },
    )
    rep = convert_single_3mf(src, out_path=tmp_path / "kitchen_sink - CC2.3mf", force=True)
    assert rep.status == "converted"
    d = rep.to_dict()

    # Legacy `warnings` stays plain strings and does NOT get a synthetic clamped string
    assert all(isinstance(w, str) for w in d["warnings"])
    assert not any("Clamped " in w for w in d["warnings"])

    codes = set(d["warning_codes"])
    expected_subset = {
        "SETTINGS_CLAMPED",
        "NOZZLE_LAYER_HEIGHT_RESCALED",
        "FILAMENT_COUNT_EXCEEDS_CANVAS",
        "SUPPORT_MATERIAL_MAPPED_TO_PLA",
        "UNKNOWN_MATERIAL_MAPPED_TO_PLA",
        "TPU_BYPASS_CANVAS",
    }
    assert expected_subset.issubset(codes), f"Missing expected codes: {expected_subset - codes}"

    by_code = {item["code"]: item for item in d["warning_details"]}
    assert by_code["SETTINGS_CLAMPED"]["severity"] == "info"
    assert "line_width" in by_code["SETTINGS_CLAMPED"]["context"]["keys"]
    assert by_code["SETTINGS_CLAMPED"]["context"]["count"] >= 1
    assert by_code["NOZZLE_LAYER_HEIGHT_RESCALED"]["severity"] == "info"
    assert by_code["FILAMENT_COUNT_EXCEEDS_CANVAS"]["severity"] == "hold"
    assert by_code["SUPPORT_MATERIAL_MAPPED_TO_PLA"]["severity"] == "hold"
    assert by_code["UNKNOWN_MATERIAL_MAPPED_TO_PLA"]["severity"] == "hold"
    assert by_code["TPU_BYPASS_CANVAS"]["severity"] == "hold"

    # Soft TPU (85A) and standard TPU (95A) also emit TPU_BYPASS_CANVAS with severity "hold"
    for raw_tpu in ("Bambu TPU 85A", "Generic TPU 95A", "Elegoo TPU 72D"):
        _, _, tpu_warns = parse_material_and_subtype_detailed("TPU", raw_tpu, "")
        assert len(tpu_warns) == 1
        assert tpu_warns[0].code == "TPU_BYPASS_CANVAS"
        assert tpu_warns[0].severity == "hold"

    # 3a: OBJECTS_REPACKED (single-plate out-of-bounds without overlap)
    oob_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1, 30, 30, 20)}{_box_obj(2, 30, 30, 20)}</resources>"
        "<build>"
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 10 10 0"/>'
        '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 310 310 0"/>'
        "</build></model>"
    )
    src_oob = _make_3mf(tmp_path / "oob_single.3mf", {"3D/3dmodel.model": oob_xml})
    rep_oob = convert_single_3mf(src_oob, out_path=tmp_path / "oob_single - CC2.3mf", force=True).to_dict()
    assert "OBJECTS_REPACKED" in rep_oob["warning_codes"]
    oob_detail = next(w for w in rep_oob["warning_details"] if w["code"] == "OBJECTS_REPACKED")
    assert oob_detail["severity"] == "info"
    assert oob_detail["context"]["reason"] == "out_of_bounds"

    # 3b: OBJECTS_REPACKED (overlap)
    ov_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}{_box_obj(2)}</resources>"
        "<build>"
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/>'
        '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 0"/>'
        "</build></model>"
    )
    src_ov = _make_3mf(tmp_path / "ov.3mf", {"3D/3dmodel.model": ov_xml})
    rep_ov = convert_single_3mf(src_ov, out_path=tmp_path / "ov - CC2.3mf", force=True).to_dict()
    assert "OBJECTS_REPACKED" in rep_ov["warning_codes"]

    # 4 & 10: PLATES_OVERFLOW_REPACKED (info) + OBJECT_EXCEEDS_BUILD_VOLUME (hold)
    spill_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1, 180, 180, 20)}{_box_obj(2, 300, 40, 20)}</resources>"
        "<build>"
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 10 10 0"/>'
        '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 200 10 0"/>'
        "</build></model>"
    )
    src_spill = _make_3mf(tmp_path / "spill.3mf", {"3D/3dmodel.model": spill_xml})
    rep_spill = convert_single_3mf(src_spill, out_path=tmp_path / "spill - CC2.3mf", force=True).to_dict()
    assert "PLATES_OVERFLOW_REPACKED" in rep_spill["warning_codes"]
    assert "OBJECT_EXCEEDS_BUILD_VOLUME" in rep_spill["warning_codes"]
    spill_by_code = {w["code"]: w for w in rep_spill["warning_details"]}
    assert spill_by_code["PLATES_OVERFLOW_REPACKED"]["severity"] == "info"
    assert spill_by_code["OBJECT_EXCEEDS_BUILD_VOLUME"]["severity"] == "hold"

    # 5: MALFORMED_SETTING_IGNORED (info)
    ir = ProjectIR()
    ir.filaments = [FilamentSlot(index=1, material="PLA")]
    proc = {"layer_height": "0.2", "initial_layer_print_height": "0.2", "line_width": "bad%"}
    validate_and_clamp(ir, proc, [{"filament_max_volumetric_speed": "18"}], set())
    d_mal = ir.report.to_dict()
    assert "MALFORMED_SETTING_IGNORED" in d_mal["warning_codes"]
    assert d_mal["warning_details"][0]["severity"] == "info"

    # Fallback: manual append to report.warnings is wrapped as UNCLASSIFIED_WARNING ("hold")
    manual_rep = ConversionReport()
    manual_rep.warnings.append("Unexpected raw warning sentence")
    d_manual = manual_rep.to_dict()
    assert d_manual["warning_codes"] == ["UNCLASSIFIED_WARNING"]
    assert d_manual["warning_details"][0]["severity"] == "hold"


def test_download_all_include_skipped_and_direct_report_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CC2_ADMIN_TOKEN", raising=False)
    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    monkeypatch.setattr("cc2conv.web.app.job_store", store)
    client = TestClient(app)

    conv_file = tmp_path / "part - CC2.3mf"
    skip_file = tmp_path / "passthrough.stl"
    stale_fail = tmp_path / "stale_failed - CC2.3mf"
    out_zip = tmp_path / "bundle - CC2.zip"
    conv_file.write_bytes(b"converted-3mf-bytes")
    skip_file.write_bytes(b"skipped-stl-bytes")
    stale_fail.write_bytes(b"stale-failed-bytes")
    with zipfile.ZipFile(out_zip, "w") as zf:
        zf.writestr("nested/inner - CC2.3mf", b"inner-3mf-member-bytes")

    # Skipped-only job: 404 by default, 200 with ?include_skipped=true
    skip_job = store.create_job("skip-only", "upload", str(skip_file), total_items=1)
    store.update_job_progress(
        skip_job,
        [{"source_file": str(skip_file), "output_file": str(skip_file), "status": "skipped"}],
        done=True,
    )
    assert client.get(f"/api/jobs/{skip_job}/download-all").status_code == 404
    r_skip_inc = client.get(f"/api/jobs/{skip_job}/download-all?include_skipped=true")
    assert r_skip_inc.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_skip_inc.content), "r") as zf:
        assert zf.namelist() == ["passthrough.stl"]
        assert zf.read("passthrough.stl") == b"skipped-stl-bytes"

    # Mixed job (converted + skipped + failed + archive member)
    mix_job = store.create_job("mixed", "upload", str(conv_file), total_items=4)
    store.update_job_progress(
        mix_job,
        [
            {"source_file": str(tmp_path / "part.3mf"), "output_file": str(conv_file), "status": "converted"},
            {"source_file": str(skip_file), "output_file": str(skip_file), "status": "skipped"},
            {"source_file": str(tmp_path / "bad.3mf"), "output_file": str(stale_fail), "status": "failed"},
            {
                "source_file": f"{tmp_path / 'bundle.zip'}::nested/inner.3mf",
                "output_file": f"{out_zip}::nested/inner - CC2.3mf",
                "status": "converted",
            },
        ],
        done=True,
    )

    r_default = client.get(f"/api/jobs/{mix_job}/download-all")
    assert r_default.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_default.content), "r") as zf:
        assert set(zf.namelist()) == {"part - CC2.3mf", "bundle - CC2.zip"}

    r_with_skip = client.get(f"/api/jobs/{mix_job}/download-all?include_skipped=true")
    assert r_with_skip.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_with_skip.content), "r") as zf:
        assert set(zf.namelist()) == {"part - CC2.3mf", "passthrough.stl", "bundle - CC2.zip"}
        assert "stale_failed - CC2.3mf" not in zf.namelist()

    # Direct per-report downloads
    r_rep0 = client.get(f"/api/jobs/{mix_job}/reports/0/download")
    assert r_rep0.status_code == 200
    assert r_rep0.content == b"converted-3mf-bytes"

    r_rep1 = client.get(f"/api/jobs/{mix_job}/reports/1/download")
    assert r_rep1.status_code == 200
    assert r_rep1.content == b"skipped-stl-bytes"

    # Failed report must return 409 and never leak stale output
    assert client.get(f"/api/jobs/{mix_job}/reports/2/download").status_code == 409
    assert client.get(f"/api/jobs/{mix_job}/reports/99/download").status_code == 404

    # Archive report: outer zip vs ?extract_member=true
    r_outer = client.get(f"/api/jobs/{mix_job}/reports/3/download")
    assert r_outer.status_code == 200
    assert r_outer.content == out_zip.read_bytes()

    r_member = client.get(f"/api/jobs/{mix_job}/reports/3/download?extract_member=true")
    assert r_member.status_code == 200
    assert r_member.content == b"inner-3mf-member-bytes"
    assert 'filename="inner - CC2.3mf"' in r_member.headers.get("content-disposition", "")


def test_upload_retention_ttl_prunes_expired_and_orphans_safely(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    models_dir = tmp_path / "models"
    uploads_dir.mkdir(parents=True)
    models_dir.mkdir(parents=True)
    monkeypatch.setattr(settings, "uploads_converted_dir", uploads_dir)
    monkeypatch.setattr(settings, "allowed_roots", [models_dir, uploads_dir])

    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    now = time.time()
    old_ts = now - (100 * 3600)

    def _stage_batch(name: str, mtime: float) -> Path:
        bdir = uploads_dir / "2026-01-01" / f"batch_{name}"
        bdir.mkdir(parents=True)
        f = bdir / "model.3mf"
        f.write_bytes(b"data")
        os.utime(f, (mtime, mtime))
        os.utime(bdir, (mtime, mtime))
        return f

    f_old_done = _stage_batch("old_done", old_ts)
    f_old_int = _stage_batch("old_int", old_ts)
    f_orphan = _stage_batch("orphan", old_ts)
    f_fresh = _stage_batch("fresh", now)
    f_running = _stage_batch("running", old_ts)
    f_server = models_dir / "library_model.3mf"
    f_server.write_bytes(b"precious-library-file")

    j_old_done = store.create_job("old-done", "upload", str(f_old_done), total_items=1)
    store.update_job_progress(j_old_done, [{"source_file": str(f_old_done), "status": "converted"}], done=True)
    j_old_int = store.create_job("old-int", "upload", str(f_old_int), total_items=1)
    j_fresh = store.create_job("fresh", "upload", str(f_fresh), total_items=1)
    store.update_job_progress(j_fresh, [{"source_file": str(f_fresh), "status": "converted"}], done=True)
    j_running = store.create_job("running", "upload", str(f_running), total_items=1)
    j_server = store.create_job("server-old", "server", str(f_server), total_items=1)
    store.update_job_progress(j_server, [{"source_file": str(f_server), "status": "converted"}], done=True)

    with store._connect() as conn:
        conn.execute(
            "UPDATE jobs SET created_at = ?, finished_at = ? WHERE job_id = ?",
            (old_ts, old_ts, j_old_done),
        )
        conn.execute(
            "UPDATE jobs SET status = 'interrupted', created_at = ?, finished_at = 0 WHERE job_id = ?",
            (old_ts, j_old_int),
        )
        conn.execute("UPDATE jobs SET created_at = ? WHERE job_id = ?", (old_ts, j_running))
        conn.execute(
            "UPDATE jobs SET created_at = ?, finished_at = ? WHERE job_id = ?",
            (old_ts, old_ts, j_server),
        )
        conn.commit()

    # Retention=0 disables pruning completely
    res_disabled = store.prune_expired_uploads(max_age_hours=0, force_run=True)
    assert res_disabled == {"jobs_pruned": 0, "batches_pruned": 0}
    assert f_old_done.exists()

    # Retention=72h prunes expired completed, expired interrupted, and orphan upload batch
    res = store.prune_expired_uploads(max_age_hours=72, force_run=True)
    assert res["jobs_pruned"] == 2
    assert res["batches_pruned"] == 3

    assert store.get_job(j_old_done) is None
    assert store.get_job(j_old_int) is None
    assert not f_old_done.parent.exists()
    assert not f_old_int.parent.exists()
    assert not f_orphan.parent.exists()

    # Protected jobs and server files remain untouched
    assert store.get_job(j_fresh) is not None and f_fresh.exists()
    assert store.get_job(j_running) is not None and f_running.exists()
    assert store.get_job(j_server) is not None and f_server.exists()


def test_e2e_printhopper_upload_poll_download_delete_flow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir(parents=True)
    monkeypatch.setenv("CC2_ADMIN_TOKEN", "ph-e2e-token-99")
    monkeypatch.setattr(settings, "uploads_converted_dir", uploads_dir)
    monkeypatch.setattr(settings, "allowed_roots", [uploads_dir])

    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    monkeypatch.setattr("cc2conv.web.app.job_store", store)
    client = TestClient(app)
    hdrs = {"X-Admin-Token": "ph-e2e-token-99"}

    # Step 1: /healthz
    assert client.get("/healthz").json()["auth_required"] is True

    # Step 2: POST /api/convert/upload
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    proj_cfg = {
        "printer_model": "Bambu Lab P1S",
        "nozzle_diameter": ["0.6"],
        "layer_height": "0.30",
        "filament_type": ["TPU"],
        "filament_settings_id": ["Generic TPU"],
        "filament_colour": ["#112233"],
    }
    src_3mf = _make_3mf(
        tmp_path / "gasket.3mf",
        {"3D/3dmodel.model": root_xml, "Metadata/project_settings.config": json.dumps(proj_cfg)},
    )
    with open(src_3mf, "rb") as fh:
        r_up = client.post(
            "/api/convert/upload",
            headers=hdrs,
            files=[("files", ("gasket.3mf", fh, "application/octet-stream"))],
        )
    assert r_up.status_code == 200
    up_body = r_up.json()
    job_id = up_body["job_id"]
    batch_dir = Path(up_body["batch_dir"])
    assert batch_dir.exists()

    # Step 3: Poll GET /api/jobs/{job_id}
    job_data = {}
    for _ in range(40):
        r_job = client.get(f"/api/jobs/{job_id}", headers=hdrs)
        assert r_job.status_code == 200
        job_data = r_job.json()
        if job_data["status"] != "running":
            break
        time.sleep(0.05)
    assert job_data.get("status") == "completed"
    rep = job_data["reports"][0]
    assert rep["status"] == "converted"
    assert "NOZZLE_LAYER_HEIGHT_RESCALED" in rep["warning_codes"]
    assert "TPU_BYPASS_CANVAS" in rep["warning_codes"]

    # Step 4: Fetch single converted .3mf directly and verify embedded report JSON also contains warning_codes
    r_dl = client.get(f"/api/jobs/{job_id}/reports/0/download", headers=hdrs)
    assert r_dl.status_code == 200
    with zipfile.ZipFile(io.BytesIO(r_dl.content), "r") as zf:
        embedded_rep = json.loads(zf.read("Metadata/cc2_conversion_report.json"))
        assert "TPU_BYPASS_CANVAS" in embedded_rep["warning_codes"]

    # Step 5: Delete job & clean up staged batch
    r_del = client.delete(f"/api/jobs/{job_id}", headers=hdrs)
    assert r_del.status_code == 200
    assert not batch_dir.exists()


def test_issue_1_unused_filaments_do_not_trigger_canvas_overflow(tmp_path: Path) -> None:
    # Scenario A: 5 listed filaments, only slot #1 used -> NO CANVAS overflow or remap warning, prime tower disabled
    one_obj_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    five_pla_cfg = {
        "printer_model": "Bambu Lab X1 Carbon",
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.20",
        "enable_support": "0",
        "support_interface_filament": "5",  # ignored because supports are disabled
        "filament_type": ["PLA"] * 5,
        "filament_settings_id": ["Bambu PLA Basic @BBL X1C"] * 5,
        "filament_colour": ["#FF0000", "#00FF00", "#0000FF", "#FFFF00", "#FFFFFF"],
    }
    src_a = _make_3mf(
        tmp_path / "five_listed_one_used.3mf",
        {"3D/3dmodel.model": one_obj_xml, "Metadata/project_settings.config": json.dumps(five_pla_cfg)},
    )
    out_a = tmp_path / "five_listed_one_used - CC2.3mf"
    rep_a = convert_single_3mf(src_a, out_path=out_a, force=True).to_dict()
    assert rep_a["status"] == "converted"
    assert len(rep_a["target"]["filaments"]) == 5
    assert [f["used"] for f in rep_a["target"]["filaments"]] == [True, False, False, False, False]
    assert "FILAMENT_COUNT_EXCEEDS_CANVAS" not in rep_a["warning_codes"]
    assert "FILAMENT_SLOT_REMAP_RECOMMENDED" not in rep_a["warning_codes"]
    with zipfile.ZipFile(out_a, "r") as zf:
        out_proj = json.loads(zf.read("Metadata/project_settings.config"))
        assert out_proj["enable_prime_tower"] == "0"
        assert len(out_proj["filament_colour"]) == 5

    # Scenario B: 5 listed filaments, slots #1 and #5 used (via active support_interface_filament=5) -> info remap note
    sup_cfg = dict(five_pla_cfg, enable_support="1", support_interface_filament="5")
    src_b = _make_3mf(
        tmp_path / "two_used_high_slot.3mf",
        {"3D/3dmodel.model": one_obj_xml, "Metadata/project_settings.config": json.dumps(sup_cfg)},
    )
    rep_b = convert_single_3mf(src_b, out_path=tmp_path / "two_used_high_slot - CC2.3mf", force=True).to_dict()
    assert "FILAMENT_COUNT_EXCEEDS_CANVAS" not in rep_b["warning_codes"]
    assert "FILAMENT_SLOT_REMAP_RECOMMENDED" in rep_b["warning_codes"]
    remap_w = next(w for w in rep_b["warning_details"] if w["code"] == "FILAMENT_SLOT_REMAP_RECOMMENDED")
    assert remap_w["severity"] == "info"
    assert remap_w["context"]["high_slots"] == [5]
    assert remap_w["context"]["used_slots"] == [1, 5]

    # Scenario C: 6 listed filaments, 5 used (#1,#2,#3,#4,#6) and #5 unused -> hold warning lists ONLY #6
    five_objs_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{''.join(_box_obj(i) for i in range(1, 6))}</resources>"
        "<build>"
        + "".join(f'<item objectid="{i}" transform="1 0 0 0 1 0 0 0 1 {30 + (i - 1) * 35} 128 0"/>' for i in range(1, 6))
        + "</build></model>"
    )
    five_objs_ms = (
        '<?xml version="1.0" encoding="UTF-8"?><config>'
        '<object id="1"><metadata key="extruder" value="1"/></object>'
        '<object id="2"><metadata key="extruder" value="2"/></object>'
        '<object id="3"><metadata key="extruder" value="3"/></object>'
        '<object id="4"><metadata key="extruder" value="4"/></object>'
        '<object id="5"><metadata key="extruder" value="6"/></object>'
        "</config>"
    )
    six_cfg = dict(
        five_pla_cfg,
        filament_type=["PLA"] * 6,
        filament_settings_id=["Bambu PLA Basic @BBL X1C"] * 6,
        filament_colour=["#111111", "#222222", "#333333", "#444444", "#555555", "#666666"],
    )
    src_c = _make_3mf(
        tmp_path / "six_listed_five_used.3mf",
        {
            "3D/3dmodel.model": five_objs_xml,
            "Metadata/model_settings.config": five_objs_ms,
            "Metadata/project_settings.config": json.dumps(six_cfg),
        },
    )
    rep_c = convert_single_3mf(src_c, out_path=tmp_path / "six_listed_five_used - CC2.3mf", force=True).to_dict()
    assert "FILAMENT_COUNT_EXCEEDS_CANVAS" in rep_c["warning_codes"]
    hold_w = next(w for w in rep_c["warning_details"] if w["code"] == "FILAMENT_COUNT_EXCEEDS_CANVAS")
    assert hold_w["severity"] == "hold"
    assert hold_w["context"]["filament_count"] == 5
    assert hold_w["context"]["listed_filament_count"] == 6
    assert hold_w["context"]["extra_slots"] == [6]
    assert "#6 (#666666)" in hold_w["message"]
    assert "#5" not in hold_w["message"]


def test_partly_painted_triangles_count_used_extruders(tmp_path: Path) -> None:
    """Issue #2: partly painted TriangleSelector strings must mark all referenced filament slots as used."""
    from cc2conv.readers._common import _extruders_from_paint

    assert _extruders_from_paint("0") == set()
    assert _extruders_from_paint("") == set()
    assert _extruders_from_paint("invalid") == set()
    assert _extruders_from_paint("C") == set()  # truncated extension nibble
    assert _extruders_from_paint("4") == {1}
    assert _extruders_from_paint("8") == {2}
    assert _extruders_from_paint("0C") == {3}
    assert _extruders_from_paint("0FC") == {18}
    assert _extruders_from_paint("44843") == {1, 2}
    assert _extruders_from_paint("43C2C43") == {1, 5, 6}
    # Nested split: root splits 1 side (2 children: leaf 8 -> ext 2, and split 3 sides -> 4 children with 4, 4, 2C, 4)
    assert _extruders_from_paint("42C44381") == {1, 2, 5}

    def _painted_box_mesh(paint_by_tri: dict[int, str]) -> str:
        verts = (
            '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
            '<vertex x="10" y="10" z="0"/><vertex x="0" y="10" z="0"/>'
            '<vertex x="0" y="0" z="10"/><vertex x="10" y="0" z="10"/>'
            '<vertex x="10" y="10" z="10"/><vertex x="0" y="10" z="10"/>'
        )
        raw_tris = [
            (0, 1, 2), (0, 2, 3),
            (4, 5, 6), (4, 6, 7),
            (0, 1, 5), (0, 5, 4),
            (2, 3, 7), (2, 7, 6),
            (1, 2, 6), (1, 6, 5),
            (0, 3, 7), (0, 7, 4),
        ]
        tris_xml = []
        for idx, (v1, v2, v3) in enumerate(raw_tris):
            pc = paint_by_tri.get(idx)
            attr = f' paint_color="{pc}"' if pc else ""
            tris_xml.append(f'<triangle v1="{v1}" v2="{v2}" v3="{v3}"{attr}/>')
        return f"<mesh><vertices>{verts}</vertices><triangles>{''.join(tris_xml)}</triangles></mesh>"

    # 1. Inline mesh: 6 colours, #1-#4 whole and #5/#6 ONLY in partly painted triangle 43C2C43
    inline_6_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f'<resources><object id="1" type="model">{_painted_box_mesh({0: "4", 1: "8", 2: "0C", 3: "1C", 4: "43C2C43"})}</object></resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    cfg_6 = {
        "printer_model": "Bambu Lab X1 Carbon",
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.20",
        "filament_type": ["PLA"] * 6,
        "filament_settings_id": ["Bambu PLA Basic @BBL X1C"] * 6,
        "filament_colour": ["#111111", "#222222", "#333333", "#444444", "#555555", "#666666"],
    }
    src_6 = _make_3mf(
        tmp_path / "six_partly_inline.3mf",
        {"3D/3dmodel.model": inline_6_xml, "Metadata/project_settings.config": json.dumps(cfg_6)},
    )
    rep_6 = convert_single_3mf(src_6, out_path=tmp_path / "six_partly_inline - CC2.3mf", force=True).to_dict()
    assert [f["used"] for f in rep_6["target"]["filaments"]] == [True, True, True, True, True, True]
    assert "FILAMENT_COUNT_EXCEEDS_CANVAS" in rep_6["warning_codes"]

    # 2. Submodel (3D/Objects/*.model): 2 colours, #2 ONLY in partly painted triangle 44843 -> prime tower enabled
    ns_p = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
    root_2_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}" xmlns:p="{ns_p}">'
        '<resources>'
        '<object id="1" type="model"><components><component p:path="/3D/Objects/obj_1.model" objectid="2"/></components></object>'
        '</resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    sub_2_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f'<resources><object id="2" type="model">{_painted_box_mesh({0: "44843"})}</object></resources></model>'
    )
    cfg_2 = {
        "printer_model": "Bambu Lab X1 Carbon",
        "nozzle_diameter": ["0.4"],
        "layer_height": "0.20",
        "filament_type": ["PLA", "PLA"],
        "filament_settings_id": ["Bambu PLA Basic @BBL X1C"] * 2,
        "filament_colour": ["#FF0000", "#00FF00"],
    }
    src_2 = _make_3mf(
        tmp_path / "two_partly_submodel.3mf",
        {
            "3D/3dmodel.model": root_2_xml,
            "3D/Objects/obj_1.model": sub_2_xml,
            "Metadata/project_settings.config": json.dumps(cfg_2),
        },
    )
    out_2 = tmp_path / "two_partly_submodel - CC2.3mf"
    rep_2 = convert_single_3mf(src_2, out_path=out_2, force=True).to_dict()
    assert [f["used"] for f in rep_2["target"]["filaments"]] == [True, True]
    with zipfile.ZipFile(out_2, "r") as zf:
        out_proj_2 = json.loads(zf.read("Metadata/project_settings.config"))
        assert out_proj_2["enable_prime_tower"] == "1"

    # 3. PrusaSlicer 1-colour INI + mmu_segmentation="44843" -> 2 filaments detected & used
    prusa_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}" '
        'xmlns:slic3rpe="http://schemas.slic3r.org/3mf/2017/06">'
        '<resources><object id="1" type="model">'
        + _painted_box_mesh({0: "44843"}).replace('paint_color="44843"', 'slic3rpe:mmu_segmentation="44843"')
        + '</object></resources>'
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    src_prusa = _make_3mf(
        tmp_path / "prusa_partly.3mf",
        {
            "3D/3dmodel.model": prusa_xml,
            "Metadata/Slic3r_PE.config": "printer_model = MK4\nnozzle_diameter = 0.4\nfilament_colour = #FF0000\n",
        },
    )
    out_prusa = tmp_path / "prusa_partly - CC2.3mf"
    rep_prusa = convert_single_3mf(src_prusa, out_path=out_prusa, force=True).to_dict()
    assert [f["used"] for f in rep_prusa["target"]["filaments"]] == [True, True]
    with zipfile.ZipFile(out_prusa, "r") as zf:
        out_proj_p = json.loads(zf.read("Metadata/project_settings.config"))
        assert out_proj_p["enable_prime_tower"] == "1"
