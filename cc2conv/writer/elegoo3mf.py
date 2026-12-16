"""Generates native, crash-proof ElegooSlicer 1.5.x / OrcaSlicer 2.4.2 .3mf files for Elegoo Centauri Carbon 2."""

import io
import json
import os
import re
import uuid
import zipfile
from pathlib import Path
from typing import Any
from lxml import etree
from PIL import Image, ImageDraw

from cc2conv.mapping.filament import map_filament_slot, map_filament_slot_detailed
from cc2conv.mapping.plate import map_bed_type
from cc2conv.mapping.process import apply_hybrid_process_mapping, normalize_intent_value
from cc2conv.model.project import FilamentSlot, MeshPart, PlateInfo, ProjectIR, SceneObject
from cc2conv.profiles.loader import (
    get_base_project_settings,
    get_elegoo_version,
    get_filament_preset,
    get_machine_preset,
    get_per_filament_keys,
    get_valid_keys,
)
from cc2conv.safety.validator import validate_and_clamp
from cc2conv.writer.structure_check import validate_elegoo_3mf

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"
NS_BBL = "http://schemas.bambulab.com/package/2021"


def _format_client_version(ver: str) -> str:
    parts = [p.strip() for p in str(ver).split(".") if p.strip()]
    return ".".join(f"{int(p):02d}" if p.isdigit() else p for p in parts)


def _hex_to_rgb(hex_col: str) -> tuple[int, int, int]:
    h = hex_col.lstrip("#")
    if len(h) >= 6:
        try:
            return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
        except Exception:
            pass
    return (142, 144, 145)


def compute_flush_volumes(colours: list[str]) -> tuple[list[str], list[str]]:
    """
    Compute NxN flush_volumes_matrix and 2N flush_volumes_vector for multi-color CANVAS purging
    based on perceptual luminance delta between source and target filament colors.
    """
    n = len(colours)
    matrix: list[str] = []
    for i in range(n):
        r1, g1, b1 = _hex_to_rgb(colours[i])
        lum1 = 0.299 * r1 + 0.587 * g1 + 0.114 * b1
        for j in range(n):
            if i == j:
                matrix.append("0")
                continue
            r2, g2, b2 = _hex_to_rgb(colours[j])
            lum2 = 0.299 * r2 + 0.587 * g2 + 0.114 * b2
            # Darker -> lighter transitions require higher purge volume
            dark_to_light = max(0.0, (lum2 - lum1) / 255.0)
            dist = ((r1 - r2) ** 2 + (g1 - g2) ** 2 + (b1 - b2) ** 2) ** 0.5 / 441.67
            vol = int(round(180 + 280 * dark_to_light + 120 * dist))
            vol = max(120, min(600, vol))
            matrix.append(str(vol))
    vector = ["140"] * (2 * n)
    return matrix, vector


