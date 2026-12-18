"""Shared XML, OPC, unit-scaling, transform, and filament-usage helpers for 3MF readers."""

from __future__ import annotations

from typing import Iterable
from lxml import etree

from cc2conv.model.project import ProjectIR

NS_CORE = "http://schemas.microsoft.com/3dmanufacturing/core/2015/02"
NS_P = "http://schemas.microsoft.com/3dmanufacturing/production/2015/06"

UNIT_TO_MM: dict[str, float] = {
    "micron": 0.001,
    "millimeter": 1.0,
    "centimeter": 10.0,
    "inch": 25.4,
    "foot": 304.8,
    "meter": 1000.0,
}


class OpcIndex:
    """Case-insensitive lookup table for 3MF/OPC archive member paths."""

    def __init__(self, names: Iterable[str]) -> None:
        self.names: list[str] = list(names)
        self.name_set: set[str] = set(self.names)
        self._by_lower: dict[str, str] = {}
        for n in self.names:
            key = n.lstrip("/").lower()
            if key not in self._by_lower:
                self._by_lower[key] = n

    def resolve(self, path: str) -> str | None:
        norm = (path or "").lstrip("/")
        if not norm:
            return None
        if norm in self.name_set:
            return norm
        return self._by_lower.get(norm.lower())

    def has(self, path: str) -> bool:
        return self.resolve(path) is not None


def parse_xml_strict(raw: bytes, label: str = "XML") -> etree._Element:
    """Parse XML strictly (no recovery on truncation/syntax errors, no entity expansion, no network)."""
    parser = etree.XMLParser(recover=False, resolve_entities=False, no_network=True)
    try:
        return etree.fromstring(raw, parser=parser)
    except etree.XMLSyntaxError as exc:
        raise ValueError(f"Malformed {label}: {exc}") from exc


def get_unit_scale(root_el: etree._Element) -> float:
    """Return multiplier to convert `<model unit="...">` coordinates and translations to millimeters."""
    raw_unit = (root_el.get("unit") or "millimeter").strip().lower()
    if raw_unit not in UNIT_TO_MM:
        raise ValueError(f"Unsupported 3MF model unit: {raw_unit!r}")
    return UNIT_TO_MM[raw_unit]


def parse_transform_3x4(t_str: str, default_tx: float = 0.0, default_ty: float = 0.0) -> list[float]:
    parts = [float(x) for x in (t_str or "").split() if x]
    if len(parts) == 12:
        return parts
    return [1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0, default_tx, default_ty, 0.0]


def format_transform_3x4(m: list[float]) -> str:
    return " ".join(f"{v:.6f}".rstrip("0").rstrip(".") if abs(v) >= 1e-9 else "0" for v in m)


def scale_transform_translation(t_str: str, scale: float) -> str:
    if abs(scale - 1.0) < 1e-12:
        return t_str
    m = parse_transform_3x4(t_str)
    m[9] *= scale
    m[10] *= scale
    m[11] *= scale
    return format_transform_3x4(m)


def compose_transform_3x4(parent_tr: str, child_tr: str) -> str:
    """Compose `child_tr` followed by `parent_tr` in 3MF row-vector convention (`p * M_child * M_parent`)."""
    p = parse_transform_3x4(parent_tr)
    c = parse_transform_3x4(child_tr)
    out = [0.0] * 12
    for r in range(3):
        for col in range(3):
            out[r * 3 + col] = c[r * 3 + 0] * p[0 + col] + c[r * 3 + 1] * p[3 + col] + c[r * 3 + 2] * p[6 + col]
    for col in range(3):
        out[9 + col] = c[9] * p[0 + col] + c[10] * p[3 + col] + c[11] * p[6 + col] + p[9 + col]
    return format_transform_3x4(out)


