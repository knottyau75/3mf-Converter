"""Maps any source filament (Bambu, Orca, Creality, Prusa, Cura, generic) to the closest Elegoo @ECC2 system filament."""

import re
from cc2conv.model.project import FilamentSlot
from cc2conv.model.warnings import WarningItem, default_severity_for_code
from cc2conv.profiles.loader import get_filament_preset, get_source_filament_lookup

# Available Elegoo @ECC2 system filaments in ElegooSlicer 1.5.x
ECC2_TAXONOMY: dict[tuple[str, str | None], str] = {
    ("PLA", None): "Elegoo PLA @ECC2",
    ("PLA", "Basic"): "Elegoo PLA Basic @ECC2",
    ("PLA", "Matte"): "Elegoo PLA Matte @ECC2",
    ("PLA", "Silk"): "Elegoo PLA Silk @ECC2",
    ("PLA", "Galaxy"): "Elegoo PLA Galaxy @ECC2",
    ("PLA", "Sparkle"): "Elegoo PLA Sparkle @ECC2",
    ("PLA", "Marble"): "Elegoo PLA Marble @ECC2",
    ("PLA", "Wood"): "Elegoo PLA Wood @ECC2",
    ("PLA", "Glow"): "Elegoo PLA Glow @ECC2",
    ("PLA", "CF"): "Elegoo PLA-CF @ECC2",
    ("PLA", "Translucent"): "Elegoo PLA Translucent @ECC2",
    ("PLA", "PRO"): "Elegoo PLA PRO @ECC2",
    ("PLA", "Plus"): "Elegoo PLA+ @ECC2",
    ("PLA", "Rapid"): "Elegoo Rapid PLA+ @ECC2",
    ("PETG", None): "Elegoo PETG @ECC2",
    ("PETG", "HF"): "Elegoo PETG HF @ECC2",
    ("PETG", "Rapid"): "Elegoo Rapid PETG @ECC2",
    ("PETG", "CF"): "Elegoo PETG-CF @ECC2",
    ("PETG", "GF"): "Elegoo PETG-GF @ECC2",
    ("PETG", "PRO"): "Elegoo PETG PRO @ECC2",
    ("PETG", "Translucent"): "Elegoo PETG Translucent @ECC2",
    ("PETG", "Glitter"): "Elegoo PETG Glitter @ECC2",
    ("ABS", None): "Elegoo ABS @ECC2",
    ("ABS", "CF"): "Elegoo ABS-CF @ECC2",
    ("ASA", None): "Elegoo ASA @ECC2",
    ("ASA", "CF"): "Elegoo ASA-CF @ECC2",
    ("PC", None): "Elegoo PC @ECC2",
    ("PC", "FR"): "Elegoo PC-FR @ECC2",
    ("PA", None): "Elegoo PAHT-CF @ECC2",
    ("PA", "CF"): "Elegoo PAHT-CF @ECC2",
    ("PA6", "CF"): "Elegoo PA6-CF @ECC2",
    ("PA612", "CF"): "Elegoo PA612-CF @ECC2",
    ("PET", "CF"): "Elegoo PET-CF @ECC2",
    ("TPU", None): "Elegoo TPU 95A @ECC2",
    ("TPU", "Rapid"): "Elegoo Rapid TPU 95A @ECC2",
    ("TPU", "72D"): "Elegoo TPU 72D @ECC2",
    ("TPU", "AMS"): "Elegoo TPU 72D @ECC2",
}


def normalize_hex_colour(col: str) -> str:
    c = (col or "").strip()
    if not c:
        return "#8E9091"
    if not c.startswith("#"):
        c = "#" + c
    # Strip alpha channel if 8-hex (#RRGGBBAA -> #RRGGBB)
    if len(c) == 9:
        c = c[:7]
    if len(c) == 4:
        c = "#" + "".join(ch * 2 for ch in c[1:])
    if not re.match(r"^#[0-9A-Fa-f]{6}$", c):
        return "#8E9091"
    return c.upper()


def _has_token(text: str, token: str) -> bool:
    """Match `token` on alphanumeric boundaries so short codes never match inside unrelated words."""
    return bool(re.search(rf"(?<![A-Z0-9]){re.escape(token)}(?![A-Z0-9])", text))


