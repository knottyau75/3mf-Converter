"""Rule-based metadata extractor (3MF metadata, README/txt/md/html/pdf, filenames, folder paths)."""

from dataclasses import dataclass, field
import html
import io
import json
from pathlib import Path
import re
from typing import Any
import zipfile
from lxml import etree

from cc2conv.config import settings
from cc2conv.safety.limits import BoundedZipFile

try:
    from pypdf import PdfReader
except Exception:
    PdfReader = None

# Approved SPDX license identifiers accepted by Manyfold
APPROVED_SPDX_LICENSES: tuple[str, ...] = (
    "CC-BY-4.0",
    "CC-BY-SA-4.0",
    "CC-BY-ND-4.0",
    "CC-BY-NC-4.0",
    "CC-BY-NC-SA-4.0",
    "CC-BY-NC-ND-4.0",
    "CC0-1.0",
    "MIT",
    "GPL-3.0-only",
    "GPL-2.0-only",
    "LGPL-3.0-only",
    "Apache-2.0",
    "BSD-3-Clause",
    "BSD-2-Clause",
    "MPL-2.0",
    "Unlicense",
)
_APPROVED_SPDX_LOOKUP: dict[str, str] = {lic.lower(): lic for lic in APPROVED_SPDX_LICENSES}

# Map common license strings to SPDX license identifiers accepted by Manyfold
SPDX_LICENSE_MAP: dict[str, str] = {
    "cc-by-nc-sa": "CC-BY-NC-SA-4.0",
    "cc by-nc-sa": "CC-BY-NC-SA-4.0",
    "by-nc-sa": "CC-BY-NC-SA-4.0",
    "attribution-noncommercial-sharealike": "CC-BY-NC-SA-4.0",
    "cc-by-nc-nd": "CC-BY-NC-ND-4.0",
    "cc by-nc-nd": "CC-BY-NC-ND-4.0",
    "by-nc-nd": "CC-BY-NC-ND-4.0",
    "attribution-noncommercial-noderivs": "CC-BY-NC-ND-4.0",
    "cc-by-nc": "CC-BY-NC-4.0",
    "cc by-nc": "CC-BY-NC-4.0",
    "by-nc": "CC-BY-NC-4.0",
    "attribution-noncommercial": "CC-BY-NC-4.0",
    "cc-by-sa": "CC-BY-SA-4.0",
    "cc by-sa": "CC-BY-SA-4.0",
    "by-sa": "CC-BY-SA-4.0",
    "attribution-sharealike": "CC-BY-SA-4.0",
    "cc-by-nd": "CC-BY-ND-4.0",
    "cc by-nd": "CC-BY-ND-4.0",
    "cc-by": "CC-BY-4.0",
    "cc by": "CC-BY-4.0",
    "creative commons attribution": "CC-BY-4.0",
    "cc0": "CC0-1.0",
    "public domain": "CC0-1.0",
    "mit": "MIT",
    "gpl-3.0": "GPL-3.0-only",
    "gpl-3": "GPL-3.0-only",
    "gplv3": "GPL-3.0-only",
    "gpl-2.0": "GPL-2.0-only",
    "gpl-2": "GPL-2.0-only",
    "lgpl-3.0": "LGPL-3.0-only",
    "lgpl-3": "LGPL-3.0-only",
    "apache-2.0": "Apache-2.0",
    "apache-2": "Apache-2.0",
    "bsd": "BSD-3-Clause",
}

# Precompiled word-boundary patterns ordered longest-first (approved SPDX IDs before aliases)
_LICENSE_MATCH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(rf"(?<![A-Za-z0-9]){re.escape(key)}(?![A-Za-z0-9])", re.IGNORECASE), spdx)
    for key, spdx in [
        *((lic, lic) for lic in sorted(APPROVED_SPDX_LICENSES, key=len, reverse=True)),
        *sorted(SPDX_LICENSE_MAP.items(), key=lambda kv: len(kv[0]), reverse=True),
    ]
)


