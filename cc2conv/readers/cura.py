"""Reader for UltiMaker Cura 3MF projects."""

import configparser
import zipfile
from typing import Any
from lxml import etree

from cc2conv.mapping.keys_cura import translate_cura_settings
from cc2conv.model.project import (
    FilamentSlot,
    MeshPart,
    PlateInfo,
    ProjectIR,
    SceneObject,
)


def _parse_cura_cfg(raw: bytes) -> dict[str, str]:
    cp = configparser.ConfigParser(interpolation=None)
    text = raw.decode("utf-8", errors="ignore")
    try:
        cp.read_string(text)
    except Exception:
        return {}
    out: dict[str, str] = {}
    if cp.has_section("values"):
        for k, v in cp.items("values"):
            out[k.strip()] = v.strip()
    if cp.has_section("general"):
        for k, v in cp.items("general"):
            out[f"_general_{k.strip()}"] = v.strip()
    if cp.has_section("metadata"):
        for k, v in cp.items("metadata"):
            out[f"_meta_{k.strip()}"] = v.strip()
    return out


def read_cura_3mf(zf: zipfile.ZipFile, source_path: str) -> ProjectIR:
    ir = ProjectIR(source_path=source_path, source_format="cura", source_app="UltiMaker Cura")
    ir.report.source_file = source_path
    names = set(zf.namelist())

    cura_values: dict[str, str] = {}
    extruder_materials: list[tuple[str, str]] = []

    for n in sorted(names):
        if n.lower().startswith("cura/") and n.lower().endswith(".cfg"):
            vals = _parse_cura_cfg(zf.read(n))
            for k, v in vals.items():
                if not k.startswith("_"):
                    cura_values[k] = v
            g_name = vals.get("_general_name", "")
            m_type = vals.get("_meta_type", "")
            if m_type == "material" or "pla" in g_name.lower() or "petg" in g_name.lower() or "abs" in g_name.lower():
                extruder_materials.append((g_name, vals.get("default_material_print_temperature", "")))
            if vals.get("_meta_type") == "machine" and g_name:
                ir.source_printer = g_name

    if ir.source_printer == "Generic":
        ir.source_printer = "UltiMaker / Cura Printer"

    if "machine_nozzle_size" in cura_values:
        try:
            ir.source_nozzle = float(cura_values["machine_nozzle_size"])
        except Exception:
            ir.source_nozzle = 0.4

    ir.source_settings = translate_cura_settings(cura_values)
    ir.changed_keys = set(ir.source_settings.keys())

    # Parse 3D/3dmodel.model
    model_entry = next((n for n in names if n.lower() == "3d/3dmodel.model"), None)
    if not model_entry:
        raise ValueError("Cura 3MF missing 3D/3dmodel.model")

    root_xml = etree.fromstring(zf.read(model_entry), parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
    for m_el in root_xml.xpath("./*[local-name()='metadata']"):
        mname = m_el.get("name", "")
        mval = (m_el.text or "").strip()
        if mname:
            ir.metadata[mname] = mval
            if mname == "Application":
                ir.source_app = mval

    build_map: dict[int, str] = {}
    for item_el in root_xml.xpath(".//*[local-name()='build']/*[local-name()='item']"):
        try:
            oid = int(item_el.get("objectid", "0"))
            build_map[oid] = item_el.get("transform", "1 0 0 0 1 0 0 0 1 128 128 0")
        except Exception:
            pass

    total_tris = 0
    max_ext = max(1, len(extruder_materials))

    # Map mesh objects by ID in case Cura uses component assemblies
    mesh_objects: dict[int, tuple[str, int, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float]]] = {}
    comp_objects: list[tuple[int, str, list[tuple[int, str]]]] = []

    for obj_el in root_xml.xpath("./*[local-name()='resources']/*[local-name()='object']"):
        try:
            oid = int(obj_el.get("id", "0"))
        except Exception:
            continue
        oname = obj_el.get("name") or f"Object_{oid}"
        ext_num = 1
        for m_el in obj_el.xpath(".//*[local-name()='metadata']"):
            mk = (m_el.get("name") or m_el.get("key") or "").lower()
            if "extruder" in mk:
                try:
                    ext_num = int((m_el.text or m_el.get("value") or "0").strip()) + 1
                except Exception:
                    ext_num = 1
        max_ext = max(max_ext, ext_num)

        comp_els = obj_el.xpath(".//*[local-name()='component']")
        if comp_els:
            comps = []
            for c_el in comp_els:
                try:
                    cid = int(c_el.get("objectid", "0"))
                    ctr = c_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0")
                    comps.append((cid, ctr))
                except Exception:
                    pass
            comp_objects.append((oid, oname, comps))
            continue

        verts: list[tuple[float, float, float]] = []
        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        for v_el in obj_el.xpath(".//*[local-name()='vertex']"):
            x = float(v_el.get("x", "0"))
            y = float(v_el.get("y", "0"))
            z = float(v_el.get("z", "0"))
            verts.append((x, y, z))
            if x < min_x:
                min_x = x
            if x > max_x:
                max_x = x
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y
            if z < min_z:
                min_z = z
            if z > max_z:
                max_z = z

        tris: list[dict[str, Any]] = []
        for t_el in obj_el.xpath(".//*[local-name()='triangle']"):
            tris.append(
                {
                    "v1": int(t_el.get("v1", "0")),
                    "v2": int(t_el.get("v2", "0")),
                    "v3": int(t_el.get("v3", "0")),
                }
            )
        if tris:
            bmin = (min_x, min_y, min_z) if min_x != float("inf") else (0.0, 0.0, 0.0)
            bmax = (max_x, max_y, max_z) if max_x != float("-inf") else (10.0, 10.0, 10.0)
            mesh_objects[oid] = (oname, ext_num, verts, tris, bmin, bmax)

    used_in_comp: set[int] = set()
    for oid, oname, comps in comp_objects:
        b_tr = build_map.get(oid, "1 0 0 0 1 0 0 0 1 128 128 0")
        sc = SceneObject(obj_id=oid, name=oname, extruder=1, item_transform=b_tr)
        for cid, ctr in comps:
            if cid in mesh_objects:
                used_in_comp.add(cid)
                mname, mext, verts, tris, bmin, bmax = mesh_objects[cid]
                total_tris += len(tris)
                sc.parts.append(
                    MeshPart(
                        part_id=cid,
                        name=mname,
                        extruder=mext,
                        comp_transform=ctr,
                        vertices=verts,
                        triangles=tris,
                        bbox_min=bmin,
                        bbox_max=bmax,
                    )
                )
        if sc.parts:
            ir.objects.append(sc)

    for oid, (mname, mext, verts, tris, bmin, bmax) in mesh_objects.items():
        if oid in used_in_comp:
            continue
        b_tr = build_map.get(oid, "1 0 0 0 1 0 0 0 1 128 128 0")
        total_tris += len(tris)
        sc = SceneObject(obj_id=oid, name=mname, extruder=mext, item_transform=b_tr)
        sc.parts.append(
            MeshPart(
                part_id=oid,
                name=mname,
                extruder=mext,
                vertices=verts,
                triangles=tris,
                bbox_min=bmin,
                bbox_max=bmax,
            )
        )
        ir.objects.append(sc)

    if not ir.objects:
        raise ValueError("No mesh objects found in Cura 3MF")

    palette = ["#8E9091", "#1A1A1A", "#D32F2F", "#FDD835"]
    for i in range(max_ext):
        mat_name = extruder_materials[i][0] if i < len(extruder_materials) else "PLA"
        ir.filaments.append(
            FilamentSlot(
                index=i + 1,
                material=mat_name or "PLA",
                colour=palette[i % len(palette)],
                source_profile=mat_name,
                used=True,
            )
        )

    thumb = zf.read("Metadata/thumbnail.png") if "Metadata/thumbnail.png" in names else b""
    ir.plates = [
        PlateInfo(
            plate_id=1,
            name="Plate 1",
            object_ids=[o.obj_id for o in ir.objects],
            thumbnail_png=thumb,
            small_thumbnail_png=thumb,
        )
    ]
    ir.report.source_app = ir.source_app
    ir.report.source_printer = ir.source_printer
    ir.report.source_nozzle = ir.source_nozzle
    ir.report.total_objects = len(ir.objects)
    ir.report.total_triangles = total_tris
    return ir