def parse_material_and_subtype_detailed(
    raw_type: str,
    raw_profile: str,
    raw_id: str,
) -> tuple[str, str | None, list[WarningItem]]:
    """Return (base_material, subtype, structured_warnings)."""
    warnings: list[WarningItem] = []
    lookup = get_source_filament_lookup()
    if raw_id and raw_id in lookup:
        info = lookup[raw_id]
        if not raw_profile:
            raw_profile = info.get("name", "")
        if not raw_type:
            raw_type = info.get("material", "")

    combined = f"{raw_type} {raw_profile} {raw_id}".upper()

    # Determine base material using token boundaries for short polymer codes
    base = "PLA"
    matched = False
    if (
        _has_token(combined, "PVA")
        or _has_token(combined, "BVOH")
        or _has_token(combined, "HIPS")
        or "SUPPORT" in combined
    ):
        base = "PLA"
        src_mat = raw_profile or raw_type or raw_id or "Support"
        warnings.append(
            WarningItem(
                code="SUPPORT_MATERIAL_MAPPED_TO_PLA",
                severity=default_severity_for_code("SUPPORT_MATERIAL_MAPPED_TO_PLA"),
                message=(
                    f"Soluble/dedicated support filament ({raw_profile or raw_type}) mapped to "
                    "Elegoo PLA @ECC2; verify support interface settings."
                ),
                context={"source_material": src_mat, "target_preset": "Elegoo PLA @ECC2"},
            )
        )
        return base, None, warnings
    elif _has_token(combined, "PA612"):
        base = "PA612"
        matched = True
    elif _has_token(combined, "PA6"):
        base = "PA6"
        matched = True
    elif (
        _has_token(combined, "PAHT")
        or _has_token(combined, "PA-CF")
        or _has_token(combined, "PA12")
        or _has_token(combined, "PA")
        or "NYLON" in combined
    ):
        base = "PA"
        matched = True
    elif (
        _has_token(combined, "PET-CF")
        or _has_token(combined, "PET CF")
        or (_has_token(combined, "PET") and (_has_token(combined, "CF") or "CARBON" in combined))
    ):
        base = "PET"
        matched = True
    elif _has_token(combined, "PETG") or _has_token(combined, "PCTG"):
        base = "PETG"
        matched = True
    elif (
        (_has_token(combined, "PC") and _has_token(combined, "ABS"))
        or _has_token(combined, "PCABS")
        or _has_token(combined, "ABSPC")
    ):
        # Deliberate blend choice: PC-ABS / ABS-PC maps to PC (higher thermal profile in ECC2_TAXONOMY).
        base = "PC"
        matched = True
    elif _has_token(combined, "ASA"):
        base = "ASA"
        matched = True
    elif _has_token(combined, "ABS"):
        base = "ABS"
        matched = True
    elif _has_token(combined, "PC") or "POLYCARBONATE" in combined:
        base = "PC"
        matched = True
    elif _has_token(combined, "TPU") or _has_token(combined, "TPE") or "FLEX" in combined:
        base = "TPU"
        matched = True
    elif _has_token(combined, "PLA"):
        base = "PLA"
        matched = True

    if not matched:
        raw_label = raw_type.strip() or raw_profile.strip() or raw_id.strip() or "Unknown"
        warnings.append(
            WarningItem(
                code="UNKNOWN_MATERIAL_MAPPED_TO_PLA",
                severity=default_severity_for_code("UNKNOWN_MATERIAL_MAPPED_TO_PLA"),
                message=(
                    f"Unsupported/unknown material '{raw_label}' mapped to "
                    "Elegoo PLA Basic @ECC2; verify temperatures and flow."
                ),
                context={"source_material": raw_label, "target_preset": "Elegoo PLA Basic @ECC2"},
            )
        )

    # Determine subtype
    sub: str | None = None
    if base == "PLA":
        if _has_token(combined, "CF") or "CARBON" in combined:
            sub = "CF"
        elif (
            "SILK" in combined
            or _has_token(combined, "DUAL")
            or _has_token(combined, "TRI")
            or "TRICOLOR" in combined
            or "METAL" in combined
        ):
            sub = "Silk"
        elif "MATTE" in combined or "POLYTERRA" in combined:
            sub = "Matte"
        elif "GALAXY" in combined:
            sub = "Galaxy"
        elif "SPARKLE" in combined or "GLITTER" in combined or "STARLIGHT" in combined:
            sub = "Sparkle"
        elif "MARBLE" in combined or "STONE" in combined or "ROCK" in combined:
            sub = "Marble"
        elif "WOOD" in combined:
            sub = "Wood"
        elif "GLOW" in combined or "LUMINOUS" in combined:
            sub = "Glow"
        elif "TRANSLUCENT" in combined or "TRANSPARENT" in combined or "CLEAR" in combined:
            sub = "Translucent"
        elif "RAPID" in combined or "HIGH SPEED" in combined or _has_token(combined, "HF") or "HYPER" in combined:
            sub = "Rapid"
        elif _has_token(combined, "PRO"):
            sub = "PRO"
        elif bool(re.search(r"(?<![A-Z0-9])PLA\+", combined)) or _has_token(combined, "PLUS") or "TOUGH" in combined:
            sub = "Plus"
        elif "BASIC" in combined or _has_token(combined, "BBL") or "BAMBU" in combined:
            sub = "Basic"
        else:
            sub = "Basic"
    elif base == "PETG":
        if _has_token(combined, "CF") or "CARBON" in combined:
            sub = "CF"
        elif _has_token(combined, "GF") or "GLASS" in combined:
            sub = "GF"
        elif _has_token(combined, "HF"):
            sub = "HF"
        elif "RAPID" in combined or "HIGH SPEED" in combined or "HYPER" in combined:
            sub = "Rapid"
        elif "TRANSLUCENT" in combined or "TRANSPARENT" in combined or "CLEAR" in combined:
            sub = "Translucent"
        elif "GLITTER" in combined or "SPARKLE" in combined:
            sub = "Glitter"
        elif _has_token(combined, "PRO") or "TOUGH" in combined:
            sub = "PRO"
    elif base in ("ABS", "ASA", "PA", "PA6", "PA612", "PET"):
        if _has_token(combined, "CF") or "CARBON" in combined or base in ("PA", "PA6", "PA612", "PET"):
            sub = "CF"
    elif base == "PC":
        if _has_token(combined, "FR"):
            sub = "FR"
    elif base == "TPU":
        if _has_token(combined, "72D") or _has_token(combined, "AMS"):
            sub = "72D"
        elif "RAPID" in combined or "HIGH SPEED" in combined:
            sub = "Rapid"
        src_tpu = raw_profile or raw_type or raw_id or "TPU"
        if _has_token(combined, "85A") or _has_token(combined, "90A"):
            warnings.append(
                WarningItem(
                    code="TPU_BYPASS_CANVAS",
                    severity=default_severity_for_code("TPU_BYPASS_CANVAS"),
                    message=(
                        f"Soft TPU ({raw_profile or raw_type}) mapped to Elegoo TPU 95A @ECC2; "
                        "feed directly bypassing CANVAS."
                    ),
                    context={"subtype": "soft", "source_material": src_tpu},
                )
            )
        else:
            warnings.append(
                WarningItem(
                    code="TPU_BYPASS_CANVAS",
                    severity=default_severity_for_code("TPU_BYPASS_CANVAS"),
                    message=(
                        f"TPU filament ({raw_profile or raw_type}) requires direct spool feeding "
                        "unless using rigid TPU 72D; verify CANVAS compatibility."
                    ),
                    context={"subtype": sub or "95A", "source_material": src_tpu},
                )
            )

    return base, sub, warnings


