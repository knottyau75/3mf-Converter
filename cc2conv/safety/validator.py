"""Safety validator and clamper for Elegoo Centauri Carbon 2 + CANVAS."""

from typing import Any
from cc2conv.model.project import ClampedItem, ProjectIR
from cc2conv.profiles.loader import get_filament_preset
from cc2conv.safety.limits import CC2_LIMITS

LINE_WIDTH_KEYS = (
    "line_width",
    "initial_layer_line_width",
    "outer_wall_line_width",
    "inner_wall_line_width",
    "sparse_infill_line_width",
    "internal_solid_infill_line_width",
    "top_surface_line_width",
    "support_line_width",
)

SPEED_TO_WIDTH_KEYS = {
    "outer_wall_speed": "outer_wall_line_width",
    "inner_wall_speed": "inner_wall_line_width",
    "sparse_infill_speed": "sparse_infill_line_width",
    "internal_solid_infill_speed": "internal_solid_infill_line_width",
    "top_surface_speed": "top_surface_line_width",
    "gap_infill_speed": "line_width",
    "support_speed": "support_line_width",
    "support_interface_speed": "support_line_width",
    "bridge_speed": "line_width",
    "internal_bridge_speed": "line_width",
    "overhang_1_speed": "outer_wall_line_width",
    "overhang_2_speed": "outer_wall_line_width",
    "overhang_3_speed": "outer_wall_line_width",
    "overhang_4_speed": "outer_wall_line_width",
    "small_perimeter_speed": "outer_wall_line_width",
    "ironing_speed": "line_width",
    "initial_layer_speed": "initial_layer_line_width",
    "initial_layer_infill_speed": "initial_layer_line_width",
}


def _to_float(val: Any, default: float) -> float:
    if val is None:
        return default
    if isinstance(val, list):
        val = val[0] if val else default
    s = str(val).strip()
    if s.endswith("%"):
        try:
            return float(s[:-1]) * 0.01 * 0.4
        except Exception:
            return default
    s = s.rstrip("mm/s").rstrip("mm")
    try:
        return float(s)
    except Exception:
        return default


def _fmt_num(val: float) -> str:
    return f"{val:.2f}".rstrip("0").rstrip(".")


