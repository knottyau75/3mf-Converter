"""Process preset selection and Hybrid Design-Intent settings carry-over."""

import re
from typing import Any
from cc2conv.model.project import ProjectIR
from cc2conv.profiles.loader import get_process_preset

# Design-intent keys carried over from source project into CC2 process preset
INTENT_KEYS: set[str] = {
    # Layer height & line widths
    "layer_height",
    "initial_layer_print_height",
    "line_width",
    "initial_layer_line_width",
    "outer_wall_line_width",
    "inner_wall_line_width",
    "sparse_infill_line_width",
    "internal_solid_infill_line_width",
    "top_surface_line_width",
    "support_line_width",
    # Shells & walls
    "wall_loops",
    "top_shell_layers",
    "bottom_shell_layers",
    "top_shell_thickness",
    "bottom_shell_thickness",
    "wall_generator",
    "wall_sequence",
    "detect_thin_wall",
    "only_one_wall_top",
    "only_one_wall_first_layer",
    "alternate_extra_wall",
    "ensure_vertical_shell_thickness",
    "extra_perimeters_on_overhangs",
    "detect_overhang_wall",
    # Infill
    "sparse_infill_density",
    "sparse_infill_pattern",
    "internal_solid_infill_pattern",
    "top_surface_pattern",
    "bottom_surface_pattern",
    "infill_wall_overlap",
    "top_bottom_infill_wall_overlap",
    "infill_direction",
    "solid_infill_direction",
    "infill_combination",
    "minimum_sparse_infill_area",
    # Supports
    "enable_support",
    "support_type",
    "support_style",
    "support_threshold_angle",
    "support_on_build_plate_only",
    "support_critical_regions_only",
    "support_remove_small_overhang",
    "support_top_z_distance",
    "support_bottom_z_distance",
    "support_interface_top_layers",
    "support_interface_bottom_layers",
    "support_interface_pattern",
    "support_interface_spacing",
    "support_bottom_interface_spacing",
    "support_object_xy_distance",
    "support_expansion",
    "support_base_pattern",
    "support_base_pattern_spacing",
    "support_filament",
    "support_interface_filament",
    "tree_support_branch_angle",
    "tree_support_branch_angle_organic",
    "tree_support_branch_diameter",
    "tree_support_branch_diameter_angle",
    "tree_support_branch_diameter_organic",
    "tree_support_branch_distance",
    "tree_support_branch_distance_organic",
    "tree_support_brim_width",
    "tree_support_auto_brim",
    "tree_support_tip_diameter",
    "tree_support_top_rate",
    "tree_support_wall_count",
    "support_ironing",
    "raft_layers",
    "enforce_support_layers",
    "bridge_no_support",
    # Adhesion / brim / skirt
    "brim_type",
    "brim_width",
    "brim_object_gap",
    "brim_ears_detection_length",
    "brim_ears_max_angle",
    "skirt_loops",
    "skirt_distance",
    "skirt_height",
    "draft_shield",
    # Seams, ironing, surface, special modes
    "seam_position",
    "seam_gap",
    "seam_slope_type",
    "seam_slope_conditional",
    "seam_slope_entire_loop",
    "seam_slope_inner_walls",
    "seam_slope_min_length",
    "seam_slope_start_height",
    "seam_slope_steps",
    "staggered_inner_seams",
    "ironing_type",
    "ironing_pattern",
    "ironing_flow",
    "ironing_spacing",
    "ironing_inset",
    "ironing_angle",
    "fuzzy_skin",
    "fuzzy_skin_first_layer",
    "fuzzy_skin_mode",
    "fuzzy_skin_noise_type",
    "fuzzy_skin_octaves",
    "fuzzy_skin_persistence",
    "fuzzy_skin_point_distance",
    "fuzzy_skin_scale",
    "fuzzy_skin_thickness",
    "spiral_mode",
    "spiral_mode_smooth",
    "slicing_mode",
    "print_sequence",
    "elefant_foot_compensation",
    "elefant_foot_compensation_layers",
    "xy_hole_compensation",
    "xy_contour_compensation",
    "hole_to_polyhole",
    "reduce_crossing_wall",
    "make_overhang_printable",
    "make_overhang_printable_angle",
    "make_overhang_printable_hole_size",
    "flush_into_infill",
    "flush_into_objects",
    "flush_into_support",
    "interface_shells",
    "interlocking_beam",
}

