"""CLI interface for CC2 3MF Converter (`python -m cc2conv.cli convert <path>`)."""

import argparse
import json
import sys
from pathlib import Path

from cc2conv.ingest.archive import convert_archive
from cc2conv.ingest.discover import ARCHIVE_EXTS, MESH_EXTS, convert_single_3mf, discover_targets, prepare_loose_mesh
from cc2conv.model.project import ConversionReport


def _convert_target(path: Path, out_path: str | None, force: bool) -> list[ConversionReport]:
    """Convert one target, dispatching on its extension (archive, loose mesh, or 3MF) the same way the job runner does."""
    ext = path.suffix.lower()
    if ext in ARCHIVE_EXTS:
        return convert_archive(path, out_path, force=force)
    if ext in MESH_EXTS:
        return [prepare_loose_mesh(path)]
    return [convert_single_3mf(path, out_path, force=force)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Elegoo Centauri Carbon 2 + CANVAS 3MF Converter")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_conv = sub.add_parser("convert", help="Convert a .3mf, .stl, .obj, .zip, .rar, or .7z file, or a folder")
    p_conv.add_argument("target", help="Path to .3mf, .stl, .obj, .zip, .rar, .7z, or directory")
    p_conv.add_argument("--output", "-o", default="", help="Optional explicit output path for single file")
    p_conv.add_argument("--force", "-f", action="store_true", help="Force re-conversion even if '- CC2' exists")
    p_conv.add_argument("--no-recursive", action="store_true", help="Do not recurse into subdirectories")
    p_conv.add_argument("--dry-run", action="store_true", help="Scan and report what would be converted without writing")
    p_conv.add_argument("--json", action="store_true", help="Print full JSON report")

    args = parser.parse_args(argv)
    target = Path(args.target)
    if not target.exists():
        print(f"Error: path does not exist: {target}", file=sys.stderr)
        return 1

    if args.dry_run:
        items = discover_targets(target, recursive=not args.no_recursive, force=args.force)
        if args.json:
            print(json.dumps(items, indent=2))
        else:
            for it in items:
                print(f"[{it['action'].upper()}] {it['source']} -> {it['output']} ({it['reason'] or 'ready'})")
        return 0

    reports = []
    if target.is_file():
        reports.extend(_convert_target(target, args.output or None, args.force))
    else:
        items = discover_targets(target, recursive=not args.no_recursive, force=args.force)
        for it in items:
            reports.extend(_convert_target(Path(it["source"]), None, args.force))

    if args.json:
        print(json.dumps([r.to_dict() for r in reports], indent=2))
    else:
        for r in reports:
            print(f"[{r.status.upper()}] {r.source_file} -> {r.output_file}")
            if r.skip_reason:
                print(f"   Reason: {r.skip_reason}")
            if r.error:
                print(f"   Error:  {r.error}")
            if r.status == "converted":
                print(
                    f"   Mapped: {r.source_app} ({r.source_printer}) -> {r.target_process} | Plate: {r.target_bed_type} | Filaments: {len(r.filaments)}"
                )
                if r.warning_details:
                    for wd in r.warning_details:
                        print(f"   WARN [{wd.severity.upper()}:{wd.code}]: {wd.message}")
                else:
                    for w in r.warnings:
                        print(f"   WARN:   {w}")
                for c in r.clamped_settings:
                    print(f"   CLAMP:  {c.key}: {c.source_value} -> {c.target_value} ({c.reason})")

    return 1 if any(r.status == "failed" for r in reports) else 0


if __name__ == "__main__":
    sys.exit(main())