def _match_license_in_text(text: str) -> str:
    """Find an approved SPDX license ID in free text using alphanumeric word boundaries."""
    if not text:
        return ""
    for pat, spdx in _LICENSE_MATCH_PATTERNS:
        if pat.search(text):
            return spdx
    return ""

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif"}
TEXT_EXTS = {".txt", ".md", ".html", ".htm", ".pdf", ".json"}
MODEL_EXTS = {".3mf", ".stl", ".step", ".stp", ".obj", ".fbx", ".zip"}

STOP_WORDS = {
    "3mf", "stl", "cc2", "files", "models", "model", "print", "printable",
    "part", "parts", "version", "final", "fixed", "repaired", "presupported",
    "supported", "bambu", "elegoo", "prusa", "cura", "uploads", "converted",
    "data", "3d-printing", "libraries", "untagged", "@untagged",
}


@dataclass
class FieldSuggestion:
    value: Any
    source: str = "rule"  # 3mf_meta | datapackage | readme | path | ai_text | ai_vision
    confidence: str = "high"  # high (green) | medium (yellow) | ai (purple) | empty


@dataclass
class PackageMetadata:
    group_id: str
    package_path: str
    existing_manyfold_model_id: str = ""
    existing_manyfold_url: str = ""
    title: FieldSuggestion = field(default_factory=lambda: FieldSuggestion("", "empty", "empty"))
    creator: FieldSuggestion = field(default_factory=lambda: FieldSuggestion("", "empty", "empty"))
    collection: FieldSuggestion = field(default_factory=lambda: FieldSuggestion("", "empty", "empty"))
    tags: FieldSuggestion = field(default_factory=lambda: FieldSuggestion([], "empty", "empty"))
    license: FieldSuggestion = field(default_factory=lambda: FieldSuggestion("", "empty", "empty"))
    source_url: FieldSuggestion = field(default_factory=lambda: FieldSuggestion("", "empty", "empty"))
    description: FieldSuggestion = field(default_factory=lambda: FieldSuggestion("", "empty", "empty"))
    sensitive: bool = False
    files: list[dict[str, Any]] = field(default_factory=list)
    preview_images: list[str] = field(default_factory=list)  # base64 data URLs or relative paths
    raw_text_snippets: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "group_id": self.group_id,
            "package_path": self.package_path,
            "existing_manyfold_model_id": self.existing_manyfold_model_id,
            "existing_manyfold_url": self.existing_manyfold_url,
            "title": {"value": self.title.value, "source": self.title.source, "confidence": self.title.confidence},
            "creator": {"value": self.creator.value, "source": self.creator.source, "confidence": self.creator.confidence},
            "collection": {"value": self.collection.value, "source": self.collection.source, "confidence": self.collection.confidence},
            "tags": {"value": self.tags.value, "source": self.tags.source, "confidence": self.tags.confidence},
            "license": {"value": self.license.value, "source": self.license.source, "confidence": self.license.confidence},
            "source_url": {"value": self.source_url.value, "source": self.source_url.source, "confidence": self.source_url.confidence},
            "description": {"value": self.description.value, "source": self.description.source, "confidence": self.description.confidence},
            "sensitive": self.sensitive,
            "files": self.files,
            "preview_images": self.preview_images,
        }


def normalize_spdx_license(raw: str, strict: bool = False) -> str:
    s = (raw or "").strip()
    if not s:
        return ""
    low = s.lower()
    if low in _APPROVED_SPDX_LOOKUP:
        return _APPROVED_SPDX_LOOKUP[low]
    matched = _match_license_in_text(s)
    if matched:
        return matched
    if strict:
        return ""
    # If already looks like SPDX (e.g. CC-BY-4.0)
    if re.match(r"^[A-Za-z0-9.\-]+$", s) and len(s) <= 32:
        return s
    return ""


