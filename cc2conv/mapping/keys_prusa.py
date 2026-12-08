"""PrusaSlicer / SuperSlicer INI key translation to OrcaSlicer / ElegooSlicer keys."""

from typing import Any

PRUSA_TO_ORCA_KEYS: dict[str, str] = {
    "layer_height": "layer_height",
    "first_layer_height": "initial_layer_print_height",
    "perimeters": "wall_loops",
    "top_solid_layers": "top_shell_layers",
    "bottom_solid_layers": "bottom_shell_layers",
    "top_solid_min_thickness": "top_shell_thickness",
    "bottom_solid_min_thickness": "bottom_shell_thickness",
    "fill_density": "sparse_infill_density",
    "fill_pattern": "sparse_infill_pattern",
    "top_fill_pattern": "top_surface_pattern",
    "bottom_fill_pattern": "bottom_surface_pattern",
    "solid_fill_pattern": "internal_solid_infill_pattern",
    "infill_overlap": "infill_wall_overlap",
    "fill_angle": "infill_direction",
    "perimeter_generator": "wall_generator",
    "external_perimeters_first": "wall_sequence",
    "thin_walls": "detect_thin_wall",
    "extra_perimeters_on_overhangs": "extra_perimeters_on_overhangs",
    "ensure_vertical_shell_thickness": "ensure_vertical_shell_thickness",
    "support_material": "enable_support",
    "support_material_auto": "support_type",
    "support_material_style": "support_style",
    "support_material_threshold": "support_threshold_angle",
    "support_material_buildplate_only": "support_on_build_plate_only",
    "support_material_contact_distance": "support_top_z_distance",
    "support_material_bottom_contact_distance": "support_bottom_z_distance",
    "support_material_interface_layers": "support_interface_top_layers",
    "support_material_bottom_interface_layers": "support_interface_bottom_layers",
    "support_material_interface_spacing": "support_interface_spacing",
    "support_material_xy_spacing": "support_object_xy_distance",
    "raft_layers": "raft_layers",
    "brim_width": "brim_width",
    "brim_separation": "brim_object_gap",
    "skirts": "skirt_loops",
    "skirt_distance": "skirt_distance",
    "skirt_height": "skirt_height",
    "seam_position": "seam_position",
    "ironing": "ironing_type",
    "ironing_type": "ironing_type",
    "ironing_flowrate": "ironing_flow",
    "ironing_spacing": "ironing_spacing",
    "fuzzy_skin": "fuzzy_skin",
    "fuzzy_skin_thickness": "fuzzy_skin_thickness",
    "fuzzy_skin_point_dist": "fuzzy_skin_point_distance",
    "spiral_vase": "spiral_mode",
    "elefant_foot_compensation": "elefant_foot_compensation",
    "xy_size_compensation": "xy_contour_compensation",
    "avoid_crossing_perimeters": "reduce_crossing_wall",
    "wipe_into_infill": "flush_into_infill",
    "wipe_into_objects": "flush_into_objects",
}


def translate_prusa_ini(ini_dict: dict[str, str]) -> dict[str, Any]:
    """Translate PrusaSlicer INI key-values into Orca/ElegooSlicer format."""
    out: dict[str, Any] = {}
    for pk, pv in ini_dict.items():
        pv = pv.strip()
        if pv.lower() in ("nil", "none", ""):
            continue
        ok = PRUSA_TO_ORCA_KEYS.get(pk)
        if not ok:
            continue
        if pk == "external_perimeters_first":
            out[ok] = "outer wall/inner wall" if pv in ("1", "true") else "inner wall/outer wall"
        elif pk == "support_material_auto":
            if "support_type" not in out:
                out["support_type"] = "normal(auto)" if pv.lower() in ("1", "true") else "normal(manual)"
        elif pk == "support_material_style":
            if "organic" in pv.lower() or "tree" in pv.lower():
                out["support_type"] = "tree(auto)"
                out["support_style"] = "organic"
            else:
                out["support_type"] = "normal(auto)"
                out["support_style"] = "grid"
        elif pk == "ironing":
            if pv.lower() in ("1", "true"):
                out["ironing_type"] = ini_dict.get("ironing_type", "top")
            else:
                out["ironing_type"] = "no ironing"
        elif pk == "ironing_type":
            ironing_flag = ini_dict.get("ironing", "").strip().lower()
            if ironing_flag in ("0", "false"):
                out["ironing_type"] = "no ironing"
            else:
                out["ironing_type"] = pv
        elif pk == "brim_width":
            try:
                bw = float(pv)
                out["brim_width"] = pv
                out["brim_type"] = "outer_only" if bw > 0 else "no_brim"
            except Exception:
                pass
        else:
            out[ok] = pv
    return out
