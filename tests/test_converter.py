"""Comprehensive unit and golden fixture tests for CC2 3MF Converter."""

import json
import zipfile
from pathlib import Path
import pytest

from cc2conv.ingest.archive import convert_zip_archive
from cc2conv.ingest.discover import (
    compute_output_path_3mf,
    convert_single_3mf,
    discover_targets,
    should_skip_source,
)
from cc2conv.mapping.filament import map_filament_slot, parse_material_and_subtype
from cc2conv.mapping.plate import map_bed_type
from cc2conv.model.project import FilamentSlot
from cc2conv.writer.structure_check import validate_elegoo_3mf

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"


def _fixture(name: str) -> Path:
    p = FIXTURES_DIR / name
    if not p.exists():
        pytest.skip(f"Binary test fixture '{name}' not present in tests/fixtures/")
    return p


@pytest.mark.parametrize(
    "raw_type,raw_profile,expected_preset",
    [
        ("PLA", "Bambu PLA Basic @BBL X1C", "Elegoo PLA Basic @ECC2"),
        ("PLA", "Bambu PLA Matte @BBL X1C", "Elegoo PLA Matte @ECC2"),
        ("PLA", "Bambu PLA Silk @BBL A1", "Elegoo PLA Silk @ECC2"),
        ("PLA", "Bambu PLA-CF @BBL X1C", "Elegoo PLA-CF @ECC2"),
        ("PLA", "Bambu PLA Galaxy", "Elegoo PLA Galaxy @ECC2"),
        ("PLA", "Bambu PLA Sparkle", "Elegoo PLA Sparkle @ECC2"),
        ("PLA", "Bambu PLA Marble", "Elegoo PLA Marble @ECC2"),
        ("PLA", "Bambu PLA Wood", "Elegoo PLA Wood @ECC2"),
        ("PLA", "Bambu PLA Glow", "Elegoo PLA Glow @ECC2"),
        ("PLA", "Generic PLA High Speed", "Elegoo Rapid PLA+ @ECC2"),
        ("PLA", "eSUN PLA+", "Elegoo PLA+ @ECC2"),
        ("PETG", "Bambu PETG Basic", "Elegoo PETG @ECC2"),
        ("PETG", "Bambu PETG HF @BBL H2D", "Elegoo PETG HF @ECC2"),
        ("PETG", "Bambu PETG-CF", "Elegoo PETG-CF @ECC2"),
        ("PETG", "Bambu PETG Translucent", "Elegoo PETG Translucent @ECC2"),
        ("ABS", "Bambu ABS @BBL X1C", "Elegoo ABS @ECC2"),
        ("ASA", "Generic ASA @System", "Elegoo ASA @ECC2"),
        ("ASA", "Bambu ASA-CF", "Elegoo ASA-CF @ECC2"),
        ("PC", "Bambu PC", "Elegoo PC @ECC2"),
        ("PA-CF", "Bambu PAHT-CF", "Elegoo PAHT-CF @ECC2"),
        ("PA6-CF", "Polymaker PA6-CF", "Elegoo PA6-CF @ECC2"),
        ("PET-CF", "Bambu PET-CF", "Elegoo PET-CF @ECC2"),
        ("TPU", "Bambu TPU 95A", "Elegoo TPU 95A @ECC2"),
        ("TPU", "Bambu TPU for AMS", "Elegoo TPU 72D @ECC2"),
    ],
)
def test_filament_taxonomy_mapping(raw_type: str, raw_profile: str, expected_preset: str):
    slot = FilamentSlot(index=1, material=raw_type, source_profile=raw_profile, colour="#ff00aaFF")
    map_filament_slot(slot)
    assert slot.target_preset == expected_preset
    assert slot.colour == "#FF00AA"


def test_plate_mapping():
    assert map_bed_type("Textured PEI Plate") == "Textured PEI Plate"
    assert map_bed_type("Bambu Cool Plate SuperTack") == "Cool Plate"
    assert map_bed_type("Cool Plate") == "Cool Plate"
    assert map_bed_type("High Temp Plate") == "High Temp Plate"
    assert map_bed_type("Smooth PEI Plate") == "High Temp Plate"
    assert map_bed_type("Engineering Plate") == "High Temp Plate"


def test_golden_bambu_motormounts(tmp_path: Path):
    src = _fixture("bambu_motormounts.3mf")
    out = tmp_path / "bambu_motormounts - CC2.3mf"
    rep = convert_single_3mf(src, out)
    assert rep.status == "converted", rep.error
    assert out.exists()
    assert validate_elegoo_3mf(out) == []

    # Check carried design-intent settings (4 walls, 45% infill, ASA mapped to Elegoo ASA @ECC2)
    assert rep.carried_settings.get("wall_loops") == "4"
    assert rep.carried_settings.get("sparse_infill_density") == "45%"
    assert rep.filaments[0]["target_preset"] == "Elegoo ASA @ECC2"
    assert rep.target_process == "0.20mm Strength @Elegoo CC2 0.4 nozzle"
    assert len(rep.dropped_keys) >= 30  # Bambu-only keys dropped cleanly


def test_golden_elegoo_already_cc2_skipped(tmp_path: Path):
    src = _fixture("elegoo_walker_holder.3mf")
    out = tmp_path / "Walker Holder v0 - CC2.3mf"
    rep = convert_single_3mf(src, out, force=False)
    assert rep.status == "skipped"
    assert "Elegoo Centauri Carbon 2" in rep.skip_reason
    assert not out.exists()


def test_golden_prusa_multicolor_mmu_spider(tmp_path: Path):
    src = _fixture("prusa_multicolor_spider.3mf")
    out = tmp_path / "spider - CC2.3mf"
    rep = convert_single_3mf(src, out)
    assert rep.status == "converted", rep.error
    assert out.exists()
    assert validate_elegoo_3mf(out) == []
    assert rep.total_triangles > 10000
    assert rep.painted_triangles > 0


def test_golden_creality_print_axolotl(tmp_path: Path):
    src = _fixture("creality_axolotl.3mf")
    out = tmp_path / "axolotl - CC2.3mf"
    rep = convert_single_3mf(src, out)
    assert rep.status == "converted", rep.error
    assert out.exists()
    assert validate_elegoo_3mf(out) == []
    assert rep.total_objects >= 1


def test_golden_freecad_plain_3mf(tmp_path: Path):
    src = _fixture("freecad_plain.3mf")
    out = tmp_path / "freecad_plain - CC2.3mf"
    rep = convert_single_3mf(src, out)
    assert rep.status == "converted", rep.error
    assert out.exists()
    assert validate_elegoo_3mf(out) == []
    assert rep.target_process == "0.20mm Standard @Elegoo CC2 0.4 nozzle"
    assert rep.filaments[0]["target_preset"] == "Elegoo PLA Basic @ECC2"


