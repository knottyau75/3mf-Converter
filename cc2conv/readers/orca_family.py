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

NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"


def _scan_submodel_stats(raw_xml: bytes, target_obj_id: int | None = None) -> tuple[tuple[float, float, float], tuple[float, float, float], int, int]:
    """
    Ultra-fast byte-level regex scan of a sub-model XML (`3D/Objects/*.model`) to compute:
    (bbox_min, bbox_max, triangle_count, painted_triangle_count) in milliseconds even on 100 MB meshes.

    When `target_obj_id` is given, only that `<object>` element is scanned (a sub-model file can contain
    several objects, and stats for one part must not include its neighbours). Vertices are sampled with a
    strided `finditer` instead of building a match list for every vertex first.
    """
    import re

    start, end = 0, len(raw_xml)
    if target_obj_id is not None:
        obj_re = re.compile(rb"<object\b[^>]*?\bid=\"(\d+)\"[^>]*>")
        close_re = re.compile(rb"</object\s*>")
        for m in obj_re.finditer(raw_xml):
            try:
                oid = int(m.group(1))
            except Exception:
                continue
            if oid != target_obj_id:
                continue
            start = m.start()
            if not m.group(0).endswith(b"/>"):
                close = close_re.search(raw_xml, m.end())
                if close:
                    end = close.end()
            break

    tris = raw_xml.count(b"<triangle ", start, end)
    painted = raw_xml.count(b'paint_color="', start, end) + raw_xml.count(b'mmu_segmentation="', start, end)
    vertex_total = raw_xml.count(b"<vertex ", start, end)
    if not vertex_total:
        return (0.0, 0.0, 0.0), (10.0, 10.0, 10.0), tris, painted

    # Sample up to ~4000 vertices uniformly across the vertex block for fast bounding box estimation,
    # without materialising a tuple for every vertex in the file first.
    v_re = re.compile(rb'<vertex\s+x="([^"]+)"\s+y="([^"]+)"\s+z="([^"]+)"')
    step = max(1, vertex_total // 4000)
    xs: list[float] = []
    ys: list[float] = []
    zs: list[float] = []
    for idx, m in enumerate(v_re.finditer(raw_xml, start, end)):
        if idx % step:
            continue
        try:
            xs.append(float(m.group(1)))
            ys.append(float(m.group(2)))
            zs.append(float(m.group(3)))
        except Exception:
            continue
    if not xs:
        return (0.0, 0.0, 0.0), (10.0, 10.0, 10.0), tris, painted
    return (min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs)), tris, painted