def _extruders_from_paint(code: str) -> set[int]:
    """Return every 1-based extruder index in an Orca/Prusa TriangleSelector string, including partly painted triangles."""
    s = (code or "").strip()
    if not s:
        return set()
    try:
        digits = [int(c, 16) for c in reversed(s)]
    except ValueError:
        return set()
    found: set[int] = set()
    pos, pending = 0, 1
    while pending and pos < len(digits):
        digit = digits[pos]
        pos += 1
        pending -= 1
        split_sides = digit & 0b11
        if split_sides:
            pending += split_sides + 1  # split node: child pieces follow
            continue
        state = digit >> 2
        if state == 3:  # 3 or more: value encoded in next nibble(s)
            if pos >= len(digits):
                break
            state = digits[pos] + 3
            pos += 1
            if state == 18:
                if pos >= len(digits):
                    break
                state = digits[pos] + 18
                pos += 1
        if state:
            found.add(state)
    return found


def _parse_positive_slot(val: object) -> int:
    if isinstance(val, list):
        val = val[0] if val else 0
    s = str(val if val is not None else "0").strip()
    try:
        idx = int(float(s))
    except (TypeError, ValueError):
        return 0
    return idx if idx >= 1 else 0


def _is_truthy_flag(val: object) -> bool:
    if isinstance(val, list):
        val = val[0] if val else ""
    return str(val if val is not None else "").strip().lower() in ("1", "true", "yes", "on")


def compute_used_extruders(ir: ProjectIR) -> set[int]:
    """Derive 1-based filament slot indices actually referenced by objects, parts, painted triangles, or active settings."""
    used: set[int] = set()
    seen_paint: set[str] = set()
    supports_active = (
        _is_truthy_flag(ir.source_settings.get("enable_support"))
        or _parse_positive_slot(ir.source_settings.get("raft_layers")) >= 1
    )

    for obj in ir.objects:
        if obj.extruder >= 1:
            used.add(obj.extruder)
        if _is_truthy_flag(obj.overrides.get("enable_support")) or _parse_positive_slot(obj.overrides.get("raft_layers")) >= 1:
            supports_active = True
        for fk in ("wall_filament", "sparse_infill_filament", "solid_infill_filament"):
            f_idx = _parse_positive_slot(obj.overrides.get(fk))
            if f_idx >= 1:
                used.add(f_idx)

        for pt in obj.parts:
            if pt.extruder >= 1:
                used.add(pt.extruder)
            if (
                pt.subtype == "support_enforcer"
                or _is_truthy_flag(pt.overrides.get("enable_support"))
                or (pt.raw_model_xml and b'paint_supports="' in pt.raw_model_xml)
            ):
                supports_active = True
            for fk in ("wall_filament", "sparse_infill_filament", "solid_infill_filament"):
                f_idx = _parse_positive_slot(pt.overrides.get(fk))
                if f_idx >= 1:
                    used.add(f_idx)
            for tri in pt.triangles:
                if tri.get("paint_supports"):
                    supports_active = True
                pc = tri.get("paint_color")
                if pc:
                    pc_str = str(pc)
                    if pc_str not in seen_paint:
                        seen_paint.add(pc_str)
                        used.update(_extruders_from_paint(pc_str))

    for fk in ("wall_filament", "sparse_infill_filament", "solid_infill_filament"):
        f_idx = _parse_positive_slot(ir.source_settings.get(fk))
        if f_idx >= 1:
            used.add(f_idx)

    if supports_active:
        for sfk in ("support_filament", "support_interface_filament"):
            f_idx = _parse_positive_slot(ir.source_settings.get(sfk))
            if f_idx >= 1:
                used.add(f_idx)
            for obj in ir.objects:
                of_idx = _parse_positive_slot(obj.overrides.get(sfk))
                if of_idx >= 1:
                    used.add(of_idx)
                for pt in obj.parts:
                    pf_idx = _parse_positive_slot(pt.overrides.get(sfk))
                    if pf_idx >= 1:
                        used.add(pf_idx)

    if not used and ir.objects:
        used.add(1)
    return used
