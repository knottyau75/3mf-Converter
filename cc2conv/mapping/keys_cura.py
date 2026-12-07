"""UltiMaker Cura .cfg key translation to OrcaSlicer / ElegooSlicer keys."""

from typing import Any

CURA_TO_ORCA_KEYS: dict[str, str] = {
    "layer_height": "layer_height",
    "layer_height_0": "initial_layer_print_height",
    "wall_line_count": "wall_loops",
    "top_layers": "top_shell_layers",
    "bottom_layers": "bottom_shell_layers",
    "top_thickness": "top_shell_thickness",
    "bottom_thickness": "bottom_shell_thickness",
    "infill_sparse_density": "sparse_infill_density",
    "infill_pattern": "sparse_infill_pattern",
    "top_bottom_pattern": "top_surface_pattern",
    "infill_overlap": "infill_wall_overlap",
    "inset_direction": "wall_sequence",
    "fill_outline_gaps": "detect_thin_wall",
    "support_enable": "enable_support",
    "support_structure": "support_type",
    "support_angle": "support_threshold_angle",
    "support_type": "support_on_build_plate_only",
    "support_z_distance": "support_top_z_distance",
    "support_xy_distance": "support_object_xy_distance",
    "adhesion_type": "brim_type",
    "brim_width": "brim_width",
    "skirt_line_count": "skirt_loops",
    "skirt_gap": "skirt_distance",
    "z_seam_type": "seam_position",
    "ironing_enabled": "ironing_type",
    "magic_fuzzy_skin_enabled": "fuzzy_skin",
    "magic_fuzzy_skin_thickness": "fuzzy_skin_thickness",
    "magic_fuzzy_skin_point_dist": "fuzzy_skin_point_distance",
    "magic_spiralize": "spiral_mode",
    "xy_offset": "xy_contour_compensation",
    "xy_offset_layer_0": "elefant_foot_compensation",
}


def translate_cura_settings(cura_dict: dict[str, str]) -> dict[str, Any]:
    """Translate UltiMaker Cura settings into Orca/ElegooSlicer format."""
    out: dict[str, Any] = {}
    for ck, cv in cura_dict.items():
        cv = cv.strip()
        if not cv:
            continue
        ok = CURA_TO_ORCA_KEYS.get(ck)
        if not ok:
            continue
        if ck == "infill_sparse_density":
            out[ok] = cv if cv.endswith("%") else f"{cv}%"
        elif ck == "support_enable":
            out[ok] = "1" if cv.lower() in ("true", "1") else "0"
        elif ck == "support_structure":
            out[ok] = "tree(auto)" if "tree" in cv.lower() else "normal(auto)"
        elif ck == "support_type":
            out[ok] = "1" if "buildplate" in cv.lower() else "0"
        elif ck == "adhesion_type":
            if "brim" in cv.lower():
                out["brim_type"] = "outer_only"
            elif "raft" in cv.lower():
                out["raft_layers"] = "3"
                out["brim_type"] = "no_brim"
            else:
                out["brim_type"] = "no_brim"
        elif ck == "ironing_enabled":
            out[ok] = "top" if cv.lower() in ("true", "1") else "no ironing"
        elif ck == "magic_fuzzy_skin_enabled":
            out[ok] = "contour" if cv.lower() in ("true", "1") else "none"
        elif ck == "magic_spiralize":
            out[ok] = "1" if cv.lower() in ("true", "1") else "0"
        elif ck == "z_seam_type":
            low = cv.lower()
            if "random" in low:
                out[ok] = "random"
            elif "back" in low or "user" in low:
                out[ok] = "back"
            elif "sharpest" in low or "corner" in low:
                out[ok] = "aligned"
            else:
                out[ok] = "nearest"
        else:
            out[ok] = cv
    return out
