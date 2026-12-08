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

NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"


def _extruder_to_paint_nibble(ext_1based: int) -> str:
    """Convert 1-based extruder index to Orca/Elegoo TriangleSelector paint_color hex nibble."""
    if ext_1based <= 1:
        return ""
    if ext_1based == 2:
        return "8"
    hi = ext_1based - 3
    return f"{hi:X}C"


def _parse_model_meshes(
    raw_xml: bytes,
    mat_id_to_extruder: dict[tuple[str, str], int],
) -> tuple[
    dict[int, tuple[str, int, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int]],
    list[tuple[int, str, list[tuple[str, int, str]]]],
]:
    root = etree.fromstring(raw_xml, parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
    meshes: dict[
        int,
        tuple[str, int, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int],
    ] = {}
    comps_list: list[tuple[int, str, list[tuple[str, int, str]]]] = []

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
                ctr = c_el.get("transform", "1 0 0 0 1 0 0 0 1 0 0 0")
                c_items.append((cpath, cid, ctr))
            comps_list.append((oid, oname, c_items))
            continue

        verts: list[tuple[float, float, float]] = []
        min_x = min_y = min_z = float("inf")
        max_x = max_y = max_z = float("-inf")
        for v_el in obj_el.xpath(".//*[local-name()='vertex']"):
            x = float(v_el.get("x", "0").replace(",", "."))
            y = float(v_el.get("y", "0").replace(",", "."))
            z = float(v_el.get("z", "0").replace(",", "."))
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

    return meshes, comps_list


def read_plain_3mf(zf: zipfile.ZipFile, source_path: str) -> ProjectIR:
    ir = ProjectIR(source_path=source_path, source_format="plain", source_app="Standard 3MF")
    ir.report.source_file = source_path
    names = set(zf.namelist())

    # Locate primary .model file (case-insensitive: 3D/3dmodel.model, 3D/3DModel.model, or any *.model)
    model_entry = next((n for n in names if n.lower() == "3d/3dmodel.model"), None)
    if not model_entry:
        model_entry = next((n for n in sorted(names) if n.lower().endswith(".model")), None)
    if not model_entry:
        raise ValueError("Archive contains no .model file")

    raw_root = zf.read(model_entry)
    root_xml = etree.fromstring(raw_root, parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))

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

    # Parse build items
    build_map: dict[int, str] = {}
    for item_el in root_xml.xpath(".//*[local-name()='build']/*[local-name()='item']"):
        try:
            oid = int(item_el.get("objectid", "0"))
            build_map[oid] = item_el.get("transform", "1 0 0 0 1 0 0 0 1 128 128 0")
        except Exception:
            pass

    root_meshes, root_comps = _parse_model_meshes(raw_root, mat_id_to_extruder)
    sub_file_meshes: dict[str, dict[int, Any]] = {}

    total_tris = 0
    total_painted = 0
    used_root_mesh_ids: set[int] = set()

    for oid, oname, c_items in root_comps:
        b_tr = build_map.get(oid, "1 0 0 0 1 0 0 0 1 128 128 0")
        sc = SceneObject(obj_id=oid, name=oname, extruder=1, item_transform=b_tr)
        for cpath, cid, ctr in c_items:
            if not cpath:
                if cid in root_meshes:
                    used_root_mesh_ids.add(cid)
                    mname, mext, verts, tris, bmin, bmax, pcnt = root_meshes[cid]
                    total_tris += len(tris)
                    total_painted += pcnt
                    sc.parts.append(
                        MeshPart(
                            part_id=cid,
                            name=mname,
                            extruder=mext,
                            comp_transform=ctr,
                            vertices=verts,
                            triangles=tris,
                            painted=pcnt > 0,
                            painted_triangles_count=pcnt,
                            bbox_min=bmin,
                            bbox_max=bmax,
                        )
                    )
            else:
                actual = cpath if cpath in names else next((n for n in names if n.lower() == cpath.lower()), "")
                if not actual:
                    continue
                if actual not in sub_file_meshes:
                    sm, _ = _parse_model_meshes(zf.read(actual), mat_id_to_extruder)
                    sub_file_meshes[actual] = sm
                sm_dict = sub_file_meshes[actual]
                m_entry = sm_dict.get(cid) or (next(iter(sm_dict.values())) if sm_dict else None)
                if m_entry:
                    mname, mext, verts, tris, bmin, bmax, pcnt = m_entry
                    total_tris += len(tris)
                    total_painted += pcnt
                    sc.parts.append(
                        MeshPart(
                            part_id=len(sc.parts) + 1,
                            name=mname,
                            extruder=mext,
                            comp_transform=ctr,
                            vertices=verts,
                            triangles=tris,
                            painted=pcnt > 0,
                            painted_triangles_count=pcnt,
                            bbox_min=bmin,
                            bbox_max=bmax,
                        )
                    )
        if sc.parts:
            ir.objects.append(sc)

    for oid, (mname, mext, verts, tris, bmin, bmax, pcnt) in root_meshes.items():
        if oid in used_root_mesh_ids:
            continue
        b_tr = build_map.get(oid, "1 0 0 0 1 0 0 0 1 128 128 0")
        total_tris += len(tris)
        total_painted += pcnt
        sc = SceneObject(obj_id=oid, name=mname, extruder=mext, item_transform=b_tr)
        sc.parts.append(
            MeshPart(
                part_id=oid,
                name=mname,
                extruder=mext,
                vertices=verts,
                triangles=tris,
                painted=pcnt > 0,
                painted_triangles_count=pcnt,
                bbox_min=bmin,
                bbox_max=bmax,
            )
        )
        ir.objects.append(sc)

    if not ir.objects:
        raise ValueError("No valid 3D mesh geometry found in 3MF file")

    thumb = b""
    for tn in ("Metadata/thumbnail.png", "Thumbnails/thumbnail.png", "Metadata/plate_1.png"):
        if tn in names:
            thumb = zf.read(tn)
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