def _extract_inline_mesh_from_element(obj_el: etree._Element) -> tuple[list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int]:
    """Extract vertices and triangles if an Orca-family 3MF put a <mesh> directly inside 3D/3dmodel.model."""
    verts: list[tuple[float, float, float]] = []
    tris: list[dict[str, Any]] = []
    min_x = min_y = min_z = float("inf")
    max_x = max_y = max_z = float("-inf")
    painted_cnt = 0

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
    names = set(zf.namelist())

    # 1. Read Metadata/project_settings.config
    cfg: dict[str, Any] = {}
    if "Metadata/project_settings.config" in names:
        try:
            raw_cfg = zf.read("Metadata/project_settings.config").decode("utf-8", errors="ignore")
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

    if "Metadata/model_settings.config" in names:
        try:
            ms_root = etree.fromstring(zf.read("Metadata/model_settings.config"), parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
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

                plates_list.append(
                    PlateInfo(
                        plate_id=pl_id,
                        name=p_meta.get("plater_name", ""),
                        object_ids=inst_oids,
                        thumbnail_png=zf.read(t_main) if t_main in names else b"",
                        small_thumbnail_png=zf.read(t_small) if t_small in names else b"",
                        top_png=zf.read(t_top) if t_top in names else b"",
                        pick_png=zf.read(t_pick) if t_pick in names else b"",
                        no_light_png=zf.read(t_nl) if t_nl in names else b"",
                    )
                )
        except Exception:
            pass

    # 4. Parse root 3D/3dmodel.model
    model_entry = next((n for n in names if n.lower() == "3d/3dmodel.model"), None)
    if not model_entry:
        raise ValueError("3MF archive is missing 3D/3dmodel.model")

    root_xml = etree.fromstring(zf.read(model_entry), parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
    for m_el in root_xml.xpath("./*[local-name()='metadata']"):
        mname = m_el.get("name", "")
        mval = (m_el.text or "").strip()
        if mname:
            ir.metadata[mname] = mval
            if mname == "Application":
                ir.source_app = mval

    if ir.source_app == "Generic 3MF":
        ir.source_app = "BambuStudio / OrcaSlicer"

    # Build item lookup (objectid -> (transform, uuid, printable))
    build_map: dict[int, tuple[str, str, bool]] = {}
    for item_el in root_xml.xpath(".//*[local-name()='build']/*[local-name()='item']"):
        try:
            oid = int(item_el.get("objectid", "0"))
        except Exception:
            continue
        tr = item_el.get("transform", "1 0 0 0 1 0 0 0 1 128 128 0")
        iuuid = item_el.get(f"{{{NS_P}}}UUID") or item_el.get("UUID") or ""
        pr = item_el.get("printable", "1") != "0"
        build_map[oid] = (tr, iuuid, pr)

    # Cache sub-model raw XML bytes & stats
    submodel_cache: dict[str, bytes] = {}
    submodel_stats_cache: dict[tuple[str, int], tuple[tuple[float, float, float], tuple[float, float, float], int, int]] = {}

    total_tris = 0
    total_painted = 0

    for obj_el in root_xml.xpath("./*[local-name()='resources']/*[local-name()='object']"):
        try:
            oid = int(obj_el.get("id", "0"))
        except Exception:
            continue

        o_meta = obj_meta_map.get(oid, {})
        obj_name = o_meta.get("name") or obj_el.get("name") or f"Object_{oid}"
        obj_ext = max(1, int(o_meta.get("extruder", 1)))
        obj_uuid = obj_el.get(f"{{{NS_P}}}UUID") or ""
        b_tr, b_uuid, b_print = build_map.get(oid, ("1 0 0 0 1 0 0 0 1 128 128 0", "", True))

        scene_obj = SceneObject(
            obj_id=oid,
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
            for c_el in comp_els:
                c_path = (c_el.get(f"{{{NS_P}}}path") or c_el.get("path") or "").lstrip("/")
                try:
                    c_obj_id = int(c_el.get("objectid", "1"))
                except Exception:
                    c_obj_id = 1
                c_tr = c_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0")
                p_meta = part_meta_map.get((oid, c_obj_id), {})
                pt_name = p_meta.get("name") or f"{obj_name}_part_{c_obj_id}"
                pt_ext = max(1, int(p_meta.get("extruder", obj_ext)))

                # Match case-insensitively if needed
                actual_path = c_path if c_path in names else next((n for n in names if n.lower() == c_path.lower()), "")
                if not actual_path:
                    continue

                if actual_path not in submodel_cache:
                    submodel_cache[actual_path] = zf.read(actual_path)
                raw_sub = submodel_cache[actual_path]

                cache_key = (actual_path, c_obj_id)
                if cache_key not in submodel_stats_cache:
                    submodel_stats_cache[cache_key] = _scan_submodel_stats(raw_sub, c_obj_id)
                bmin, bmax, t_cnt, p_cnt = submodel_stats_cache[cache_key]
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
        elif obj_el.xpath("./*[local-name()='mesh']"):
            # Naked inline mesh inside root 3D/3dmodel.model
            verts, tris, bmin, bmax, p_cnt = _extract_inline_mesh_from_element(obj_el)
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

    if not ir.objects:
        raise ValueError("No printable 3D mesh objects found in 3MF archive")

    if not plates_list:
        t1 = zf.read("Metadata/plate_1.png") if "Metadata/plate_1.png" in names else b""
        ts1 = zf.read("Metadata/plate_1_small.png") if "Metadata/plate_1_small.png" in names else b""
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
