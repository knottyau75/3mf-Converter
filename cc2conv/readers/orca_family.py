"""Reader for Bambu Studio, OrcaSlicer, Creality Print, Anycubic Slicer Next, Snapmaker Orca, and ElegooSlicer 3MFs."""

import io
import json
import zipfile
from pathlib import Path
from typing import Any
from lxml import etree

from cc2conv.model.project import (
    FilamentSlot,
    MeshPart,
    PlateInfo,
    ProjectIR,
    SceneObject,
)

import re
from cc2conv.readers._common import (
    NS_P,
    OpcIndex,
    _extruders_from_paint,
    compose_transform_3x4,
    compute_used_extruders,
    get_unit_scale,
    parse_xml_strict,
    scale_transform_translation,
)


def _get_submodel_unit_scale(raw_xml: bytes) -> float:
    m = re.search(rb'<model\b[^>]*?\bunit="([^"]+)"', raw_xml[:2048])
    if not m:
        return 1.0
    unit = m.group(1).decode("utf-8", errors="ignore").strip().lower()
    from cc2conv.readers._common import UNIT_TO_MM

    if unit not in UNIT_TO_MM:
        raise ValueError(f"Unsupported 3MF submodel unit: {unit!r}")
    return UNIT_TO_MM[unit]


def _scan_submodel_stats(
    raw_xml: bytes, target_obj_id: int | None = None, unit_scale: float = 1.0
) -> tuple[tuple[float, float, float], tuple[float, float, float], int, int]:
    """
    Exact streaming byte-level regex scan of a sub-model XML (`3D/Objects/*.model`) to compute:
    (bbox_min, bbox_max, triangle_count, painted_triangle_count) without building a DOM or sampling.
    """
    start, end = 0, len(raw_xml)
    found = target_obj_id is None
    if target_obj_id is not None:
        obj_re = re.compile(rb'<object\b[^>]*?\bid="(\d+)"[^>]*>')
        close_re = re.compile(rb"</object\s*>")
        for m in obj_re.finditer(raw_xml):
            try:
                oid = int(m.group(1))
            except Exception:
                continue
            if oid != target_obj_id:
                continue
            found = True
            start = m.start()
            if not m.group(0).endswith(b"/>"):
                close = close_re.search(raw_xml, m.end())
                if close:
                    end = close.end()
            break

    if not found:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), 0, 0

    tris = raw_xml.count(b"<triangle ", start, end)
    painted = raw_xml.count(b'paint_color="', start, end) + raw_xml.count(b'mmu_segmentation="', start, end)
    vertex_total = raw_xml.count(b"<vertex ", start, end)
    if not vertex_total:
        return (0.0, 0.0, 0.0), (0.0, 0.0, 0.0), tris, painted

    v_re = re.compile(rb'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"')
    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    any_v = False
    for m in v_re.finditer(raw_xml, start, end):
        try:
            x = float(m.group(1)) * unit_scale
            y = float(m.group(2)) * unit_scale
            z = float(m.group(3)) * unit_scale
        except Exception:
            continue
        any_v = True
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
    if not any_v:
        return (0.0, 0.0, 0.0), (10.0, 10.0, 10.0), tris, painted
    return (min_x, min_y, min_z), (max_x, max_y, max_z), tris, painted


def _extract_inline_mesh_from_element(
    obj_el: etree._Element, unit_scale: float = 1.0
) -> tuple[list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int]:
    """Extract vertices and triangles from an `<object>` element, scaling coordinates to millimeters."""
    verts: list[tuple[float, float, float]] = []
    tris: list[dict[str, Any]] = []
    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    painted_cnt = 0

    for v_el in obj_el.xpath(".//*[local-name()='vertex']"):
        x = float(v_el.get("x", "0")) * unit_scale
        y = float(v_el.get("y", "0")) * unit_scale
        z = float(v_el.get("z", "0")) * unit_scale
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
        ps = t_el.get("paint_supports")
        if ps:
            t_dict["paint_supports"] = ps
        pseam = t_el.get("paint_seam")
        if pseam:
            t_dict["paint_seam"] = pseam
        tris.append(t_dict)

    if min_x == float("inf"):
        bmin, bmax = (0.0, 0.0, 0.0), (10.0, 10.0, 10.0)
    else:
        bmin, bmax = (min_x, min_y, min_z), (max_x, max_y, max_z)
    return verts, tris, bmin, bmax, painted_cnt