def render_fallback_plate_png(ir: ProjectIR, plate: PlateInfo, size: int = 512) -> bytes:
    """Render a clean top-down plate preview PNG if the source 3MF did not include thumbnails."""
    img = Image.new("RGBA", (size, size), (30, 34, 42, 255))
    draw = ImageDraw.Draw(img)
    pad = int(size * 0.06)
    draw.rounded_rectangle([pad, pad, size - pad, size - pad], radius=16, fill=(45, 50, 62, 255), outline=(90, 100, 120, 255), width=2)

    scale = (size - 2 * pad) / 256.0
    # Grid lines every 32mm
    for g in range(32, 256, 32):
        px = int(pad + g * scale)
        draw.line([(px, pad), (px, size - pad)], fill=(58, 64, 78, 255), width=1)
        draw.line([(pad, px), (size - pad, px)], fill=(58, 64, 78, 255), width=1)

    obj_map = {o.obj_id: o for o in ir.objects}
    for oid in plate.object_ids:
        obj = obj_map.get(oid)
        if not obj:
            continue
        b = obj.world_bbox
        x0 = max(pad, min(size - pad, int(pad + b[0] * scale)))
        y0 = max(pad, min(size - pad, int(size - pad - b[4] * scale)))
        x1 = max(x0 + 6, min(size - pad, int(pad + b[3] * scale)))
        y1 = max(y0 + 6, min(size - pad, int(size - pad - b[1] * scale)))
        ext_idx = max(0, min(len(ir.filaments) - 1, obj.extruder - 1))
        col_hex = ir.filaments[ext_idx].colour if ir.filaments else "#00BCD4"
        rgb = _hex_to_rgb(col_hex)
        draw.rounded_rectangle([x0, y0, x1, y1], radius=4, fill=(*rgb, 215), outline=(255, 255, 255, 220), width=2)

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _rewrite_submodel_object_ids(raw_xml: bytes, id_remap: dict[int, int]) -> bytes:
    """
    Fast regex rewrite of `<object id="OLD">` headers inside an existing `3D/Objects/*.model` XML blob so that
    object IDs are globally unique across the entire 3MF archive while preserving all mesh vertices,
    triangles, and `paint_color` attributes verbatim without parsing 50 MB of triangles into a DOM.

    Object elements that are not present in `id_remap` (i.e. objects in the source sub-model file that no
    converted part references) are dropped entirely: leaving them behind would keep stale IDs that can
    collide with the generated parent IDs, or orphan geometry that no component points at.
    """
    obj_tag_re = re.compile(rb"(<object\b[^>]*?\bid=\")(\d+)(\"[^>]*>)")

    present_ids: set[int] = set()
    for m in obj_tag_re.finditer(raw_xml):
        try:
            present_ids.add(int(m.group(2)))
        except Exception:
            continue
    if not present_ids.issubset(id_remap):
        obj_elem_re = re.compile(rb"<object\b[^>]*?\bid=\"(\d+)\"[^>]*?(?:/>|>.*?</object\s*>)", re.DOTALL)

        def _drop_unreferenced(m: re.Match) -> bytes:
            try:
                oid = int(m.group(1))
            except Exception:
                return m.group(0)
            return b"" if oid not in id_remap else m.group(0)

        raw_xml = obj_elem_re.sub(_drop_unreferenced, raw_xml)

    injected_p_uuid = False

    def _repl(m: re.Match) -> bytes:
        nonlocal injected_p_uuid
        prefix, old_id_bytes, suffix = m.group(1), m.group(2), m.group(3)
        try:
            old_id = int(old_id_bytes)
        except Exception:
            old_id = 1
        new_id = id_remap.get(old_id, old_id)
        if b"UUID=" not in prefix and b"UUID=" not in suffix:
            uuid_attr = f' p:UUID="0001{new_id:04x}-81cb-4c03-9d28-80fed5dfa1dc"'.encode("ascii")
            # `suffix` begins with the id attribute's closing quote: add the attribute after it, not inside the id value
            suffix = suffix[:1] + uuid_attr + suffix[1:]
            injected_p_uuid = True
        return prefix + str(new_id).encode("ascii") + suffix

    rewritten = obj_tag_re.sub(_repl, raw_xml)

    if injected_p_uuid:
        # Ensure the submodel's <model ...> root declares xmlns:p and requiredextensions="p"
        model_open_re = re.compile(rb"(<model\b)([^>]*)(>)")

        def _ensure_p_ns(m: re.Match) -> bytes:
            start, attrs, end = m.group(1), m.group(2), m.group(3)
            if not re.search(rb'\bxmlns:p\s*=', attrs):
                attrs += f' xmlns:p="{NS_P}"'.encode("ascii")
            req_m = re.search(rb'(\brequiredextensions=")([^"]*)(")', attrs)
            if req_m:
                tokens = req_m.group(2).split()
                if b"p" not in tokens:
                    tokens.append(b"p")
                    attrs = attrs[: req_m.start(2)] + b" ".join(tokens) + attrs[req_m.end(2) :]
            else:
                attrs += b' requiredextensions="p"'
            return start + attrs + end

        rewritten = model_open_re.sub(_ensure_p_ns, rewritten, count=1)

    return rewritten


