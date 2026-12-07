"""Single-file conversion pipeline, freshness & skip checks, and directory discovery."""

import json
import os
import zipfile
from pathlib import Path
from typing import Any

from cc2conv.layout.arrange import arrange_and_check_plates
from cc2conv.model.project import ConversionReport
from cc2conv.readers.detect import detect_and_read_3mf
from cc2conv.writer.elegoo3mf import write_elegoo_3mf

CC2_SUFFIX_3MF = " - CC2.3mf"
CC2_SUFFIX_ZIP = " - CC2.zip"
ARCHIVE_EXTS = {".zip", ".rar", ".7z"}
MESH_EXTS = {".stl", ".obj"}
PROCESSABLE_EXTS = {".3mf", *ARCHIVE_EXTS, *MESH_EXTS}


def compute_output_path_3mf(src: Path) -> Path:
    """Compute `<original_stem> - CC2.3mf` next to the source file."""
    name = src.name
    if name.lower().endswith(".gcode.3mf"):
        base = name[:-10]
    elif name.lower().endswith(".3mf"):
        base = name[:-4]
    else:
        base = src.stem
    return src.with_name(f"{base}{CC2_SUFFIX_3MF}")


def compute_output_path_zip(src: Path) -> Path:
    """Compute `<zip_stem> - CC2.zip` next to the source zip."""
    return src.with_name(f"{src.stem}{CC2_SUFFIX_ZIP}")


def is_already_cc2_filename(path: Path) -> bool:
    low = path.name.lower()
    return low.endswith(" - cc2.3mf") or low.endswith(" - cc2.zip") or low.endswith("-cc2.3mf")


def inspect_if_already_cc2_3mf(path: Path) -> bool:
    """Quick check of the embedded project config to see if a .3mf is already configured for Elegoo Centauri Carbon 2."""
    if is_already_cc2_filename(path):
        return True
    try:
        with zipfile.ZipFile(path, "r") as zf:
            if "Metadata/cc2_conversion_report.json" in zf.namelist():
                return True
            if "Metadata/project_settings.config" in zf.namelist():
                raw_cfg = zf.read("Metadata/project_settings.config").decode("utf-8", errors="ignore")
                # Project keys are stored alphabetically, so `printer_model` sits well past the first 8 KB.
                # Apply the same rule as the Orca-family reader so a skip here always matches a skip at convert time.
                try:
                    cfg = json.loads(raw_cfg)
                except Exception:
                    cfg = {}
                printer_id = ""
                if isinstance(cfg, dict):
                    printer_id = f"{cfg.get('printer_model') or ''} {cfg.get('printer_settings_id') or ''}"
                if "Elegoo Centauri Carbon 2" in printer_id:
                    return True
    except Exception:
        pass
    return False


def should_skip_source(src: Path, out: Path, force: bool = False) -> tuple[bool, str]:
    """
    Returns (should_skip, reason) according to user rules:
    1. Always skip files that are already '- CC2' outputs.
    2. For .3mf files, always skip if already configured for the Elegoo Centauri Carbon 2 (unless force=True).
    3. Skip if `<name> - CC2.3mf` / `<zip> - CC2.zip` already exists and is newer than `src` (unless force=True).
    """
    if is_already_cc2_filename(src):
        return True, "File is already a '- CC2' output"
    if src.suffix.lower() == ".3mf" and not force and inspect_if_already_cc2_3mf(src):
        return True, "Already configured for Elegoo Centauri Carbon 2"
    if not force and out.exists():
        try:
            if out.stat().st_mtime >= src.stat().st_mtime:
                return True, f"Up-to-date '{out.name}' already exists"
        except Exception:
            pass
    if not force and src.suffix.lower() in (".rar", ".7z"):
        repack_zip = src.with_name(f"{src.stem}.zip")
        if repack_zip.exists():
            try:
                if repack_zip.stat().st_mtime >= src.stat().st_mtime:
                    return True, f"Up-to-date '{repack_zip.name}' already exists"
            except Exception:
                pass
    return False, ""


def convert_single_3mf(
    src_path: Path | str,
    out_path: Path | str | None = None,
    force: bool = False,
    dry_run: bool = False,
) -> ConversionReport:
    """
    End-to-end conversion of a single .3mf file into `<name> - CC2.3mf`.
    Never raises on corrupt or unparseable files; returns a `ConversionReport` with `status` in
    ('converted', 'skipped', 'failed').
    """
    src = Path(src_path)
    out = Path(out_path) if out_path else compute_output_path_3mf(src)
    report = ConversionReport(source_file=str(src), output_file=str(out))

    skip, reason = should_skip_source(src, out, force=force)
    if skip:
        report.status = "skipped"
        report.skip_reason = reason
        if not out.exists() and src.exists():
            report.output_file = str(src)
        return report

    if dry_run:
        report.status = "dry_run"
        return report

    try:
        ir = detect_and_read_3mf(src)
        if ir.already_cc2 and not force:
            report.status = "skipped"
            report.skip_reason = "Source 3MF is already configured for Elegoo Centauri Carbon 2"
            if not out.exists() and src.exists():
                report.output_file = str(src)
            return report
        arrange_and_check_plates(ir)
        write_elegoo_3mf(ir, out)
        ir.report.status = "converted"
        return ir.report
    except Exception as exc:
        report.status = "failed"
        report.error = str(exc)
        return report


def prepare_loose_mesh(src_path: Path | str) -> ConversionReport:
    """Pass a loose .stl or .obj file through the pipeline ready for Manyfold without CC2 conversion."""
    src = Path(src_path)
    return ConversionReport(
        source_file=str(src),
        output_file=str(src),
        status="skipped",
        skip_reason="Mesh file (no CC2 conversion needed; ready for Manyfold)",
    )


def discover_targets(
    root_path: Path | str,
    recursive: bool = True,
    force: bool = False,
) -> list[dict[str, Any]]:
    """
    Scan a file or folder for `.3mf`, `.stl`, `.obj`, and archive (`.zip`, `.rar`, `.7z`) files
    and report what action will be taken for each.
    """
    root = Path(root_path)
    items: list[dict[str, Any]] = []
    if not root.exists():
        return items

    if root.is_file():
        candidates = [root]
    else:
        pattern_iter = root.rglob("*") if recursive else root.glob("*")
        candidates = sorted(
            [
                p
                for p in pattern_iter
                if p.is_file()
                and p.suffix.lower() in PROCESSABLE_EXTS
                and not any(part.startswith(".") for part in p.relative_to(root).parts)
            ]
        )

    for c in candidates:
        ext = c.suffix.lower()
        if is_already_cc2_filename(c):
            continue
        if ext in MESH_EXTS:
            out = c
            skip = True
            reason = "Mesh file (no CC2 conversion needed; ready for Manyfold)"
        else:
            out = compute_output_path_3mf(c) if ext == ".3mf" else compute_output_path_zip(c)
            skip, reason = should_skip_source(c, out, force=force)
        items.append(
            {
                "source": str(c),
                "name": c.name,
                "type": ext.lstrip("."),
                "size": c.stat().st_size if c.exists() else 0,
                "output": str(out),
                "action": "skip" if skip else "convert",
                "reason": reason,
            }
        )
    return items