def clean_title_from_slug(raw: str) -> str:
    s = re.sub(r" - CC2$", "", raw, flags=re.IGNORECASE)
    s = re.sub(r"#\d+$", "", s)
    s = re.sub(r"[_\-+]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s.title() if s.islower() or s.isupper() else s


def _read_3mf_embedded_meta(path_or_bytes: Path | bytes) -> tuple[dict[str, str], bytes]:
    """Extract `<metadata>` tags and `Metadata/plate_1.png` thumbnail from a .3mf file."""
    meta: dict[str, str] = {}
    thumb: bytes = b""
    try:
        zf = zipfile.ZipFile(io.BytesIO(path_or_bytes) if isinstance(path_or_bytes, bytes) else path_or_bytes, "r")
        with zf:
            names = set(zf.namelist())
            model_entry = next((n for n in names if n.lower() == "3d/3dmodel.model"), None)
            if model_entry:
                root = etree.fromstring(zf.read(model_entry), parser=etree.XMLParser(recover=True, resolve_entities=False, no_network=True))
                for m_el in root.xpath("./*[local-name()='metadata']"):
                    k = m_el.get("name", "")
                    v = (m_el.text or "").strip()
                    if k and v:
                        meta[k] = v
            for tn in ("Metadata/plate_1.png", "Metadata/thumbnail.png", "Thumbnails/thumbnail.png"):
                if tn in names:
                    thumb = zf.read(tn)
                    break
    except Exception:
        pass
    return meta, thumb


def _decode_text_smart(data: bytes) -> str:
    """Decode bytes trying UTF-8 first, fixing common mojibake, and falling back to CP1252/CP1251."""
    if not data:
        return ""
    text = ""
    for enc in ("utf-8-sig", "utf-8"):
        try:
            text = data.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text:
        # Heuristic: if many bytes in 0xC0-0xFF and no 0x80-0x9F smart-quotes, try cp1251/cp1252
        for enc in ("cp1252", "cp1251", "latin-1"):
            try:
                text = data.decode(enc)
                break
            except Exception:
                continue
    # Fix common UTF-8-decoded-as-Latin-1 mojibake (e.g., "Ã¤" -> "ä", "â€™" -> "’")
    if any(seq in text for seq in ("Ã¤", "Ã¶", "Ã¼", "ÃŸ", "â€™", "â€œ", "Ð")):
        try:
            fixed = text.encode("latin-1").decode("utf-8")
            text = fixed
        except Exception:
            pass
    return text


def _clean_readme_text(text: str) -> str:
    """Remove control chars, ASCII-art dividers, and excessive blank lines from README text."""
    if not text:
        return ""
    # Strip control chars (except \n, \r, \t) and zero-width chars
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b-\u200d\ufeff]", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")

    cleaned_lines: list[str] = []
    divider_re = re.compile(r"^[\s=*\-_~#+.|/\\╔═╗║╚╝─│┌┐└┘├┤┬┴┼▀▄█░▒▓]+$")
    for line in text.split("\n"):
        stripped = line.strip()
        if len(stripped) >= 4 and divider_re.match(stripped):
            continue
        cleaned_lines.append(stripped)

    out = "\n".join(cleaned_lines)
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out.strip()


