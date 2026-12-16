"""Plate layout, re-centring, 256x256x256 bounds check, and multi-plate overflow packing."""

from cc2conv.model.project import PlateInfo, ProjectIR, SceneObject
from cc2conv.safety.limits import CC2_LIMITS


def parse_transform_3x4(t_str: str) -> list[float]:
    """Parse 3MF 12-float affine transform: m00 m01 m02 m10 m11 m12 m20 m21 m22 tx ty tz."""
    parts = [float(x) for x in (t_str or "").split() if x]
    if len(parts) == 12:
        return parts
    return [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, 128.0, 128.0, 0.0]


def format_transform_3x4(m: list[float]) -> str:
    return " ".join(f"{v:.4f}".rstrip("0").rstrip(".") if abs(v) >= 1e-6 else "0" for v in m)


def apply_transform_to_bbox(
    bmin: tuple[float, float, float],
    bmax: tuple[float, float, float],
    m: list[float],
) -> tuple[float, float, float, float, float, float]:
    """Transform an axis-aligned 3D bounding box by a 3MF 3x4 transform matrix."""
    corners = [
        (bmin[0], bmin[1], bmin[2]),
        (bmin[0], bmin[1], bmax[2]),
        (bmin[0], bmax[1], bmin[2]),
        (bmin[0], bmax[1], bmax[2]),
        (bmax[0], bmin[1], bmin[2]),
        (bmax[0], bmin[1], bmax[2]),
        (bmax[0], bmax[1], bmin[2]),
        (bmax[0], bmax[1], bmax[2]),
    ]
    xs, ys, zs = [], [], []
    for x, y, z in corners:
        wx = m[0] * x + m[3] * y + m[6] * z + m[9]
        wy = m[1] * x + m[4] * y + m[7] * z + m[10]
        wz = m[2] * x + m[5] * y + m[8] * z + m[11]
        xs.append(wx)
        ys.append(wy)
        zs.append(wz)
    return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))


def compute_object_world_bbox(obj: SceneObject) -> tuple[float, float, float, float, float, float]:
    """Compute world-space bounding box of a SceneObject across its parts."""
    item_m = parse_transform_3x4(obj.item_transform)
    if not obj.parts:
        tx, ty, tz = item_m[9], item_m[10], item_m[11]
        obj.world_bbox = (tx - 10.0, ty - 10.0, tz, tx + 10.0, ty + 10.0, tz + 20.0)
        return obj.world_bbox

    # Aggregate local bounding box across all normal parts
    l_min_x = l_min_y = l_min_z = float("inf")
    l_max_x = l_max_y = l_max_z = float("-inf")
    has_valid = False
    for pt in obj.parts:
        if pt.bbox_max[0] > pt.bbox_min[0] or pt.bbox_max[1] > pt.bbox_min[1] or pt.bbox_max[2] > pt.bbox_min[2]:
            comp_m = parse_transform_3x4(pt.comp_transform)
            cbox = apply_transform_to_bbox(pt.bbox_min, pt.bbox_max, comp_m)
            l_min_x = min(l_min_x, cbox[0])
            l_min_y = min(l_min_y, cbox[1])
            l_min_z = min(l_min_z, cbox[2])
            l_max_x = max(l_max_x, cbox[3])
            l_max_y = max(l_max_y, cbox[4])
            l_max_z = max(l_max_z, cbox[5])
            has_valid = True

    if not has_valid:
        tx, ty, tz = item_m[9], item_m[10], item_m[11]
        obj.world_bbox = (tx - 10.0, ty - 10.0, tz, tx + 10.0, ty + 10.0, tz + 20.0)
        return obj.world_bbox

    obj.world_bbox = apply_transform_to_bbox((l_min_x, l_min_y, l_min_z), (l_max_x, l_max_y, l_max_z), item_m)
    return obj.world_bbox


def _translate_object_xy(obj: SceneObject, dx: float, dy: float) -> None:
    m = parse_transform_3x4(obj.item_transform)
    m[9] = round(m[9] + dx, 3)
    m[10] = round(m[10] + dy, 3)
    obj.item_transform = format_transform_3x4(m)
    b = obj.world_bbox
    obj.world_bbox = (b[0] + dx, b[1] + dy, b[2], b[3] + dx, b[4] + dy, b[5])


