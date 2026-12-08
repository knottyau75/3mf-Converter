"""Deterministic reproduction tests for Priority 2 medium findings (M1-M9, M11-M12)."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest

from cc2conv.ingest.archive import convert_archive, extract_archive_safely
from cc2conv.ingest.discover import convert_single_3mf
from cc2conv.mapping.filament import map_filament_slot
from cc2conv.mapping.keys_cura import translate_cura_settings
from cc2conv.mapping.keys_prusa import translate_prusa_ini
from cc2conv.mapping.process import apply_hybrid_process_mapping
from cc2conv.metadata.extract import extract_package_metadata
from cc2conv.model.project import FilamentSlot, ProjectIR

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"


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


def _box_obj(oid: int, size: float = 20.0) -> str:
    s = size
    return (
        f'<object id="{oid}" type="model"><mesh><vertices>'
        f'<vertex x="0" y="0" z="0"/><vertex x="{s}" y="0" z="0"/>'
        f'<vertex x="0" y="{s}" z="0"/><vertex x="0" y="0" z="{s}"/>'
        "</vertices><triangles>"
        '<triangle v1="0" v2="2" v3="1"/><triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/><triangle v1="2" v2="0" v3="3"/>'
        "</triangles></mesh></object>"
    )


# M1: Collision detection is never invoked
def test_m1_coincident_objects_trigger_overlap_handling(tmp_path: Path) -> None:
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}{_box_obj(2)}</resources>"
        "<build>"
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/>'
        '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 0"/>'
        "</build></model>"
    )
    src = _make_3mf(tmp_path / "overlap.3mf", {"3D/3dmodel.model": root_xml})
    rep = convert_single_3mf(src, out_path=tmp_path / "overlap - CC2.3mf", force=True)
    assert rep.status == "converted"
    assert any("overlap" in w.lower() or "collid" in w.lower() or "pack" in w.lower() for w in rep.warnings), (
        f"M1: coincident objects produced no overlap/packing warning: {rep.warnings}"
    )


# M2: XML recovery hides truncation
def test_m2_truncated_xml_fails_instead_of_partial_success(tmp_path: Path) -> None:
    truncated = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build>'
        # Missing closing </model>
    )
    src = _make_3mf(tmp_path / "truncated.3mf", {"3D/3dmodel.model": truncated})
    rep = convert_single_3mf(src, out_path=tmp_path / "truncated - CC2.3mf", force=True)
    assert rep.status == "failed", f"M2: truncated XML was accepted with status={rep.status}"


# M3: Unknown materials silently become PLA
def test_m3_unknown_material_preserves_source_and_warns(tmp_path: Path) -> None:
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    src = _make_3mf(
        tmp_path / "pp_mat.3mf",
        {
            "3D/3dmodel.model": root_xml,
            "Metadata/project_settings.config": json.dumps(
                {
                    "printer_model": "Bambu Lab X1 Carbon",
                    "nozzle_diameter": ["0.4"],
                    "filament_type": ["PP"],
                    "filament_colour": ["#FFFFFF"],
                    "filament_settings_id": ["Generic PP"],
                }
            ),
        },
    )
    rep = convert_single_3mf(src, out_path=tmp_path / "pp_mat - CC2.3mf", force=True)
    assert rep.status == "converted"
    assert rep.filaments[0]["source_material"] == "PP", (
        f"M3: unknown material PP was overwritten in report: {rep.filaments[0]}"
    )
    assert any("PP" in w for w in rep.warnings), f"M3: no warning for unsupported material PP: {rep.warnings}"


# M4: Explicit extruder-1 triangle assignments disappear
def test_m4_explicit_extruder_1_triangle_override_preserved(tmp_path: Path) -> None:
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        "<resources>"
        '<basematerials id="1">'
        '<base name="Mat1" displaycolor="#FF0000"/>'
        '<base name="Mat2" displaycolor="#00FF00"/>'
        "</basematerials>"
        '<object id="2" type="model" pid="1" pindex="1"><mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
        '<vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/>'
        "</vertices><triangles>"
        '<triangle v1="0" v2="2" v3="1" pid="1" p1="0"/>'  # explicit extruder 1 on extruder-2 object
        '<triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/>'
        '<triangle v1="2" v2="0" v3="3"/>'
        "</triangles></mesh></object>"
        "</resources>"
        '<build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    src = _make_3mf(tmp_path / "ext1_override.3mf", {"3D/3dmodel.model": root_xml})
    out = tmp_path / "ext1_override - CC2.3mf"
    rep = convert_single_3mf(src, out_path=out, force=True)
    assert rep.status == "converted", rep.error
    with zipfile.ZipFile(out, "r") as zf:
        sub_files = [n for n in zf.namelist() if n.startswith("3D/Objects/") and n.endswith(".model")]
        sub_xml = zf.read(sub_files[0]).decode("utf-8")
    assert 'paint_color="4"' in sub_xml, f"M4: explicit extruder-1 override missing paint_color='4' in:\n{sub_xml}"


# M5: Source line widths vanish without a report
def test_m5_source_line_widths_are_carried_or_reported() -> None:
    ir = ProjectIR(
        source_format="orca_family",
        source_settings={"line_width": "0.44", "outer_wall_line_width": "0.42"},
        changed_keys={"line_width", "outer_wall_line_width"},
    )
    apply_hybrid_process_mapping(ir)
    carried = ir.report.carried_settings
    clamped = {c.key for c in ir.report.clamped_settings}
    dropped = set(ir.report.dropped_keys)
    assert "line_width" in carried or "line_width" in clamped or "line_width" in dropped, (
        f"M5: line_width vanished without carried/clamped/dropped report"
    )


# M6: Prusa/Cura value mappings are incorrect
def test_m6_prusa_and_cura_value_mappings() -> None:
    prusa = translate_prusa_ini(
        {
            "ironing": "0",
            "ironing_type": "top",
            "support_material_auto": "1",
        }
    )
    assert prusa.get("ironing_type") == "no ironing", f"M6 Prusa ironing=0 overwritten: {prusa}"
    assert prusa.get("support_type") != "1", f"M6 Prusa support_material_auto emitted invalid '1': {prusa}"

    cura = translate_cura_settings({"inset_direction": "outside_in"})
    ir = ProjectIR(source_format="cura", source_settings=cura, changed_keys=set(cura.keys()))
    out, _ = apply_hybrid_process_mapping(ir)
    assert out.get("wall_sequence") == "outer wall/inner wall", f"M6 Cura outside_in reversed: {out.get('wall_sequence')}"


# M7: Every configured filament is marked used
def test_m7_unused_filament_slot_not_marked_used(tmp_path: Path) -> None:
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        "<resources>"
        '<basematerials id="1">'
        '<base name="Mat1" displaycolor="#FF0000"/>'
        '<base name="Mat2" displaycolor="#00FF00"/>'
        "</basematerials>"
        '<object id="2" type="model" pid="1" pindex="0"><mesh><vertices>'
        '<vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/>'
        '<vertex x="0" y="10" z="0"/><vertex x="0" y="0" z="10"/>'
        "</vertices><triangles>"
        '<triangle v1="0" v2="2" v3="1"/>'
        "</triangles></mesh></object>"
        "</resources>"
        '<build><item objectid="2" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    src = _make_3mf(tmp_path / "one_used.3mf", {"3D/3dmodel.model": root_xml})
    rep = convert_single_3mf(src, out_path=tmp_path / "one_used - CC2.3mf", force=True)
    assert rep.status == "converted"
    assert len(rep.filaments) == 2
    assert rep.filaments[0]["used"] is True
    assert rep.filaments[1]["used"] is False, f"M7: unused slot 2 marked used=True: {rep.filaments}"


# M8: Archive members already configured for CC2 are forcibly reconverted
def test_m8_archive_respects_force_false_for_already_cc2(tmp_path: Path) -> None:
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    cc2_3mf = _make_3mf(
        tmp_path / "already_cc2.3mf",
        {
            "3D/3dmodel.model": root_xml,
            "Metadata/project_settings.config": json.dumps(
                {"printer_model": "Elegoo Centauri Carbon 2", "nozzle_diameter": ["0.4"]}
            ),
        },
    )
    arch = tmp_path / "bundle.zip"
    with zipfile.ZipFile(arch, "w") as zf:
        zf.write(cc2_3mf, arcname="already_cc2.3mf")

    reps = convert_archive(arch, force=False)
    assert len(reps) == 1
    assert reps[0].status == "skipped", f"M8: already-CC2 archive member was not skipped with force=False: {reps[0]}"


def test_nested_archive_output_paths_never_reference_temp_dir(tmp_path: Path) -> None:
    inner = tmp_path / "inner.zip"
    with zipfile.ZipFile(inner, "w") as zf:
        zf.writestr("part.stl", "solid s\nendsolid s\n")
    outer = tmp_path / "outer.zip"
    with zipfile.ZipFile(outer, "w") as zf:
        zf.write(inner, arcname="nested/inner.zip")

    reps = convert_archive(outer, force=True)
    assert reps
    for rep in reps:
        base_out = Path(rep.output_file.split("::")[0])
        assert base_out == outer, f"Nested archive output_file leaked temp path: {rep.output_file}"
        assert "cc2arc_" not in rep.output_file, f"Temp dir leaked in output_file: {rep.output_file}"


# M9: ZIP-embedded datapackage.json is ignored
def test_m9_zip_embedded_datapackage_json_parsed(tmp_path: Path) -> None:
    arch = tmp_path / "pkg.zip"
    dp = {"title": "DP Custom Title", "author": "DP Author", "license": "MIT", "description": "From datapackage"}
    with zipfile.ZipFile(arch, "w") as zf:
        zf.writestr("datapackage.json", json.dumps(dp))
        zf.writestr("model.stl", "solid s\nendsolid s\n")

    meta = extract_package_metadata(arch)
    assert meta.title.value == "DP Custom Title", f"M9: datapackage title ignored: {meta}"
    assert meta.creator.value == "DP Author", f"M9: datapackage author ignored: {meta}"
    assert meta.license.value == "MIT", f"M9: datapackage license ignored: {meta}"


# M11: Duplicate archive paths silently overwrite content
def test_m11_duplicate_archive_paths_rejected(tmp_path: Path) -> None:
    arch = tmp_path / "dup.zip"
    with zipfile.ZipFile(arch, "w") as zf:
        zf.writestr("part.stl", b"first")
        zf.writestr("./part.stl", b"second")

    with pytest.raises(ValueError, match="(?i)duplicate|collision"):
        extract_archive_safely(arch, tmp_path / "out")


# M12: Case-insensitive detection followed by case-sensitive settings reads
def test_m12_case_insensitive_orca_metadata_reads(tmp_path: Path) -> None:
    root_xml = (
        f'<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xmlns="{NS_CORE}">'
        f"<resources>{_box_obj(1)}</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build></model>'
    )
    src = _make_3mf(
        tmp_path / "lower_meta.3mf",
        {
            "3d/3dmodel.model": root_xml,
            "metadata/project_settings.config": json.dumps(
                {"printer_model": "Bambu Lab A1", "nozzle_diameter": ["0.4"]}
            ),
        },
    )
    rep = convert_single_3mf(src, out_path=tmp_path / "lower_meta - CC2.3mf", force=True)
    assert rep.status == "converted", rep.error
    assert rep.source_printer == "Bambu Lab A1", f"M12: lowercase metadata/project_settings.config ignored: {rep.source_printer}"
