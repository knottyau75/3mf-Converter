"""Deterministic reproduction tests for Priority 3 audit findings (H4, M10, H6, H7)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from cc2conv.config import settings
from cc2conv.metadata.extract import extract_package_metadata
from cc2conv.model.project import FilamentSlot, MeshPart, ProjectIR, SceneObject
from cc2conv.readers.detect import detect_and_read_3mf
from cc2conv.safety.validator import validate_and_clamp
from cc2conv.web.app import app

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"


def test_h4_volumetric_flow_covers_all_extruding_speeds_and_no_unsafe_floor() -> None:
    ir = ProjectIR()
    ir.filaments = [FilamentSlot(index=1, material="TPU", target_preset="Elegoo TPU 95A @ECC2")]
    fil_cfgs = [
        {
            "filament_settings_id": ["Elegoo TPU 95A @ECC2"],
            "filament_max_volumetric_speed": ["3.2"],
        }
    ]
    proc_cfg = {
        "layer_height": "0.20",
        "initial_layer_print_height": "0.20",
        "line_width": "0.42",
        "bridge_speed": "50",
        "internal_bridge_speed": "50",
        "support_interface_speed": "80",
        "overhang_2_speed": "60",
        "small_perimeter_speed": "60",
        "ironing_speed": "50",
        "outer_wall_line_width": "0.80",
        "outer_wall_speed": "20",  # 3.2 / (0.80 * 0.28) = 14.2 -> must be <= 14, not floored to 15!
    }
    # Use 0.28 layer height with 0.80 outer_wall_line_width so 15 mm/s * 0.80 * 0.28 = 3.36 > 3.2
    proc_cfg["layer_height"] = "0.28"
    modified: set[str] = set()
    validate_and_clamp(ir, proc_cfg, fil_cfgs, modified)

    for key in (
        "bridge_speed",
        "internal_bridge_speed",
        "support_interface_speed",
        "overhang_2_speed",
        "small_perimeter_speed",
        "ironing_speed",
    ):
        spd = float(proc_cfg[key])
        assert spd * 0.42 * 0.28 <= 3.2 + 1e-6, f"H4: {key}={spd} exceeds 3.2 mm^3/s"

    assert float(proc_cfg["outer_wall_speed"]) <= 14.0, (
        f"H4: 15 mm/s floor violated 3.2 mm^3/s ceiling: outer_wall_speed={proc_cfg['outer_wall_speed']}"
    )


def test_m10_per_object_flow_uses_effective_width_and_layer_height() -> None:
    ir = ProjectIR()
    ir.filaments = [FilamentSlot(index=1, material="TPU", target_preset="Elegoo TPU 95A @ECC2")]
    obj = SceneObject(
        obj_id=1,
        name="ThickObj",
        overrides={
            "layer_height": "0.28",
            "outer_wall_line_width": "0.80",
            "outer_wall_speed": "30",  # 30 * 0.80 * 0.28 = 6.72 > 3.2 (global 30 * 0.42 * 0.20 = 2.52 would miss it!)
        },
        parts=[MeshPart(part_id=1, name="p1")],
    )
    ir.objects = [obj]
    fil_cfgs = [
        {
            "filament_settings_id": ["Elegoo TPU 95A @ECC2"],
            "filament_max_volumetric_speed": ["3.2"],
        }
    ]
    proc_cfg = {
        "layer_height": "0.20",
        "initial_layer_print_height": "0.20",
        "line_width": "0.42",
    }
    validate_and_clamp(ir, proc_cfg, fil_cfgs, set())
    clamped_spd = float(obj.overrides["outer_wall_speed"])
    assert clamped_spd * 0.80 * 0.28 <= 3.2 + 1e-6, (
        f"M10: per-object outer_wall_speed={clamped_spd} exceeds 3.2 mm^3/s using effective 0.80x0.28"
    )


def test_h6_loose_3mf_and_metadata_enforce_streamed_byte_budgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "max_zip_uncompressed_bytes", 1024)
    monkeypatch.setattr(settings, "max_zip_members", 6)

    pad = "A" * 4096
    model_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<!-- {pad} -->"
        "<resources><object id='1' type='model'><mesh><vertices>"
        "<vertex x='0' y='0' z='0'/><vertex x='1' y='0' z='0'/><vertex x='0' y='1' z='0'/>"
        "</vertices><triangles><triangle v1='0' v2='1' v3='2'/></triangles></mesh></object></resources>"
        "<build><item objectid='1'/></build></model>"
    )
    big_3mf = tmp_path / "bomb.3mf"
    with zipfile.ZipFile(big_3mf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    with pytest.raises(ValueError, match="(?i)limit|budget|size|exceed"):
        detect_and_read_3mf(big_3mf)

    # Also test metadata inspection budget on a ZIP with oversized text/3mf member
    big_zip = tmp_path / "bomb_pkg.zip"
    with zipfile.ZipFile(big_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("README.txt", "B" * 4096)

    with pytest.raises(ValueError, match="(?i)limit|budget|size|exceed"):
        extract_package_metadata(big_zip)


def test_h7_browser_upload_staging_enforces_size_and_count_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    uploads_dir = tmp_path / "uploads"
    uploads_dir.mkdir()
    monkeypatch.setattr(settings, "uploads_converted_dir", uploads_dir)
    monkeypatch.setattr(settings, "max_upload_bytes", 128, raising=False)
    monkeypatch.setattr(settings, "max_upload_files", 2, raising=False)

    client = TestClient(app)

    # 1. Exceeds aggregate byte budget (even with .txt companion)
    r_big = client.post(
        "/api/convert/upload",
        files=[("files", ("notes.txt", b"X" * 512, "text/plain"))],
    )
    assert r_big.status_code == 413, f"H7: oversized upload returned {r_big.status_code} ({r_big.text})"
    assert not any(uploads_dir.rglob("*")), "H7: oversized upload left staging files behind"

    # 2. Exceeds file count budget
    r_many = client.post(
        "/api/convert/upload",
        files=[
            ("files", ("a.txt", b"1", "text/plain")),
            ("files", ("b.txt", b"2", "text/plain")),
            ("files", ("c.txt", b"3", "text/plain")),
        ],
    )
    assert r_many.status_code == 413, f"H7: too-many-files upload returned {r_many.status_code}"
    assert not any(uploads_dir.rglob("*")), "H7: rejected upload left staging files behind"
