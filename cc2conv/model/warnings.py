"""Canonical machine-readable warning taxonomy for CC2 3MF conversion reports."""

from dataclasses import dataclass, field
from typing import Any

WARNING_CODES_VERSION = 1
SEVERITY_INFO = "info"
SEVERITY_HOLD = "hold"
UNCLASSIFIED_WARNING = "UNCLASSIFIED_WARNING"

WARNING_SEVERITIES: dict[str, str] = {
    SEVERITY_INFO: "Informational notice; conversion is safe to proceed automatically.",
    SEVERITY_HOLD: "Human review required before printing or filing.",
}

WARNING_CATALOG: dict[str, dict[str, str]] = {
    "SETTINGS_CLAMPED": {
        "code": "SETTINGS_CLAMPED",
        "severity": SEVERITY_INFO,
        "title": "Settings clamped to CC2 limits",
        "description": (
            "One or more layer heights, line widths, volumetric flow speeds, bed temperatures, "
            "or filament indices were clamped to Elegoo CC2 + CANVAS safe ranges."
        ),
    },
    "NOZZLE_LAYER_HEIGHT_RESCALED": {
        "code": "NOZZLE_LAYER_HEIGHT_RESCALED",
        "severity": SEVERITY_INFO,
        "title": "Layer height rescaled from another nozzle size",
        "description": (
            "Source project targeted a non-0.4 mm nozzle; target layer height was rescaled "
            "proportionally for the CC2 0.4 mm nozzle."
        ),
    },
    "OBJECTS_REPACKED": {
        "code": "OBJECTS_REPACKED",
        "severity": SEVERITY_INFO,
        "title": "Objects shelf-packed onto 256x256 mm plate",
        "description": (
            "Overlapping or out-of-bounds objects on a plate were shelf-packed to fit within "
            "the CC2 256x256 mm build plate."
        ),
    },
    "PLATES_OVERFLOW_REPACKED": {
        "code": "PLATES_OVERFLOW_REPACKED",
        "severity": SEVERITY_INFO,
        "title": "Objects spread across additional plates",
        "description": (
            "Source layout overflowed a single 256x256 mm bed and objects were re-packed "
            "across additional plates."
        ),
    },
    "MALFORMED_SETTING_IGNORED": {
        "code": "MALFORMED_SETTING_IGNORED",
        "severity": SEVERITY_INFO,
        "title": "Malformed source setting ignored",
        "description": (
            "A non-fatal malformed setting value in the source project (such as an invalid "
            "percentage line width) was ignored safely."
        ),
    },
    "FILAMENT_SLOT_REMAP_RECOMMENDED": {
        "code": "FILAMENT_SLOT_REMAP_RECOMMENDED",
        "severity": SEVERITY_INFO,
        "title": "Used filament sits in slot #5 or higher (<= 4 used total)",
        "description": (
            "Project uses 4 or fewer filaments total, so no mid-print manual swaps are required, "
            "but at least one used filament sits in slot #5 or higher and should be mapped to an "
            "active CANVAS tray (1-4) in ElegooSlicer."
        ),
    },
    "FILAMENT_COUNT_EXCEEDS_CANVAS": {
        "code": "FILAMENT_COUNT_EXCEEDS_CANVAS",
        "severity": SEVERITY_HOLD,
        "title": "More than four filaments (> 4 CANVAS slots)",
        "description": (
            "Project uses more than 4 filaments. All colours were preserved, but manual "
            "filament swaps are required beyond the 4 CANVAS slots."
        ),
    },
    "UNKNOWN_MATERIAL_MAPPED_TO_PLA": {
        "code": "UNKNOWN_MATERIAL_MAPPED_TO_PLA",
        "severity": SEVERITY_HOLD,
        "title": "Unknown material mapped to PLA",
        "description": (
            "An unsupported or unrecognized source material was mapped to Elegoo PLA Basic @ECC2; "
            "verify temperatures and flow."
        ),
    },
    "SUPPORT_MATERIAL_MAPPED_TO_PLA": {
        "code": "SUPPORT_MATERIAL_MAPPED_TO_PLA",
        "severity": SEVERITY_HOLD,
        "title": "Support filament mapped to PLA",
        "description": (
            "A soluble or dedicated support filament (PVA, BVOH, HIPS, Support) was mapped to "
            "Elegoo PLA @ECC2; verify support interface settings."
        ),
    },
    "TPU_BYPASS_CANVAS": {
        "code": "TPU_BYPASS_CANVAS",
        "severity": SEVERITY_HOLD,
        "title": "TPU filament may need to bypass CANVAS",
        "description": (
            "Project uses TPU filament (soft 85A/90A, 95A, Rapid, or 72D/AMS) which requires "
            "direct spool feeding or CANVAS compatibility verification."
        ),
    },
    "OBJECT_EXCEEDS_BUILD_VOLUME": {
        "code": "OBJECT_EXCEEDS_BUILD_VOLUME",
        "severity": SEVERITY_HOLD,
        "title": "Object exceeds CC2 256x256x256 mm build volume",
        "description": (
            "At least one object's dimensions exceed the CC2 256x256x256 mm build volume "
            "and was left unscaled per policy."
        ),
    },
}


def default_severity_for_code(code: str) -> str:
    entry = WARNING_CATALOG.get(code)
    if entry:
        return entry["severity"]
    return SEVERITY_HOLD


@dataclass
class WarningItem:
    code: str
    severity: str
    message: str
    context: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "context": dict(self.context),
        }