def validate_and_clamp(
    ir: ProjectIR,
    process_cfg: dict[str, Any],
    filament_cfgs: list[dict[str, Any]],
    modified_keys: set[str],
) -> None:
    """
    Enforces CC2 + CANVAS safety rules on `process_cfg`, `filament_cfgs`, and per-object/part overrides.
    Records all clamped values and warnings in `ir.report`.
    """
    lim = CC2_LIMITS

    # 1. Check CANVAS 4-slot limit against actually USED filaments (keep all listed colours in output)
    num_fils = len(ir.filaments)
    used_fils = [f for f in ir.filaments if f.used]
    if not used_fils and ir.filaments:
        used_fils = [ir.filaments[0]]
    num_used = len(used_fils)
    if num_used > lim.canvas_slots:
        overflow_used = used_fils[lim.canvas_slots :]
        extra_slots = ", ".join(f"#{f.index} ({f.colour})" for f in overflow_used)
        listed_note = f" (of {num_fils} listed)" if num_fils != num_used else ""
        ir.report.add_warning(
            "FILAMENT_COUNT_EXCEEDS_CANVAS",
            f"Project uses {num_used} filaments{listed_note} (> {lim.canvas_slots} CANVAS slots). Kept all {num_fils} colours; manual filament swaps required for slots: {extra_slots}.",
            context={
                "filament_count": num_used,
                "listed_filament_count": num_fils,
                "canvas_slots": lim.canvas_slots,
                "used_slots": [f.index for f in used_fils],
                "extra_slots": [f.index for f in overflow_used],
            },
        )
    else:
        high_used = [f for f in used_fils if f.index > lim.canvas_slots]
        if high_used:
            remap_slots = ", ".join(f"#{f.index} ({f.colour})" for f in high_used)
            ir.report.add_warning(
                "FILAMENT_SLOT_REMAP_RECOMMENDED",
                f"Project uses {num_used} of {num_fils} listed filaments (fits within {lim.canvas_slots} CANVAS slots), but used slot(s) {remap_slots} sit above slot #{lim.canvas_slots}; map them to active CANVAS trays 1–{lim.canvas_slots} in ElegooSlicer.",
                context={
                    "filament_count": num_used,
                    "listed_filament_count": num_fils,
                    "canvas_slots": lim.canvas_slots,
                    "used_slots": [f.index for f in used_fils],
                    "high_slots": [f.index for f in high_used],
                },
            )

    # 2. Clamp layer height & initial layer height
    lh = _to_float(process_cfg.get("layer_height"), 0.20)
    if lh < lim.min_layer_height or lh > lim.max_layer_height:
        clamped_lh = max(lim.min_layer_height, min(lim.max_layer_height, lh))
        ir.report.clamped_settings.append(
            ClampedItem("layer_height", process_cfg.get("layer_height"), _fmt_num(clamped_lh),
                        f"CC2 0.4 mm nozzle safe layer range [{lim.min_layer_height}, {lim.max_layer_height}] mm")
        )
        process_cfg["layer_height"] = _fmt_num(clamped_lh)
        modified_keys.add("layer_height")
        lh = clamped_lh

    flh = _to_float(process_cfg.get("initial_layer_print_height"), 0.20)
    if flh < lim.min_first_layer_height or flh > lim.max_first_layer_height:
        clamped_flh = max(lim.min_first_layer_height, min(lim.max_first_layer_height, flh))
        ir.report.clamped_settings.append(
            ClampedItem("initial_layer_print_height", process_cfg.get("initial_layer_print_height"), _fmt_num(clamped_flh),
                        f"CC2 0.4 mm nozzle safe first layer range [{lim.min_first_layer_height}, {lim.max_first_layer_height}] mm")
        )
        process_cfg["initial_layer_print_height"] = _fmt_num(clamped_flh)
        modified_keys.add("initial_layer_print_height")
        flh = clamped_flh

    # 3. Clamp line widths
    for wk in LINE_WIDTH_KEYS:
        if wk not in process_cfg:
            continue
        raw_w = str(process_cfg[wk]).strip()
        if raw_w.endswith("%"):
            try:
                pct = float(raw_w[:-1])
            except (TypeError, ValueError):
                # A malformed percentage must not fail the whole conversion; leave this line width untouched
                ir.report.add_warning(
                    "MALFORMED_SETTING_IGNORED",
                    f"Ignoring malformed percent line width for {wk}: {raw_w!r}",
                    context={"key": wk, "raw_value": raw_w},
                )
                continue
            w_mm = round(0.4 * pct / 100.0, 3)
        else:
            w_mm = _to_float(raw_w, 0.42)
        if w_mm > 0 and (w_mm < lim.min_line_width or w_mm > lim.max_line_width):
            clamped_w = max(lim.min_line_width, min(lim.max_line_width, w_mm))
            ir.report.clamped_settings.append(
                ClampedItem(wk, raw_w, _fmt_num(clamped_w),
                            f"CC2 0.4 mm nozzle line width range [{lim.min_line_width}, {lim.max_line_width}] mm")
            )
            process_cfg[wk] = _fmt_num(clamped_w)
            modified_keys.add(wk)

    # 4. Determine minimum volumetric flow ceiling across all active (used) filaments
    active_zero_indices = {f.index - 1 for f in used_fils}
    min_max_flow = 22.0
    limiting_filament_name = "Elegoo PLA Basic @ECC2"
    for idx, f_cfg in enumerate(filament_cfgs):
        if active_zero_indices and idx not in active_zero_indices:
            continue
        mvs = _to_float(f_cfg.get("filament_max_volumetric_speed"), 18.0)
        if mvs > 0 and mvs < min_max_flow:
            min_max_flow = mvs
            fname = f_cfg.get("filament_settings_id", ["Elegoo PLA @ECC2"])
            limiting_filament_name = fname[0] if isinstance(fname, list) else str(fname)

    # 5. Volumetric flow check: speed * line_width * layer_height <= min_max_flow
    default_w = _to_float(process_cfg.get("line_width"), 0.42)
    for sk, wk in SPEED_TO_WIDTH_KEYS.items():
        if sk not in process_cfg:
            continue
        raw_s = str(process_cfg[sk]).strip()
        if raw_s.endswith("%"):
            continue
        spd = _to_float(raw_s, 100.0)
        w = _to_float(process_cfg.get(wk), default_w)
        if w <= 0:
            w = 0.42
        eff_lh = flh if "initial_layer" in sk else lh
        flow = spd * w * eff_lh
        if flow > min_max_flow and eff_lh > 0 and w > 0:
            safe_spd = int(min_max_flow / (w * eff_lh))
            safe_spd = max(1, min(int(lim.max_speed_xy), safe_spd))
            if safe_spd < int(spd):
                ir.report.clamped_settings.append(
                    ClampedItem(
                        sk,
                        raw_s,
                        str(safe_spd),
                        f"Volumetric flow {flow:.1f} mm³/s exceeded {limiting_filament_name} ceiling ({min_max_flow:.1f} mm³/s at {w:.2f}×{eff_lh:.2f} mm)",
                    )
                )
                process_cfg[sk] = str(safe_spd)
                modified_keys.add(sk)

    # 6. Validate bed & nozzle temperatures per filament
    bed_temp_keys = (
        "hot_plate_temp", "hot_plate_temp_initial_layer",
        "textured_plate_temp", "textured_plate_temp_initial_layer",
        "cool_plate_temp", "cool_plate_temp_initial_layer",
        "eng_plate_temp", "eng_plate_temp_initial_layer",
        "supertack_plate_temp", "supertack_plate_temp_initial_layer",
        "textured_cool_plate_temp", "textured_cool_plate_temp_initial_layer",
    )
    for f_idx, f_cfg in enumerate(filament_cfgs):
        for btk in bed_temp_keys:
            if btk in f_cfg:
                t = _to_float(f_cfg[btk], 60.0)
                if t > lim.max_bed_temp:
                    ir.report.clamped_settings.append(
                        ClampedItem(f"{btk}[{f_idx+1}]", t, int(lim.max_bed_temp), f"CC2 max bed temperature is {int(lim.max_bed_temp)} °C")
                    )
                    f_cfg[btk] = [str(int(lim.max_bed_temp))]

    # 7. Validate support filament index bounds
    for sfk in ("support_filament", "support_interface_filament", "wall_filament", "sparse_infill_filament", "solid_infill_filament"):
        if sfk in process_cfg:
            idx_val = int(_to_float(process_cfg[sfk], 0))
            if idx_val > num_fils or idx_val < 0:
                ir.report.clamped_settings.append(
                    ClampedItem(sfk, idx_val, 0, f"Filament index {idx_val} out of range (0..{num_fils}); reset to default (0)")
                )
                process_cfg[sfk] = "0"

    # 8. Validate per-object and per-part overrides
    def _clamp_overrides(ov: dict[str, Any], label: str, parent_ov: dict[str, Any] | None = None) -> None:
        # Pass 1: clamp layer heights & line widths first so speed flow checks use effective clamped dimensions
        for ok, oval in list(ov.items()):
            if ok == "layer_height":
                v = _to_float(oval, lh)
                if v < lim.min_layer_height or v > lim.max_layer_height:
                    c = max(lim.min_layer_height, min(lim.max_layer_height, v))
                    ir.report.clamped_settings.append(
                        ClampedItem(f"{label}.{ok}", oval, _fmt_num(c), "Per-object layer height clamped to CC2 0.4 mm range")
                    )
                    ov[ok] = _fmt_num(c)
            elif ok == "initial_layer_print_height":
                v = _to_float(oval, flh)
                if v < lim.min_first_layer_height or v > lim.max_first_layer_height:
                    c = max(lim.min_first_layer_height, min(lim.max_first_layer_height, v))
                    ir.report.clamped_settings.append(
                        ClampedItem(f"{label}.{ok}", oval, _fmt_num(c), "Per-object first layer height clamped to CC2 0.4 mm range")
                    )
                    ov[ok] = _fmt_num(c)
            elif ok in LINE_WIDTH_KEYS:
                v = _to_float(oval, 0.42)
                if v > 0 and (v < lim.min_line_width or v > lim.max_line_width):
                    c = max(lim.min_line_width, min(lim.max_line_width, v))
                    ir.report.clamped_settings.append(
                        ClampedItem(f"{label}.{ok}", oval, _fmt_num(c), "Per-object line width clamped to CC2 0.4 mm range")
                    )
                    ov[ok] = _fmt_num(c)

        parent = parent_ov or {}
        eff_obj_lh = _to_float(ov.get("layer_height") if "layer_height" in ov else parent.get("layer_height"), lh)
        eff_obj_flh = _to_float(
            ov.get("initial_layer_print_height")
            if "initial_layer_print_height" in ov
            else parent.get("initial_layer_print_height"),
            flh,
        )
        eff_obj_def_w = _to_float(ov.get("line_width") if "line_width" in ov else parent.get("line_width"), default_w)

        # Pass 2: volumetric flow check using effective per-object/part width and layer height
        for ok, oval in list(ov.items()):
            if ok not in SPEED_TO_WIDTH_KEYS:
                continue
            raw_s = str(oval).strip()
            if raw_s.endswith("%"):
                continue
            v = _to_float(raw_s, 100.0)
            wk = SPEED_TO_WIDTH_KEYS[ok]
            raw_w = ov.get(wk) if wk in ov else (parent.get(wk) if wk in parent else process_cfg.get(wk))
            eff_w = _to_float(raw_w, eff_obj_def_w)
            if eff_w <= 0:
                eff_w = 0.42
            eff_h = eff_obj_flh if "initial_layer" in ok else eff_obj_lh
            flow = v * eff_w * eff_h
            if flow > min_max_flow and eff_w > 0 and eff_h > 0:
                safe_v = max(1, min(int(lim.max_speed_xy), int(min_max_flow / (eff_w * eff_h))))
                if safe_v < int(v):
                    ir.report.clamped_settings.append(
                        ClampedItem(
                            f"{label}.{ok}",
                            oval,
                            str(safe_v),
                            f"Per-object speed clamped for {min_max_flow:.1f} mm³/s flow ceiling ({eff_w:.2f}×{eff_h:.2f} mm)",
                        )
                    )
                    ov[ok] = str(safe_v)

    for obj in ir.objects:
        if obj.extruder < 1 or obj.extruder > max(1, num_fils):
            obj.extruder = 1
        _clamp_overrides(obj.overrides, f"Object({obj.name})")
        for pt in obj.parts:
            if pt.extruder < 1 or pt.extruder > max(1, num_fils):
                pt.extruder = 1
            _clamp_overrides(pt.overrides, f"Part({pt.name})", parent_ov=obj.overrides)