def _build_submodel_xml_from_geometry(mesh_obj_id: int, part: MeshPart) -> bytes:
    """Build a compliant `3D/Objects/{name}.model` XML from parsed vertices & triangles."""
    sub_uuid = f"0001{mesh_obj_id:04x}-81cb-4c03-9d28-80fed5dfa1dc"
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        f'<model unit="millimeter" xml:lang="en-US" xmlns="{NS_CORE}" xmlns:BambuStudio="{NS_BBL}" xmlns:p="{NS_P}" requiredextensions="p">',
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>',
        " <resources>",
        f'  <object id="{mesh_obj_id}" p:UUID="{sub_uuid}" type="model">',
        "   <mesh>",
        "    <vertices>",
    ]
    for vx, vy, vz in part.vertices:
        lines.append(f'     <vertex x="{vx:.4f}" y="{vy:.4f}" z="{vz:.4f}"/>')
    lines.append("    </vertices>")
    lines.append("    <triangles>")
    for tri in part.triangles:
        v1, v2, v3 = tri["v1"], tri["v2"], tri["v3"]
        pc = tri.get("paint_color")
        ps = tri.get("paint_supports")
        pseam = tri.get("paint_seam")
        attrs = f'v1="{v1}" v2="{v2}" v3="{v3}"'
        if pc and pc not in ("1", "2", "3"):
            attrs += f' paint_color="{pc}"'
        if ps:
            attrs += f' paint_supports="{ps}"'
        if pseam:
            attrs += f' paint_seam="{pseam}"'
        lines.append(f"     <triangle {attrs}/>")
    lines.append("    </triangles>")
    lines.append("   </mesh>")
    lines.append("  </object>")
    lines.append(" </resources>")
    lines.append(" <build/>")
    lines.append("</model>")
    return "\n".join(lines).encode("utf-8")


def build_project_settings(ir: ProjectIR) -> dict[str, Any]:
    """
    Assemble the complete, valid `Metadata/project_settings.config` JSON dictionary
    for ElegooSlicer 1.5.x (also compatible with OrcaSlicer 2.4.2).
    """
    if not ir.filaments:
        ir.filaments = [FilamentSlot(index=1, material="PLA", subtype="Basic", colour="#8E9091")]

    # Map filaments
    filament_cfgs: list[dict[str, Any]] = []
    ir.report.filaments = []
    for idx, slot in enumerate(ir.filaments):
        slot.index = idx + 1
        orig_material = slot.material
        for f_warn in map_filament_slot_detailed(slot):
            ir.report.add_warning(f_warn.code, f_warn.message, context=f_warn.context, severity=f_warn.severity)
        f_preset = get_filament_preset(slot.target_preset)
        filament_cfgs.append(f_preset)
        ir.report.filaments.append(
            {
                "slot": slot.index,
                "colour": slot.colour,
                "source_material": orig_material,
                "source_profile": slot.source_profile or orig_material,
                "target_preset": slot.target_preset,
                "used": slot.used,
            }
        )

    # Map bed type
    target_bed = map_bed_type(ir.source_bed_type)
    ir.report.target_bed_type = target_bed

    # Map process settings (Hybrid strategy)
    process_cfg, modified_proc_keys = apply_hybrid_process_mapping(ir)

    # Run CC2 + CANVAS safety validator & clamping
    validate_and_clamp(ir, process_cfg, filament_cfgs, modified_proc_keys)

    # Flatten native ElegooSlicer baseline + machine + process + per-filament arrays
    base_project = get_base_project_settings()
    machine_cfg = get_machine_preset()
    valid_keys = get_valid_keys()
    per_fil_keys = get_per_filament_keys()
    num_fils = len(ir.filaments)

    # Record dropped source keys
    for sk in sorted(ir.source_settings.keys()):
        if sk not in valid_keys and not sk.startswith("_"):
            ir.report.dropped_keys.append(sk)

    merged: dict[str, Any] = {}
    for k, v in base_project.items():
        if not k.startswith("_") and k in valid_keys:
            merged[k] = v
    for k, v in machine_cfg.items():
        if not k.startswith("_") and k in valid_keys:
            merged[k] = v
    for k, v in process_cfg.items():
        if not k.startswith("_") and k in valid_keys:
            merged[k] = v

    # Aggregate per-filament arrays of exact length N
    all_fil_keys = set(per_fil_keys)
    for f_cfg in filament_cfgs:
        for k, v in f_cfg.items():
            if not k.startswith("_") and k in valid_keys and isinstance(v, list):
                all_fil_keys.add(k)

    for fk in sorted(all_fil_keys):
        if fk not in valid_keys:
            continue
        arr: list[str] = []
        base_val = base_project.get(fk)
        base_item = str(base_val[0]) if isinstance(base_val, list) and base_val else (str(base_val) if base_val is not None else None)
        for idx in range(num_fils):
            f_cfg = filament_cfgs[idx]
            val = f_cfg.get(fk)
            if isinstance(val, list) and val:
                arr.append(str(val[0]))
            elif val is not None:
                arr.append(str(val))
            elif base_item is not None:
                arr.append(base_item)
            else:
                m_val = merged.get(fk)
                if isinstance(m_val, list) and m_val:
                    arr.append(str(m_val[0]))
                elif m_val is not None:
                    arr.append(str(m_val))
                else:
                    arr.append("0")
        merged[fk] = arr

    # Explicit filament array overrides
    colours = [f.colour for f in ir.filaments]
    merged["filament_colour"] = colours
    merged["filament_multi_colour"] = colours
    merged["default_filament_colour"] = colours
    merged["filament_self_index"] = [str(i + 1) for i in range(num_fils)]
    merged["filament_settings_id"] = [f.target_preset for f in ir.filaments]
    merged["filament_ids"] = [f.target_id for f in ir.filaments]
    merged["filament_type"] = [f.material for f in ir.filaments]
    merged["filament_vendor"] = ["Elegoo"] * num_fils
    merged["filament_extruder_variant"] = ["Direct Drive Standard"] * num_fils

    # Include both chamber_temperature (ElegooSlicer 1.5.x) and chamber_temperatures (OrcaSlicer 2.4.2)
    ch_temps = merged.get("chamber_temperature") or merged.get("chamber_temperatures") or ["0"] * num_fils
    if not isinstance(ch_temps, list) or len(ch_temps) != num_fils:
        ch_temps = [str(ch_temps[0]) if isinstance(ch_temps, list) and ch_temps else "0"] * num_fils
    merged["chamber_temperature"] = ch_temps
    merged["chamber_temperatures"] = ch_temps

    # Flush volumes matrix & vector
    f_mat, f_vec = compute_flush_volumes(colours)
    merged["flush_volumes_matrix"] = f_mat
    merged["flush_volumes_vector"] = f_vec

    # Machine & process identifiers
    merged["printer_model"] = "Elegoo Centauri Carbon 2"
    merged["printer_settings_id"] = "Elegoo Centauri Carbon 2 0.4 nozzle"
    merged["printer_variant"] = "0.4"
    merged["nozzle_diameter"] = ["0.4"]
    merged["printable_area"] = ["0x0", "256x0", "256x256", "0x256"]
    merged["printable_height"] = "256"
    merged["support_multi_bed_types"] = "1"
    merged["curr_bed_type"] = target_bed
    merged["print_settings_id"] = ir.report.target_process
    merged["default_print_profile"] = "0.20mm Standard @Elegoo CC2 0.4 nozzle"
    merged["default_filament_profile"] = ["Elegoo PLA Basic @ECC2"]
    merged["name"] = "project_settings"
    merged["from"] = "project"
    merged["is_custom_defined"] = "0"
    merged["version"] = get_elegoo_version()

    # Build different_settings_to_system array: [process_diff, machine_diff, fil1_diff, ..., filN_diff]
    proc_diff = ";".join(sorted(k for k in modified_proc_keys if k in merged))
    merged["different_settings_to_system"] = [proc_diff, ""] + [""] * num_fils

    return merged


