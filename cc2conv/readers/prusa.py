"""Reader for PrusaSlicer / SuperSlicer 3MF files (including MMU painted multi-color models)."""

import zipfile
from typing import Any
from lxml import etree

from cc2conv.mapping.keys_prusa import translate_prusa_ini
from cc2conv.readers._common import (
    OpcIndex,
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


def _parse_prusa_ini_bytes(raw: bytes) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in raw.decode("utf-8", errors="ignore").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or s.startswith(";"):
            continue
        if "=" in s:
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _split_semi(val: str) -> list[str]:
    if not val:
        return []
    sep = ";" if ";" in val else ","
    return [x.strip().strip('"') for x in val.split(sep) if x.strip()]


def read_prusa_3mf(zf: zipfile.ZipFile, source_path: str) -> ProjectIR:
    ir = ProjectIR(source_path=source_path, source_format="prusa", source_app="PrusaSlicer")
    ir.report.source_file = source_path
    names = set(zf.namelist())

    # 1. Parse Metadata/Slic3r_PE.config if present
    ini_cfg: dict[str, str] = {}
    pe_cfg_name = next((n for n in names if n.lower() == "metadata/slic3r_pe.config"), None)
    if pe_cfg_name:
        ini_cfg = _parse_prusa_ini_bytes(zf.read(pe_cfg_name))

    ir.source_printer = ini_cfg.get("printer_model") or ini_cfg.get("printer_settings_id") or "Prusa Printer"
    noz_list = _split_semi(ini_cfg.get("nozzle_diameter", "0.4"))
    if noz_list:
        try:
            ir.source_nozzle = float(noz_list[0])
        except Exception:
            ir.source_nozzle = 0.4

    ir.source_settings = translate_prusa_ini(ini_cfg)
    ir.changed_keys = set(ir.source_settings.keys())

    # Extract filaments from Prusa INI
    colours = _split_semi(ini_cfg.get("filament_colour", "")) or _split_semi(ini_cfg.get("extruder_colour", ""))
    ftypes = _split_semi(ini_cfg.get("filament_type", ""))
    fprofiles = _split_semi(ini_cfg.get("filament_settings_id", ""))
    fvendors = _split_semi(ini_cfg.get("filament_vendor", ""))

    # 2. Parse Metadata/Slic3r_PE_model.config if present (volume triangle ranges & per-volume extruders/modifiers)
    vol_map: dict[int, list[dict[str, Any]]] = {}
    pe_model_name = next((n for n in names if n.lower() == "metadata/slic3r_pe_model.config"), None)
    if pe_model_name:
        try:
            pm_root = etree.fromstring(zf.read(pe_model_name), parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
            for o_el in pm_root.xpath("./object"):
                oid = int(o_el.get("id", "0"))
                vols: list[dict[str, Any]] = []
                for v_el in o_el.xpath("./volume"):
                    v_info: dict[str, Any] = {
                        "firstid": int(v_el.get("firstid", "0")),
                        "lastid": int(v_el.get("lastid", "-1")),
                        "extruder": 1,
                        "name": "",
                        "subtype": "normal_part",
                        "overrides": {},
                    }
                    for m_el in v_el.xpath("./metadata"):
                        mk = m_el.get("key", "")
                        mv = m_el.get("value", "")
                        if mk == "name":
                            v_info["name"] = mv
                        elif mk == "extruder":
                            try:
                                v_info["extruder"] = max(1, int(mv))
                            except Exception:
                                pass
                        elif mk == "volume_type":
                            if "modifier" in mv.lower():
                                v_info["subtype"] = "modifier_part"
                            elif "negative" in mv.lower():
                                v_info["subtype"] = "negative_part"
                            elif "blocker" in mv.lower():
                                v_info["subtype"] = "support_blocker"
                            elif "enforcer" in mv.lower():
                                v_info["subtype"] = "support_enforcer"
                        elif mk:
                            mapped = translate_prusa_ini({mk: mv})
                            v_info["overrides"].update(mapped)
                    vols.append(v_info)
                if vols:
                    vol_map[oid] = vols
        except Exception:
            pass

    opc = OpcIndex(zf.namelist())
    # 3. Parse root 3D/3dmodel.model
    model_entry = opc.resolve("3D/3dmodel.model")
    if not model_entry:
        raise ValueError("Prusa 3MF missing 3D/3dmodel.model")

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
        raise ValueError("No build items found in PrusaSlicer 3MF")

    max_extruder_seen = max(len(colours), len(ftypes), 1)
    total_tris = 0
    total_painted = 0
    parsed_objs: dict[int, tuple[str, list[tuple[float, float, float]], list[dict[str, Any]], tuple[float, float, float], tuple[float, float, float], int]] = {}

    for obj_el in root_xml.xpath("./*[local-name()='resources']/*[local-name()='object']"):
        try:
            oid = int(obj_el.get("id", "0"))
        except Exception:
            continue
        obj_name = obj_el.get("name") or f"Object_{oid}"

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

        all_tris: list[dict[str, Any]] = []
        painted_cnt = 0
        for t_el in obj_el.xpath(".//*[local-name()='triangle']"):
            t_dict: dict[str, Any] = {
                "v1": int(t_el.get("v1", "0")),
                "v2": int(t_el.get("v2", "0")),
                "v3": int(t_el.get("v3", "0")),
            }
            # PrusaSlicer uses slic3rpe:mmu_segmentation or paint_color with identical TriangleSelector hex nibbles!
            for attr_k, attr_v in t_el.attrib.items():
                alow = attr_k.lower()
                if alow.endswith("mmu_segmentation") or alow.endswith("paint_color"):
                    t_dict["paint_color"] = attr_v
                    painted_cnt += 1
                    # Estimate highest extruder referenced by paint nibble
                    if attr_v == "8":
                        max_extruder_seen = max(max_extruder_seen, 2)
                    elif attr_v.endswith("C") or attr_v.endswith("c"):
                        try:
                            hi = int(attr_v[:-1] or "0", 16)
                            max_extruder_seen = max(max_extruder_seen, hi + 3)
                        except Exception:
                            max_extruder_seen = max(max_extruder_seen, 4)
                elif alow.endswith("custom_supports") or alow.endswith("paint_supports"):
                    t_dict["paint_supports"] = attr_v
                elif alow.endswith("custom_seam") or alow.endswith("paint_seam"):
                    t_dict["paint_seam"] = attr_v
            all_tris.append(t_dict)

        if not all_tris:
            continue

        bmin = (min_x, min_y, min_z) if min_x != float("inf") else (0.0, 0.0, 0.0)
        bmax = (max_x, max_y, max_z) if max_x != float("-inf") else (10.0, 10.0, 10.0)
        parsed_objs[oid] = (obj_name, verts, all_tris, bmin, bmax, painted_cnt)

    used_obj_ids: set[int] = set()
    next_synth_id = max([oid for oid, *_ in build_items] + list(parsed_objs.keys()) + [0]) + 1

    for oid, b_tr, b_print in build_items:
        if oid not in parsed_objs:
            raise ValueError(f"Dangling build item objectid={oid} in PrusaSlicer 3MF")
        obj_name, verts, all_tris, bmin, bmax, painted_cnt = parsed_objs[oid]
        if oid in used_obj_ids:
            scene_oid = next_synth_id
            next_synth_id += 1
        else:
            scene_oid = oid
        used_obj_ids.add(scene_oid)

        total_tris += len(all_tris)
        total_painted += painted_cnt
        scene_obj = SceneObject(
            obj_id=scene_oid,
            name=obj_name,
            extruder=1,
            item_transform=b_tr,
            printable=b_print,
        )

        vols = vol_map.get(oid, [])
        if len(vols) > 1:
            for v_idx, v_info in enumerate(vols, start=1):
                f_id = max(0, v_info["firstid"])
                l_id = v_info["lastid"]
                sub_tris = all_tris[f_id : l_id + 1] if l_id >= f_id else all_tris
                if not sub_tris:
                    continue
                ext = v_info.get("extruder", 1)
                max_extruder_seen = max(max_extruder_seen, ext)
                p_cnt = sum(1 for t in sub_tris if "paint_color" in t)
                scene_obj.parts.append(
                    MeshPart(
                        part_id=scene_oid * 100 + v_idx,
                        name=v_info.get("name") or f"{obj_name}_vol_{v_idx}",
                        subtype=v_info.get("subtype", "normal_part"),
                        extruder=ext,
                        vertices=verts,
                        triangles=sub_tris,
                        painted=p_cnt > 0,
                        painted_triangles_count=p_cnt,
                        overrides=v_info.get("overrides", {}),
                        bbox_min=bmin,
                        bbox_max=bmax,
                    )
                )
        else:
            ext = vols[0].get("extruder", 1) if vols else 1
            max_extruder_seen = max(max_extruder_seen, ext)
            scene_obj.extruder = ext
            scene_obj.parts.append(
                MeshPart(
                    part_id=scene_oid,
                    name=obj_name,
                    subtype=vols[0].get("subtype", "normal_part") if vols else "normal_part",
                    extruder=ext,
                    vertices=verts,
                    triangles=all_tris,
                    painted=painted_cnt > 0,
                    painted_triangles_count=painted_cnt,
                    overrides=vols[0].get("overrides", {}) if vols else {},
                    bbox_min=bmin,
                    bbox_max=bmax,
                )
            )
        ir.objects.append(scene_obj)

    if not ir.objects:
        raise ValueError("No mesh objects found in PrusaSlicer 3MF")

    # Populate filaments up to max_extruder_seen
    used_extruders = compute_used_extruders(ir)
    default_palette = ["#8E9091", "#1A1A1A", "#D32F2F", "#FDD835", "#1976D2", "#388E3C", "#F57C00", "#7B1FA2"]
    for i in range(max_extruder_seen):
        col = colours[i] if i < len(colours) and colours[i] else default_palette[i % len(default_palette)]
        mat = ftypes[i] if i < len(ftypes) and ftypes[i] else "PLA"
        prof = fprofiles[i] if i < len(fprofiles) else ""
        vend = fvendors[i] if i < len(fvendors) and fvendors[i] else "Generic"
        ir.filaments.append(
            FilamentSlot(
                index=i + 1,
                material=mat,
                colour=col,
                vendor=vend,
                source_profile=prof,
                used=(i + 1) in used_extruders,
            )
        )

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