def _boxes_overlap_2d(
    a: tuple[float, float, float, float, float, float],
    b: tuple[float, float, float, float, float, float],
    gap: float = 2.0,
) -> bool:
    return not (a[3] + gap <= b[0] or b[3] + gap <= a[0] or a[4] + gap <= b[1] or b[4] + gap <= a[1])


def arrange_and_check_plates(ir: ProjectIR) -> None:
    """
    1. Computes world bounding box for every object.
    2. Checks 256x256x256 build volume per object; flags warnings (never auto-scales).
    3. For each plate: if all objects fit within [margin..256-margin] without colliding, keeps relative arrangement
       (shifting group towards bed center 128,128 if any part hangs outside 0..256).
    4. If a plate overflows 256x256 or has overlapping objects, shelf-packs objects onto the plate and spills
       overflow objects onto newly created plates.
    """
    bed_w = CC2_LIMITS.bed_width
    bed_d = CC2_LIMITS.bed_depth
    bed_h = CC2_LIMITS.bed_height
    margin = 6.0
    usable_w = bed_w - 2 * margin
    usable_d = bed_d - 2 * margin

    obj_by_id: dict[int, SceneObject] = {}
    for obj in ir.objects:
        wbox = compute_object_world_bbox(obj)
        obj_by_id[obj.obj_id] = obj
        dx = wbox[3] - wbox[0]
        dy = wbox[4] - wbox[1]
        dz = wbox[5] - wbox[2]
        if dx > bed_w or dy > bed_d or dz > bed_h:
            ir.report.add_warning(
                "OBJECT_EXCEEDS_BUILD_VOLUME",
                f"Object '{obj.name}' dimensions ({dx:.1f} × {dy:.1f} × {dz:.1f} mm) exceed CC2 build volume ({bed_w:.0f} × {bed_d:.0f} × {bed_h:.0f} mm). Left unscaled per policy.",
                context={
                    "object_name": obj.name,
                    "dimensions_mm": [round(dx, 1), round(dy, 1), round(dz, 1)],
                    "build_volume_mm": [bed_w, bed_d, bed_h],
                },
            )

    if not ir.plates:
        ir.plates = [PlateInfo(plate_id=1, name="Plate 1", object_ids=[o.obj_id for o in ir.objects])]

    ir.report.source_plates = len(ir.plates)
    new_plates: list[PlateInfo] = []
    next_plate_id = 1

    for plate in ir.plates:
        p_objs = [obj_by_id[oid] for oid in plate.object_ids if oid in obj_by_id]
        if not p_objs:
            continue

        # Check collective footprint of the existing plate layout
        g_min_x = min(o.world_bbox[0] for o in p_objs)
        g_min_y = min(o.world_bbox[1] for o in p_objs)
        g_max_x = max(o.world_bbox[3] for o in p_objs)
        g_max_y = max(o.world_bbox[4] for o in p_objs)
        g_w = g_max_x - g_min_x
        g_d = g_max_y - g_min_y

        in_bounds = g_min_x >= 1.0 and g_min_y >= 1.0 and g_max_x <= (bed_w - 1.0) and g_max_y <= (bed_d - 1.0)
        has_overlap = any(
            _boxes_overlap_2d(p_objs[i].world_bbox, p_objs[j].world_bbox, gap=1.0)
            for i in range(len(p_objs))
            for j in range(i + 1, len(p_objs))
        )
        if has_overlap:
            ir.report.add_warning(
                "OBJECTS_REPACKED",
                f"Detected overlapping objects on Plate {plate.plate_id}; shelf-packing to avoid collisions.",
                context={"plate_id": plate.plate_id, "reason": "overlap"},
            )

        if in_bounds and not has_overlap:
            # Everything already fits inside 256x256 without overlapping! Preserve exact placement.
            plate.plate_id = next_plate_id
            for o in p_objs:
                o.plate_index = next_plate_id
            new_plates.append(plate)
            next_plate_id += 1
            continue

        if g_w <= usable_w and g_d <= usable_d and not has_overlap:
            # Group fits on a single 256x256 plate if re-centered to (128, 128)
            cx = (g_min_x + g_max_x) / 2.0
            cy = (g_min_y + g_max_y) / 2.0
            shift_x = (bed_w / 2.0) - cx
            shift_y = (bed_d / 2.0) - cy
            for o in p_objs:
                _translate_object_xy(o, shift_x, shift_y)
                o.plate_index = next_plate_id
            plate.plate_id = next_plate_id
            new_plates.append(plate)
            next_plate_id += 1
            continue

        # Otherwise, pack objects into 256x256 plates using 2D shelf bin-packing
        source_plate_id = plate.plate_id
        chunks_for_plate = 0
        remaining = list(p_objs)
        first_chunk = True
        while remaining:
            cur_x = margin
            cur_y = margin
            shelf_h = 0.0
            placed: list[SceneObject] = []
            overflow: list[SceneObject] = []

            for o in remaining:
                b = o.world_bbox
                ow = b[3] - b[0]
                od = b[4] - b[1]

                # Oversized object (> usable bed): place alone on current plate centered
                if (ow > usable_w or od > usable_d) and not placed:
                    cx = (b[0] + b[3]) / 2.0
                    cy = (b[1] + b[4]) / 2.0
                    _translate_object_xy(o, (bed_w / 2.0) - cx, (bed_d / 2.0) - cy)
                    placed.append(o)
                    continue
                elif ow > usable_w or od > usable_d:
                    overflow.append(o)
                    continue

                if cur_x + ow > (bed_w - margin) and placed:
                    cur_x = margin
                    cur_y += shelf_h + 6.0
                    shelf_h = 0.0

                if cur_y + od > (bed_d - margin) and placed:
                    overflow.append(o)
                    continue

                # Move object so its min corner sits at (cur_x, cur_y)
                _translate_object_xy(o, cur_x - b[0], cur_y - b[1])
                placed.append(o)
                cur_x += ow + 6.0
                if od > shelf_h:
                    shelf_h = od

            # Center the placed objects on the 256x256 bed
            if placed:
                p_min_x = min(o.world_bbox[0] for o in placed)
                p_min_y = min(o.world_bbox[1] for o in placed)
                p_max_x = max(o.world_bbox[3] for o in placed)
                p_max_y = max(o.world_bbox[4] for o in placed)
                sx = (bed_w / 2.0) - ((p_min_x + p_max_x) / 2.0)
                sy = (bed_d / 2.0) - ((p_min_y + p_max_y) / 2.0)
                for o in placed:
                    _translate_object_xy(o, sx, sy)
                    o.plate_index = next_plate_id

            p_info = PlateInfo(
                plate_id=next_plate_id,
                name=plate.name if first_chunk else f"{plate.name or 'Plate'} (Overflow {next_plate_id})",
                object_ids=[o.obj_id for o in placed],
                thumbnail_png=plate.thumbnail_png if first_chunk else b"",
                small_thumbnail_png=plate.small_thumbnail_png if first_chunk else b"",
                top_png=plate.top_png if first_chunk else b"",
                pick_png=plate.pick_png if first_chunk else b"",
                no_light_png=plate.no_light_png if first_chunk else b"",
            )
            new_plates.append(p_info)
            next_plate_id += 1
            chunks_for_plate += 1
            first_chunk = False
            remaining = overflow

        if not has_overlap and chunks_for_plate == 1:
            ir.report.add_warning(
                "OBJECTS_REPACKED",
                f"Objects on Plate {source_plate_id} extended outside 256×256 mm bed; shelf-packed onto plate.",
                context={"plate_id": source_plate_id, "reason": "out_of_bounds"},
            )

    if not new_plates and ir.objects:
        new_plates = [
            PlateInfo(
                plate_id=1,
                name="Plate 1",
                object_ids=[o.obj_id for o in ir.objects],
            )
        ]

    if len(new_plates) > ir.report.source_plates:
        ir.report.add_warning(
            "PLATES_OVERFLOW_REPACKED",
            f"Source layout overflowed 256×256 mm bed; re-packed objects across {len(new_plates)} plates (was {ir.report.source_plates}).",
            context={"source_plates": ir.report.source_plates, "target_plates": len(new_plates)},
        )
    ir.plates = new_plates
    ir.report.target_plates = len(new_plates)