def write_elegoo_3mf(ir: ProjectIR, out_path: Path | str) -> Path:
    """
    Write a complete, validated ElegooSlicer 1.5.x / OrcaSlicer 2.4.2 .3mf project file
    using atomic write-then-replace.
    """
    out_p = Path(out_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    # The PID alone is not unique: every worker thread shares one process, so two jobs writing the same
    # output path would clobber each other's temp file. The random suffix keeps each attempt distinct.
    tmp_p = out_p.with_suffix(out_p.suffix + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")

    project_settings = build_project_settings(ir)

    # Assign globally unique integer IDs across all sub-models and parent objects
    # Sub-model mesh objects get odd IDs (1, 3, 5, ...), parent assembly objects get even IDs (2, 4, 6, ...)
    next_id = 1
    submodel_files: dict[str, bytes] = {}
    raw_file_parts: dict[str, list[MeshPart]] = {}
    for obj in ir.objects:
        for pt in obj.parts:
            if pt.raw_model_xml is not None and pt.source_obj_path:
                raw_file_parts.setdefault(pt.source_obj_path, []).append(pt)

    # Map each sub-model file or geometry part to globally unique mesh IDs
    raw_file_new_path: dict[str, str] = {}
    raw_file_id_remap: dict[str, dict[int, int]] = {}

    raw_parts_done: set[int] = set()
    for src_path, pts in raw_file_parts.items():
        id_remap: dict[int, int] = {}
        for pt in pts:
            if pt.source_mesh_obj_id not in id_remap:
                id_remap[pt.source_mesh_obj_id] = next_id
                next_id += 2
            pt.part_id = id_remap[pt.source_mesh_obj_id]
        raw_file_id_remap[src_path] = id_remap
        clean_name = re.sub(r"[^A-Za-z0-9_.-]", "_", Path(src_path).stem)
        new_rel_path = f"3D/Objects/{clean_name}_{ pts[0].part_id }.model"
        raw_file_new_path[src_path] = new_rel_path
        submodel_files[new_rel_path] = _rewrite_submodel_object_ids(pts[0].raw_model_xml, id_remap)
        # The rewritten bytes are now held in `submodel_files`; release the (potentially huge) source XML
        # these parts share so both copies are not kept alive for the rest of the write.
        for pt in pts:
            raw_parts_done.add(id(pt))
            pt.raw_model_xml = None

    for obj in ir.objects:
        for pt in obj.parts:
            if id(pt) not in raw_parts_done and (pt.raw_model_xml is None or not pt.source_obj_path):
                pt.part_id = next_id
                next_id += 2
                clean_name = re.sub(r"[^A-Za-z0-9_.-]", "_", pt.name or f"part_{pt.part_id}")
                new_rel_path = f"3D/Objects/{clean_name}_{pt.part_id}.model"
                pt.source_obj_path = new_rel_path
                submodel_files[new_rel_path] = _build_submodel_xml_from_geometry(pt.part_id, pt)
            else:
                pt.source_obj_path = raw_file_new_path[pt.source_obj_path]

    # Now assign parent object IDs (even IDs: 2, 4, 6, ... guaranteed distinct from odd mesh IDs)
    old_to_new_obj_id: dict[int, int] = {}
    valid_keys = get_valid_keys()
    for idx, obj in enumerate(ir.objects):
        new_parent_id = (idx + 1) * 2
        old_to_new_obj_id[obj.obj_id] = new_parent_id
        obj.obj_id = new_parent_id

    for plate in ir.plates:
        plate.object_ids = [old_to_new_obj_id.get(oid, oid) for oid in plate.object_ids if oid in old_to_new_obj_id]

    # Build 3D/_rels/3dmodel.model.rels
    rels_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">',
    ]
    for r_idx, rel_target in enumerate(sorted(submodel_files.keys()), start=1):
        rels_lines.append(
            f' <Relationship Target="/{rel_target}" Id="rel-{r_idx}" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>'
        )
    rels_lines.append("</Relationships>")
    model_rels_xml = "\n".join(rels_lines).encode("utf-8")

    # Build 3D/3dmodel.model and Metadata/model_settings.config
    top_resources: list[str] = []
    build_items: list[str] = []
    ms_objects: list[str] = []
    assemble_items: list[str] = []

    valid_keys = get_valid_keys()
    for idx, obj in enumerate(ir.objects):
        p_uuid = obj.uuid_str or f"0000{idx+1:04x}-61cb-4c03-9d28-80fed5dfa1dc"
        i_uuid = obj.item_uuid or f"0000{idx+1:04x}-b1ec-4553-aec9-835e5b724bb4"
        comp_lines: list[str] = []
        part_lines: list[str] = []

        for sp_idx, pt in enumerate(obj.parts):
            c_uuid = f"0002{idx+1:02x}{sp_idx+1:02x}-b206-40ff-9872-83e8017abed1"
            comp_lines.append(
                f'    <component p:path="/{pt.source_obj_path}" objectid="{pt.part_id}" p:UUID="{c_uuid}" transform="{pt.comp_transform}"/>'
            )
            pt_meta = [
                f'      <metadata key="name" value="{_xml_escape(pt.name)}"/>',
                f'      <metadata key="matrix" value="{pt.matrix}"/>',
                f'      <metadata key="extruder" value="{pt.extruder}"/>',
            ]
            for ok, oval in pt.overrides.items():
                if ok in valid_keys:
                    norm_ov = normalize_intent_value(ok, oval)
                    pt_meta.append(f'      <metadata key="{_xml_escape(ok)}" value="{_xml_escape(str(norm_ov))}"/>')
            pt_meta.append(
                '      <mesh_stat edges_fixed="0" degenerate_facets="0" facets_removed="0" facets_reversed="0" backwards_edges="0"/>'
            )
            part_lines.append(
                f'    <part id="{pt.part_id}" subtype="{_xml_escape(pt.subtype)}">\n'
                + "\n".join(pt_meta)
                + "\n    </part>"
            )

        top_resources.append(
            f'  <object id="{obj.obj_id}" p:UUID="{p_uuid}" type="model">\n'
            f"   <components>\n"
            + "\n".join(comp_lines)
            + "\n   </components>\n"
            f"  </object>"
        )
        printable_val = "1" if obj.printable else "0"
        build_items.append(
            f'  <item objectid="{obj.obj_id}" p:UUID="{i_uuid}" transform="{obj.item_transform}" printable="{printable_val}"/>'
        )

        obj_meta = [
            f'    <metadata key="name" value="{_xml_escape(obj.name)}"/>',
            f'    <metadata key="extruder" value="{obj.extruder}"/>',
        ]
        for ok, oval in obj.overrides.items():
            if ok in valid_keys:
                norm_ov = normalize_intent_value(ok, oval)
                obj_meta.append(f'    <metadata key="{_xml_escape(ok)}" value="{_xml_escape(str(norm_ov))}"/>')

        ms_objects.append(
            f'  <object id="{obj.obj_id}">\n'
            + "\n".join(obj_meta)
            + "\n"
            + "\n".join(part_lines)
            + "\n  </object>"
        )
        assemble_items.append(
            f'   <assemble_item object_id="{obj.obj_id}" instance_id="0" transform="1 0 0 0 1 0 0 0 1 0 0 0" offset="0 0 0" />'
        )

    # Prepare summary metadata in 3D/3dmodel.model
    meta_dict = dict(ir.metadata)
    title = meta_dict.get("Title") or Path(ir.source_path).stem or "CC2 Converted Project"
    summary_note = (
        f"[CC2 3MF Converter] Source: {ir.report.source_app} ({ir.report.source_printer}) -> "
        f"{ir.report.target_process} on {ir.report.target_bed_type} ({len(ir.filaments)} filaments)."
    )
    existing_desc = meta_dict.get("Description", "").strip()
    meta_dict["Title"] = title
    meta_dict["Description"] = f"{existing_desc}\n\n{summary_note}".strip() if existing_desc else summary_note

    elegoo_ver = get_elegoo_version()
    meta_xml_lines = [
        f' <metadata name="Application">ElegooSlicer-{_xml_escape(elegoo_ver)}</metadata>',
        ' <metadata name="OrcaSlicer">2.4.2</metadata>',
        ' <metadata name="BambuStudio:3mfVersion">1</metadata>',
    ]
    for mk in ("Title", "Description", "Designer", "DesignerUserId", "License", "Origin", "Copyright", "CreationDate", "ModificationDate"):
        if mk in meta_dict:
            meta_xml_lines.append(f' <metadata name="{mk}">{_xml_escape(meta_dict[mk])}</metadata>')

    build_uuid = str(uuid.uuid4())
    root_model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<model unit="millimeter" xml:lang="en-US" xmlns="{NS_CORE}" xmlns:BambuStudio="{NS_BBL}" xmlns:p="{NS_P}" requiredextensions="p">\n'
        + "\n".join(meta_xml_lines)
        + "\n <resources>\n"
        + "\n".join(top_resources)
        + f'\n </resources>\n <build p:UUID="{build_uuid}">\n'
        + "\n".join(build_items)
        + "\n </build>\n</model>"
    ).encode("utf-8")

    # Build plates XML and ensure thumbnails exist for each plate
    plate_xml_blocks: list[str] = []
    thumbnail_entries: dict[str, bytes] = {}
    num_fils = len(ir.filaments)
    fil_maps_str = " ".join(["1"] * num_fils)
    ident_counter = 100

    for plate in ir.plates:
        pid = plate.plate_id
        p_png = plate.thumbnail_png or render_fallback_plate_png(ir, plate, size=512)
        ps_png = plate.small_thumbnail_png or p_png
        thumbnail_entries[f"Metadata/plate_{pid}.png"] = p_png
        thumbnail_entries[f"Metadata/plate_{pid}_small.png"] = ps_png
        if plate.no_light_png:
            thumbnail_entries[f"Metadata/plate_no_light_{pid}.png"] = plate.no_light_png
        if plate.top_png:
            thumbnail_entries[f"Metadata/top_{pid}.png"] = plate.top_png
        if plate.pick_png:
            thumbnail_entries[f"Metadata/pick_{pid}.png"] = plate.pick_png

        inst_lines: list[str] = []
        for oid in plate.object_ids:
            inst_lines.append(
                f"    <model_instance>\n"
                f'      <metadata key="object_id" value="{oid}"/>\n'
                f'      <metadata key="instance_id" value="0"/>\n'
                f'      <metadata key="identify_id" value="{ident_counter}"/>\n'
                f"    </model_instance>"
            )
            ident_counter += 1

        plate_meta_lines = [
            f'    <metadata key="plater_id" value="{pid}"/>',
            f'    <metadata key="plater_name" value="{_xml_escape(plate.name)}"/>',
            '    <metadata key="locked" value="false"/>',
            '    <metadata key="filament_map_mode" value="Auto For Flush"/>',
            f'    <metadata key="filament_maps" value="{fil_maps_str}"/>',
            f'    <metadata key="thumbnail_file" value="Metadata/plate_{pid}.png"/>',
        ]
        if plate.no_light_png:
            plate_meta_lines.append(
                f'    <metadata key="thumbnail_no_light_file" value="Metadata/plate_no_light_{pid}.png"/>'
            )
        if plate.top_png:
            plate_meta_lines.append(f'    <metadata key="top_file" value="Metadata/top_{pid}.png"/>')
        if plate.pick_png:
            plate_meta_lines.append(f'    <metadata key="pick_file" value="Metadata/pick_{pid}.png"/>')

        plate_xml_blocks.append(
            "  <plate>\n"
            + "\n".join(plate_meta_lines)
            + ("\n" + "\n".join(inst_lines) if inst_lines else "")
            + "\n  </plate>"
        )

    model_settings_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n'
        + "\n".join(ms_objects)
        + "\n"
        + "\n".join(plate_xml_blocks)
        + "\n  <assemble>\n"
        + "\n".join(assemble_items)
        + "\n  </assemble>\n</config>"
    ).encode("utf-8")

    slice_info_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<config>\n"
        "  <header>\n"
        '    <header_item key="X-BBL-Client-Name" value="ElegooSlicer"/>\n'
        f'    <header_item key="X-BBL-Client-Version" value="{_xml_escape(_format_client_version(elegoo_ver))}"/>\n'
        "  </header>\n"
        "</config>"
    ).encode("utf-8")

    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">\n'
        ' <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>\n'
        ' <Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/>\n'
        ' <Default Extension="png" ContentType="image/png"/>\n'
        ' <Default Extension="json" ContentType="application/json"/>\n'
        ' <Default Extension="config" ContentType="text/xml"/>\n'
        "</Types>"
    ).encode("utf-8")

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n'
        ' <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/>\n'
        ' <Relationship Target="/Metadata/plate_1.png" Id="rel-2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/thumbnail"/>\n'
        "</Relationships>"
    ).encode("utf-8")

    ir.report.output_file = str(out_p)
    report_json = json.dumps(ir.report.to_dict(), indent=2).encode("utf-8")

    try:
        with zipfile.ZipFile(tmp_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("[Content_Types].xml", content_types_xml)
            zf.writestr("_rels/.rels", root_rels_xml)
            zf.writestr("3D/3dmodel.model", root_model_xml)
            zf.writestr("3D/_rels/3dmodel.model.rels", model_rels_xml)
            for mpath, mbytes in submodel_files.items():
                zf.writestr(mpath, mbytes)
            zf.writestr("Metadata/project_settings.config", json.dumps(project_settings, indent=4).encode("utf-8"))
            zf.writestr("Metadata/model_settings.config", model_settings_xml)
            zf.writestr("Metadata/slice_info.config", slice_info_xml)
            zf.writestr(
                "Metadata/filament_sequence.json",
                b'{"plate_1":{"nozzle_sequence":[],"optimal_assignment":[],"sequence":[]}}',
            )
            zf.writestr("Metadata/cc2_conversion_report.json", report_json)
            for tpath, tbytes in thumbnail_entries.items():
                zf.writestr(tpath, tbytes)

        # Mandatory structural assertions before committing file
        errors = validate_elegoo_3mf(tmp_p)
        if errors:
            raise ValueError(f"Generated 3MF failed structural check: {'; '.join(errors)}")

        os.replace(tmp_p, out_p)
    finally:
        # On success os.replace consumes the temp file, so this only cleans up after a failed attempt
        try:
            tmp_p.unlink(missing_ok=True)
        except Exception:
            pass
    return out_p


def _xml_escape(s: str) -> str:
    return (
        (s or "")
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )
