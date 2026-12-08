"""Reader for UltiMaker Cura 3MF projects."""

import configparser
import zipfile
from typing import Any
from lxml import etree

from cc2conv.mapping.keys_cura import translate_cura_settings
from cc2conv.readers._common import (
    OpcIndex,
    compose_transform_3x4,
    compute_used_extruders,
    get_unit_scale,
    parse_xml_strict,
    scale_transform_translation,
)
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

    opc = OpcIndex(zf.namelist())
    # Parse 3D/3dmodel.model
    model_entry = opc.resolve("3D/3dmodel.model")
    if not model_entry:
        raise ValueError("Cura 3MF missing 3D/3dmodel.model")

    root_xml = parse_xml_strict(zf.read(model_entry), model_entry)
    root_unit_scale = get_unit_scale(root_xml)
    for m_el in root_xml.xpath("./*[local-name()='metadata']"):
        mname = m_el.get("name", "")
        mval = (m_el.text or "").strip()
        if mname:
            ir.metadata[mname] = mval
            if mname == "Application":
                ir.source_app = mval

    build_items: list[tuple[int, str, bool]] = []
    for item_el in root_xml.xpath(".//*[local-name()='build']/*[local-name()='item']"):
        try:
            oid = int(item_el.get("objectid", "0"))
        except Exception:
            continue
        raw_tr = item_el.get("transform", "1 0 0 0 1 0 0 0 1 128 128 0")
        tr = scale_transform_translation(raw_tr, root_unit_scale)
        pr = item_el.get("printable", "1") != "0"
        build_items.append((oid, tr, pr))

    if not build_items:
        raise ValueError("No build items found in Cura 3MF")

    total_tris = 0
    max_ext = max(1, len(extruder_materials))

    # Map mesh objects and component assemblies by ID
    mesh_objects: dict[int, tuple[str, int, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float]]] = {}
    comp_objects: dict[int, tuple[str, list[tuple[int, str]]]] = {}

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
                    ctr = scale_transform_translation(c_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0"), root_unit_scale)
                    comps.append((cid, ctr))
                except Exception:
                    pass
            comp_objects[oid] = (oname, comps)
            continue

        verts: list[tuple[float, float, float]] = []
        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        for v_el in obj_el.xpath(".//*[local-name()='vertex']"):
            x = float(v_el.get("x", "0")) * root_unit_scale
            y = float(v_el.get("y", "0")) * root_unit_scale
            z = float(v_el.get("z", "0")) * root_unit_scale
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

    def _resolve_cura_parts(target_oid: int, parent_tr: str, visited: set[int], seq: list[int]) -> list[MeshPart]:
        if target_oid in visited:
            raise ValueError(f"Cyclic component reference in Cura 3MF: object {target_oid}")
        if target_oid in mesh_objects:
            mname, mext, verts, tris, bmin, bmax = mesh_objects[target_oid]
            seq[0] += 1
            return [
                MeshPart(
                    part_id=seq[0],
                    name=mname,
                    extruder=mext,
                    comp_transform=parent_tr,
                    vertices=verts,
                    triangles=tris,
                    bbox_min=bmin,
                    bbox_max=bmax,
                )
            ]
        if target_oid in comp_objects:
            _, comps = comp_objects[target_oid]
            parts: list[MeshPart] = []
            for cid, ctr in comps:
                parts.extend(_resolve_cura_parts(cid, compose_transform_3x4(parent_tr, ctr), visited | {target_oid}, seq))
            return parts
        raise ValueError(f"Dangling reference in Cura 3MF: object {target_oid}")

    used_obj_ids: set[int] = set()
    next_synth_id = max([oid for oid, *_ in build_items] + list(mesh_objects.keys()) + list(comp_objects.keys()) + [0]) + 1

    for oid, b_tr, b_print in build_items:
        seq = [0]
        parts = _resolve_cura_parts(oid, "1 0 0 0 1 0 0 0 1 0 0 0", set(), seq)
        if not parts:
            continue
        if oid in used_obj_ids:
            scene_oid = next_synth_id
            next_synth_id += 1
        else:
            scene_oid = oid
        used_obj_ids.add(scene_oid)
        obj_name = comp_objects[oid][0] if oid in comp_objects else parts[0].name
        obj_ext = parts[0].extruder
        for pt in parts:
            total_tris += len(pt.triangles)
        sc = SceneObject(obj_id=scene_oid, name=obj_name, extruder=obj_ext, item_transform=b_tr, printable=b_print, parts=parts)
        ir.objects.append(sc)

    if not ir.objects:
        raise ValueError("No mesh objects found in Cura 3MF")

    used_extruders = compute_used_extruders(ir)
    palette = ["#8E9091", "#1A1A1A", "#D32F2F", "#FDD835"]
    for i in range(max_ext):
        mat_name = extruder_materials[i][0] if i < len(extruder_materials) else "PLA"
        ir.filaments.append(
            FilamentSlot(
                index=i + 1,
                material=mat_name or "PLA",
                colour=palette[i % len(palette)],
                source_profile=mat_name,
                used=(i + 1) in used_extruders,
            )
        )

    thumb_entry = opc.resolve("Metadata/thumbnail.png")
    thumb = zf.read(thumb_entry) if thumb_entry else b""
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