# Supported infill pattern names in ElegooSlicer 1.5.x
VALID_SPARSE_PATTERNS: set[str] = {
    "rectilinear", "grid", "triangles", "cubic", "gyroid", "honeycomb",
    "adaptivecubic", "alignedrectilinear", "3dhoneycomb", "hilbertcurve",
    "archimedeanchords", "octagramspiral", "supportcubic", "lightning",
    "concentric", "crosshatch", "zig-zag", "line",
}

PATTERN_SYNONYMS: dict[str, str] = {
    "monotonic": "rectilinear",
    "monotonicline": "line",
    "stars": "triangles",
    "cubic_subdivision": "adaptivecubic",
    "quarter_cubic": "cubic",
    "octet": "cubic",
    "tri-hexagon": "triangles",
    "cross": "crosshatch",
    "CrossHatch": "crosshatch",
    "zigzag": "zig-zag",
}


def _parse_float(val: Any, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, list):
        val = val[0] if val else default
    s = str(val).strip().rstrip("%").rstrip("mm")
    try:
        return float(s)
    except Exception:
        return default


def choose_cc2_process_preset(ir: ProjectIR) -> tuple[str, float]:
    """Select the nearest CC2 0.4 nozzle system process preset and scaled layer height."""
    src_cfg = ir.source_settings
    src_nozzle = ir.source_nozzle if ir.source_nozzle > 0 else 0.4
    raw_lh = _parse_float(src_cfg.get("layer_height"), 0.20)

    # Scale layer height if source was sliced for a different nozzle (e.g., 0.2 or 0.6)
    if abs(src_nozzle - 0.4) > 0.05:
        scaled_lh = round(raw_lh * (0.4 / src_nozzle), 2)
        scaled_lh = max(0.08, min(0.28, scaled_lh))
        ir.report.add_warning(
            "NOZZLE_LAYER_HEIGHT_RESCALED",
            f"Source nozzle was {src_nozzle:.2f} mm (layer height {raw_lh:.2f} mm); rescaled target layer height to {scaled_lh:.2f} mm for CC2 0.4 mm nozzle.",
            context={
                "source_nozzle_mm": round(src_nozzle, 2),
                "source_layer_height_mm": round(raw_lh, 2),
                "target_layer_height_mm": round(scaled_lh, 2),
            },
        )
    else:
        scaled_lh = raw_lh

    # Determine wall loops & infill density to distinguish Standard vs Strength at 0.20mm
    walls = int(_parse_float(src_cfg.get("wall_loops"), 2))
    infill = _parse_float(src_cfg.get("sparse_infill_density"), 15.0)
    src_print_id = str(src_cfg.get("print_settings_id", "")).lower()

    if scaled_lh <= 0.14:
        preset = "0.12mm Fine @Elegoo CC2 0.4 nozzle"
    elif scaled_lh <= 0.18:
        preset = "0.16mm Optimal @Elegoo CC2 0.4 nozzle"
    elif scaled_lh <= 0.22:
        if walls >= 4 or infill >= 25.0 or "strength" in src_print_id or "structural" in src_print_id:
            preset = "0.20mm Strength @Elegoo CC2 0.4 nozzle"
        else:
            preset = "0.20mm Standard @Elegoo CC2 0.4 nozzle"
    elif scaled_lh <= 0.26:
        preset = "0.24mm Draft @Elegoo CC2 0.4 nozzle"
    else:
        preset = "0.28mm Extra Draft @Elegoo CC2 0.4 nozzle"

    return preset, scaled_lh