def parse_material_and_subtype(raw_type: str, raw_profile: str, raw_id: str) -> tuple[str, str | None, list[str]]:
    """Return (base_material, subtype, warnings) as plain strings for backward compatibility."""
    base, sub, items = parse_material_and_subtype_detailed(raw_type, raw_profile, raw_id)
    return base, sub, [w.message for w in items]


def map_filament_slot_detailed(slot: FilamentSlot) -> list[WarningItem]:
    """Populates `slot.material`, `slot.subtype`, `slot.target_preset`, `slot.target_id`, normalizes `slot.colour`, and returns structured warnings."""
    slot.colour = normalize_hex_colour(slot.colour)
    base, sub, warning_items = parse_material_and_subtype_detailed(slot.material, slot.source_profile, slot.source_id)
    slot.material = base
    slot.subtype = sub

    preset_name = ECC2_TAXONOMY.get((base, sub)) or ECC2_TAXONOMY.get((base, None)) or "Elegoo PLA Basic @ECC2"
    preset_data = get_filament_preset(preset_name)
    slot.target_preset = preset_name
    fid = preset_data.get("filament_id") or preset_data.get("_setting_id") or "EPLABASICECC2"
    if isinstance(fid, list):
        fid = fid[0]
    slot.target_id = str(fid)
    for item in warning_items:
        item.context["slot"] = slot.index
        item.context.setdefault("target_preset", preset_name)
    return warning_items


def map_filament_slot(slot: FilamentSlot) -> list[str]:
    """Populates `slot.material`, `slot.subtype`, `slot.target_preset`, `slot.target_id`, and normalizes `slot.colour`."""
    return [w.message for w in map_filament_slot_detailed(slot)]
