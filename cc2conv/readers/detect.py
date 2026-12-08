"""Auto-detects 3MF source slicer format and dispatches to the appropriate reader."""

import zipfile
from pathlib import Path

from cc2conv.config import settings
from cc2conv.model.project import ProjectIR
from cc2conv.readers.cura import read_cura_3mf
from cc2conv.readers.orca_family import read_orca_family_3mf
from cc2conv.readers.plain import read_plain_3mf
from cc2conv.readers.prusa import read_prusa_3mf
from cc2conv.safety.limits import BoundedZipFile


def detect_and_read_3mf(path: Path | str) -> ProjectIR:
    p = Path(path)
    if not p.exists() or not p.is_file():
        raise FileNotFoundError(f"3MF file not found: {p}")

    try:
        zf = zipfile.ZipFile(p, "r")
    except Exception as exc:
        raise ValueError(f"Not a valid ZIP/3MF file ({p.name}): {exc}") from exc

    with zf:
        bzf = BoundedZipFile(
            zf,
            max_members=settings.max_zip_members,
            max_bytes=settings.max_zip_uncompressed_bytes,
            max_ratio=settings.max_zip_ratio,
        )
        names = set(bzf.namelist())
        low_names = {n.lower() for n in names}

        if "metadata/project_settings.config" in low_names:
            return read_orca_family_3mf(bzf, str(p))

        if "metadata/slic3r_pe.config" in low_names or "metadata/slic3r_pe_model.config" in low_names:
            return read_prusa_3mf(bzf, str(p))

        if any(n.startswith("cura/") and n.endswith(".cfg") for n in low_names):
            return read_cura_3mf(bzf, str(p))

        # Check Application metadata inside 3D/3dmodel.model in case it's a Prusa MMU painted file without Slic3r_PE.config
        model_entry = next((n for n in names if n.lower() == "3d/3dmodel.model"), None)
        if model_entry:
            # Stream only the head of the root model instead of loading the whole file just to sniff its creator
            try:
                with bzf.open(model_entry) as head_fh:
                    head_bytes = head_fh.read(4096).decode("utf-8", errors="ignore")
            except Exception:
                head_bytes = ""
            if "PrusaSlicer" in head_bytes or "SuperSlicer" in head_bytes or "slic3rpe:mmu_segmentation" in head_bytes:
                return read_prusa_3mf(bzf, str(p))
            if "Cura" in head_bytes:
                return read_cura_3mf(bzf, str(p))
            if ("BambuStudio" in head_bytes or "OrcaSlicer" in head_bytes or "ElegooSlicer" in head_bytes) and any(
                n.lower().startswith("3d/objects/") for n in names
            ):
                return read_orca_family_3mf(bzf, str(p))

        return read_plain_3mf(bzf, str(p))