def _extract_text_from_bytes(fname: str, data: bytes) -> str:
    ext = Path(fname).suffix.lower()
    if ext in (".txt", ".md"):
        return _clean_readme_text(_decode_text_smart(data))[:8000]
    if ext in (".html", ".htm"):
        raw = _decode_text_smart(data)
        text = re.sub(r"<script.*?</script>", " ", raw, flags=re.DOTALL | re.IGNORECASE)
        text = re.sub(r"<style.*?</style>", " ", text, flags=re.DOTALL | re.IGNORECASE)
        # Preserve link hrefs before stripping HTML tags
        text = re.sub(
            r'<a\b[^>]*href=["\'](https?://[^"\']+)["\'][^>]*>(.*?)</a>',
            r" \2 (\1) ",
            text,
            flags=re.DOTALL | re.IGNORECASE,
        )
        text = re.sub(r"<[^>]+>", " ", text)
        text = html.unescape(text)
        return _clean_readme_text(re.sub(r"[ \t]+", " ", text))[:8000]
    if ext == ".pdf" and PdfReader is not None:
        try:
            reader = PdfReader(io.BytesIO(data))
            pages = [p.extract_text() or "" for p in reader.pages[:4]]
            return _clean_readme_text("\n".join(pages))[:8000]
        except Exception:
            return ""
    return ""


_PRIORITY_URL_RE = re.compile(
    r"(https?://(?:www\.)?(?:makerworld\.com(?:\.cn)?|printables\.com|thingiverse\.com|thangs\.com|cults3d\.com|myminifactory\.com|patreon\.com|github\.com|crealitycloud\.com|boosty\.to|ko-fi\.com|gumroad\.com)[^\s\"'<>)\]]+)",
    re.IGNORECASE,
)
_ANY_URL_RE = re.compile(r"(https?://[^\s\"'<>)\]]+)", re.IGNORECASE)
_IGNORE_URL_DOMAINS = ("creativecommons.org", "spdx.org", "opensource.org", "w3.org", "schema.org", "gnu.org")


def _parse_clues_from_text(text: str) -> dict[str, str]:
    clues: dict[str, str] = {}
    if not text:
        return clues

    # 1. Prioritize known 3D printing platforms, then fall back to any non-license URL (e.g., t.me/...)
    url_match = _PRIORITY_URL_RE.search(text)
    if url_match:
        clues["source_url"] = url_match.group(1).rstrip(".,;)]\"'")
    else:
        for m in _ANY_URL_RE.finditer(text):
            cand = m.group(1).rstrip(".,;)]\"'")
            low_cand = cand.lower()
            if any(dom in low_cand for dom in _IGNORE_URL_DOMAINS):
                continue
            clues["source_url"] = cand
            break

    # Creator / Designer pattern
    creator_match = re.search(
        r"\b(?:created\s+by|designed\s+by|author|artist|creator|designer)\s*[:\-]?\s+([A-Za-z0-9_.\- ]{2,40})",
        text,
        re.IGNORECASE,
    )
    if creator_match:
        cand = creator_match.group(1).strip()
        if cand and not cand.lower().startswith("http"):
            clues["creator"] = cand

    # License pattern (word-boundary match so e.g. 'mit' never matches 'limited' or 'smith')
    matched_license = _match_license_in_text(text)
    if matched_license:
        clues["license"] = matched_license

    return clues


def _apply_datapackage_dict(dp: dict[str, Any], pkg: PackageMetadata) -> None:
    if dp.get("title"):
        pkg.title = FieldSuggestion(str(dp["title"]), "datapackage", "high")
    if dp.get("keywords"):
        pkg.tags = FieldSuggestion(list(dp["keywords"]), "datapackage", "high")
    if dp.get("license"):
        spdx = normalize_spdx_license(str(dp["license"]))
        if spdx:
            pkg.license = FieldSuggestion(spdx, "datapackage", "high")
    if dp.get("description"):
        pkg.description = FieldSuggestion(str(dp["description"]), "datapackage", "high")
    if "sensitive" in dp:
        pkg.sensitive = bool(dp["sensitive"])
    if dp.get("collections") and isinstance(dp["collections"], list) and dp["collections"]:
        c_title = dp["collections"][0].get("title", "")
        if c_title:
            pkg.collection = FieldSuggestion(c_title, "datapackage", "high")
    creator_val = dp.get("author") or ""
    if dp.get("creators") and isinstance(dp["creators"], list) and dp["creators"]:
        creator_val = dp["creators"][0].get("title") or dp["creators"][0].get("name") or creator_val
    if creator_val:
        pkg.creator = FieldSuggestion(str(creator_val), "datapackage", "high")
    homepage = str(dp.get("homepage", ""))
    if "/models/" in homepage:
        pkg.existing_manyfold_url = homepage
        pkg.existing_manyfold_model_id = homepage.rstrip("/").split("/models/")[-1].split("/")[0]