def test_synthetic_cura_and_8_color_bambu_and_zip(tmp_path: Path):
    # 1. Build a synthetic Cura 3MF
    cura_3mf = tmp_path / "cura_sample.3mf"
    model_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
 <metadata name="Application">Cura-5.8.0</metadata>
 <Metadata name="Title">Cura Bracket</Metadata>
 <resources>
  <object id="1" name="Bracket" type="model">
   <mesh>
    <vertices>
     <vertex x="0" y="0" z="0"/><vertex x="20" y="0" z="0"/><vertex x="0" y="20" z="0"/><vertex x="0" y="0" z="20"/>
    </vertices>
    <triangles>
     <triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="2" v3="3"/>
    </triangles>
   </mesh>
  </object>
 </resources>
 <build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 100 100 0"/></build>
</model>"""
    cura_cfg = """[general]
name = PETG Generic
[metadata]
type = material
[values]
layer_height = 0.16
wall_line_count = 4
infill_sparse_density = 30
infill_pattern = gyroid
support_enable = True
support_structure = tree
adhesion_type = brim
brim_width = 6
"""
    with zipfile.ZipFile(cura_3mf, "w") as z:
        z.writestr("3D/3dmodel.model", model_xml)
        z.writestr("Cura/settings.inst.cfg", cura_cfg)

    cura_out = tmp_path / "cura_sample - CC2.3mf"
    rep_cura = convert_single_3mf(cura_3mf, cura_out)
    assert rep_cura.status == "converted", rep_cura.error
    assert validate_elegoo_3mf(cura_out) == []
    assert rep_cura.target_process == "0.16mm Optimal @Elegoo CC2 0.4 nozzle"
    assert rep_cura.carried_settings.get("wall_loops") == "4"
    assert rep_cura.carried_settings.get("sparse_infill_density") == "30%"
    assert rep_cura.carried_settings.get("enable_support") == "1"

    # 2. Build a synthetic 8-color Bambu H2D 3MF (all 8 slots actively used) with unsafe speed (400 mm/s) & 0.04 mm layer height
    h2d_3mf = tmp_path / "bambu_8color.3mf"
    h2d_objs_xml = "\n".join(
        f'  <object id="{i}" name="Part{i}" type="model"><mesh>'
        '<vertices><vertex x="0" y="0" z="0"/><vertex x="12" y="0" z="0"/><vertex x="0" y="12" z="0"/><vertex x="0" y="0" z="12"/></vertices>'
        '<triangles><triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/><triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="2" v3="3"/></triangles>'
        "</mesh></object>"
        for i in range(1, 9)
    )
    h2d_items_xml = "\n".join(
        f'  <item objectid="{i}" transform="1 0 0 0 1 0 0 0 1 {20 + (i - 1) * 24} 100 0"/>'
        for i in range(1, 9)
    )
    h2d_model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xml:lang="en-US" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        f" <resources>\n{h2d_objs_xml}\n </resources>\n"
        f" <build>\n{h2d_items_xml}\n </build>\n</model>"
    )
    h2d_ms_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        + "\n".join(f'  <object id="{i}"><metadata key="extruder" value="{i}"/></object>' for i in range(1, 9))
        + "\n</config>"
    )
    h2d_cfg = {
        "printer_model": "Bambu Lab H2D",
        "nozzle_diameter": ["0.4"],
        "curr_bed_type": "Bambu Cool Plate SuperTack",
        "layer_height": "0.04",
        "outer_wall_speed": "400",
        "wall_loops": "3",
        "filament_colour": ["#FF0000", "#00FF00", "#0000FF", "#FFFF00", "#FF00FF", "#00FFFF", "#FFFFFF", "#000000"],
        "filament_type": ["PLA"] * 8,
        "filament_settings_id": ["Bambu PLA Silk @BBL H2D"] * 8,
    }
    with zipfile.ZipFile(h2d_3mf, "w") as z:
        z.writestr("3D/3dmodel.model", h2d_model_xml)
        z.writestr("Metadata/model_settings.config", h2d_ms_xml)
        z.writestr("Metadata/project_settings.config", json.dumps(h2d_cfg))

    h2d_out = tmp_path / "bambu_8color - CC2.3mf"
    rep_h2d = convert_single_3mf(h2d_3mf, h2d_out)
    assert rep_h2d.status == "converted", rep_h2d.error
    assert validate_elegoo_3mf(h2d_out) == []
    assert len(rep_h2d.filaments) == 8  # All 8 colors kept per Q5
    assert any("8 filaments (> 4 CANVAS slots)" in w for w in rep_h2d.warnings)
    assert any(c.key == "layer_height" and c.target_value == "0.08" for c in rep_h2d.clamped_settings)
    assert rep_h2d.target_bed_type == "Cool Plate"

    # 3. Test Freshness skip on re-run without force
    rep_skip = convert_single_3mf(h2d_3mf, h2d_out, force=False)
    assert rep_skip.status == "skipped"
    assert "already exists" in rep_skip.skip_reason

    # 4. Test ZIP archive with 3MF + README.txt
    pkg_zip = tmp_path / "model_pack.zip"
    with zipfile.ZipFile(pkg_zip, "w") as z:
        z.write(cura_3mf, "SubFolder/cura_sample.3mf")
        z.writestr("SubFolder/README.txt", "Model by TestCreator\nLicense: CC-BY-4.0")

    zip_reps = convert_zip_archive(pkg_zip)
    assert len(zip_reps) == 1
    assert zip_reps[0].status == "converted"
    out_zip = tmp_path / "model_pack - CC2.zip"
    assert out_zip.exists()
    with zipfile.ZipFile(out_zip, "r") as z:
        znames = set(z.namelist())
        assert "SubFolder/cura_sample - CC2.3mf" in znames
        assert "SubFolder/README.txt" in znames


def test_7z_conversion_repackaging_and_manyfold_zip_only(tmp_path: Path):
    import py7zr
    from cc2conv.ingest.archive import convert_archive
    from cc2conv.metadata.extract import extract_package_metadata

    src_3mf = _fixture("bambu_motormounts.3mf")

    # 1. .7z containing a 3MF + README -> outputs <stem> - CC2.zip
    arch_7z = tmp_path / "bambu_pack.7z"
    with py7zr.SevenZipFile(arch_7z, "w") as sz:
        sz.write(src_3mf, "Parts/motormounts.3mf")
        readme_tmp = tmp_path / "README.txt"
        readme_tmp.write_text("Designed by TestMaker\nLicense: CC-BY-4.0", encoding="utf-8")
        sz.write(readme_tmp, "Parts/README.txt")

    reps = convert_archive(arch_7z)
    assert len(reps) == 1
    assert reps[0].status == "converted", reps[0].error
    cc2_zip = tmp_path / "bambu_pack - CC2.zip"
    assert cc2_zip.exists()
    with zipfile.ZipFile(cc2_zip, "r") as zf:
        names = set(zf.namelist())
        assert "Parts/motormounts - CC2.3mf" in names
        assert "Parts/README.txt" in names

    # Manyfold metadata must list ONLY .zip, never .7z
    pkg = extract_package_metadata(arch_7z)
    assert [f["name"] for f in pkg.files] == ["bambu_pack - CC2.zip"]
    assert pkg.creator.value == "TestMaker"
    assert pkg.license.value == "CC-BY-4.0"

    # 2. STL-only .7z -> repackages to <stem>.zip
    stl_7z = tmp_path / "stl_only_model.7z"
    stl_file = tmp_path / "part1.stl"
    stl_file.write_bytes(b"solid test\nendsolid test\n")
    with py7zr.SevenZipFile(stl_7z, "w") as sz:
        sz.write(stl_file, "part1.stl")

    reps_stl = convert_archive(stl_7z)
    assert len(reps_stl) == 1
    assert reps_stl[0].status == "skipped"
    repack_zip = tmp_path / "stl_only_model.zip"
    assert repack_zip.exists()
    with zipfile.ZipFile(repack_zip, "r") as zf:
        assert "part1.stl" in zf.namelist()

    pkg_stl = extract_package_metadata(stl_7z)
    assert [f["name"] for f in pkg_stl.files] == ["stl_only_model.zip"]

    # 3. Corrupt .rar -> fails cleanly with error message
    bad_rar = tmp_path / "corrupt.rar"
    bad_rar.write_bytes(b"not a real rar file")
    reps_bad = convert_archive(bad_rar)
    assert len(reps_bad) == 1
    assert reps_bad[0].status == "failed"
    assert reps_bad[0].error


def test_loose_stl_and_obj_unified_pipeline(tmp_path: Path, monkeypatch):
    import time
    from fastapi.testclient import TestClient
    from cc2conv.config import settings
    from cc2conv.ingest.discover import discover_targets
    from cc2conv.web.app import app

    # 1. discover_targets includes loose .stl and .obj
    model_dir = tmp_path / "loose_models"
    model_dir.mkdir()
    stl_p = model_dir / "part_a.stl"
    obj_p = model_dir / "part_b.obj"
    stl_p.write_bytes(b"solid a\nendsolid a\n")
    obj_p.write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")

    items = discover_targets(model_dir)
    by_name = {it["name"]: it for it in items}
    assert set(by_name.keys()) == {"part_a.stl", "part_b.obj"}
    assert by_name["part_a.stl"]["action"] == "skip"
    assert by_name["part_b.obj"]["type"] == "obj"

    # 2. /api/fs/list + /api/convert/upload + /api/manyfold/prepare
    monkeypatch.setattr(settings, "uploads_converted_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "allowed_roots", [tmp_path])
    monkeypatch.setattr(settings, "manyfold_enabled", True)
    monkeypatch.setattr(settings, "manyfold_client_id", "test-cid")
    monkeypatch.setattr(settings, "manyfold_client_secret", "test-sec")
    monkeypatch.setattr(settings, "manyfold_secret_origin", "")

    client = TestClient(app)
    fs_resp = client.get("/api/fs/list", params={"path": str(model_dir)})
    assert fs_resp.status_code == 200
    listed_names = {e["name"] for e in fs_resp.json()["entries"]}
    assert listed_names == {"part_a.stl", "part_b.obj"}

    up_resp = client.post(
        "/api/convert/upload",
        files=[
            ("files", ("part_a.stl", b"solid a\nendsolid a\n", "application/octet-stream")),
            ("files", ("part_b.obj", b"v 0 0 0\n", "text/plain")),
            ("files", ("README.txt", b"Created by LooseMaker\nLicense: CC-BY-4.0", "text/plain")),
        ],
    )
    assert up_resp.status_code == 200, up_resp.text
    job_id = up_resp.json()["job_id"]

    job_data = None
    for _ in range(30):
        jr = client.get(f"/api/jobs/{job_id}")
        assert jr.status_code == 200
        job_data = jr.json()
        if job_data["status"] != "running":
            break
        time.sleep(0.1)

    assert job_data is not None
    assert job_data["status"] == "completed"
    assert len(job_data["reports"]) == 2
    assert all(r["status"] == "skipped" for r in job_data["reports"])

    prep_paths = [r["source_file"] for r in job_data["reports"]]
    prep_resp = client.post("/api/manyfold/prepare", json={"paths": prep_paths, "use_ai": False})
    assert prep_resp.status_code == 200, prep_resp.text
    pkgs = prep_resp.json()["packages"]
    assert len(pkgs) == 1
    pkg_file_names = {f["name"] for f in pkgs[0]["files"]}
    assert {"part_a.stl", "part_b.obj", "README.txt"} <= pkg_file_names
    assert pkgs[0]["creator"]["value"] == "LooseMaker"
    assert pkgs[0]["license"]["value"] == "CC-BY-4.0"


def test_preview_endpoints_loose_and_zip(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from cc2conv.config import settings
    from cc2conv.web.app import app

    monkeypatch.setattr(settings, "allowed_roots", [tmp_path])

    stl_p = tmp_path / "widget.stl"
    stl_p.write_bytes(b"solid w\nendsolid w\n")

    src_3mf = _fixture("bambu_motormounts.3mf")
    zip_p = tmp_path / "bundle.zip"
    with zipfile.ZipFile(zip_p, "w") as zf:
        zf.write(src_3mf, "Parts/motormounts.3mf")
        zf.writestr("Parts/README.txt", "Hello preview")
        zf.write(stl_p, "Parts/widget.stl")

    client = TestClient(app)

    # 1. Loose file entries & streaming
    r1 = client.get("/api/preview/entries", params={"path": str(stl_p)})
    assert r1.status_code == 200
    assert r1.json()["is_archive"] is False
    assert r1.json()["entries"][0]["kind"] == "3d"

    f1 = client.get("/api/preview/file", params={"path": str(stl_p)})
    assert f1.status_code == 200
    assert b"solid w" in f1.content

    # 2. Archive entries & member streaming + zip-slip rejection
    r2 = client.get("/api/preview/entries", params={"path": str(zip_p)})
    assert r2.status_code == 200
    d2 = r2.json()
    assert d2["is_archive"] is True
    names = {e["name"] for e in d2["entries"]}
    assert names == {"Parts/motormounts.3mf", "Parts/widget.stl", "Parts/README.txt"}

    f2 = client.get("/api/preview/file", params={"path": str(zip_p), "member": "Parts/README.txt"})
    assert f2.status_code == 200
    assert f2.text == "Hello preview"

    bad_member = client.get("/api/preview/file", params={"path": str(zip_p), "member": "../etc/passwd"})
    assert bad_member.status_code == 400

    # 3. 3MF thumbnail extraction inside zip
    th = client.get("/api/preview/thumbnail", params={"path": str(zip_p), "member": "Parts/motormounts.3mf"})
    assert th.status_code == 200
    assert th.headers["content-type"].startswith("image/png")

    # 4. Disallowed path rejected
    denied = client.get("/api/preview/entries", params={"path": "C:/Windows/System32/drivers/etc/hosts"})
    assert denied.status_code == 403


def test_strict_approved_spdx_license_filtering():
    from cc2conv.metadata.extract import APPROVED_SPDX_LICENSES, normalize_spdx_license

    assert "CC-BY-NC-SA-4.0" in APPROVED_SPDX_LICENSES
    assert normalize_spdx_license("cc-by-4.0", strict=True) == "CC-BY-4.0"
    assert normalize_spdx_license("CC BY-NC-SA", strict=True) == "CC-BY-NC-SA-4.0"
    assert normalize_spdx_license("Personal-Use-Only", strict=True) == ""
    assert normalize_spdx_license("Proprietary", strict=True) == ""


def test_readme_url_fallback_and_ascii_cleanup(tmp_path: Path):
    from cc2conv.metadata.extract import _clean_readme_text, _decode_text_smart, _parse_clues_from_text

    # 1. Telegram / non-whitelist URL extracted, license URLs skipped
    txt = (
        "================\n"
        "License: https://creativecommons.org/licenses/by/4.0/\n"
        "Данная модель была скачана с канала 3DMP STL [ https://t.me/morozprintm ]\n"
        "----------------\n"
    )
    cleaned = _clean_readme_text(txt)
    assert "================" not in cleaned
    assert "----------------" not in cleaned
    clues = _parse_clues_from_text(cleaned)
    assert clues["source_url"] == "https://t.me/morozprintm"

    # 2. CP1252 / UTF-8 mojibake decoded cleanly
    mojibake_bytes = "Farbverlauf für Gecko — Größe".encode("utf-8").decode("latin-1").encode("latin-1")
    assert "für" in _decode_text_smart(mojibake_bytes)


def test_runtime_config_api_and_secret_masking(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient
    from cc2conv.config import settings
    from cc2conv.web.app import app, mf_client

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "manyfold_url", "http://localhost:3214")
    monkeypatch.setattr(settings, "manyfold_client_id", "")
    monkeypatch.setattr(settings, "manyfold_client_secret", "")

    client = TestClient(app)
    r_get = client.get("/api/config")
    assert r_get.status_code == 200
    assert r_get.json()["config"]["has_manyfold_secret"] is False

    r_post = client.post(
        "/api/config",
        json={
            "manyfold_url": "http://manyfold.local:3214/",
            "manyfold_public_url": "https://manyfold.example.com",
            "manyfold_client_id": "uid-123",
            "manyfold_client_secret": "super-secret-xyz",
            "allowed_roots": str(tmp_path),
            "workers": 6,
        },
    )
    assert r_post.status_code == 200, r_post.text
    cfg = r_post.json()["config"]
    assert cfg["manyfold_url"] == "http://manyfold.local:3214"
    assert cfg["manyfold_public_url"] == "https://manyfold.example.com"
    assert cfg["manyfold_client_id"] == "uid-123"
    assert cfg["has_manyfold_secret"] is True
    assert "super-secret-xyz" not in str(cfg)
    assert cfg["workers"] == 6
    assert (tmp_path / "app_config.json").exists()
    assert mf_client.base_url == "http://manyfold.local:3214"
    assert mf_client.client_id == "uid-123"

    # Blank secret preserves existing secret
    r_post2 = client.post(
        "/api/config",
        json={"manyfold_client_secret": "", "workers": 4},
    )
    assert r_post2.status_code == 200
    assert r_post2.json()["config"]["has_manyfold_secret"] is True
    assert settings.manyfold_client_secret == "super-secret-xyz"


def test_manyfold_oauth_requested_scopes(monkeypatch):
    import asyncio
    from cc2conv.manyfold.client import ManyfoldClient

    captured = {}

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"access_token": "tok_123", "expires_in": 3600}

    class _FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None, **kwargs):
            captured["url"] = url
            captured["data"] = data
            return _FakeResp()

    monkeypatch.setattr("cc2conv.manyfold.client.httpx.AsyncClient", lambda **kw: _FakeClient())
    mfc = ManyfoldClient(base_url="http://manyfold.test:3214", client_id="cid", client_secret="csec")
    tok = asyncio.run(mfc.get_token())
    assert tok == "tok_123"
    assert captured["data"]["scope"] == "public read write upload"


def test_manyfold_endpoints_reject_paths_outside_allow_list(tmp_path: Path, monkeypatch):
    """/api/manyfold/prepare and /api/manyfold/upload must honour the same allow-list as the other endpoints."""
    from fastapi.testclient import TestClient

    import cc2conv.web.app as app_module
    from cc2conv.config import settings

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("TOP-SECRET-TOKEN", encoding="utf-8")
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    (allowed / "model.txt").write_text("hello", encoding="utf-8")
    monkeypatch.setattr(settings, "allowed_roots", [allowed])
    monkeypatch.setattr(settings, "uploads_converted_dir", tmp_path / "uploads")
    monkeypatch.setattr(settings, "manyfold_enabled", True)
    monkeypatch.setattr(settings, "manyfold_client_id", "test-cid")
    monkeypatch.setattr(settings, "manyfold_client_secret", "test-sec")
    monkeypatch.setattr(settings, "manyfold_secret_origin", "")

    async def _no_list(*args, **kwargs):
        return []  # keep the test off the network

    async def _must_not_upload(*args, **kwargs):
        raise AssertionError("upload must not start for a path outside the allow-list")

    monkeypatch.setattr(app_module.mf_client, "list_collections", _no_list)
    monkeypatch.setattr(app_module.mf_client, "list_creators", _no_list)
    monkeypatch.setattr(app_module.mf_client, "list_tags", _no_list)
    monkeypatch.setattr(app_module.mf_client, "sync_package_to_manyfold", _must_not_upload)

    client = TestClient(app_module.app)
    secret = str(outside / "secret.txt")
    r = client.post("/api/manyfold/prepare", json={"paths": [secret], "use_ai": False})
    assert r.status_code == 403
    assert "TOP-SECRET" not in r.text
    r = client.post("/api/manyfold/upload", json={"title": "x", "file_paths": [secret]})
    assert r.status_code == 403

    # Paths inside the allow-list still work
    r = client.post("/api/manyfold/prepare", json={"paths": [str(allowed / "model.txt")], "use_ai": False})
    assert r.status_code == 200
    assert r.json()["packages"][0]["files"][0]["name"] == "model.txt"


def test_concurrent_conversions_to_same_output_use_distinct_temp_files(tmp_path: Path, monkeypatch):
    """All worker threads share one PID: two jobs converting the same file must not share a temp file."""
    import threading
    import time

    import cc2conv.writer.elegoo3mf as writer

    real_validate = writer.validate_elegoo_3mf
    delays: dict[int, float] = {}

    def slow_validate(path):
        # Staggered so the final os.replace() calls do not land on the same instant: Windows rejects simultaneous
        # replaces onto one file with "Access is denied", which is unrelated to the temp-file collision under test.
        time.sleep(delays[threading.get_ident()])
        return real_validate(path)

    monkeypatch.setattr(writer, "validate_elegoo_3mf", slow_validate)

    src = _fixture("bambu_motormounts.3mf")
    out = tmp_path / "shared - CC2.3mf"
    reports: list = []
    errors: list = []

    def run(i: int) -> None:
        delays[threading.get_ident()] = 0.3 + 0.15 * i  # widen the window the way a large mesh naturally would
        try:
            reports.append(convert_single_3mf(src, out, force=True))
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert [r.status for r in reports] == ["converted"] * 3, [r.error for r in reports]
    assert validate_elegoo_3mf(out) == []
    assert not list(tmp_path.glob("*.tmp")), "temp files were left behind"


def test_failed_write_leaves_no_temp_file(tmp_path: Path, monkeypatch):
    import cc2conv.writer.elegoo3mf as writer

    def _crash(_path):
        raise RuntimeError("simulated validator crash")

    monkeypatch.setattr(writer, "validate_elegoo_3mf", _crash)
    out = tmp_path / "freecad_plain - CC2.3mf"
    rep = convert_single_3mf(_fixture("freecad_plain.3mf"), out)
    assert rep.status == "failed"
    assert "simulated validator crash" in rep.error
    assert not out.exists()
    assert list(tmp_path.iterdir()) == []


def test_inspect_if_already_cc2_reads_past_first_8kb(tmp_path: Path):
    """Real projects store keys alphabetically, so printer_model sits well beyond the first 8 KB of the config."""
    from cc2conv.ingest.discover import inspect_if_already_cc2_3mf

    # Real ElegooSlicer export: printer_model is at ~22 KB in its 31 KB config
    assert inspect_if_already_cc2_3mf(_fixture("elegoo_walker_holder.3mf")) is True

    # Synthetic projects padded so printer_model lands past 8 KB; the Bambu one is the negative control
    padding = {f"aaa_padding_{i:04d}": "0" for i in range(600)}
    for name, printer_model, expected in (
        ("elegoo_padded", "Elegoo Centauri Carbon 2", True),
        ("bambu_padded", "Bambu Lab X1C", False),
    ):
        p = tmp_path / f"{name}.3mf"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr("3D/3dmodel.model", '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"/>')
            z.writestr("Metadata/project_settings.config", json.dumps({**padding, "printer_model": printer_model}, sort_keys=True))
        assert inspect_if_already_cc2_3mf(p) is expected
        (item,) = discover_targets(p)
        assert item["action"] == ("skip" if expected else "convert")


def test_object_without_uuid_gets_well_formed_uuid_attribute(tmp_path: Path):
    """Sources that omit p:UUID on <object> used to get the attribute injected inside the id value (invalid XML)."""
    from lxml import etree

    from cc2conv.writer.elegoo3mf import _rewrite_submodel_object_ids

    rewritten = _rewrite_submodel_object_ids(b'<object id="7" type="model">', {7: 1})
    obj = etree.fromstring(b'<r xmlns:p="urn:p">' + rewritten + b"</object></r>")[0]
    assert obj.get("id") == "1"
    assert obj.get("{urn:p}UUID") == "00010001-81cb-4c03-9d28-80fed5dfa1dc"

    # End to end: an Orca-family 3MF whose sub-model object carries no p:UUID
    mesh = (
        "<mesh><vertices>"
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/>'
        "</vertices><triangles>"
        '<triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="2" v3="3"/>'
        "</triangles></mesh>"
    )
    ns = (
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
    )
    root = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" {ns}><resources>'
        '<object id="1" type="model"><components>'
        '<component objectid="1" p:path="/3D/Objects/object_1.model"/>'
        "</components></object></resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    sub = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" {ns}><resources>'
        f'<object id="1" type="model">{mesh}</object>'
        "</resources><build/></model>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>'
    )
    src = tmp_path / "no_uuid.3mf"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", root)
        z.writestr("3D/Objects/object_1.model", sub)
        z.writestr("Metadata/project_settings.config", json.dumps({"printer_model": "Bambu Lab X1C", "layer_height": "0.2"}))

    out = tmp_path / "no_uuid - CC2.3mf"
    rep = convert_single_3mf(src, out)
    assert rep.status == "converted", rep.error
    assert validate_elegoo_3mf(out) == []
    with zipfile.ZipFile(out) as z:
        sub_out = next(n for n in z.namelist() if n.startswith("3D/Objects/"))
        ids = [e.get("id") for e in etree.fromstring(z.read(sub_out)).xpath("//*[local-name()='object']")]
    assert ids == ["1"]


def test_cli_passes_loose_meshes_through(tmp_path: Path, capsys):
    """Loose .stl/.obj files need no conversion; the CLI used to report them as FAILED and exit 1."""
    from cc2conv.cli import main

    folder = tmp_path / "mixed"
    folder.mkdir()
    (folder / "part.stl").write_bytes(b"solid a\nendsolid a\n")
    (folder / "shape.obj").write_text("v 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")

    assert main(["convert", str(folder)]) == 0
    out = capsys.readouterr().out
    assert out.count("[SKIPPED]") == 2
    assert "[FAILED]" not in out

    assert main(["convert", str(folder / "part.stl")]) == 0
    assert "[SKIPPED]" in capsys.readouterr().out


def test_job_progress_total_grows_with_archive_reports_and_list_jobs_stays_lean(tmp_path: Path):
    """An archive expands to many reports: totals must not overflow, and list_jobs must not parse reports."""
    import time

    from cc2conv.jobs.store import JobStore

    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    try:
        arch = tmp_path / "pack.zip"
        with zipfile.ZipFile(arch, "w") as z:
            for i in range(3):
                z.write(_fixture("bambu_motormounts.3mf"), f"m{i}/model{i}.3mf")

        job_id = store.submit_batch("t", "server", [arch], force=True)
        job = None
        for _ in range(150):
            job = store.get_job(job_id)
            if job and job["status"] != "running":
                break
            time.sleep(0.2)
        assert job is not None and job["status"] == "completed"
        assert len(job["reports"]) == 3
        assert job["total_items"] == 3
        assert job["completed_items"] == 3

        listed = store.list_jobs(limit=5)
        assert len(listed) == 1
        assert "reports_json" not in listed[0]
        assert listed[0]["reports"] == []
    finally:
        store._executor.shutdown(wait=True)


def _wait_for_terminal_job(store, job_id, attempts=150, delay=0.1):
    import time

    job = None
    for _ in range(attempts):
        job = store.get_job(job_id)
        if job and job["status"] != "running":
            break
        time.sleep(delay)
    return job


def test_job_worker_reaches_failed_state_when_progress_persist_fails(tmp_path: Path, monkeypatch):
    """If writing progress throws, the worker must still land in a terminal (deletable) state."""
    import cc2conv.jobs.store as store_module
    from cc2conv.jobs.store import JobStore

    src = _fixture("freecad_plain.3mf")

    # 1) An intermediate progress write fails mid-batch
    store = JobStore(db_path=tmp_path / "jobs_a.sqlite3")
    original_update = store.update_job_progress

    def fail_intermediate(job_id, reports, done=False):
        if not done:
            raise RuntimeError("simulated persistence failure")
        return original_update(job_id, reports, done=done)

    store.update_job_progress = fail_intermediate  # type: ignore[method-assign]
    monkeypatch.setattr(store_module, "_PROGRESS_PERSIST_INTERVAL", 0.0)  # force the intermediate write
    try:
        job = _wait_for_terminal_job(store, store.submit_batch("t", "server", [src], force=True))
        assert job is not None and job["status"] == "failed"
        assert job["finished_at"] > 0
    finally:
        store._executor.shutdown(wait=True)

    # 2) The final completion write itself fails
    store = JobStore(db_path=tmp_path / "jobs_b.sqlite3")

    def fail_final(job_id, reports, done=False):
        if done:
            raise RuntimeError("simulated persistence failure")
        return None

    store.update_job_progress = fail_final  # type: ignore[method-assign]
    try:
        job = _wait_for_terminal_job(store, store.submit_batch("t", "server", [src], force=True))
        assert job is not None and job["status"] == "failed"
    finally:
        store._executor.shutdown(wait=True)


def test_job_progress_writes_are_throttled(tmp_path: Path, monkeypatch):
    """Intermediate progress writes are rate-limited; below the interval a batch gets exactly one (final) write."""
    import cc2conv.jobs.store as store_module
    from cc2conv.jobs.store import JobStore

    monkeypatch.setattr(store_module, "_PROGRESS_PERSIST_INTERVAL", 3600.0)
    store = JobStore(db_path=tmp_path / "jobs.sqlite3")
    writes: list[bool] = []  # True for the final write
    original_update = store.update_job_progress

    def counting_update(job_id, reports, done=False):
        writes.append(done)
        return original_update(job_id, reports, done=done)

    store.update_job_progress = counting_update  # type: ignore[method-assign]
    try:
        targets = [_fixture("freecad_plain.3mf"), _fixture("bambu_motormounts.3mf")]
        job = _wait_for_terminal_job(store, store.submit_batch("t", "server", targets, force=True))
        assert job is not None and job["status"] == "completed"
        assert writes == [True]
        assert job["completed_items"] == 2
    finally:
        store._executor.shutdown(wait=True)


def test_unreferenced_submodel_objects_are_dropped(tmp_path: Path):
    """Leftover objects in a source sub-model file must not survive (or collide with parent IDs)."""
    from lxml import etree

    mesh = (
        "<mesh><vertices>"
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/>'
        "</vertices><triangles>"
        '<triangle v1="0" v2="1" v3="2"/><triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/><triangle v1="0" v2="2" v3="3"/>'
        "</triangles></mesh>"
    )
    ns = (
        'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
        'xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
    )
    root = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" {ns}><resources>'
        '<object id="1" type="model"><components>'
        '<component objectid="1" p:path="/3D/Objects/object_1.model"/>'
        "</components></object></resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    # id=2 is never referenced by a component; id=2 would collide with the generated parent object id
    sub = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" {ns}><resources>'
        f'<object id="1" p:UUID="00010001-81cb-4c03-9d28-80fed5dfa1dc" type="model">{mesh}</object>'
        f'<object id="2" p:UUID="00020001-81cb-4c03-9d28-80fed5dfa1dc" type="model">{mesh}</object>'
        "</resources><build/></model>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Target="/3D/3dmodel.model" Id="rel-1" '
        'Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>'
    )
    content_types = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>'
    )
    src = tmp_path / "leftover.3mf"
    with zipfile.ZipFile(src, "w") as z:
        z.writestr("[Content_Types].xml", content_types)
        z.writestr("_rels/.rels", rels)
        z.writestr("3D/3dmodel.model", root)
        z.writestr("3D/Objects/object_1.model", sub)
        z.writestr("Metadata/project_settings.config", json.dumps({"printer_model": "Bambu Lab X1C", "layer_height": "0.2"}))

    out = tmp_path / "leftover - CC2.3mf"
    rep = convert_single_3mf(src, out)
    assert rep.status == "converted", rep.error
    assert validate_elegoo_3mf(out) == []
    with zipfile.ZipFile(out) as z:
        sub_out = next(n for n in z.namelist() if n.startswith("3D/Objects/"))
        ids = [e.get("id") for e in etree.fromstring(z.read(sub_out)).xpath("//*[local-name()='object']")]
    assert ids == ["1"]


def test_scan_submodel_stats_only_counts_target_object():
    from cc2conv.readers.orca_family import _scan_submodel_stats

    def obj(oid: int, x: float, tris: int) -> bytes:
        verts = "".join(
            f'<vertex x="{x + i}" y="0" z="0"/>' for i in range(4)
        )
        triangles = "".join('<triangle v1="0" v2="1" v3="2"/>' for _ in range(tris))
        return (
            f'<object id="{oid}" type="model"><mesh><vertices>{verts}</vertices>'
            f"<triangles>{triangles}</triangles></mesh></object>"
        ).encode()

    raw = b"<model><resources>" + obj(1, 0.0, 1) + obj(2, 100.0, 3) + b"</resources></model>"
    bmin, bmax, tri_count, _painted = _scan_submodel_stats(raw, target_obj_id=2)
    assert tri_count == 3
    assert bmin == (100.0, 0.0, 0.0)
    assert bmax == (103.0, 0.0, 0.0)


def test_malformed_percent_line_width_does_not_fail_validation():
    from cc2conv.model.project import ProjectIR
    from cc2conv.safety.validator import validate_and_clamp

    ir = ProjectIR()
    process_cfg: dict = {"layer_height": "0.2", "line_width": "abc%"}
    validate_and_clamp(ir, process_cfg, [], set())
    assert process_cfg["line_width"] == "abc%"
    assert any("malformed percent line width" in w for w in ir.report.warnings)


def test_ai_runtime_config_uses_settings_models_and_binds_token_to_origin(tmp_path: Path, monkeypatch):
    import cc2conv.metadata.ai as ai
    from cc2conv.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path / "data")
    monkeypatch.setattr(settings, "ollama_text_model", "ENV-TEXT")
    monkeypatch.setattr(settings, "ollama_vision_model", "ENV-VISION")
    monkeypatch.setattr(settings, "openwebui_url", "http://192.168.1.70:8080")
    monkeypatch.setattr(settings, "ollama_url", "http://192.168.1.70:11434")
    monkeypatch.setattr(settings, "openwebui_api_key", "")

    cfg = ai._get_ai_runtime_config()
    assert cfg["text_model"] == "ENV-TEXT"
    assert cfg["vision_model"] == "ENV-VISION"

    # A config file written by an older build persisted its hard-coded model names: the environment must win
    (tmp_path / "data").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "ai_config.json").write_text(
        json.dumps(
            {
                "ollama_url": "http://192.168.1.70:11434",
                "openwebui_url": "http://192.168.1.70:8080",
                "api_key": "LEGACY-TOKEN",
                "text_model": "qwen2.5-coder-7b-instruct-q4_k_m",
                "vision_model": "qwen2.5-coder-7b-instruct-q4_k_m",
            }
        ),
        encoding="utf-8",
    )
    cfg = ai._get_ai_runtime_config()
    assert cfg["text_model"] == "ENV-TEXT"
    assert cfg["vision_model"] == "ENV-VISION"
    # The legacy token is bound to the OpenWebUI origin it was saved for
    assert ai._openwebui_headers(cfg) == {"Authorization": "Bearer LEGACY-TOKEN"}

    cfg = ai.save_ai_runtime_config({"api_key": "TOKEN-1"})
    assert cfg["api_key_origin"] == "http://192.168.1.70:8080"
    assert ai._openwebui_headers(cfg) == {"Authorization": "Bearer TOKEN-1"}
    # Saving keeps the effective model names out of the file unless they were chosen explicitly,
    # so a later environment change is not masked by a previously persisted default.
    saved = json.loads((tmp_path / "data" / "ai_config.json").read_text(encoding="utf-8"))
    assert "text_model" not in saved and "vision_model" not in saved
    assert cfg["text_model"] == "ENV-TEXT"

    # Changing the OpenWebUI origin without a replacement token drops the stored token
    cfg = ai.save_ai_runtime_config({"openwebui_url": "http://192.168.1.71:8080"})
    assert cfg["api_key"] == ""
    assert ai._openwebui_headers(cfg) == {}

    # A token minted for the new origin is not sendable to a different one (and never to direct Ollama)
    cfg = ai.save_ai_runtime_config({"api_key": "TOKEN-2"})
    assert ai._openwebui_headers(cfg) == {"Authorization": "Bearer TOKEN-2"}
    elsewhere = {**cfg, "openwebui_url": "http://192.168.1.70:8080"}
    assert ai._openwebui_headers(elsewhere) == {}

    with pytest.raises(ValueError):
        ai.save_ai_runtime_config({"openwebui_url": "https://example.com"})


def test_manyfold_pagination_and_missing_model_id(tmp_path: Path, monkeypatch):
    import asyncio
    import time

    import cc2conv.manyfold.client as client_module
    from cc2conv.manyfold.client import ManyfoldClient

    class FakeResp:
        def __init__(self, status=200, json_data=None, headers=None, text=""):
            self.status_code = status
            self._json = json_data or {}
            self.headers = headers or {}
            self.text = text

        def json(self):
            return self._json

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

    class FakeAsyncClient:
        calls: list = []

        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, params=None, headers=None):
            FakeAsyncClient.calls.append(("GET", url, params))
            if url.endswith("/creators"):
                pages = {
                    1: [{"@id": "/creators/a", "name": "A"}],
                    2: [{"@id": "/creators/b"}],
                    3: [{"@id": "/creators/c", "name": "C"}],
                }
                return FakeResp(200, {"member": pages.get((params or {}).get("page"), []), "totalItems": 3})
            if url.endswith("/creators/b"):
                return FakeResp(200, {"@id": "/creators/b", "name": "B"})
            return FakeResp(404)

        async def post(self, url, headers=None, json=None, data=None):
            FakeAsyncClient.calls.append(("POST", url, None))
            if url.endswith("/upload"):
                return FakeResp(201, {}, headers={"Location": "/upload/up1"})
            if url.endswith("/models"):
                return FakeResp(201, {}, headers={})  # no Location, no body id -> must fail loudly
            return FakeResp(404)

        async def patch(self, url, headers=None, content=None, json=None):
            offset = int((headers or {}).get("Upload-Offset", "0")) + len(content or b"")
            return FakeResp(204, {}, headers={"Upload-Offset": str(offset)})

    monkeypatch.setattr(client_module.httpx, "AsyncClient", FakeAsyncClient)

    client = ManyfoldClient(base_url="http://mf.test", client_id="id", client_secret="secret")
    client._token = "tok"
    client._token_expiry = time.time() + 3600

    async def scenario():
        creators = await client.list_creators()
        assert [c["name"] for c in creators] == ["A", "B", "C"]
        detail_calls = [u for method, u, _ in FakeAsyncClient.calls if method == "GET" and u.endswith("/creators/b")]
        assert len(detail_calls) == 1  # only the entry without a name needed a detail request

        model_file = tmp_path / "model.3mf"
        model_file.write_bytes(b"fake-3mf-bytes")
        with pytest.raises(ValueError, match="did not include a model ID"):
            await client.sync_package_to_manyfold(title="T", file_paths=[model_file])

    asyncio.run(scenario())


def test_upload_with_no_convertible_files_leaves_no_staged_batch(tmp_path: Path, monkeypatch):
    from fastapi.testclient import TestClient

    from cc2conv.config import settings
    from cc2conv.web.app import app

    uploads = tmp_path / "uploads"
    monkeypatch.setattr(settings, "uploads_converted_dir", uploads)
    monkeypatch.setattr(settings, "allowed_roots", [tmp_path])

    client = TestClient(app)
    resp = client.post(
        "/api/convert/upload",
        files=[("files", ("README.txt", b"Created by Someone\n", "text/plain"))],
    )
    assert resp.status_code == 400
    assert not list(uploads.rglob("batch_*"))


def test_ai_enrichment_is_text_only_and_uses_configured_text_model(tmp_path: Path, monkeypatch):
    """Enrichment must use the configured text model and not send images or switch models implicitly."""
    import asyncio

    import cc2conv.metadata.ai as ai
    from cc2conv.config import settings
    from cc2conv.metadata.extract import PackageMetadata

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "openwebui_url", "http://192.168.1.70:8080")
    monkeypatch.setattr(settings, "ollama_url", "http://192.168.1.70:11434")
    monkeypatch.setattr(settings, "ollama_text_model", "ENV-TEXT")
    monkeypatch.setattr(settings, "ollama_vision_model", "ENV-VISION")
    monkeypatch.setattr(settings, "openwebui_api_key", "")

    captured: dict = {}

    class FakeResp:
        status_code = 200

        def json(self):
            return {"response": '{"title": "AI Title", "tags": ["tag1"]}'}

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None, data=None):
            captured.update({"url": url, "json": json, "headers": headers})
            return FakeResp()

    monkeypatch.setattr(ai.httpx, "AsyncClient", FakeClient)
    pkg = PackageMetadata(group_id="pkg_1", package_path="/x/model.3mf")
    status = {"online": True, "mode": "ollama_direct", "base_api": "http://192.168.1.70:11434/api", "models": ["ENV-TEXT", "ENV-VISION"]}

    result = asyncio.run(ai.enrich_metadata_with_ai(pkg, [b"\x89PNG-not-really-an-image"], ["Col"], ["tag1"], status=status))

    assert result["ai_used"] is True
    assert result["model"] == "ENV-TEXT"
    assert captured["url"].endswith("/api/generate")
    assert captured["json"]["model"] == "ENV-TEXT"
    assert "images" not in captured["json"]
    assert captured["headers"] == {}  # no OpenWebUI token is sent to the direct-Ollama endpoint
    assert pkg.title.value == "AI Title"


def test_vision_hint_is_opt_in_and_guarded(tmp_path: Path, monkeypatch):
    """The VL pass runs only when opted in, when the model is served, and when the title isn't authoritative."""
    import asyncio

    import cc2conv.metadata.ai as ai
    from cc2conv.config import settings
    from cc2conv.metadata.extract import FieldSuggestion, PackageMetadata

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "openwebui_url", "http://192.168.1.70:8080")
    monkeypatch.setattr(settings, "ollama_url", "http://192.168.1.70:11434")
    monkeypatch.setattr(settings, "openwebui_api_key", "TOKEN")
    monkeypatch.setattr(settings, "ollama_text_model", "TEXT-M")
    monkeypatch.setattr(settings, "ollama_vision_model", "VL-M")

    calls: list[dict] = []

    class FakeResp:
        status_code = 200

        def __init__(self, payload):
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, headers=None, json=None, data=None):
            calls.append(json)
            if json["model"] == "TEXT-M":
                return FakeResp({"choices": [{"message": {"content": '{"title": "Text Title"}'}}]})
            content = json["messages"][1]["content"]
            assert isinstance(content, list) and any(part.get("type") == "image_url" for part in content)
            return FakeResp(
                {"choices": [{"message": {"content": '{"title": "Vision Title", "description": "Vision desc", "tags": ["vt"]}'}}]}
            )

    monkeypatch.setattr(ai.httpx, "AsyncClient", FakeClient)
    base_status = {
        "online": True,
        "mode": "openwebui_openai",
        "base_api": "http://192.168.1.70:8080/api",
        "models": ["TEXT-M", "VL-M"],
    }

    def run(use_images, models=("TEXT-M", "VL-M"), high_title=None):
        calls.clear()
        pkg = PackageMetadata(group_id="pkg_1", package_path="/x/model.3mf")
        if high_title:
            pkg.title = FieldSuggestion(high_title, "3mf_meta", "high")
        res = asyncio.run(
            ai.enrich_metadata_with_ai(pkg, [b"\x89PNG\r\n\x1a\nfake"], status={**base_status, "models": list(models)}, use_images=use_images)
        )
        return pkg, res, [call["model"] for call in calls]

    # Opted out: text model only
    pkg, _res, used = run(False)
    assert used == ["TEXT-M"]
    assert pkg.title.value == "Text Title"

    # Opted in and the vision model is served: second call, image attached, hint applied
    pkg, res, used = run(True)
    assert used == ["TEXT-M", "VL-M"]
    assert pkg.title.value == "Vision Title" and pkg.title.source == "ai_vision"
    assert "Vision hint applied" in res["reason"]

    # Opted in but the vision model is not served: no second call
    pkg, res, used = run(True, models=("TEXT-M",))
    assert used == ["TEXT-M"]
    assert "not served" in res["reason"]

    # Authoritative (high confidence) title: no vision call
    pkg, _res, used = run(True, high_title="Authoritative")
    assert used == ["TEXT-M"]
    assert pkg.title.value == "Authoritative"


