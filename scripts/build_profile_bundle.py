"""
build_profile_bundle.py
Resolves ElegooSlicer 1.5.x system inheritance chains for Elegoo Centauri Carbon 2 (CC2 0.4 nozzle)
machine, process, and filament presets, plus extracts the full valid ElegooSlicer project_settings key schema.
"""

import json
import os
from pathlib import Path

APPDATA = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
ELEGOO_SYS = APPDATA / "ElegooSlicer" / "system"
ELEGOO_USER = APPDATA / "ElegooSlicer" / "user" / "default"
OUT_DIR = Path(__file__).resolve().parent.parent / "cc2conv" / "profiles" / "data"
SCRATCH_KEYS = Path(os.environ.get("ELEGOO_KEYS_FILE", str(OUT_DIR / "elegoo_keys.txt")))


def index_json_profiles(root_dir: Path) -> dict[str, tuple[Path, dict]]:
    """Index all profile JSONs by their `name` field across system directories."""
    by_name: dict[str, tuple[Path, dict]] = {}
    if not root_dir.exists():
        return by_name
    for p in root_dir.rglob("*.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8", errors="ignore"))
        except Exception:
            continue
        if isinstance(data, dict) and "name" in data:
            by_name[data["name"]] = (p, data)
    return by_name


def resolve_chain(name: str, index: dict[str, tuple[Path, dict]]) -> dict:
    """Resolve `inherits` chain bottom-up and return a flattened dictionary."""
    chain = []
    curr = name
    visited = set()
    while curr and curr not in visited:
        visited.add(curr)
        if curr not in index:
            break
        _, data = index[curr]
        chain.append(data)
        curr = data.get("inherits", "")
    merged = {}
    for item in reversed(chain):
        for k, v in item.items():
            if k in ("inherits", "instantiation", "type", "from", "compatible_printers", "compatible_printers_condition"):
                continue
            merged[k] = v
    if chain:
        top = chain[0]
        merged["_name"] = top.get("name", name)
        merged["_setting_id"] = top.get("setting_id", "")
        merged["_type"] = top.get("type", "")
    return merged


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    elegoo_idx = index_json_profiles(ELEGOO_SYS / "Elegoo")
    ofl_idx = index_json_profiles(ELEGOO_SYS / "OrcaFilamentLibrary")
    bbl_idx = index_json_profiles(ELEGOO_SYS / "BBL")
    creality_idx = index_json_profiles(ELEGOO_SYS / "Creality")
    combined_idx = {**ofl_idx, **elegoo_idx}

    # 1. Resolve CC2 0.4 nozzle machine preset
    machine_name = "Elegoo Centauri Carbon 2 0.4 nozzle"
    machine_flat = resolve_chain(machine_name, combined_idx)
    machine_flat["support_multi_bed_types"] = "1"
    machine_flat["printer_settings_id"] = "Elegoo Centauri Carbon 2 0.4 nozzle"
    machine_flat["printer_model"] = "Elegoo Centauri Carbon 2"
    machine_flat["printer_variant"] = "0.4"

    # 2. Resolve all CC2 0.4 nozzle process presets (clean system ones + Figures/Structural user presets)
    process_presets = {}
    for name, (path, data) in elegoo_idx.items():
        if data.get("type") == "process" and "Elegoo CC2 0.4 nozzle" in name and data.get("instantiation") == "true":
            flat = resolve_chain(name, combined_idx)
            flat["print_settings_id"] = name
            process_presets[name] = flat

    if ELEGOO_USER.exists():
        user_idx = index_json_profiles(ELEGOO_USER)
        full_user_idx = {**combined_idx, **user_idx}
        for name, (path, data) in user_idx.items():
            if "Elegoo CC2 0.4 nozzle" in name and ("Figures" in name or "Structural" in name):
                flat = resolve_chain(name, full_user_idx)
                flat["print_settings_id"] = name
                process_presets[name] = flat

    # 3. Resolve all @ECC2 filament presets
    filament_presets = {}
    for name, (path, data) in combined_idx.items():
        if data.get("type") == "filament" and "@ECC2" in name and data.get("instantiation") == "true":
            if "0.2 nozzle" in name:
                continue
            flat = resolve_chain(name, combined_idx)
            flat["filament_settings_id"] = [name]
            filament_presets[name] = flat

    # 4. Collect all valid keys across machine, process, filament presets, and native ElegooSlicer 3MF archive
    all_keys = set()
    per_filament_array_keys = set()
    for k, v in machine_flat.items():
        if not k.startswith("_"):
            all_keys.add(k)
    for p in process_presets.values():
        for k, v in p.items():
            if not k.startswith("_"):
                all_keys.add(k)
    for f in filament_presets.values():
        for k, v in f.items():
            if not k.startswith("_"):
                all_keys.add(k)
                if isinstance(v, list):
                    per_filament_array_keys.add(k)

    if SCRATCH_KEYS.exists():
        for line in SCRATCH_KEYS.read_text(encoding="utf-8", errors="ignore").splitlines():
            if line.startswith("ELEGOO_KEYS="):
                all_keys.update(json.loads(line.split("=", 1)[1]))
            elif line.startswith("ELEGOO_FILAMENT_ARR="):
                per_filament_array_keys.update(json.loads(line.split("=", 1)[1]))

    # Cross-slicer compatibility keys (ElegooSlicer 1.5.x + OrcaSlicer 2.4.2)
    extra_keys = {
        "curr_bed_type",
        "default_filament_profile",
        "default_print_profile",
        "different_settings_to_system",
        "filament_colour",
        "filament_multi_colour",
        "filament_self_index",
        "filament_settings_id",
        "filament_ids",
        "filament_extruder_variant",
        "flush_volumes_matrix",
        "flush_volumes_vector",
        "from",
        "is_custom_defined",
        "name",
        "print_settings_id",
        "printer_model",
        "printer_settings_id",
        "printer_variant",
        "support_multi_bed_types",
        "version",
        "chamber_temperature",
        "chamber_temperatures",
        "activate_air_filtration",
        "during_print_exhaust_fan_speed",
        "complete_print_exhaust_fan_speed",
        "additional_cooling_fan_speed",
    }
    all_keys.update(extra_keys)
    per_filament_array_keys.update({
        "filament_colour",
        "filament_multi_colour",
        "filament_self_index",
        "filament_settings_id",
        "filament_ids",
        "filament_type",
        "filament_vendor",
        "filament_extruder_variant",
        "filament_max_volumetric_speed",
        "chamber_temperature",
        "chamber_temperatures",
        "activate_air_filtration",
        "during_print_exhaust_fan_speed",
        "complete_print_exhaust_fan_speed",
        "additional_cooling_fan_speed",
    })

    # 5. Also build a lookup map of BBL / Creality filament setting_ids -> material/subtype
    source_filament_id_map = {}
    for idx_map in (bbl_idx, creality_idx, ofl_idx):
        for name, (path, data) in idx_map.items():
            if data.get("type") == "filament":
                fid = data.get("filament_id") or data.get("setting_id")
                ftype = data.get("filament_type")
                if isinstance(ftype, list) and ftype:
                    ftype = ftype[0]
                if fid:
                    source_filament_id_map[str(fid)] = {"name": name, "material": ftype or ""}

    bundle = {
        "elegoo_version": "1.5.3.5",
        "orca_version": "2.4.2",
        "machine": machine_flat,
        "processes": process_presets,
        "filaments": filament_presets,
        "valid_keys": sorted(all_keys),
        "per_filament_keys": sorted(per_filament_array_keys),
        "source_filament_ids": source_filament_id_map,
    }

    if not machine_flat or not process_presets or not filament_presets:
        raise SystemExit(
            "Refusing to overwrite cc2_profiles_bundle.json: missing ElegooSlicer/OrcaSlicer profile data "
            f"(machine={len(machine_flat)} keys, processes={len(process_presets)}, filaments={len(filament_presets)}). "
            "Set ELEGOO_KEYS_FILE or install ElegooSlicer/OrcaSlicer profiles before regenerating."
        )

    out_file = OUT_DIR / "cc2_profiles_bundle.json"
    out_file.write_text(json.dumps(bundle, indent=2), encoding="utf-8")
    print(f"Wrote {out_file} ({out_file.stat().st_size:,} bytes)")
    print(f"  Processes ({len(process_presets)}): {sorted(process_presets.keys())}")
    print(f"  Filaments ({len(filament_presets)}): {len(filament_presets)}")
    print(f"  Valid keys: {len(all_keys)}, Per-filament array keys: {len(per_filament_array_keys)}")
    print(f"  Source filament IDs indexed: {len(source_filament_id_map)}")


if __name__ == "__main__":
    main()
