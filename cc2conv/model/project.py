"""Canonical project intermediate representation (IR) for 3MF conversion."""

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from cc2conv.model.warnings import (
    SEVERITY_HOLD,
    SEVERITY_INFO,
    UNCLASSIFIED_WARNING,
    WarningItem,
    default_severity_for_code,
)


@dataclass
class FilamentSlot:
    index: int  # 1-based slot index
    material: str = "PLA"  # e.g., PLA, PETG, ABS, ASA, TPU, PA, PC
    subtype: str | None = None  # e.g., Basic, Matte, Silk, HF, CF, Wood, Marble, Glow
    colour: str = "#8E9091"  # #RRGGBB (or #RRGGBBAA normalized to 6-char hex)
    vendor: str = "Generic"
    source_profile: str = ""
    source_id: str = ""
    used: bool = True
    target_preset: str = "Elegoo PLA Basic @ECC2"
    target_id: str = "EPLABASICECC2"


@dataclass
class MeshPart:
    part_id: int
    name: str
    subtype: str = "normal_part"  # normal_part | modifier_part | negative_part | support_blocker | support_enforcer
    extruder: int = 1
    matrix: str = "1 0 0 0 0 1 0 0 0 0 1 0 0 0 0 1"
    comp_transform: str = "1 0 0 0 1 0 0 0 1 0 0 0"
    source_obj_path: str = ""  # e.g. "3D/Objects/object_1.model" if already in sub-model file
    source_mesh_obj_id: int = 1
    raw_model_xml: bytes | None = None  # Complete sub-model XML if copied verbatim
    vertices: list[tuple[float, float, float]] = field(default_factory=list)
    triangles: list[dict[str, Any]] = field(default_factory=list)  # [{'v1':0,'v2':1,'v3':2,'paint_color':'8'}, ...]
    painted: bool = False
    painted_triangles_count: int = 0
    overrides: dict[str, Any] = field(default_factory=dict)
    bbox_min: tuple[float, float, float] = (0.0, 0.0, 0.0)
    bbox_max: tuple[float, float, float] = (0.0, 0.0, 0.0)


@dataclass
class SceneObject:
    obj_id: int
    name: str
    extruder: int = 1
    uuid_str: str = ""
    parts: list[MeshPart] = field(default_factory=list)
    overrides: dict[str, Any] = field(default_factory=dict)
    # Build item placement
    item_transform: str = "1 0 0 0 1 0 0 0 1 128 128 0"
    item_uuid: str = ""
    printable: bool = True
    plate_index: int = 1
    # Computed world bounding box (min_x, min_y, min_z, max_x, max_y, max_z)
    world_bbox: tuple[float, float, float, float, float, float] = (0.0, 0.0, 0.0, 10.0, 10.0, 10.0)


@dataclass
class PlateInfo:
    plate_id: int = 1
    name: str = ""
    object_ids: list[int] = field(default_factory=list)
    thumbnail_png: bytes = b""
    small_thumbnail_png: bytes = b""
    top_png: bytes = b""
    pick_png: bytes = b""
    no_light_png: bytes = b""


@dataclass
class ClampedItem:
    key: str
    source_value: Any
    target_value: Any
    reason: str


@dataclass
class ConversionReport:
    source_file: str = ""
    output_file: str = ""
    source_app: str = "Unknown"
    source_printer: str = "Unknown"
    source_nozzle: float = 0.4
    source_plates: int = 1
    target_plates: int = 1
    target_printer: str = "Elegoo Centauri Carbon 2 0.4 nozzle"
    target_process: str = "0.20mm Standard @Elegoo CC2 0.4 nozzle"
    target_bed_type: str = "Textured PEI Plate"
    filaments: list[dict[str, Any]] = field(default_factory=list)
    carried_settings: dict[str, Any] = field(default_factory=dict)
    clamped_settings: list[ClampedItem] = field(default_factory=list)
    dropped_keys: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    warning_details: list[WarningItem] = field(default_factory=list)
    total_objects: int = 0
    total_triangles: int = 0
    painted_triangles: int = 0
    status: str = "converted"  # converted | skipped | failed
    skip_reason: str = ""
    error: str = ""

    def add_warning(
        self,
        code: str,
        message: str,
        context: dict[str, Any] | None = None,
        severity: str | None = None,
    ) -> None:
        eff_sev = severity or default_severity_for_code(code)
        self.warnings.append(message)
        self.warning_details.append(
            WarningItem(
                code=code,
                severity=eff_sev,
                message=message,
                context=dict(context) if context else {},
            )
        )

    def to_dict(self) -> dict[str, Any]:
        detail_dicts: list[dict[str, Any]] = [w.to_dict() for w in self.warning_details]
        covered_counts = Counter(w.message for w in self.warning_details)
        for raw_msg in self.warnings:
            if covered_counts[raw_msg] > 0:
                covered_counts[raw_msg] -= 1
            else:
                detail_dicts.append(
                    {
                        "code": UNCLASSIFIED_WARNING,
                        "severity": SEVERITY_HOLD,
                        "message": raw_msg,
                        "context": {},
                    }
                )
        if self.clamped_settings and not any(d["code"] == "SETTINGS_CLAMPED" for d in detail_dicts):
            clamped_keys = list(dict.fromkeys(c.key for c in self.clamped_settings))
            detail_dicts.append(
                {
                    "code": "SETTINGS_CLAMPED",
                    "severity": SEVERITY_INFO,
                    "message": f"Clamped {len(self.clamped_settings)} setting(s) to Elegoo CC2 + CANVAS limits.",
                    "context": {
                        "count": len(self.clamped_settings),
                        "keys": clamped_keys,
                    },
                }
            )
        warning_codes = list(dict.fromkeys(d["code"] for d in detail_dicts))
        return {
            "source_file": self.source_file,
            "output_file": self.output_file,
            "status": self.status,
            "skip_reason": self.skip_reason,
            "error": self.error,
            "source": {
                "app": self.source_app,
                "printer": self.source_printer,
                "nozzle": self.source_nozzle,
                "plates": self.source_plates,
                "filaments": len(self.filaments),
            },
            "target": {
                "printer": self.target_printer,
                "process": self.target_process,
                "plate": self.target_bed_type,
                "plates": self.target_plates,
                "filaments": self.filaments,
            },
            "stats": {
                "objects": self.total_objects,
                "triangles": self.total_triangles,
                "painted_triangles": self.painted_triangles,
            },
            "carried": self.carried_settings,
            "clamped": [
                {"key": c.key, "from": str(c.source_value), "to": str(c.target_value), "reason": c.reason}
                for c in self.clamped_settings
            ],
            "dropped": self.dropped_keys,
            "warnings": self.warnings,
            "warning_codes": warning_codes,
            "warning_details": detail_dicts,
        }


@dataclass
class ProjectIR:
    source_path: str = ""
    source_format: str = "plain"  # orca_family | prusa | cura | plain
    source_app: str = "Generic 3MF"
    source_printer: str = "Generic"
    source_nozzle: float = 0.4
    source_bed_type: str = "Textured PEI Plate"
    already_cc2: bool = False
    objects: list[SceneObject] = field(default_factory=list)
    plates: list[PlateInfo] = field(default_factory=list)
    filaments: list[FilamentSlot] = field(default_factory=list)
    source_settings: dict[str, Any] = field(default_factory=dict)
    changed_keys: set[str] = field(default_factory=set)
    metadata: dict[str, str] = field(default_factory=dict)
    extra_thumbnails: dict[str, bytes] = field(default_factory=dict)
    report: ConversionReport = field(default_factory=ConversionReport)