def extract_package_metadata(target_path: Path | str, group_id: str = "pkg_1") -> PackageMetadata:
    """
    Inspect a converted file, folder, or ZIP package to extract all Manyfold metadata
    using deterministic rules (datapackage.json, 3MF metadata, README/txt/pdf, path tags).
    """
    p = Path(target_path)
    pkg = PackageMetadata(group_id=group_id, package_path=str(p))

    folder = p if p.is_dir() else p.parent

    # 1. Check if folder already contains a Manyfold `datapackage.json`
    dp_file = folder / "datapackage.json"
    if dp_file.exists():
        try:
            dp = json.loads(dp_file.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(dp, dict):
                _apply_datapackage_dict(dp, pkg)
        except Exception:
            pass

    # 2. Gather files in package (either ZIP contents or folder contents)
    text_blobs: list[str] = []
    meta_3mf: dict[str, str] = {}

    if p.is_file() and p.suffix.lower() in (".zip", ".rar", ".7z"):
        cc2_zip = p.with_name(f"{p.stem} - CC2.zip")
        repack_zip = p.with_name(f"{p.stem}.zip")
        # Always send only .zip files to Manyfold (never .rar or .7z)
        if p.suffix.lower() == ".zip":
            pkg.files.append({"path": str(p), "name": p.name, "size": p.stat().st_size, "selected": True})
        elif repack_zip.exists():
            pkg.files.append({"path": str(repack_zip), "name": repack_zip.name, "size": repack_zip.stat().st_size, "selected": True})
        if cc2_zip.exists() and cc2_zip != p:
            pkg.files.append({"path": str(cc2_zip), "name": cc2_zip.name, "size": cc2_zip.stat().st_size, "selected": True})

        inspect_z = cc2_zip if cc2_zip.exists() else (repack_zip if repack_zip.exists() else p)
        if inspect_z.suffix.lower() == ".zip" and inspect_z.exists():
            with zipfile.ZipFile(inspect_z, "r") as raw_zf:
                zf = BoundedZipFile(
                    raw_zf,
                    max_members=settings.max_zip_members,
                    max_bytes=settings.max_zip_uncompressed_bytes,
                    max_ratio=settings.max_zip_ratio,
                )
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    if Path(info.filename).name.lower() == "datapackage.json" and info.file_size < 1024 * 1024:
                        try:
                            dp = json.loads(zf.read(info.filename).decode("utf-8", errors="ignore"))
                            if isinstance(dp, dict):
                                _apply_datapackage_dict(dp, pkg)
                        except Exception:
                            pass
                        continue
                    ext = Path(info.filename).suffix.lower()
                    if ext == ".3mf" and not meta_3mf:
                        m, _ = _read_3mf_embedded_meta(zf.read(info.filename))
                        meta_3mf.update(m)
                    elif ext in TEXT_EXTS and info.file_size < 5 * 1024 * 1024:
                        t = _extract_text_from_bytes(info.filename, zf.read(info.filename))
                        if t:
                            text_blobs.append(t)
                if not text_blobs:
                    member_names = [info.filename for info in zf.infolist() if not info.is_dir()][:40]
                    text_blobs.append(f"Archive filename: {p.name}\nFiles inside archive: {', '.join(member_names)}")
    else:
        # Folder or loose file (never include .rar or .7z in Manyfold upload list)
        scan_files = sorted(folder.iterdir())
        for f in scan_files:
            if not f.is_file() or f.name.startswith(".") or f.name == "datapackage.json":
                continue
            ext = f.suffix.lower()
            if ext in (".rar", ".7z"):
                continue
            if ext in MODEL_EXTS or ext in IMAGE_EXTS or ext in TEXT_EXTS:
                pkg.files.append({"path": str(f), "name": f.name, "size": f.stat().st_size, "selected": True})
            if ext == ".3mf" and not meta_3mf:
                m, _ = _read_3mf_embedded_meta(f)
                meta_3mf.update(m)
            elif ext in TEXT_EXTS and f.stat().st_size < 5 * 1024 * 1024:
                t = _extract_text_from_bytes(f.name, f.read_bytes())
                if t:
                    text_blobs.append(t)

    # 3. Apply 3MF embedded metadata (high confidence)
    if meta_3mf.get("Title") and pkg.title.confidence == "empty":
        t_val = meta_3mf["Title"].strip()
        if len(t_val) >= 3 and t_val.lower() not in ("elegoo multi-color project", "generic", "untitled", "model"):
            pkg.title = FieldSuggestion(clean_title_from_slug(t_val), "3mf_meta", "high")

    if meta_3mf.get("Designer") and pkg.creator.confidence == "empty":
        pkg.creator = FieldSuggestion(meta_3mf["Designer"].strip(), "3mf_meta", "high")

    if meta_3mf.get("License") and pkg.license.confidence == "empty":
        spdx = normalize_spdx_license(meta_3mf["License"])
        if spdx:
            pkg.license = FieldSuggestion(spdx, "3mf_meta", "high")

    if meta_3mf.get("Origin") and pkg.source_url.confidence == "empty":
        orig = meta_3mf["Origin"].strip()
        if orig.startswith("http"):
            pkg.source_url = FieldSuggestion(orig, "3mf_meta", "high")

    if meta_3mf.get("Description") and pkg.description.confidence == "empty":
        desc = meta_3mf["Description"].strip()
        if desc:
            pkg.description = FieldSuggestion(desc, "3mf_meta", "high")

    # 4. Apply README / text file regex extraction (medium confidence)
    combined_text = "\n\n".join(text_blobs)[:10000]
    pkg.raw_text_snippets = combined_text
    clues = _parse_clues_from_text(combined_text)

    if clues.get("creator") and pkg.creator.confidence == "empty":
        pkg.creator = FieldSuggestion(clues["creator"], "readme", "medium")
    if clues.get("license") and pkg.license.confidence == "empty":
        pkg.license = FieldSuggestion(clues["license"], "readme", "medium")
    if clues.get("source_url") and pkg.source_url.confidence == "empty":
        pkg.source_url = FieldSuggestion(clues["source_url"], "readme", "medium")
    if combined_text and pkg.description.confidence == "empty":
        pkg.description = FieldSuggestion(combined_text[:1200].strip(), "readme", "medium")

    # 5. Fallback Title & Tags from folder/file path segments
    if pkg.title.confidence == "empty":
        if p.is_file() or folder.name.startswith("batch_") or folder.name in ("uploads", "models", "converted"):
            base_name = p.stem
        else:
            base_name = folder.name
        pkg.title = FieldSuggestion(clean_title_from_slug(base_name), "path", "medium")

    if pkg.tags.confidence == "empty" or not pkg.tags.value:
        path_tags: list[str] = []
        tag_sources = [p.stem] if p.is_file() else [seg for seg in folder.parts[-3:] if not seg.startswith("batch_")]
        for part in tag_sources:
            clean_p = re.sub(r"#\d+$", "", part).lower()
            for tok in re.split(r"[_\-\+\s]+", clean_p):
                if len(tok) >= 3 and tok not in STOP_WORDS and not tok.isdigit() and not tok.startswith("batch"):
                    if tok not in path_tags:
                        path_tags.append(tok)
        if path_tags:
            pkg.tags = FieldSuggestion(path_tags[:8], "path", "medium")

    return pkg
