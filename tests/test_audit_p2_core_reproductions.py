"""Deterministic reproduction tests for Priority 2 core findings (H1, H2, H3, H5)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest
from lxml import etree

from cc2conv.ingest.discover import convert_single_3mf
from cc2conv.writer.structure_check import validate_elegoo_3mf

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


def _tetra_mesh_xml(oid: int, scale: float = 1.0, offset_x: float = 0.0) -> str:
    s = scale
    ox = offset_x
    return (
        f'<object id="{oid}" type="model">'
        "<mesh>"
        "<vertices>"
        f'<vertex x="{ox}" y="0" z="0"/>'
        f'<vertex x="{ox + s}" y="0" z="0"/>'
        f'<vertex x="{ox}" y="{s}" z="0"/>'
        f'<vertex x="{ox}" y="0" z="{s}"/>'
        "</vertices>"
        "<triangles>"
        '<triangle v1="0" v2="2" v3="1"/>'
        '<triangle v1="0" v2="1" v3="3"/>'
        '<triangle v1="1" v2="2" v3="3"/>'
        '<triangle v1="2" v2="0" v3="3"/>'
        "</triangles>"
        "</mesh>"
        "</object>"
    )


# ---------------------------------------------------------------------------
# H1: Nested component graphs become validator-approved empty geometry
# ---------------------------------------------------------------------------
def test_h1_nested_component_graph_preserves_geometry_and_validator_catches_dangling(tmp_path: Path) -> None:
    sub_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{NS_CORE}" xmlns:p="{NS_P}">'
        "<resources>"
        + _tetra_mesh_xml(20, scale=10.0)
        + '<object id="10" type="model"><components><component objectid="20" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
        "</resources>"
        "<build/>"
        "</model>"
    )
    root_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{NS_CORE}" xmlns:p="{NS_P}">'
        "<resources>"
        '<object id="1" type="model"><components><component p:path="/3D/Objects/sub.model" objectid="10" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
        "</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build>'
        "</model>"
    )
    src = _make_3mf(
        tmp_path / "nested_orca.3mf",
        {
            "3D/3dmodel.model": root_xml,
            "3D/Objects/sub.model": sub_xml,
            "Metadata/project_settings.config": '{"printer_model": "Bambu Lab X1 Carbon", "nozzle_diameter": ["0.4"]}',
        },
    )
    out = tmp_path / "nested_orca - CC2.3mf"
    rep = convert_single_3mf(src, out_path=out, force=True)
    assert rep.status == "converted", rep.error
    assert rep.total_triangles == 4, f"H1: expected 4 triangles, got {rep.total_triangles}"
    assert validate_elegoo_3mf(out) == []

    # Also verify structural validator catches dangling component objectid references
    with zipfile.ZipFile(out, "r") as zin:
        items = {n: zin.read(n) for n in zin.namelist()}
    # Corrupt root 3dmodel.model to reference nonexistent objectid="9999" in an existing submodel
    root_doc = etree.fromstring(items["3D/3dmodel.model"])
    comp = root_doc.xpath("//*[local-name()='component']")[0]
    comp.set("objectid", "9999")
    items["3D/3dmodel.model"] = etree.tostring(root_doc, xml_declaration=True, encoding="utf-8")
    broken = tmp_path / "broken_dangling.3mf"
    with zipfile.ZipFile(broken, "w") as zout:
        for n, b in items.items():
            zout.writestr(n, b)
    errs = validate_elegoo_3mf(broken)
    assert errs, "H1: validate_elegoo_3mf failed to detect dangling component objectid=9999"


# ---------------------------------------------------------------------------
# H2: Build-item instances are lost, unbuilt resources introduced, printable lost
# ---------------------------------------------------------------------------
def test_h2_build_instances_unbuilt_resources_and_printable_flag(tmp_path: Path) -> None:
    root_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{NS_CORE}" xmlns:p="{NS_P}">'
        "<resources>"
        + _tetra_mesh_xml(1, scale=10.0)
        + _tetra_mesh_xml(2, scale=10.0)
        + _tetra_mesh_xml(3, scale=10.0)  # NOT in <build>
        + "</resources>"
        "<build>"
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 10 10 0" printable="1"/>'
        '<item objectid="1" transform="1 0 0 0 1 0 0 0 1 50 50 0" printable="1"/>'
        '<item objectid="2" transform="1 0 0 0 1 0 0 0 1 90 90 0" printable="0"/>'
        "</build>"
        "</model>"
    )
    src = _make_3mf(tmp_path / "build_cases.3mf", {"3D/3dmodel.model": root_xml})
    out = tmp_path / "build_cases - CC2.3mf"
    rep = convert_single_3mf(src, out_path=out, force=True)
    assert rep.status == "converted", rep.error

    with zipfile.ZipFile(out, "r") as zf:
        out_root = etree.fromstring(zf.read("3D/3dmodel.model"))
    items = out_root.xpath(".//*[local-name()='build']/*[local-name()='item']")
    assert len(items) == 3, f"H2: expected 3 build items (2 instances of obj1 + 1 of obj2, no unbuilt obj3), got {len(items)}"
    non_printable = [it for it in items if it.get("printable") == "0"]
    assert len(non_printable) == 1, f"H2: printable='0' was lost: {[etree.tostring(i) for i in items]}"


# ---------------------------------------------------------------------------
# H3: Source model units are ignored
# ---------------------------------------------------------------------------
@pytest.mark.parametrize(
    "unit,factor",
    [
        ("inch", 25.4),
        ("centimeter", 10.0),
        ("meter", 1000.0),
        ("foot", 304.8),
        ("micron", 0.001),
        ("millimeter", 1.0),
    ],
)
def test_h3_source_units_normalized_to_millimeters(tmp_path: Path, unit: str, factor: float) -> None:
    root_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="{unit}" xmlns="{NS_CORE}">'
        "<resources>"
        + _tetra_mesh_xml(1, scale=1.0)
        + "</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 2 0 0"/></build>'
        "</model>"
    )
    src = _make_3mf(tmp_path / f"unit_{unit}.3mf", {"3D/3dmodel.model": root_xml})
    out = tmp_path / f"unit_{unit} - CC2.3mf"
    rep = convert_single_3mf(src, out_path=out, force=True)
    assert rep.status == "converted", rep.error

    with zipfile.ZipFile(out, "r") as zf:
        out_root = etree.fromstring(zf.read("3D/3dmodel.model"))
        assert out_root.get("unit") == "millimeter"
        obj_files = [n for n in zf.namelist() if n.startswith("3D/Objects/") and n.endswith(".model")]
        assert obj_files
        sub_root = etree.fromstring(zf.read(obj_files[0]))
        xs = [float(v.get("x", "0")) for v in sub_root.xpath(".//*[local-name()='vertex']")]
    assert max(xs) == pytest.approx(factor, rel=1e-3), f"H3: unit={unit} max x={max(xs)} != {factor}"


# ---------------------------------------------------------------------------
# H5: Sampled Orca bounding boxes can miss extreme geometry
# ---------------------------------------------------------------------------
def test_h5_orca_bounding_box_does_not_miss_un_sampled_extrema(tmp_path: Path) -> None:
    # 8000 vertices where index 1 has x=1000 (off-bed!) and all others are near 0..10
    verts_xml = ['<vertex x="0" y="0" z="0"/>', '<vertex x="1000" y="0" z="0"/>']
    for i in range(2, 8000):
        verts_xml.append(f'<vertex x="{(i % 10):.1f}" y="1" z="1"/>')
    sub_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{NS_CORE}" xmlns:p="{NS_P}">'
        "<resources>"
        '<object id="10" type="model"><mesh>'
        f"<vertices>{''.join(verts_xml)}</vertices>"
        '<triangles><triangle v1="0" v2="1" v3="2"/></triangles>'
        "</mesh></object>"
        "</resources>"
        "<build/>"
        "</model>"
    )
    root_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<model unit="millimeter" xmlns="{NS_CORE}" xmlns:p="{NS_P}">'
        "<resources>"
        '<object id="1" type="model"><components><component p:path="/3D/Objects/sub.model" objectid="10" transform="1 0 0 0 1 0 0 0 1 0 0 0"/></components></object>'
        "</resources>"
        '<build><item objectid="1" transform="1 0 0 0 1 0 0 0 1 128 128 0"/></build>'
        "</model>"
    )
    src = _make_3mf(
        tmp_path / "orca_extrema.3mf",
        {
            "3D/3dmodel.model": root_xml,
            "3D/Objects/sub.model": sub_xml,
            "Metadata/project_settings.config": '{"printer_model": "Bambu Lab X1 Carbon", "nozzle_diameter": ["0.4"]}',
        },
    )
    out = tmp_path / "orca_extrema - CC2.3mf"
    rep = convert_single_3mf(src, out_path=out, force=True)
    assert rep.status == "converted", rep.error
    assert any("build volume" in w.lower() or "exceeds" in w.lower() for w in rep.warnings), (
        f"H5: off-bed x=1000 vertex was missed; warnings={rep.warnings}"
    )