def normalize_intent_value(key: str, val: Any) -> Any:
    """Normalize pattern names or boolean strings across slicers."""
    if isinstance(val, list):
        return val
    s = str(val).strip()
    if key == "sparse_infill_pattern":
        low = s.lower()
        if low in PATTERN_SYNONYMS:
            return PATTERN_SYNONYMS[low]
        if low in VALID_SPARSE_PATTERNS:
            return low
        return "gyroid"
    if key in ("top_surface_pattern", "bottom_surface_pattern", "internal_solid_infill_pattern"):
        low = s.lower()
        if low in ("monotonic", "monotonicline", "rectilinear", "concentric", "hilbertcurve", "archimedeanchords", "octagramspiral"):
            return low
        return "monotonicline"
    if key == "support_type":
        low = s.lower()
        if "tree" in low or "organic" in low:
            return "tree(auto)" if "manual" not in low else "tree(manual)"
        if "normal" in low or "grid" in low or "snug" in low:
            return "normal(auto)" if "manual" not in low else "normal(manual)"
    if key == "wall_sequence":
        low = s.lower()
        if "outside" in low or ("outer" in low and ("inner" not in low or low.find("outer") < low.find("inner"))):
            return "outer wall/inner wall"
        return "inner wall/outer wall"
    if key == "ensure_vertical_shell_thickness":
        low = s.lower()
        if low in ("ensure_all", "ensure_moderate", "ensure_only_overhangs", "ensure_none"):
            return low
        if low in ("disabled", "none", "0", "false"):
            return "ensure_none"
        if "moderate" in low:
            return "ensure_moderate"
        if "overhang" in low:
            return "ensure_only_overhangs"
        return "ensure_all"
    if key == "filament_retract_lift_enforce":
        low = s.lower()
        if low in ("0", "0,0", ""):
            return "nil"
    return s


def apply_hybrid_process_mapping(ir: ProjectIR) -> tuple[dict[str, Any], set[str]]:
    """
    Build the target process settings dictionary by starting from the chosen CC2 system process preset
    and overlaying the source's design-intent settings.
    Returns (process_dict, modified_process_keys).
    """
    preset_name, scaled_lh = choose_cc2_process_preset(ir)
    base_proc = get_process_preset(preset_name)
    ir.report.target_process = preset_name

    src = ir.source_settings
    modified_keys: set[str] = set()

    for key in INTENT_KEYS:
        if key not in src:
            continue
        raw_val = src[key]
        if raw_val is None or raw_val == "":
            continue

        # If source was rescaled from another nozzle, use scaled layer height
        if key == "layer_height" and abs(ir.source_nozzle - 0.4) > 0.05:
            norm_val = f"{scaled_lh:.2f}".rstrip("0").rstrip(".")
        elif key == "initial_layer_print_height" and abs(ir.source_nozzle - 0.4) > 0.05:
            norm_val = "0.2"
        else:
            norm_val = normalize_intent_value(key, raw_val)

        base_val = base_proc.get(key)
        if str(base_val) != str(norm_val) or key in ir.changed_keys:
            base_proc[key] = norm_val
            modified_keys.add(key)
            ir.report.carried_settings[key] = norm_val

    # Multi-color prime tower handling (only enable when >1 filament is actually used)
    used_filaments = [f for f in ir.filaments if f.used]
    if len(used_filaments) > 1 or (not used_filaments and len(ir.filaments) > 1):
        base_proc["enable_prime_tower"] = "1"
        base_proc["flush_into_infill"] = src.get("flush_into_infill", "1")
        base_proc["flush_into_support"] = src.get("flush_into_support", "1")
    else:
        base_proc["enable_prime_tower"] = "0"

    return base_proc, modified_keys
