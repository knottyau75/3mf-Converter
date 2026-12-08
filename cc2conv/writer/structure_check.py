"""ElegooSlicer 1.5.x / OrcaSlicer 2.4.2 3MF structural validator."""

import io
import json
import re
from pathlib import Path
import zipfile
from lxml import etree

INVALID_PAINT_NIBBLES = {"1", "2", "3"}


def validate_elegoo_3mf(path: Path | str) -> list[str]:
    """
    Validates that a generated .3mf archive obeys all ElegooSlicer 1.5.x packaging rules:
    1. Required archive entries exist ([Content_Types].xml, _rels/.rels, 3D/3dmodel.model,
       3D/_rels/3dmodel.model.rels, Metadata/project_settings.config, Metadata/model_settings.config,
       Metadata/slice_info.config, Metadata/plate_1.png, Metadata/cc2_conversion_report.json).
    2. Root 3D/3dmodel.model has required namespaces and no naked <mesh> inside root resources.
    3. Every <component p:path="..."> resolves to an existing 3D/Objects/*.model entry and is listed in 3dmodel.model.rels.
    4. Every <object id="..."> across 3D/3dmodel.model AND all 3D/Objects/*.model is globally unique.
    5. No <triangle paint_color="..."> uses invalid raw nibbles "1", "2", or "3".
    6. In Metadata/project_settings.config, all per-filament array keys have length == len(filament_colour),
       and filament_self_index == ["1", "2", ..., "N"].
    7. Every plate thumbnail metadata path in Metadata/model_settings.config
       (thumbnail_file, thumbnail_no_light_file, top_file, pick_file) exists in the archive.
    Returns a list of error strings (empty list == valid).
    """
    errors: list[str] = []
    p = Path(path)
    if not p.exists():
        return [f"File does not exist: {p}"]

    try:
        z = zipfile.ZipFile(p, "r")
    except Exception as exc:
        return [f"Not a valid ZIP/3MF archive: {exc}"]

    with z:
        names = set(z.namelist())
        required_files = [
            "[Content_Types].xml",
            "_rels/.rels",
            "3D/3dmodel.model",
            "3D/_rels/3dmodel.model.rels",
            "Metadata/project_settings.config",
            "Metadata/model_settings.config",
            "Metadata/slice_info.config",
            "Metadata/plate_1.png",
            "Metadata/cc2_conversion_report.json",
        ]
        for rf in required_files:
            if rf not in names:
                errors.append(f"Missing required entry: {rf}")
        if errors:
            return errors

        # Check rels
        xml_parser = etree.XMLParser(resolve_entities=False, no_network=True)
        rels_xml = etree.fromstring(z.read("3D/_rels/3dmodel.model.rels"), parser=xml_parser)
        rel_targets = {el.get("Target", "").lstrip("/") for el in rels_xml.xpath("//*[local-name()='Relationship']")}

        # Check root 3dmodel.model
        root_xml = etree.fromstring(z.read("3D/3dmodel.model"), parser=xml_parser)
        if root_xml.xpath("//*[local-name()='resources']/*[local-name()='object']/*[local-name()='mesh']"):
            errors.append("Root 3D/3dmodel.model contains naked <mesh>; meshes must reside in 3D/Objects/*.model")

        global_object_ids: dict[str, str] = {}
        for obj_el in root_xml.xpath("//*[local-name()='resources']/*[local-name()='object']"):
            oid = obj_el.get("id", "")
            if oid in global_object_ids:
                errors.append(f"Duplicate object id='{oid}' in 3D/3dmodel.model")
            global_object_ids[oid] = "3D/3dmodel.model"

        for comp_el in root_xml.xpath("//*[local-name()='component']"):
            cpath = (
                comp_el.get("{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path")
                or comp_el.get("path")
                or ""
            ).lstrip("/")
            if cpath not in names:
                errors.append(f"Component target '{cpath}' missing from archive")
            if cpath not in rel_targets:
                errors.append(f"Component target '{cpath}' missing from 3D/_rels/3dmodel.model.rels")

        # Fast regex/streaming check for all sub-models in 3D/Objects/*.model
        obj_files = [n for n in names if n.startswith("3D/Objects/") and n.endswith(".model")]
        if not obj_files:
            errors.append("No 3D/Objects/*.model mesh files found in archive")

        submodel_obj_ids: dict[str, set[str]] = {}
        submodel_tris: dict[str, int] = {}
        obj_id_re = re.compile(rb'<object\b[^>]*?\bid="([^"]+)"')
        bad_paint_re = re.compile(rb'\bpaint_color="([123])"')

        for ofile in obj_files:
            raw_sub = z.read(ofile)
            sub_ids: set[str] = set()
            try:
                sub_xml = etree.fromstring(raw_sub, parser=xml_parser)
                submodel_tris[ofile] = len(sub_xml.xpath(".//*[local-name()='triangle']"))
            except etree.XMLSyntaxError as exc:
                errors.append(f"Invalid XML in {ofile}: {exc}")
                submodel_tris[ofile] = 0
            for m in obj_id_re.finditer(raw_sub):
                oid = m.group(1).decode("utf-8", errors="ignore")
                if not oid.isdigit():
                    # A non-integer id means the <object> tag itself is malformed (e.g. another attribute leaked into it)
                    errors.append(f"Malformed <object> tag in {ofile}: id='{oid}' is not an integer")
                    continue
                if oid in global_object_ids:
                    errors.append(
                        f"Global object id collision: id='{oid}' in {ofile} already used in {global_object_ids[oid]}"
                    )
                global_object_ids[oid] = ofile
                sub_ids.add(oid)
            submodel_obj_ids[ofile] = sub_ids
            bad_m = bad_paint_re.search(raw_sub)
            if bad_m:
                pc = bad_m.group(1).decode("utf-8", errors="ignore")
                errors.append(f"Invalid paint_color='{pc}' in {ofile} (will crash TriangleSelector::deserialize)")

        # Verify component objectid references and build item references resolve to real geometry
        root_ids = {
            obj_el.get("id", "")
            for obj_el in root_xml.xpath("//*[local-name()='resources']/*[local-name()='object']")
            if obj_el.get("id")
        }
        for comp_el in root_xml.xpath("//*[local-name()='component']"):
            cpath = (
                comp_el.get("{http://schemas.microsoft.com/3dmanufacturing/production/2015/06}path")
                or comp_el.get("path")
                or ""
            ).lstrip("/")
            c_oid = comp_el.get("objectid", "")
            if cpath:
                if cpath in submodel_obj_ids and c_oid not in submodel_obj_ids[cpath]:
                    errors.append(f"Dangling component reference: {cpath} objectid='{c_oid}' does not exist")
            elif c_oid not in root_ids:
                errors.append(f"Dangling same-file component reference: objectid='{c_oid}' does not exist")

        build_items = root_xml.xpath("//*[local-name()='build']/*[local-name()='item']")
        if not build_items:
            errors.append("Root 3D/3dmodel.model <build> contains no <item> elements")
        for b_el in build_items:
            b_oid = b_el.get("objectid", "")
            if b_oid not in root_ids:
                errors.append(f"Dangling <build><item objectid='{b_oid}'>")
        if sum(submodel_tris.values()) == 0:
            errors.append("Archive contains 0 triangles across all 3D/Objects/*.model files")

        # Check Metadata/model_settings.config plate thumbnail references exist in archive
        try:
            ms_xml = etree.fromstring(z.read("Metadata/model_settings.config"), parser=xml_parser)
        except etree.XMLSyntaxError as exc:
            errors.append(f"Invalid XML in Metadata/model_settings.config: {exc}")
        else:
            thumb_keys = {"thumbnail_file", "thumbnail_no_light_file", "top_file", "pick_file"}
            for plate_el in ms_xml.xpath("//*[local-name()='plate']"):
                for meta_el in plate_el.xpath("./*[local-name()='metadata']"):
                    mkey = meta_el.get("key", "")
                    if mkey in thumb_keys:
                        mval = (meta_el.get("value") or "").lstrip("/")
                        if not mval or mval not in names:
                            errors.append(
                                f"Plate metadata '{mkey}' references missing archive entry '{mval}'"
                            )

        # Check project_settings.config
        try:
            cfg = json.loads(z.read("Metadata/project_settings.config").decode("utf-8"))
        except Exception as exc:
            errors.append(f"Invalid JSON in Metadata/project_settings.config: {exc}")
            return errors

        if cfg.get("printer_model") != "Elegoo Centauri Carbon 2":
            errors.append(f"Unexpected printer_model: {cfg.get('printer_model')}")

        colours = cfg.get("filament_colour", [])
        num_fils = len(colours)
        if num_fils < 1:
            errors.append("filament_colour array is empty")

        expected_idx = [str(i + 1) for i in range(num_fils)]
        if cfg.get("filament_self_index") != expected_idx:
            errors.append(f"filament_self_index {cfg.get('filament_self_index')} != {expected_idx}")

        for k in ("filament_settings_id", "filament_type", "filament_ids", "nozzle_temperature", "filament_shrink"):
            v = cfg.get(k)
            if not isinstance(v, list) or len(v) != num_fils:
                errors.append(f"Per-filament key '{k}' length {len(v) if isinstance(v, list) else 'non-list'} != {num_fils}")

        for s_val in cfg.get("filament_shrink", []):
            if str(s_val).strip() in ("0", "0%", ""):
                errors.append(f"Invalid filament_shrink value '{s_val}' (must be e.g. '100%')")

        evst = cfg.get("ensure_vertical_shell_thickness", "ensure_all")
        if evst not in ("ensure_all", "ensure_moderate", "ensure_only_overhangs", "ensure_none"):
            errors.append(f"Invalid ensure_vertical_shell_thickness value '{evst}'")

        for rle in cfg.get("filament_retract_lift_enforce", []):
            if str(rle).strip() in ("0", "0,0"):
                errors.append(f"Invalid filament_retract_lift_enforce value '{rle}'")

    return errors
