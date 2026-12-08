"""Reader for plain / geometry-only 3MF files (CAD exports, FreeCAD, JSCAD, Fusion 360, Printables, Thingiverse)."""

import zipfile
from typing import Any
from lxml import etree

from cc2conv.mapping.filament import normalize_hex_colour
from cc2conv.model.project import (
    FilamentSlot,
    MeshPart,
    PlateInfo,
    ProjectIR,
    SceneObject,
)

from cc2conv.readers._common import (
    NS_P,
    OpcIndex,
    compose_transform_3x4,
    compute_used_extruders,
    get_unit_scale,
    parse_xml_strict,
    scale_transform_translation,
)


def _extruder_to_paint_nibble(ext_1based: int) -> str:
    """Convert 1-based extruder index to Orca/Elegoo TriangleSelector paint_color hex nibble."""
    if ext_1based <= 0:
        return ""
    if ext_1based == 1:
        return "4"
    if ext_1based == 2:
        return "8"
    hi = ext_1based - 3
    return f"{hi:X}C"


def _parse_model_meshes(
    raw_xml: bytes,
    mat_id_to_extruder: dict[tuple[str, str], int],
    label: str = "3MF model",
) -> tuple[
    dict[int, tuple[str, int, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int]],
    dict[int, tuple[str, list[tuple[str, int, str]]]],
    float,
]:
    root = parse_xml_strict(raw_xml, label)
    unit_scale = get_unit_scale(root)
    meshes: dict[
        int,
        tuple[str, int, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int],
    ] = {}
    comps_map: dict[int, tuple[str, list[tuple[str, int, str]]]] = {}

    for obj_el in root.xpath("./*[local-name()='resources']/*[local-name()='object']"):
        try:
            oid = int(obj_el.get("id", "0"))
        except Exception:
            continue
        oname = obj_el.get("name") or f"Object_{oid}"
        obj_pid = obj_el.get("pid", "")
        obj_pindex = obj_el.get("pindex", "0")
        obj_ext = mat_id_to_extruder.get((obj_pid, obj_pindex), 1)

        comp_els = obj_el.xpath(".//*[local-name()='component']")
        if comp_els:
            c_items: list[tuple[str, int, str]] = []
            for c_el in comp_els:
                cpath = (c_el.get(f"{{{NS_P}}}path") or c_el.get("path") or "").lstrip("/")
                try:
                    cid = int(c_el.get("objectid", "0"))
                except Exception:
                    cid = 1
                ctr = scale_transform_translation(c_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0"), unit_scale)
                c_items.append((cpath, cid, ctr))
            comps_map[oid] = (oname, c_items)
            continue

        verts: list[tuple[float, float, float]] = []
        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        for v_el in obj_el.xpath(".//*[local-name()='vertex']"):
            x = float(v_el.get("x", "0").replace(",", ".")) * unit_scale
            y = float(v_el.get("y", "0").replace(",", ".")) * unit_scale
            z = float(v_el.get("z", "0").replace(",", ".")) * unit_scale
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
        painted_cnt = 0
        for t_el in obj_el.xpath(".//*[local-name()='triangle']"):
            t_dict: dict[str, Any] = {
                "v1": int(t_el.get("v1", "0")),
                "v2": int(t_el.get("v2", "0")),
                "v3": int(t_el.get("v3", "0")),
            }
            pc = t_el.get("paint_color") or t_el.get("mmu_segmentation")
            if pc:
                t_dict["paint_color"] = pc
                painted_cnt += 1
            else:
                t_pid = t_el.get("pid") or obj_pid
                t_p1 = t_el.get("p1")
                if t_pid and t_p1 is not None:
                    ext = mat_id_to_extruder.get((t_pid, t_p1), obj_ext)
                    if ext != obj_ext:
                        nib = _extruder_to_paint_nibble(ext)
                        if nib:
                            t_dict["paint_color"] = nib
                            painted_cnt += 1
            tris.append(t_dict)

        if tris:
            bmin = (min_x, min_y, min_z) if min_x != float("inf") else (0.0, 0.0, 0.0)
            bmax = (max_x, max_y, max_z) if max_x != float("-inf") else (10.0, 10.0, 10.0)
            meshes[oid] = (oname, obj_ext, verts, tris, bmin, bmax, painted_cnt)

    return meshes, comps_map, unit_scale


def read_plain_3mf(zf: zipfile.ZipFile, source_path: str) -> ProjectIR:
    ir = ProjectIR(source_path=source_path, source_format="plain", source_app="Standard 3MF")
    ir.report.source_file = source_path
    opc = OpcIndex(zf.namelist())

    # Locate primary .model file (case-insensitive: 3D/3dmodel.model, 3D/3DModel.model, or any *.model)
    model_entry = opc.resolve("3D/3dmodel.model")
    if not model_entry:
        model_entry = next((n for n in sorted(opc.names) if n.lower().endswith(".model")), None)
    if not model_entry:
        raise ValueError("Archive contains no .model file")

    raw_root = zf.read(model_entry)
    root_xml = parse_xml_strict(raw_root, model_entry)
    root_unit_scale = get_unit_scale(root_xml)

    for m_el in root_xml.xpath("./*[local-name()='metadata']"):
        mname = m_el.get("name", "")
        mval = (m_el.text or "").strip()
        if mname:
            ir.metadata[mname] = mval
            if mname == "Application" and mval:
                ir.source_app = mval

    # Check for 3MF Core <basematerials> or Materials extension <colorgroup>
    colours_list: list[str] = []
    mat_id_to_extruder: dict[tuple[str, str], int] = {}

    for bm_el in root_xml.xpath("./*[local-name()='resources']/*[local-name()='basematerials']"):
        bm_id = bm_el.get("id", "")
        for idx, base_el in enumerate(bm_el.xpath("./*[local-name()='base']")):
            dcol = normalize_hex_colour(base_el.get("displaycolor", "#8E9091"))
            if dcol not in colours_list:
                colours_list.append(dcol)
            ext_idx = colours_list.index(dcol) + 1
            mat_id_to_extruder[(bm_id, str(idx))] = ext_idx

    for cg_el in root_xml.xpath("./*[local-name()='resources']/*[local-name()='colorgroup']"):
        cg_id = cg_el.get("id", "")
        for idx, col_el in enumerate(cg_el.xpath("./*[local-name()='color']")):
            dcol = normalize_hex_colour(col_el.get("color", "#8E9091"))
            if dcol not in colours_list:
                colours_list.append(dcol)
            ext_idx = colours_list.index(dcol) + 1
            mat_id_to_extruder[(cg_id, str(idx))] = ext_idx

    if not colours_list:
        colours_list = ["#8E9091"]

    for idx, col in enumerate(colours_list, start=1):
        ir.filaments.append(
            FilamentSlot(
                index=idx,
                material="PLA",
                subtype="Basic",
                colour=col,
                used=True,
            )
        )

    # Parse ordered build items (preserving repeated instances, transforms, UUIDs, and printable flags)
    build_items: list[tuple[int, str, str, bool]] = []
    for item_el in root_xml.xpath(".//*[local-name()='build']/*[local-name()='item']"):
        try:
            oid = int(item_el.get("objectid", "0"))
        except Exception:
            continue
        raw_tr = item_el.get("transform", "1 0 0 0 1 0 0 0 1 128 128 0")
        tr = scale_transform_translation(raw_tr, root_unit_scale)
        iuuid = item_el.get(f"{{{NS_P}}}UUID") or item_el.get("UUID") or ""
        pr = item_el.get("printable", "1") != "0"
        build_items.append((oid, tr, iuuid, pr))

    if not build_items:
        raise ValueError("No build items found in 3MF file")

    root_meshes, root_comps, _ = _parse_model_meshes(raw_root, mat_id_to_extruder, model_entry)
    parsed_models: dict[str, tuple[dict[int, Any], dict[int, Any], float]] = {
        model_entry: (root_meshes, root_comps, root_unit_scale)
    }

    def _get_model(path: str) -> tuple[dict[int, Any], dict[int, Any], float]:
        actual = opc.resolve(path)
        if not actual:
            raise ValueError(f"Dangling component model path: {path}")
        if actual not in parsed_models:
            parsed_models[actual] = _parse_model_meshes(zf.read(actual), mat_id_to_extruder, actual)
        return parsed_models[actual]

    def _resolve_parts(
        cur_path: str,
        target_oid: int,
        parent_tr: str,
        visited: set[tuple[str, int]],
        part_counter: list[int],
    ) -> list[MeshPart]:
        key = (cur_path, target_oid)
        if key in visited:
            raise ValueError(f"Cyclic component reference detected at {cur_path}#{target_oid}")
        meshes, comps, _ = _get_model(cur_path)
        if target_oid in meshes:
            mname, mext, verts, tris, bmin, bmax, pcnt = meshes[target_oid]
            part_counter[0] += 1
            return [
                MeshPart(
                    part_id=part_counter[0],
                    name=mname,
                    extruder=mext,
                    comp_transform=parent_tr,
                    vertices=verts,
                    triangles=tris,
                    painted=pcnt > 0,
                    painted_triangles_count=pcnt,
                    bbox_min=bmin,
                    bbox_max=bmax,
                )
            ]
        if target_oid in comps:
            _, c_items = comps[target_oid]
            next_visited = visited | {key}
            resolved: list[MeshPart] = []
            for cpath, cid, ctr in c_items:
                next_path = cpath if cpath else cur_path
                composed = compose_transform_3x4(parent_tr, ctr)
                resolved.extend(_resolve_parts(next_path, cid, composed, next_visited, part_counter))
            return resolved
        raise ValueError(f"Dangling component/build reference: {cur_path}#{target_oid}")

    total_tris = 0
    total_painted = 0
    used_obj_ids: set[int] = set()
    next_synth_id = max([oid for oid, *_ in build_items] + [0]) + 1

    for oid, b_tr, b_uuid, b_print in build_items:
        part_counter = [0]
        parts = _resolve_parts(model_entry, oid, "1 0 0 0 1 0 0 0 1 0 0 0", set(), part_counter)
        if not parts:
            continue
        if oid in used_obj_ids:
            scene_oid = next_synth_id
            next_synth_id += 1
        else:
            scene_oid = oid
        used_obj_ids.add(scene_oid)

        _, comps_root, _ = parsed_models[model_entry]
        if oid in comps_root:
            obj_name = comps_root[oid][0]
            obj_ext = parts[0].extruder
        else:
            obj_name = parts[0].name
            obj_ext = parts[0].extruder

        for pt in parts:
            total_tris += len(pt.triangles)
            total_painted += pt.painted_triangles_count

        sc = SceneObject(
            obj_id=scene_oid,
            name=obj_name,
            extruder=obj_ext,
            item_transform=b_tr,
            item_uuid=b_uuid,
            printable=b_print,
            parts=parts,
        )
        ir.objects.append(sc)

    if not ir.objects or total_tris == 0:
        raise ValueError("No valid 3D mesh geometry found in 3MF file")

    used_extruders = compute_used_extruders(ir)
    for slot in ir.filaments:
        slot.used = slot.index in used_extruders

    thumb = b""
    for tn in ("Metadata/thumbnail.png", "Thumbnails/thumbnail.png", "Metadata/plate_1.png"):
        resolved_tn = opc.resolve(tn)
        if resolved_tn:
            thumb = zf.read(resolved_tn)
            break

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
    ir.report.painted_triangles = total_painted
    return ir