def test_ai_status_reports_the_model_the_app_will_use(tmp_path: Path, monkeypatch):
    """The status must name the configured model when the server serves it, not the server's first entry."""
    import asyncio

    import cc2conv.metadata.ai as ai
    from cc2conv.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(settings, "openwebui_url", "http://192.168.1.70:8080")
    monkeypatch.setattr(settings, "ollama_url", "http://192.168.1.70:11434")
    monkeypatch.setattr(settings, "openwebui_api_key", "TOKEN")
    served = ["Meta-Llama-3.1-8B-Instruct-Q5_K_M", "qwen2.5-coder-7b-instruct-q4_k_m"]

    class FakeResp:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, headers=None, params=None):
            if url.endswith("/api/version"):
                return FakeResp({})
            if url.endswith("/api/models"):
                return FakeResp({"data": [{"id": m} for m in served]})
            return FakeResp({})

    monkeypatch.setattr(ai.httpx, "AsyncClient", FakeClient)

    monkeypatch.setattr(settings, "ollama_text_model", "qwen2.5-coder-7b-instruct-q4_k_m")
    status = asyncio.run(ai._check_ai_server_status_uncached(ai._get_ai_runtime_config()))
    assert status["text_model"] == "qwen2.5-coder-7b-instruct-q4_k_m"

    # If the configured model is not served, fall back to the first available one
    monkeypatch.setattr(settings, "ollama_text_model", "not-served-model")
    status = asyncio.run(ai._check_ai_server_status_uncached(ai._get_ai_runtime_config()))
    assert status["text_model"] == served[0]
