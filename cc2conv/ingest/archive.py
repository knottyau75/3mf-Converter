"""Recursive ZIP / RAR / 7-Zip archive converter with safety guards and unified .zip output."""

import os
from pathlib import Path
import shutil
import tempfile
import uuid
import zipfile

import py7zr
import rarfile

from cc2conv.config import settings
from cc2conv.ingest.discover import (
    ARCHIVE_EXTS,
    compute_output_path_zip,
    convert_single_3mf,
    is_already_cc2_filename,
    should_skip_source,
)
from cc2conv.model.project import ConversionReport


def _validate_member_path(filename: str) -> str:
    """Ensure archive member path has no traversal (zip-slip) or drive letters; return clean POSIX rel path."""
    clean = filename.replace("\\", "/").lstrip("/")
    norm = os.path.normpath(clean).replace("\\", "/")
    if norm.startswith("..") or norm == "." or ":" in norm or norm.startswith("/"):
        raise ValueError(f"Unsafe path in archive: {filename}")
    return norm


def _validate_archive_entries(entries: list[tuple[str, int, int, bool]]) -> None:
    """
    Validate list of `(filename, file_size, compress_size, is_encrypted)` entries
    against count, total size, ratio, traversal, and encryption limits.
    """
    if len(entries) > settings.max_zip_members:
        raise ValueError(f"Archive exceeds maximum member count ({len(entries)} > {settings.max_zip_members})")
    total_uncompressed = 0
    seen_norm: dict[str, str] = {}
    seen_case: dict[str, str] = {}
    for fname, fsize, csize, encrypted in entries:
        if encrypted:
            raise ValueError(f"Archive is password-protected or encrypted ({fname})")
        norm = _validate_member_path(fname)
        if norm in seen_norm:
            raise ValueError(f"Duplicate archive path: {fname!r} collides with {seen_norm[norm]!r}")
        if norm.lower() in seen_case:
            raise ValueError(f"Case-colliding archive path: {fname!r} collides with {seen_case[norm.lower()]!r}")
        seen_norm[norm] = fname
        seen_case[norm.lower()] = fname
        total_uncompressed += max(0, fsize)
        if total_uncompressed > settings.max_zip_uncompressed_bytes:
            raise ValueError("Archive uncompressed size exceeds safety limit (4 GB)")
        if csize > 0 and fsize > 10 * 1024 * 1024:
            ratio = fsize / csize
            if ratio > settings.max_zip_ratio:
                raise ValueError(f"Suspicious compression ratio ({ratio:.0f}x) in {fname}")


def list_archive_entries(archive_path: Path) -> list[str]:
    """Return non-directory member paths inside a `.zip`, `.rar`, or `.7z` archive."""
    ext = archive_path.suffix.lower()
    if ext == ".zip":
        with zipfile.ZipFile(archive_path, "r") as zf:
            return [i.filename for i in zf.infolist() if not i.is_dir()]
    if ext == ".7z":
        with py7zr.SevenZipFile(archive_path, "r") as sz:
            return [i.filename for i in sz.list() if not i.is_directory]
    if ext == ".rar":
        with rarfile.RarFile(archive_path, "r") as rf:
            return [i.filename for i in rf.infolist() if not i.is_dir()]
    return []