def read_orca_family_3mf(zf: zipfile.ZipFile, source_path: str) -> ProjectIR:
    ir = ProjectIR(source_path=source_path, source_format="orca_family")
    ir.report.source_file = source_path
    opc = OpcIndex(zf.namelist())

    # 1. Read Metadata/project_settings.config (case-insensitive OPC lookup)
    cfg: dict[str, Any] = {}
    proj_cfg_entry = opc.resolve("Metadata/project_settings.config")
    if proj_cfg_entry:
        try:
            raw_cfg = zf.read(proj_cfg_entry).decode("utf-8", errors="ignore")
            cfg = json.loads(raw_cfg)
        except Exception:
            cfg = {}
    ir.source_settings = cfg

    # Parse changed_keys from different_settings_to_system
    diffs = cfg.get("different_settings_to_system", [])
    if isinstance(diffs, list):
        for d_item in diffs:
            if isinstance(d_item, str) and d_item:
                for k in d_item.split(";"):
                    k = k.strip()
                    if k:
                        ir.changed_keys.add(k)

    # Identify source printer, nozzle, bed
    ir.source_printer = str(cfg.get("printer_model") or cfg.get("printer_settings_id") or "Bambu / Orca Printer")
    if "Elegoo Centauri Carbon 2" in ir.source_printer:
        ir.already_cc2 = True

    noz = cfg.get("nozzle_diameter", ["0.4"])
    if isinstance(noz, list) and noz:
        try:
            ir.source_nozzle = float(noz[0])
        except Exception:
            ir.source_nozzle = 0.4
    elif noz:
        try:
            ir.source_nozzle = float(noz)
        except Exception:
            ir.source_nozzle = 0.4

    ir.source_bed_type = str(cfg.get("curr_bed_type") or cfg.get("default_bed_type") or "Textured PEI Plate")

    # 2. Extract filaments
    colours = cfg.get("filament_colour") or cfg.get("default_filament_colour") or ["#8E9091"]
    if not isinstance(colours, list):
        colours = [str(colours)]
    ftypes = cfg.get("filament_type") or ["PLA"] * len(colours)
    if not isinstance(ftypes, list):
        ftypes = [str(ftypes)] * len(colours)
    fprofiles = cfg.get("filament_settings_id") or [""] * len(colours)
    if not isinstance(fprofiles, list):
        fprofiles = [str(fprofiles)] * len(colours)
    fids = cfg.get("filament_ids") or [""] * len(colours)
    if not isinstance(fids, list):
        fids = [str(fids)] * len(colours)
    fvendors = cfg.get("filament_vendor") or ["Generic"] * len(colours)
    if not isinstance(fvendors, list):
        fvendors = [str(fvendors)] * len(colours)

    num_fils = max(len(colours), len(ftypes), 1)
    for i in range(num_fils):
        col = colours[i] if i < len(colours) else "#8E9091"
        mat = ftypes[i] if i < len(ftypes) else "PLA"
        prof = fprofiles[i] if i < len(fprofiles) else ""
        fid = fids[i] if i < len(fids) else ""
        vend = fvendors[i] if i < len(fvendors) else "Generic"
        ir.filaments.append(
            FilamentSlot(
                index=i + 1,
                material=str(mat),
                colour=str(col),
                vendor=str(vend),
                source_profile=str(prof),
                source_id=str(fid),
                used=True,
            )
        )

    # 3. Parse Metadata/model_settings.config if present (for object/part names, extruders, overrides, plates)
    obj_meta_map: dict[int, dict[str, Any]] = {}
    part_meta_map: dict[tuple[int, int], dict[str, Any]] = {}
    plates_list: list[PlateInfo] = []

    ms_entry = opc.resolve("Metadata/model_settings.config")
    if ms_entry:
        try:
            ms_root = parse_xml_strict(zf.read(ms_entry), ms_entry)
            for o_el in ms_root.xpath("./object"):
                oid = int(o_el.get("id", "0"))
                o_info: dict[str, Any] = {"overrides": {}}
                for m_el in o_el.xpath("./metadata"):
                    k = m_el.get("key", "")
                    v = m_el.get("value", "")
                    if k == "name":
                        o_info["name"] = v
                    elif k == "extruder":
                        try:
                            o_info["extruder"] = int(v)
                        except Exception:
                            o_info["extruder"] = 1
                    elif k:
                        o_info["overrides"][k] = v
                obj_meta_map[oid] = o_info

                for p_el in o_el.xpath("./part"):
                    pid = int(p_el.get("id", "0"))
                    p_info: dict[str, Any] = {
                        "subtype": p_el.get("subtype", "normal_part"),
                        "overrides": {},
                    }
                    for pm_el in p_el.xpath("./metadata"):
                        pk = pm_el.get("key", "")
                        pv = pm_el.get("value", "")
                        if pk == "name":
                            p_info["name"] = pv
                        elif pk == "extruder":
                            try:
                                p_info["extruder"] = int(pv)
                            except Exception:
                                p_info["extruder"] = 1
                        elif pk == "matrix":
                            p_info["matrix"] = pv
                        elif pk and not pk.startswith("source_"):
                            p_info["overrides"][pk] = pv
                    part_meta_map[(oid, pid)] = p_info

            for pl_el in ms_root.xpath("./plate"):
                p_meta = {m.get("key", ""): m.get("value", "") for m in pl_el.xpath("./metadata")}
                try:
                    pl_id = int(p_meta.get("plater_id", str(len(plates_list) + 1)))
                except Exception:
                    pl_id = len(plates_list) + 1
                inst_oids = []
                for mi in pl_el.xpath("./model_instance"):
                    mi_meta = {m.get("key", ""): m.get("value", "") for m in mi.xpath("./metadata")}
                    if "object_id" in mi_meta:
                        try:
                            inst_oids.append(int(mi_meta["object_id"]))
                        except Exception:
                            pass

                t_main = p_meta.get("thumbnail_file") or f"Metadata/plate_{pl_id}.png"
                t_small = f"Metadata/plate_{pl_id}_small.png"
                t_top = p_meta.get("top_file") or f"Metadata/top_{pl_id}.png"
                t_pick = p_meta.get("pick_file") or f"Metadata/pick_{pl_id}.png"
                t_nl = p_meta.get("thumbnail_no_light_file") or f"Metadata/plate_no_light_{pl_id}.png"

                t_main_p = opc.resolve(t_main)
                t_small_p = opc.resolve(t_small)
                t_top_p = opc.resolve(t_top)
                t_pick_p = opc.resolve(t_pick)
                t_nl_p = opc.resolve(t_nl)

                plates_list.append(
                    PlateInfo(
                        plate_id=pl_id,
                        name=p_meta.get("plater_name", ""),
                        object_ids=inst_oids,
                        thumbnail_png=zf.read(t_main_p) if t_main_p else b"",
                        small_thumbnail_png=zf.read(t_small_p) if t_small_p else b"",
                        top_png=zf.read(t_top_p) if t_top_p else b"",
                        pick_png=zf.read(t_pick_p) if t_pick_p else b"",
                        no_light_png=zf.read(t_nl_p) if t_nl_p else b"",
                    )
                )
        except Exception:
            pass

    # 4. Parse root 3D/3dmodel.model
    model_entry = opc.resolve("3D/3dmodel.model")
    if not model_entry:
        raise ValueError("3MF archive is missing 3D/3dmodel.model")

    root_xml = parse_xml_strict(zf.read(model_entry), model_entry)
    root_unit_scale = get_unit_scale(root_xml)
    for m_el in root_xml.xpath("./*[local-name()='metadata']"):
        mname = m_el.get("name", "")
        mval = (m_el.text or "").strip()
        if mname:
            ir.metadata[mname] = mval
            if mname == "Application":
                ir.source_app = mval

    if ir.source_app == "Generic 3MF":
        ir.source_app = "BambuStudio / OrcaSlicer"

    # Build item list (ordered, preserving repeated instances, transforms, UUIDs, and printable flags)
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
        raise ValueError("No build items found in 3MF archive")

    root_obj_by_id: dict[int, etree._Element] = {}
    for obj_el in root_xml.xpath("./*[local-name()='resources']/*[local-name()='object']"):
        try:
            root_obj_by_id[int(obj_el.get("id", "0"))] = obj_el
        except Exception:
            continue

    submodel_cache: dict[str, bytes] = {}
    submodel_dom_cache: dict[str, tuple[etree._Element, dict[int, etree._Element], float]] = {}
    submodel_stats_cache: dict[tuple[str, int], tuple[tuple[float, float, float], tuple[float, float, float], int, int]] = {}

    def _get_submodel_raw(actual_path: str) -> bytes:
        if actual_path not in submodel_cache:
            submodel_cache[actual_path] = zf.read(actual_path)
        return submodel_cache[actual_path]

    def _get_submodel_dom(actual_path: str) -> tuple[etree._Element, dict[int, etree._Element], float]:
        if actual_path not in submodel_dom_cache:
            raw = _get_submodel_raw(actual_path)
            doc = parse_xml_strict(raw, actual_path)
            uscale = get_unit_scale(doc)
            omap: dict[int, etree._Element] = {}
            for o in doc.xpath("./*[local-name()='resources']/*[local-name()='object']"):
                try:
                    omap[int(o.get("id", "0"))] = o
                except Exception:
                    continue
            submodel_dom_cache[actual_path] = (doc, omap, uscale)
        return submodel_dom_cache[actual_path]

    def _resolve_component_parts(
        cur_path: str,
        target_oid: int,
        parent_tr: str,
        p_meta: dict[str, Any],
        pt_name: str,
        pt_ext: int,
        visited: set[tuple[str, int]],
        part_seq: list[int],
    ) -> list[MeshPart]:
        if (cur_path, target_oid) in visited:
            raise ValueError(f"Cyclic component reference detected at {cur_path}#{target_oid}")
        next_visited = visited | {(cur_path, target_oid)}

        if cur_path == model_entry:
            target_el = root_obj_by_id.get(target_oid)
            if target_el is None:
                raise ValueError(f"Dangling component reference: {cur_path}#{target_oid}")
            uscale = root_unit_scale
        else:
            _, omap, uscale = _get_submodel_dom(cur_path)
            target_el = omap.get(target_oid)
            if target_el is None:
                raise ValueError(f"Dangling component reference: {cur_path}#{target_oid}")

        nested_comps = target_el.xpath("./*[local-name()='components']/*[local-name()='component']")
        if nested_comps:
            resolved: list[MeshPart] = []
            for nc_el in nested_comps:
                nc_path_raw = (nc_el.get(f"{{{NS_P}}}path") or nc_el.get("path") or "").lstrip("/")
                if nc_path_raw:
                    nc_actual = opc.resolve(nc_path_raw)
                    if not nc_actual:
                        raise ValueError(f"Dangling component model path: {nc_path_raw}")
                else:
                    nc_actual = cur_path
                try:
                    nc_oid = int(nc_el.get("objectid", "0"))
                except Exception as exc:
                    raise ValueError(f"Invalid component objectid in {cur_path}") from exc
                nc_tr = scale_transform_translation(
                    nc_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0"),
                    uscale,
                )
                composed_tr = compose_transform_3x4(parent_tr, nc_tr)
                resolved.extend(
                    _resolve_component_parts(
                        nc_actual,
                        nc_oid,
                        composed_tr,
                        p_meta,
                        pt_name,
                        pt_ext,
                        next_visited,
                        part_seq,
                    )
                )
            return resolved

        verts, tris, bmin, bmax, p_cnt = _extract_inline_mesh_from_element(target_el, unit_scale=uscale)
        if not tris:
            return []
        part_seq[0] += 1
        return [
            MeshPart(
                part_id=part_seq[0],
                name=pt_name,
                subtype=p_meta.get("subtype", "normal_part"),
                extruder=pt_ext,
                matrix=p_meta.get("matrix", "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"),
                comp_transform=parent_tr,
                vertices=verts,
                triangles=tris,
                painted=p_cnt > 0,
                painted_triangles_count=p_cnt,
                overrides=dict(p_meta.get("overrides", {})),
                bbox_min=bmin,
                bbox_max=bmax,
            )
        ]

    total_tris = 0
    total_painted = 0
    used_obj_ids: set[int] = set()
    next_synth_id = max([oid for oid, *_ in build_items] + list(root_obj_by_id.keys()) + [0]) + 1
    extra_plate_oids: dict[int, list[int]] = {}

    for oid, b_tr, b_uuid, b_print in build_items:
        obj_el = root_obj_by_id.get(oid)
        if obj_el is None:
            raise ValueError(f"Dangling build item objectid={oid}")

        if oid in used_obj_ids:
            scene_oid = next_synth_id
            next_synth_id += 1
            extra_plate_oids.setdefault(oid, []).append(scene_oid)
        else:
            scene_oid = oid
        used_obj_ids.add(scene_oid)

        o_meta = obj_meta_map.get(oid, {})
        obj_name = o_meta.get("name") or obj_el.get("name") or f"Object_{oid}"
        obj_ext = max(1, int(o_meta.get("extruder", 1)))
        obj_uuid = obj_el.get(f"{{{NS_P}}}UUID") or ""

        scene_obj = SceneObject(
            obj_id=scene_oid,
            name=obj_name,
            extruder=obj_ext,
            uuid_str=obj_uuid,
            overrides=dict(o_meta.get("overrides", {})),
            item_transform=b_tr,
            item_uuid=b_uuid,
            printable=b_print,
        )

        comp_els = obj_el.xpath(".//*[local-name()='component']")
        if comp_els:
            part_seq = [1000]
            for c_el in comp_els:
                c_path = (c_el.get(f"{{{NS_P}}}path") or c_el.get("path") or "").lstrip("/")
                try:
                    c_obj_id = int(c_el.get("objectid", "1"))
                except Exception:
                    c_obj_id = 1
                c_tr = scale_transform_translation(
                    c_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0"),
                    root_unit_scale,
                )
                p_meta = part_meta_map.get((oid, c_obj_id), {})
                pt_name = p_meta.get("name") or f"{obj_name}_part_{c_obj_id}"
                pt_ext = max(1, int(p_meta.get("extruder", obj_ext)))

                if not c_path:
                    resolved_parts = _resolve_component_parts(
                        model_entry, c_obj_id, c_tr, p_meta, pt_name, pt_ext, {(model_entry, oid)}, part_seq
                    )
                    for rp in resolved_parts:
                        total_tris += len(rp.triangles)
                        total_painted += rp.painted_triangles_count
                        scene_obj.parts.append(rp)
                    continue

                actual_path = opc.resolve(c_path)
                if not actual_path:
                    raise ValueError(f"Dangling component model path: {c_path}")

                raw_sub = _get_submodel_raw(actual_path)
                sub_scale = _get_submodel_unit_scale(raw_sub)
                cache_key = (actual_path, c_obj_id)
                if cache_key not in submodel_stats_cache:
                    submodel_stats_cache[cache_key] = _scan_submodel_stats(raw_sub, c_obj_id, unit_scale=sub_scale)
                bmin, bmax, t_cnt, p_cnt = submodel_stats_cache[cache_key]

                if t_cnt > 0 and abs(sub_scale - 1.0) < 1e-12:
                    total_tris += t_cnt
                    total_painted += p_cnt
                    scene_obj.parts.append(
                        MeshPart(
                            part_id=c_obj_id,
                            name=pt_name,
                            subtype=p_meta.get("subtype", "normal_part"),
                            extruder=pt_ext,
                            matrix=p_meta.get("matrix", "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"),
                            comp_transform=c_tr,
                            source_obj_path=actual_path,
                            source_mesh_obj_id=c_obj_id,
                            raw_model_xml=raw_sub,
                            painted=p_cnt > 0,
                            painted_triangles_count=p_cnt,
                            overrides=dict(p_meta.get("overrides", {})),
                            bbox_min=bmin,
                            bbox_max=bmax,
                        )
                    )
                else:
                    resolved_parts = _resolve_component_parts(
                        actual_path, c_obj_id, c_tr, p_meta, pt_name, pt_ext, {(model_entry, oid)}, part_seq
                    )
                    for rp in resolved_parts:
                        total_tris += len(rp.triangles)
                        total_painted += rp.painted_triangles_count
                        scene_obj.parts.append(rp)
        elif obj_el.xpath("./*[local-name()='mesh']"):
            verts, tris, bmin, bmax, p_cnt = _extract_inline_mesh_from_element(obj_el, unit_scale=root_unit_scale)
            if tris:
                total_tris += len(tris)
                total_painted += p_cnt
                p_meta = part_meta_map.get((oid, oid), {})
                scene_obj.parts.append(
                    MeshPart(
                        part_id=oid,
                        name=obj_name,
                        subtype=p_meta.get("subtype", "normal_part"),
                        extruder=obj_ext,
                        vertices=verts,
                        triangles=tris,
                        painted=p_cnt > 0,
                        painted_triangles_count=p_cnt,
                        overrides=dict(p_meta.get("overrides", {})),
                        bbox_min=bmin,
                        bbox_max=bmax,
                    )
                )

        if scene_obj.parts:
            ir.objects.append(scene_obj)

    if not ir.objects or total_tris == 0:
        raise ValueError("No printable 3D mesh objects found in 3MF archive")

    for pl in plates_list:
        expanded: list[int] = []
        for oid in pl.object_ids:
            if oid in used_obj_ids:
                expanded.append(oid)
            for extra_oid in extra_plate_oids.get(oid, []):
                expanded.append(extra_oid)
        pl.object_ids = expanded

    used_extruders = compute_used_extruders(ir)
    paint_nib_re = re.compile(rb'(?:paint_color|mmu_segmentation)="([^"]+)"')
    seen_paint: set[bytes] = set()
    for obj in ir.objects:
        for pt in obj.parts:
            if pt.raw_model_xml and pt.painted_triangles_count > 0:
                for m in paint_nib_re.finditer(pt.raw_model_xml):
                    raw_code = m.group(1)
                    if raw_code not in seen_paint:
                        seen_paint.add(raw_code)
                        used_extruders.update(
                            _extruders_from_paint(raw_code.decode("utf-8", errors="ignore"))
                        )
    for slot in ir.filaments:
        slot.used = slot.index in used_extruders

    if not plates_list:
        p1_entry = opc.resolve("Metadata/plate_1.png")
        p1s_entry = opc.resolve("Metadata/plate_1_small.png")
        t1 = zf.read(p1_entry) if p1_entry else b""
        ts1 = zf.read(p1s_entry) if p1s_entry else b""
        plates_list = [
            PlateInfo(
                plate_id=1,
                name="Plate 1",
                object_ids=[o.obj_id for o in ir.objects],
                thumbnail_png=t1,
                small_thumbnail_png=ts1,
            )
        ]

    ir.plates = plates_list
    ir.report.source_app = ir.source_app
    ir.report.source_printer = ir.source_printer
    ir.report.source_nozzle = ir.source_nozzle
    ir.report.total_objects = len(ir.objects)
    ir.report.total_triangles = total_tris
    ir.report.painted_triangles = total_painted
    return ir