def collect_safe_extracted_files(dest_dir: Path) -> list[tuple[str, Path]]:
    """
    Walk `dest_dir` without following symlinks, rejecting any symlink entry or any path whose
    resolved target escapes `dest_dir`. Returns sorted `(relative_posix_path, file_path)` pairs.
    """
    root = dest_dir.resolve()
    extracted: list[tuple[str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(dest_dir, followlinks=False):
        cur_dir = Path(dirpath)
        for dname in dirnames:
            dpath = cur_dir / dname
            rel_d = dpath.relative_to(dest_dir).as_posix()
            if dpath.is_symlink():
                raise ValueError(f"Refusing symlink directory in archive: {rel_d}")
            try:
                d_res = dpath.resolve()
            except OSError as exc:
                raise ValueError(f"Unresolvable extracted directory in archive: {rel_d}") from exc
            if not d_res.is_relative_to(root):
                raise ValueError(f"Extracted directory escapes destination: {rel_d}")

        for fname in filenames:
            fpath = cur_dir / fname
            rel = fpath.relative_to(dest_dir).as_posix()
            if fpath.is_symlink():
                raise ValueError(f"Refusing symlink file in archive: {rel}")
            try:
                f_res = fpath.resolve()
            except OSError as exc:
                raise ValueError(f"Unresolvable extracted file in archive: {rel}") from exc
            if not f_res.is_relative_to(root):
                raise ValueError(f"Extracted file escapes destination: {rel}")
            if not fpath.is_file():
                continue
            low = rel.lower()
            if "/__macosx/" in low or low.startswith("__macosx/"):
                continue
            extracted.append((rel, fpath))

    extracted.sort(key=lambda item: item[0])
    return extracted


def extract_archive_safely(archive_path: Path, dest_dir: Path) -> list[tuple[str, Path]]:
    """
    Validate and extract a `.zip`, `.rar`, or `.7z` archive into `dest_dir`.
    Returns a sorted list of `(relative_posix_path, extracted_file_path)` for all regular files.
    """
    ext = archive_path.suffix.lower()
    entries: list[tuple[str, int, int, bool]] = []

    if ext == ".zip":
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                        raise ValueError(f"Refusing symlink in ZIP archive: {info.filename}")
                    encrypted = bool(info.flag_bits & 0x1)
                    entries.append((info.filename, info.file_size, info.compress_size, encrypted))
                _validate_archive_entries(entries)
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    rel = _validate_member_path(info.filename)
                    target = dest_dir / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info, "r") as src_f, open(target, "wb") as dst_f:
                        # Stream the member instead of loading it fully into memory first
                        shutil.copyfileobj(src_f, dst_f, length=1024 * 1024)
        except zipfile.BadZipFile as exc:
            raise ValueError(f"Invalid ZIP archive: {exc}") from exc
        except RuntimeError as exc:
            if "encrypted" in str(exc).lower() or "password" in str(exc).lower():
                raise ValueError("ZIP archive is password-protected") from exc
            raise

    elif ext == ".7z":
        try:
            with py7zr.SevenZipFile(archive_path, "r") as sz:
                if sz.needs_password():
                    raise ValueError("7-Zip archive is password-protected")
                for info in sz.list():
                    if bool(getattr(info, "is_symlink", False)):
                        raise ValueError(f"Refusing symlink in 7-Zip archive: {info.filename}")
                    if info.is_directory:
                        continue
                    entries.append(
                        (
                            info.filename,
                            int(info.uncompressed or 0),
                            int(info.compressed or 0),
                            bool(getattr(info, "encrypted", False)),
                        )
                    )
                _validate_archive_entries(entries)
                sz.extractall(path=dest_dir)
        except py7zr.exceptions.PasswordRequired as exc:
            raise ValueError("7-Zip archive is password-protected") from exc
        except py7zr.exceptions.Bad7zFile as exc:
            raise ValueError(f"Invalid 7-Zip archive: {exc}") from exc

    elif ext == ".rar":
        try:
            with rarfile.RarFile(archive_path, "r") as rf:
                if rf.needs_password():
                    raise ValueError("RAR archive is password-protected")
                for info in rf.infolist():
                    is_sym = getattr(info, "is_symlink", None)
                    if callable(is_sym) and is_sym():
                        raise ValueError(f"Refusing symlink in RAR archive: {info.filename}")
                    if info.is_dir():
                        continue
                    entries.append(
                        (
                            info.filename,
                            int(info.file_size or 0),
                            int(info.compress_size or 0),
                            bool(info.needs_password()),
                        )
                    )
                _validate_archive_entries(entries)
                rf.extractall(path=dest_dir)
        except rarfile.PasswordRequired as exc:
            raise ValueError("RAR archive is password-protected") from exc
        except rarfile.NeedFirstVolume as exc:
            raise ValueError("Incomplete multipart RAR archive (missing first volume)") from exc
        except (rarfile.BadRarFile, rarfile.RarCannotExec, rarfile.Error) as exc:
            raise ValueError(f"RAR extraction error: {exc}") from exc
    else:
        raise ValueError(f"Unsupported archive format: {ext}")

    return collect_safe_extracted_files(dest_dir)


def convert_archive(
    src_archive: Path | str,
    out_zip: Path | str | None = None,
    force: bool = False,
    depth: int = 0,
) -> list[ConversionReport]:
    """
    Convert a `.zip`, `.rar`, or `.7z` archive into a `.zip` output:
    - If `.3mf` files (or nested archives with `.3mf`) are converted, writes `<stem> - CC2.zip`.
    - If a `.rar` or `.7z` contains NO `.3mf` files (STL/other only), repackages it into `<stem>.zip`
      next to the source so Manyfold always receives `.zip`.
    - Nested `.zip`, `.rar`, and `.7z` archives are recursively processed up to `settings.max_zip_depth`.
    """
    src_p = Path(src_archive)
    ext = src_p.suffix.lower()
    out_p = Path(out_zip) if out_zip else compute_output_path_zip(src_p)
    repack_p = src_p.with_name(f"{src_p.stem}.zip") if ext in (".rar", ".7z") else src_p

    if depth == 0:
        skip, reason = should_skip_source(src_p, out_p, force=force)
        if skip:
            existing_out = out_p if out_p.exists() else (repack_p if repack_p.exists() else out_p)
            return [
                ConversionReport(
                    source_file=str(src_p),
                    output_file=str(existing_out),
                    status="skipped",
                    skip_reason=reason,
                )
            ]

    if depth > settings.max_zip_depth:
        return [
            ConversionReport(
                source_file=str(src_p),
                output_file=str(out_p),
                status="skipped",
                skip_reason=f"Max nested archive depth ({settings.max_zip_depth}) reached",
            )
        ]

    reports: list[ConversionReport] = []
    with tempfile.TemporaryDirectory(prefix="cc2arc_") as tmp_dir:
        tmp_root = Path(tmp_dir)
        extract_dir = tmp_root / "extracted"
        extract_dir.mkdir(parents=True, exist_ok=True)

        try:
            members = extract_archive_safely(src_p, extract_dir)
        except Exception as exc:
            return [
                ConversionReport(
                    source_file=str(src_p),
                    output_file=str(out_p),
                    status="failed",
                    error=str(exc),
                )
            ]

        has_candidates = any(
            rel.lower().endswith(".3mf") or Path(rel).suffix.lower() in ARCHIVE_EXTS
            for rel, _ in members
        )

        # If a .zip has no .3mf or nested archives, no repackaging needed
        if not has_candidates and ext == ".zip":
            return [
                ConversionReport(
                    source_file=str(src_p),
                    output_file=str(src_p),
                    status="skipped",
                    skip_reason="ZIP contains no .3mf files (contains STL/other files ready for Manyfold)",
                )
            ]

        # Build output .zip archive
        out_p.parent.mkdir(parents=True, exist_ok=True)
        tmp_out_zip = tmp_root / "building.zip"
        converted_any = False

        with zipfile.ZipFile(tmp_out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf_out:
            for rel_name, member_path in members:
                low_name = rel_name.lower()
                m_ext = member_path.suffix.lower()

                if low_name.endswith(".3mf") and not is_already_cc2_filename(Path(rel_name)):
                    conv_3mf = tmp_root / "out - CC2.3mf"
                    rep = convert_single_3mf(member_path, conv_3mf, force=force)
                    rep.source_file = f"{src_p}::{rel_name}"
                    p_rel = Path(rel_name)
                    base_stem = p_rel.name[:-10] if p_rel.name.lower().endswith(".gcode.3mf") else p_rel.stem
                    cc2_rel_name = p_rel.with_name(f"{base_stem} - CC2.3mf").as_posix()
                    rep.output_file = f"{out_p}::{cc2_rel_name}"
                    reports.append(rep)

                    if rep.status == "converted" and conv_3mf.exists():
                        zf_out.write(conv_3mf, cc2_rel_name)
                        converted_any = True
                        conv_3mf.unlink(missing_ok=True)
                    else:
                        zf_out.write(member_path, rel_name)

                elif m_ext in ARCHIVE_EXTS and not is_already_cc2_filename(Path(rel_name)):
                    nested_out = tmp_root / f"nested_{depth}_out.zip"
                    sub_reps = convert_archive(member_path, nested_out, force=force, depth=depth + 1)
                    nested_had_conv = any(r.status == "converted" for r in sub_reps)

                    p_rel = Path(rel_name)
                    if nested_out.exists():
                        target_rel = (
                            p_rel.with_name(f"{p_rel.stem} - CC2.zip").as_posix()
                            if nested_had_conv
                            else p_rel.with_name(f"{p_rel.stem}.zip").as_posix()
                        )
                        zf_out.write(nested_out, target_rel)
                        if nested_had_conv or m_ext in (".rar", ".7z"):
                            converted_any = True
                        nested_out.unlink(missing_ok=True)
                    else:
                        target_rel = rel_name
                        zf_out.write(member_path, rel_name)

                    for sr in sub_reps:
                        sr.source_file = f"{src_p}::{rel_name} -> {Path(sr.source_file).name}"
                        inner_suffix = sr.output_file.split("::", 1)[1] if "::" in (sr.output_file or "") else ""
                        sr.output_file = f"__CC2_OUTER__::{target_rel}" + (f" -> {inner_suffix}" if inner_suffix else "")
                    reports.extend(sub_reps)
                else:
                    zf_out.write(member_path, rel_name)

        def _commit_zip(src_tmp: Path, dest: Path) -> None:
            dest.parent.mkdir(parents=True, exist_ok=True)
            # The PID alone is not unique across worker threads; the random suffix avoids temp-file collisions
            tmp_final = dest.with_suffix(dest.suffix + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            shutil.move(str(src_tmp), str(tmp_final))
            try:
                os.replace(tmp_final, dest)
            finally:
                # No-op on success (os.replace consumes the temp file); removes the temp if the commit failed
                try:
                    tmp_final.unlink(missing_ok=True)
                except Exception:
                    pass

        if converted_any:
            _commit_zip(tmp_out_zip, out_p)
            final_outer_path = out_p
        elif ext in (".rar", ".7z"):
            # STL-only RAR/7z: repackage into <stem>.zip next to source for Manyfold
            final_dest = Path(out_zip) if out_zip else repack_p
            _commit_zip(tmp_out_zip, final_dest)
            final_outer_path = final_dest
            reports.append(
                ConversionReport(
                    source_file=str(src_p),
                    output_file=str(final_dest),
                    status="skipped",
                    skip_reason=f"Repackaged {ext.upper().lstrip('.')} to ZIP (no .3mf files inside; ready for Manyfold)",
                )
            )
        else:
            tmp_out_zip.unlink(missing_ok=True)
            final_outer_path = src_p
            if not reports:
                reports.append(
                    ConversionReport(
                        source_file=str(src_p),
                        output_file=str(src_p),
                        status="skipped",
                        skip_reason="ZIP contains no convertible .3mf files",
                    )
                )

        for rep in reports:
            if rep.output_file.startswith("__CC2_OUTER__::"):
                rep.output_file = f"{final_outer_path}::{rep.output_file.split('::', 1)[1]}"

    return reports


# Backward-compatible alias
convert_zip_archive = convert_archive
