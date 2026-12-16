"""FastAPI application for CC2 3MF Converter & Manyfold Uploader."""

import asyncio
import base64
from contextlib import asynccontextmanager
from datetime import datetime
import hmac
import io
import json
import logging
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
from typing import Any
import uuid
import zipfile

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from cc2conv.config import settings, url_origin
from cc2conv.ingest.discover import ARCHIVE_EXTS, PROCESSABLE_EXTS, discover_targets
from cc2conv.jobs.store import job_store
from cc2conv.manyfold.client import ManyfoldClient, ManyfoldPartialUploadError
from cc2conv.model.warnings import WARNING_CATALOG, WARNING_CODES_VERSION, WARNING_SEVERITIES
from cc2conv.metadata.ai import (
    _invalidate_ai_status_cache,
    check_ai_server_status,
    enrich_metadata_with_ai,
    login_openwebui_and_save_token,
    save_ai_runtime_config,
)
from cc2conv.metadata.extract import (
    IMAGE_EXTS,
    PackageMetadata,
    _clean_readme_text,
    _decode_text_smart,
    extract_package_metadata,
)

logger = logging.getLogger(__name__)
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
STATIC_DIR = Path(__file__).resolve().parent / "static"
templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    if not settings.effective_admin_token():
        logger.warning(
            "CC2_ADMIN_TOKEN is not set; all /api/* endpoints are unauthenticated. "
            "Set CC2_ADMIN_TOKEN or place this service behind an authenticated reverse proxy."
        )
    try:
        await run_in_threadpool(job_store.prune_expired_uploads, None, True)
    except Exception:
        logger.debug("Startup upload pruning skipped", exc_info=True)
    yield


app = FastAPI(title="Elegoo CC2 3MF Converter & Manyfold Sync", version="1.0.0", lifespan=_lifespan)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
mf_client = ManyfoldClient()
_DEFAULT_MF_CLIENT = mf_client


def _is_manyfold_configured() -> bool:
    if settings.is_manyfold_configured():
        return True
    if mf_client is not _DEFAULT_MF_CLIENT:
        return bool(mf_client.base_url.strip() and mf_client.client_id.strip() and mf_client.client_secret.strip())
    return False


def _manyfold_inactive_reason() -> str:
    if not settings.manyfold_enabled:
        return "Manyfold integration is disabled in Settings."
    if not _is_manyfold_configured():
        return "Manyfold settings (Internal URL, OAuth Client ID, and Client Secret) are not configured."
    return ""


async def _get_manyfold_status(creds_required: bool = False) -> dict[str, Any]:
    configured = _is_manyfold_configured()
    enabled = bool(settings.manyfold_enabled)
    if not enabled:
        return {
            "online": False,
            "enabled": False,
            "configured": configured,
            "active": False,
            "status": "disabled",
            "url": settings.manyfold_url,
            "error": "Disabled in Settings",
        }
    if creds_required:
        return {
            "online": False,
            "enabled": True,
            "configured": False,
            "active": False,
            "status": "unconfigured",
            "credentials_required": True,
            "url": settings.manyfold_url,
            "error": "Manyfold URL changed; re-enter OAuth client secret to connect.",
        }
    if not configured:
        return {
            "online": False,
            "enabled": True,
            "configured": False,
            "active": False,
            "status": "unconfigured",
            "url": settings.manyfold_url,
            "error": "Manyfold OAuth credentials not configured",
        }
    if mf_client is _DEFAULT_MF_CLIENT:
        mf_client.reload_from_settings()
    stat = await mf_client.check_connection()
    stat["enabled"] = True
    stat["configured"] = True
    stat["active"] = True
    stat["status"] = "online" if stat.get("online") else "offline"
    return stat


def _extract_request_admin_token(request: Request) -> str:
    hdr = (request.headers.get("X-Admin-Token") or "").strip()
    if hdr:
        return hdr
    auth = (request.headers.get("Authorization") or "").strip()
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.cookies.get("cc2_admin_token") or "").strip()


@app.middleware("http")
async def _admin_token_middleware(request: Request, call_next):
    expected = settings.effective_admin_token()
    path = request.url.path
    if expected and path.startswith("/api/") and path != "/api/auth/session":
        provided = _extract_request_admin_token(request)
        if not provided or not hmac.compare_digest(provided, expected):
            return JSONResponse({"detail": "Admin token required"}, status_code=401)
    return await call_next(request)


def sanitize_upload_relative_path(raw_rel: str, base_dir: Path, fallback_name: str) -> Path:
    """Safely resolve a browser-supplied relative upload path inside `base_dir`.

    Rejects UNC paths (`\\\\server\\share\\...`), drive letters (`C:\\...`), absolute paths,
    NUL bytes, and any `..` traversal segment on both Windows and POSIX.
    """
    raw = (raw_rel or "").strip()
    if not raw:
        raw = fallback_name
    if "\x00" in raw:
        raise ValueError("Unsafe upload path: NUL byte not allowed")
    if raw.startswith(("\\\\", "//", "/", "\\")) or re.match(r"^[A-Za-z]:", raw):
        raise ValueError(f"Unsafe upload path: absolute or UNC path rejected ({raw_rel!r})")

    # Split on both POSIX and Windows separators so backslashes cannot smuggle traversal on Linux
    raw_parts = re.split(r"[/\\]+", raw)
    clean_parts: list[str] = []
    for part in raw_parts:
        if part in ("", "."):
            continue
        if part == ".." or ":" in part:
            raise ValueError(f"Unsafe upload path: traversal or drive segment rejected ({raw_rel!r})")
        clean_parts.append(part)

    if not clean_parts:
        clean_parts = [fallback_name]

    base_resolved = base_dir.resolve()
    dest = base_dir.joinpath(*clean_parts).resolve()
    if dest == base_resolved or not dest.is_relative_to(base_resolved):
        raise ValueError(f"Unsafe upload path: resolves outside staging directory ({raw_rel!r})")
    return dest


class ServerConvertRequest(BaseModel):
    path: str
    recursive: bool = True
    force: bool = False
    dry_run: bool = False
    selected_sources: list[str] | None = None


class ManyfoldPrepareRequest(BaseModel):
    paths: list[str]
    use_ai: bool = True
    use_ai_images: bool | None = None  # None -> follow the AI_VISION_ENABLED deployment default


class ManyfoldUploadRequest(BaseModel):
    title: str
    existing_model_id: str = ""
    creator: str = ""
    collection: str = ""
    tags: list[str] = []
    license: str = ""
    source_url: str = ""
    description: str = ""
    sensitive: bool = False
    file_paths: list[str]


class AIConfigRequest(BaseModel):
    ollama_url: str | None = None
    openwebui_url: str | None = None
    api_key: str | None = None
    email: str | None = None
    password: str | None = None
    text_model: str | None = None
    vision_model: str | None = None


class AdminSessionRequest(BaseModel):
    token: str


class AppConfigRequest(BaseModel):
    manyfold_enabled: bool | None = None
    manyfold_url: str | None = None
    manyfold_public_url: str | None = None
    manyfold_client_id: str | None = None
    manyfold_client_secret: str | None = None
    manyfold_libraries_mount: str | None = None
    manyfold_db_path: str | None = None
    ollama_url: str | None = None
    openwebui_url: str | None = None
    openwebui_api_key: str | None = None
    clear_openwebui_api_key: bool = False
    email: str | None = None
    password: str | None = None
    ollama_text_model: str | None = None
    ollama_vision_model: str | None = None
    ai_vision_enabled: bool | None = None
    allowed_roots: str | None = None
    uploads_converted_dir: str | None = None
    workers: int | None = None
    upload_retention_hours: int | None = None


@app.post("/api/auth/session")
async def api_auth_session(req: AdminSessionRequest, request: Request) -> JSONResponse:
    """Validate CC2_ADMIN_TOKEN and issue an HttpOnly SameSite=Strict session cookie for browser UI."""
    expected = settings.effective_admin_token()
    if not expected:
        return JSONResponse({"authenticated": True, "auth_enabled": False})
    if not hmac.compare_digest((req.token or "").strip(), expected):
        raise HTTPException(status_code=401, detail="Invalid admin token")
    resp = JSONResponse({"authenticated": True, "auth_enabled": True})
    resp.set_cookie(
        key="cc2_admin_token",
        value=expected,
        httponly=True,
        samesite="strict",
        secure=(request.url.scheme == "https"),
    )
    return resp


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "cc2-converter",
        "version": "1.0.0",
        "auth_required": bool(settings.effective_admin_token()),
        "warning_codes_version": WARNING_CODES_VERSION,
        "capabilities": [
            "warning_codes",
            "warning_codes_catalog",
            "download_include_skipped",
            "report_direct_download",
            "upload_retention_ttl",
        ],
    }


@app.get("/api/warning-codes")
def api_warning_codes() -> dict[str, Any]:
    """Return the canonical catalog of machine-readable conversion warning codes and severities."""
    return {
        "version": WARNING_CODES_VERSION,
        "severities": WARNING_SEVERITIES,
        "codes": WARNING_CATALOG,
    }


@app.get("/", response_class=HTMLResponse)
async def index(request: Request) -> HTMLResponse:
    roots = await run_in_threadpool(_describe_roots)
    mf_configured = _is_manyfold_configured()
    mf_enabled = bool(settings.manyfold_enabled)
    mf_active = bool(mf_enabled and mf_configured)
    mf_reason = _manyfold_inactive_reason()
    return templates.TemplateResponse(
        request,
        "index.html",
        {
            "allowed_roots": roots,
            "manyfold_public_url": settings.effective_manyfold_public_url(),
            "manyfold_enabled": mf_enabled,
            "manyfold_configured": mf_configured,
            "manyfold_active": mf_active,
            "manyfold_inactive_reason": mf_reason,
            "ai_vision_enabled": settings.ai_vision_enabled,
            "auth_enabled": bool(settings.effective_admin_token()),
        },
    )


@app.get("/api/status")
async def api_status() -> dict[str, Any]:
    mf_stat = await _get_manyfold_status()
    ai_stat = await check_ai_server_status()
    roots = await run_in_threadpool(_describe_roots)
    return {
        "manyfold": mf_stat,
        "ai_server": ai_stat,
        "allowed_roots": roots,
        "workers": settings.workers,
    }


@app.get("/api/fs/list")
def api_fs_list(path: str = Query("")) -> dict[str, Any]:
    """Browse directories and 3MF/ZIP files within the allow-listed roots."""
    if not path:
        return {
            "current": "",
            "parent": "",
            "entries": [
                {"name": r.name or str(r), "path": str(r), "is_dir": True, "size": 0}
                for r in settings.allowed_roots
                if r.exists()
            ],
        }

    target = Path(path)
    if not settings.is_path_allowed(target):
        raise HTTPException(status_code=403, detail=f"Path is outside allow-listed roots: {path}")
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Path not found: {path}")

    parent_str = ""
    if settings.is_path_allowed(target.parent) and target.parent != target:
        parent_str = str(target.parent)

    entries: list[dict[str, Any]] = []
    if target.is_dir():
        for child in sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower())):
            if child.name.startswith("."):
                continue
            if child.is_dir():
                entries.append({"name": child.name, "path": str(child), "is_dir": True, "size": 0})
            elif child.suffix.lower() in PROCESSABLE_EXTS:
                entries.append(
                    {
                        "name": child.name,
                        "path": str(child),
                        "is_dir": False,
                        "size": child.stat().st_size,
                        "is_cc2": child.name.lower().endswith(" - cc2.3mf") or child.name.lower().endswith(" - cc2.zip"),
                    }
                )
    return {"current": str(target), "parent": parent_str, "entries": entries}


@app.post("/api/convert/scan")
def api_convert_scan(req: ServerConvertRequest) -> dict[str, Any]:
    target = Path(req.path)
    if not settings.is_path_allowed(target):
        raise HTTPException(status_code=403, detail=f"Path is outside allow-listed roots: {req.path}")
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Path does not exist: {req.path}")

    items = discover_targets(target, recursive=req.recursive, force=req.force)
    return {
        "target": str(target),
        "total": len(items),
        "to_convert": sum(1 for i in items if i["action"] == "convert"),
        "to_skip": sum(1 for i in items if i["action"] == "skip"),
        "items": items,
    }


@app.post("/api/convert/server")
def api_convert_server(req: ServerConvertRequest) -> dict[str, Any]:
    target = Path(req.path)
    if not settings.is_path_allowed(target):
        raise HTTPException(status_code=403, detail=f"Path is outside allow-listed roots: {req.path}")
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Path does not exist: {req.path}")

    if req.selected_sources:
        targets: list[Path] = []
        for s in req.selected_sources:
            sp = Path(s)
            if not settings.is_path_allowed(sp):
                raise HTTPException(status_code=403, detail=f"Selected path outside allow-list: {s}")
            if sp.exists():
                targets.append(sp)
    else:
        items = discover_targets(target, recursive=req.recursive, force=req.force)
        targets = [Path(i["source"]) for i in items]

    if req.dry_run:
        return {
            "dry_run": True,
            "target": str(target),
            "total_items": len(targets),
            "items": [str(t) for t in targets],
        }

    job_id = job_store.submit_batch(
        title=f"Server: {target.name}",
        source_type="server",
        targets=targets,
        force=req.force,
    )
    return {"job_id": job_id, "total_items": len(targets)}


_UPLOAD_ACTIVE_LOCK = threading.Lock()
_UPLOAD_ACTIVE_COUNT = 0


@app.middleware("http")
async def _upload_size_guard_middleware(request: Request, call_next):
    """Reject oversized upload requests at the ASGI boundary before multipart spooling."""
    if request.method == "POST" and request.url.path == "/api/convert/upload":
        cl_raw = request.headers.get("content-length")
        if cl_raw:
            try:
                cl = int(cl_raw)
                # Allow small multipart header overhead (+64 KiB) above max_upload_bytes
                if cl > settings.max_upload_bytes + 65536:
                    return JSONResponse(
                        status_code=413,
                        content={"detail": f"Upload exceeds maximum allowed size ({settings.max_upload_bytes} bytes)"},
                    )
            except ValueError:
                pass
    return await call_next(request)


@app.post("/api/convert/upload")
def api_convert_upload(
    files: list[UploadFile] = File(...),
    relative_paths: str = Form("[]"),
    force: bool = Form(True),
) -> dict[str, Any]:
    """
    Accepts single or multiple uploaded files / drag-and-dropped folder / ZIPs from the browser,
    stages them under `UPLOADS_CONVERTED_DIR/<YYYY-MM-DD>/<batch_id>/`,
    and runs conversion in-place so `<name> - CC2.3mf` and companion images/readmes are preserved for
    both browser download and Manyfold upload.
    """
    global _UPLOAD_ACTIVE_COUNT
    if len(files) > settings.max_upload_files:
        raise HTTPException(
            status_code=413,
            detail=f"Too many files in upload ({len(files)} > {settings.max_upload_files})",
        )

    with _UPLOAD_ACTIVE_LOCK:
        if _UPLOAD_ACTIVE_COUNT >= settings.max_concurrent_uploads:
            raise HTTPException(status_code=429, detail="Too many concurrent uploads; please retry shortly.")
        _UPLOAD_ACTIVE_COUNT += 1

    try:
        date_str = datetime.now().strftime("%Y-%m-%d")
        batch_id = f"{datetime.now().strftime('%H%M%S_%f')}_{uuid.uuid4().hex[:8]}"
        base_dir = settings.uploads_converted_dir / date_str / f"batch_{batch_id}"
        base_dir.mkdir(parents=True, exist_ok=True)

        try:
            rel_list = json.loads(relative_paths)
        except Exception:
            rel_list = []

        saved_targets: list[Path] = []
        total_bytes = 0
        try:
            for idx, uf in enumerate(files):
                rel = rel_list[idx] if idx < len(rel_list) and rel_list[idx] else (uf.filename or f"file_{idx}.3mf")
                try:
                    dest = sanitize_upload_relative_path(rel, base_dir, f"upload_{idx}.3mf")
                except ValueError as exc:
                    raise HTTPException(status_code=400, detail=str(exc)) from exc
                dest.parent.mkdir(parents=True, exist_ok=True)
                with open(dest, "wb") as out_f:
                    while True:
                        chunk = uf.file.read(65536)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > settings.max_upload_bytes:
                            raise HTTPException(
                                status_code=413,
                                detail=f"Upload exceeds maximum aggregate size ({settings.max_upload_bytes} bytes)",
                            )
                        out_f.write(chunk)
                if dest.suffix.lower() in PROCESSABLE_EXTS:
                    saved_targets.append(dest)
        except Exception:
            # A failed staging attempt must not leave an orphan batch folder that no job row references
            shutil.rmtree(base_dir, ignore_errors=True)
            try:
                if base_dir.parent != settings.uploads_converted_dir and not any(base_dir.parent.iterdir()):
                    base_dir.parent.rmdir()
            except Exception:
                pass
            raise

        if not saved_targets:
            shutil.rmtree(base_dir, ignore_errors=True)
            try:
                if base_dir.parent != settings.uploads_converted_dir and not any(base_dir.parent.iterdir()):
                    base_dir.parent.rmdir()
            except Exception:
                pass
            raise HTTPException(status_code=400, detail="No .3mf, .stl, .obj, .zip, .rar, or .7z files found in upload.")

        title_label = saved_targets[0].name if len(saved_targets) == 1 else f"Upload ({len(saved_targets)} files)"
        job_id = job_store.submit_batch(
            title=title_label,
            source_type="upload",
            targets=saved_targets,
            force=force,
        )
        job_store.prune_expired_uploads()
        return {"job_id": job_id, "batch_dir": str(base_dir), "total_items": len(saved_targets)}
    finally:
        with _UPLOAD_ACTIVE_LOCK:
            _UPLOAD_ACTIVE_COUNT = max(0, _UPLOAD_ACTIVE_COUNT - 1)


@app.get("/api/jobs")
def api_list_jobs() -> dict[str, Any]:
    job_store.prune_expired_uploads()
    return {"jobs": job_store.list_jobs(limit=30)}


@app.get("/api/jobs/{job_id}")
def api_get_job(job_id: str) -> dict[str, Any]:
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


@app.delete("/api/jobs/{job_id}")
def api_delete_job(job_id: str) -> dict[str, Any]:
    res = job_store.delete_job(job_id)
    if not res.get("deleted"):
        raise HTTPException(status_code=400, detail=res.get("reason", "Could not delete job"))
    return res


@app.delete("/api/jobs")
def api_clear_jobs() -> dict[str, Any]:
    return job_store.clear_completed_jobs()


_PREVIEW_3D_EXTS = {".stl", ".obj", ".3mf"}
_PREVIEW_TEXT_EXTS = {".txt", ".md", ".json", ".nfo"}
_PREVIEW_MAX_BYTES = 200 * 1024 * 1024


def _describe_roots() -> list[dict[str, Any]]:
    """Describe each allow-listed root. Calls `exists()`, so run it off the event loop."""
    return [{"path": str(r), "name": r.name or str(r), "exists": r.exists()} for r in settings.allowed_roots]


def _is_path_permitted(target: Path) -> bool:
    """True if `target` lies inside an allow-listed root or inside the staged browser-upload directory."""
    if settings.is_path_allowed(target):
        return True
    try:
        resolved = target.resolve()
        uploads_root = settings.uploads_converted_dir.resolve()
    except Exception:
        return False
    return resolved == uploads_root or uploads_root in resolved.parents


def _resolve_allowed_file(raw_path: str) -> Path:
    """Resolve a file path and ensure it lies within allow-listed roots or staged uploads."""
    clean_p = raw_path.split("::")[0]
    p = Path(clean_p)
    if not _is_path_permitted(p):
        raise HTTPException(status_code=403, detail="Access denied to path")
    if not p.exists() or not p.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    return p


def _classify_preview_kind(ext: str) -> str:
    low = ext.lower()
    if low in _PREVIEW_3D_EXTS:
        return "3d"
    if low in IMAGE_EXTS:
        return "image"
    if low in _PREVIEW_TEXT_EXTS:
        return "text"
    return "other"


def _read_zip_member_bytes(zip_path: Path, member: str) -> bytes:
    """Safely read a member from a .zip file with zip-slip and size guards."""
    clean = member.replace("\\", "/").lstrip("/")
    if not clean or ".." in Path(clean).parts:
        raise HTTPException(status_code=400, detail="Invalid archive member path")
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            info = next(
                (i for i in zf.infolist() if not i.is_dir() and i.filename.replace("\\", "/").lstrip("/") == clean),
                None,
            )
            if info is None:
                raise HTTPException(status_code=404, detail="Archive member not found")
            if info.file_size > _PREVIEW_MAX_BYTES:
                raise HTTPException(status_code=413, detail="Archive member too large to preview")
            return zf.read(info.filename)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to read archive member: {exc}") from exc


@app.get("/api/download")
def api_download_file(path: str = Query(...)):
    """Download a single converted `- CC2.3mf` or `- CC2.zip` file."""
    p = _resolve_allowed_file(path)
    return FileResponse(p, filename=p.name, media_type="application/octet-stream")


@app.get("/api/preview/entries")
def api_preview_entries(path: str = Query(...)) -> dict[str, Any]:
    """List previewable entries for a loose file or inside a .zip archive."""
    p = _resolve_allowed_file(path)
    if p.suffix.lower() != ".zip":
        ext = p.suffix.lower()
        return {
            "path": str(p),
            "is_archive": False,
            "entries": [
                {
                    "path": str(p),
                    "member": "",
                    "name": p.name,
                    "ext": ext,
                    "size": p.stat().st_size,
                    "kind": _classify_preview_kind(ext),
                }
            ],
        }

    entries: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(p, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                norm = info.filename.replace("\\", "/").lstrip("/")
                if not norm or norm.startswith("__MACOSX/") or ".." in Path(norm).parts:
                    continue
                ext = Path(norm).suffix.lower()
                entries.append(
                    {
                        "path": str(p),
                        "member": norm,
                        "name": norm,
                        "ext": ext,
                        "size": info.file_size,
                        "kind": _classify_preview_kind(ext),
                    }
                )
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Failed to list archive: {exc}") from exc

    entries.sort(key=lambda e: ({"3d": 0, "image": 1, "text": 2}.get(e["kind"], 3), e["name"].lower()))
    return {"path": str(p), "is_archive": True, "entries": entries}


@app.get("/api/preview/file")
def api_preview_file(path: str = Query(...), member: str = Query("")):
    """Stream a loose file or a member inside a .zip archive for browser preview."""
    p = _resolve_allowed_file(path)
    mime_map = {
        ".stl": "model/stl",
        ".obj": "text/plain; charset=utf-8",
        ".3mf": "model/3mf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".gif": "image/gif",
        ".txt": "text/plain; charset=utf-8",
        ".md": "text/plain; charset=utf-8",
        ".json": "application/json; charset=utf-8",
        ".nfo": "text/plain; charset=utf-8",
    }
    if member:
        if p.suffix.lower() != ".zip":
            raise HTTPException(status_code=400, detail="Archive member requested for non-zip file")
        data = _read_zip_member_bytes(p, member)
        ext = Path(member).suffix.lower()
        if ext in (".txt", ".md", ".nfo"):
            return Response(content=_clean_readme_text(_decode_text_smart(data)), media_type="text/plain; charset=utf-8")
        return Response(content=data, media_type=mime_map.get(ext, "application/octet-stream"))

    if p.stat().st_size > _PREVIEW_MAX_BYTES:
        raise HTTPException(status_code=413, detail="File too large to preview")
    ext = p.suffix.lower()
    if ext in (".txt", ".md", ".nfo"):
        return Response(content=_clean_readme_text(_decode_text_smart(p.read_bytes())), media_type="text/plain; charset=utf-8")
    return FileResponse(p, media_type=mime_map.get(ext, "application/octet-stream"))


@app.get("/api/preview/thumbnail")
def api_preview_thumbnail(path: str = Query(...), member: str = Query("")):
    """Extract Metadata/plate_1.png or thumbnail.png from a .3mf (loose or inside a .zip)."""
    p = _resolve_allowed_file(path)
    try:
        # Loose files are opened in place; only a member inside a .zip has to be materialised first
        zf_ctx = zipfile.ZipFile(io.BytesIO(_read_zip_member_bytes(p, member)), "r") if member else zipfile.ZipFile(p, "r")
        with zf_ctx as zf:
            for tn in ("Metadata/plate_1.png", "Metadata/thumbnail.png", "Metadata/plate_1_small.png"):
                if tn in zf.namelist():
                    return Response(content=zf.read(tn), media_type="image/png")
    except Exception:
        pass
    raise HTTPException(status_code=404, detail="No embedded thumbnail found in 3MF")


def _unlink_quietly(path: str) -> None:
    try:
        Path(path).unlink(missing_ok=True)
    except Exception:
        pass


def _unique_arcname(out_p: Path, common_root: Path | None, used_names: set[str]) -> str:
    """Compute a collision-free, path-safe archive member name."""
    candidate = out_p.name
    if common_root is not None:
        try:
            rel = out_p.relative_to(common_root).as_posix()
            if rel and not rel.startswith(".."):
                candidate = rel
        except ValueError:
            pass
    if candidate not in used_names:
        used_names.add(candidate)
        return candidate
    stem = Path(candidate).stem
    suffix = Path(candidate).suffix
    parent = Path(candidate).parent.as_posix()
    idx = 2
    while True:
        alt = f"{stem}_{idx}{suffix}"
        if parent and parent != ".":
            alt = f"{parent}/{alt}"
        if alt not in used_names:
            used_names.add(alt)
            return alt
        idx += 1


def _build_job_zip(job: dict[str, Any], job_id: str, include_skipped: bool = False) -> Path:
    """Write a job's converted (and optionally skipped) outputs to a temp ZIP file instead of holding the whole bundle in RAM."""
    allowed_statuses = ("converted", "skipped") if include_skipped else ("converted",)
    converted_paths: list[Path] = []
    seen_files: set[str] = set()
    for rep in job.get("reports", []):
        if rep.get("status") not in allowed_statuses:
            continue
        out_str = (rep.get("output_file") or "").split("::")[0]
        if not out_str or out_str in seen_files:
            continue
        out_p = Path(out_str)
        if out_p.exists() and out_p.is_file():
            seen_files.add(out_str)
            converted_paths.append(out_p)

    if not converted_paths:
        detail = (
            "No converted or skipped outputs available for download"
            if include_skipped
            else "No converted outputs available for download"
        )
        raise HTTPException(status_code=404, detail=detail)

    common_root: Path | None = None
    if len(converted_paths) > 1:
        try:
            common_root = Path(os.path.commonpath([str(p.parent) for p in converted_paths]))
        except ValueError:
            common_root = None

    fd, tmp_name = tempfile.mkstemp(prefix=f"cc2_{job_id}_", suffix=".zip")
    tmp_path = Path(tmp_name)
    os.close(fd)
    try:
        used_names: set[str] = set()
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for out_p in converted_paths:
                arcname = _unique_arcname(out_p, common_root, used_names)
                zf.write(out_p, arcname)
    except Exception:
        _unlink_quietly(str(tmp_path))
        raise
    return tmp_path


@app.get("/api/jobs/{job_id}/download-all")
def api_download_job_zip(job_id: str, include_skipped: bool = Query(False)):
    """Bundle converted (and optionally skipped) outputs of a job into a single downloadable ZIP."""
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") == "running":
        raise HTTPException(status_code=409, detail="Job is still running; wait for completion before downloading")

    tmp_path = _build_job_zip(job, job_id, include_skipped=include_skipped)
    return FileResponse(
        tmp_path,
        media_type="application/zip",
        filename=f"cc2_converted_{job_id}.zip",
        background=BackgroundTask(_unlink_quietly, str(tmp_path)),
    )


@app.get("/api/jobs/{job_id}/reports/{report_index}/download")
def api_download_job_report(job_id: str, report_index: int, extract_member: bool = Query(False)):
    """Directly download the output file of a specific report entry (`converted` or `skipped`)."""
    job = job_store.get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.get("status") == "running":
        raise HTTPException(status_code=409, detail="Job is still running; wait for completion before downloading")

    reports = job.get("reports", [])
    if report_index < 0 or report_index >= len(reports):
        raise HTTPException(status_code=404, detail="Report index out of range")

    rep = reports[report_index]
    if rep.get("status") == "failed":
        raise HTTPException(status_code=409, detail="Report failed conversion; no output file available")

    raw_out = (rep.get("output_file") or "").strip()
    if not raw_out:
        raise HTTPException(status_code=404, detail="No output file recorded for report")

    if extract_member and "::" in raw_out and " -> " not in raw_out:
        outer_str, member_rel = raw_out.split("::", 1)
        outer_p = Path(outer_str)
        if not outer_p.exists() or not outer_p.is_file():
            raise HTTPException(status_code=404, detail="Output archive not found")
        if outer_p.suffix.lower() != ".zip":
            raise HTTPException(status_code=400, detail="Archive member extraction is only supported for .zip outputs")
        data = _read_zip_member_bytes(outer_p, member_rel)
        member_name = Path(member_rel).name or "converted.3mf"
        safe_name = re.sub(r'[\r\n"\\]', "_", member_name)
        return Response(
            content=data,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
        )

    out_p = Path(raw_out.split("::")[0])
    if not out_p.exists() or not out_p.is_file():
        raise HTTPException(status_code=404, detail="Output file not found")
    return FileResponse(out_p, filename=out_p.name, media_type="application/octet-stream")


@app.get("/api/manyfold/options")
async def api_manyfold_options() -> dict[str, Any]:
    """Return existing Manyfold creators, collections, and tags for dropdowns in the UI."""
    reason = _manyfold_inactive_reason()
    if reason:
        return {"online": False, "error": reason, "creators": [], "collections": [], "tags": []}
    try:
        creators, collections, tags = await asyncio.gather(
            mf_client.list_creators(),
            mf_client.list_collections(),
            mf_client.list_tags(),
        )
        return {"online": True, "creators": creators, "collections": collections, "tags": tags}
    except Exception as exc:
        return {"online": False, "error": str(exc), "creators": [], "collections": [], "tags": []}


@app.get("/api/manyfold/tags")
async def api_manyfold_tags(q: str = Query("")) -> dict[str, Any]:
    """Live search endpoint for Manyfold tags."""
    if _manyfold_inactive_reason():
        return {"tags": []}
    tags = await mf_client.list_tags(query=q)
    return {"tags": tags}


@app.post("/api/ai/configure")
async def api_ai_configure(req: AIConfigRequest) -> dict[str, Any]:
    """Configure or authenticate AI Server (direct Ollama :11434 or OpenWebUI :8080)."""
    try:
        updates = {
            k: v
            for k, v in {
                "ollama_url": req.ollama_url,
                "openwebui_url": req.openwebui_url,
                "api_key": req.api_key,
                "text_model": req.text_model,
                "vision_model": req.vision_model,
            }.items()
            if v
        }
        if updates:
            await run_in_threadpool(save_ai_runtime_config, updates)
        if req.email and req.password:
            return await login_openwebui_and_save_token(req.email, req.password)
        return await check_ai_server_status()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/config")
async def api_get_config() -> dict[str, Any]:
    """Return current runtime configuration with secrets masked."""
    return {"config": settings.get_sanitized_config()}


_CONFIG_SAVE_ASYNC_LOCK: asyncio.Lock | None = None


def _get_config_save_lock() -> asyncio.Lock:
    global _CONFIG_SAVE_ASYNC_LOCK
    if _CONFIG_SAVE_ASYNC_LOCK is None:
        _CONFIG_SAVE_ASYNC_LOCK = asyncio.Lock()
    return _CONFIG_SAVE_ASYNC_LOCK


@app.post("/api/config")
async def api_save_config(req: AppConfigRequest) -> dict[str, Any]:
    """Atomically validate and persist Manyfold, AI Server, and Storage settings at runtime."""
    raw_updates = req.model_dump(
        exclude_none=True,
        exclude={"email", "password", "openwebui_api_key", "clear_openwebui_api_key"},
    )
    async with _get_config_save_lock():
        return await _save_config_transactional(req, raw_updates)


async def _save_config_transactional(req: AppConfigRequest, raw_updates: dict[str, Any]) -> dict[str, Any]:
    # Phase 1: Dry-run validation before any in-memory or disk mutation
    try:
        validated = settings.validate_updates(raw_updates)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    # Phase 2: Snapshot in-memory state and config files for rollback on error
    state_snap = settings.snapshot_state()
    old_workers = job_store._max_workers
    app_cfg_path = settings.runtime_config_path
    ai_cfg_path = settings.data_dir / "ai_config.json"
    app_cfg_bytes = app_cfg_path.read_bytes() if app_cfg_path.exists() else None
    ai_cfg_bytes = ai_cfg_path.read_bytes() if ai_cfg_path.exists() else None

    mf_creds_required = False
    prev_ow_origin = url_origin(settings.openwebui_url)
    try:
        if validated:
            _, mf_creds_required = await run_in_threadpool(settings.save_runtime_config, validated)

        ai_updates: dict[str, Any] = {}
        for dst_key, val in (
            ("ollama_url", validated.get("ollama_url")),
            ("openwebui_url", validated.get("openwebui_url")),
            ("text_model", validated.get("ollama_text_model")),
            ("vision_model", validated.get("ollama_vision_model")),
        ):
            if val is not None:
                ai_updates[dst_key] = val

        if req.clear_openwebui_api_key:
            ai_updates["api_key"] = ""
        elif req.openwebui_api_key is not None and req.openwebui_api_key.strip():
            ai_updates["api_key"] = req.openwebui_api_key.strip()

        if ai_updates:
            await run_in_threadpool(save_ai_runtime_config, ai_updates)

        if req.email and req.password:
            await login_openwebui_and_save_token(req.email, req.password)

        if "workers" in validated:
            job_store.reconfigure_workers(settings.workers)
    except Exception as exc:
        # Roll back in-memory settings, executor size, and persisted files
        settings.restore_state(state_snap)
        if app_cfg_bytes is None:
            app_cfg_path.unlink(missing_ok=True)
        else:
            app_cfg_path.write_bytes(app_cfg_bytes)
        if ai_cfg_bytes is None:
            ai_cfg_path.unlink(missing_ok=True)
        else:
            ai_cfg_path.write_bytes(ai_cfg_bytes)
        if job_store._max_workers != old_workers:
            job_store.reconfigure_workers(old_workers)
        mf_client.reload_from_settings()
        _invalidate_ai_status_cache()
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    mf_client.reload_from_settings()
    mf_stat = await _get_manyfold_status(creds_required=mf_creds_required)

    ow_changed_without_key = (
        "openwebui_url" in validated
        and url_origin(validated["openwebui_url"]) != prev_ow_origin
        and not (req.openwebui_api_key and req.openwebui_api_key.strip())
        and not (req.email and req.password)
    )
    if ow_changed_without_key:
        ai_stat: dict[str, Any] = {
            "online": False,
            "needs_auth": True,
            "url": settings.openwebui_url,
            "models": [],
            "error": "OpenWebUI URL changed; previous token was cleared. Enter a new key or sign in.",
        }
    else:
        ai_stat = await check_ai_server_status()

    roots = await run_in_threadpool(_describe_roots)
    return {
        "config": settings.get_sanitized_config(),
        "manyfold": mf_stat,
        "manyfold_credentials_required": mf_creds_required,
        "ai_server": ai_stat,
        "allowed_roots": roots,
    }


@app.post("/api/manyfold/test")
async def api_test_manyfold() -> dict[str, Any]:
    """Test Manyfold OAuth2 + API connectivity with the currently configured settings."""
    mf_client.reload_from_settings()
    return await mf_client.check_connection()


def _gather_preview_images(pkg: PackageMetadata) -> list[bytes]:
    """Collect up to 3 preview images for `pkg` (loose image files, else plate_1.png from the first .3MF)."""
    image_bytes_list: list[bytes] = []
    for f_entry in pkg.files:
        fp = Path(f_entry["path"])
        if fp.suffix.lower() in IMAGE_EXTS and fp.exists() and fp.stat().st_size < 4 * 1024 * 1024:
            ib = fp.read_bytes()
            image_bytes_list.append(ib)
            b64 = base64.b64encode(ib).decode("ascii")
            mime = "image/png" if fp.suffix.lower() == ".png" else "image/jpeg"
            pkg.preview_images.append(f"data:{mime};base64,{b64}")
            if len(pkg.preview_images) >= 3:
                break

    if not pkg.preview_images:
        # Extract plate_1.png from the first .3mf in the package
        for f_entry in pkg.files:
            fp = Path(f_entry["path"])
            if fp.suffix.lower() == ".3mf" and fp.exists():
                try:
                    with zipfile.ZipFile(fp, "r") as zf:
                        for tn in ("Metadata/plate_1.png", "Metadata/thumbnail.png"):
                            if tn in zf.namelist():
                                ib = zf.read(tn)
                                image_bytes_list.append(ib)
                                b64 = base64.b64encode(ib).decode("ascii")
                                pkg.preview_images.append(f"data:image/png;base64,{b64}")
                                break
                except Exception:
                    pass
            if pkg.preview_images:
                break
    return image_bytes_list


def _group_prepare_targets(paths: list[str]) -> dict[str, Path]:
    """Group requested paths by package container, enforcing the allow-list. Runs in a threadpool."""
    grouped_targets: dict[str, Path] = {}
    for raw_p in paths:
        clean_p = raw_p.split("::")[0]
        p = Path(clean_p)
        if not _is_path_permitted(p):
            raise HTTPException(status_code=403, detail=f"Path is outside allow-listed roots: {clean_p}")
        if not p.exists():
            # Fallback if a skipped report passed a non-existent '- CC2.zip' or '- CC2.3mf' output path
            alt_name = re.sub(r" - CC2(\.(?:zip|3mf))$", r"\1", p.name, flags=re.IGNORECASE)
            alt_p = p.with_name(alt_name)
            if alt_p.exists():
                p = alt_p
            else:
                continue
        if p.suffix.lower() in ARCHIVE_EXTS:
            # Use the base archive path (strip ' - CC2.zip' to group source + converted zip together)
            stem = p.stem[:-6] if p.stem.lower().endswith(" - cc2") else p.stem
            # Prefer .zip if available (never send raw .rar/.7z to Manyfold)
            zip_cand = p.with_name(f"{stem}.zip")
            cc2_cand = p.with_name(f"{stem} - CC2.zip")
            if zip_cand.exists():
                key_p = zip_cand
            elif cc2_cand.exists():
                key_p = cc2_cand
            elif p.suffix.lower() == ".zip":
                key_p = p
            else:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Cannot prepare raw {p.suffix.lower()} archive '{p.name}' for Manyfold. "
                        "Convert or repackage it to .zip first."
                    ),
                )
            grouped_targets[str(key_p)] = key_p
        elif p.is_dir():
            grouped_targets[str(p)] = p
        else:
            grouped_targets[str(p.parent)] = p.parent
    return grouped_targets


@app.post("/api/manyfold/prepare")
async def api_manyfold_prepare(req: ManyfoldPrepareRequest) -> dict[str, Any]:
    """
    Group selected converted files into Manyfold model packages (1 package per folder, zip, or loose file),
    extract rule-based metadata (3MF metadata, datapackage.json, README/txt/pdf, path tags),
    and optionally enrich with the configured AI Server (OpenWebUI / Ollama) if online.
    """
    # Group paths by their package container (a .zip is its own group; files in the same folder share a group).
    # Grouping touches the filesystem for every path, so it runs in a threadpool.
    grouped_targets = await run_in_threadpool(_group_prepare_targets, req.paths)
    inactive_reason = _manyfold_inactive_reason()
    if inactive_reason:
        raise HTTPException(status_code=400, detail=inactive_reason)

    packages: list[dict[str, Any]] = []
    ai_status_note = ""

    collections_list = []
    creators_list = []
    tags_list = []
    try:
        collections_list, creators_list, tags_list = await asyncio.gather(
            mf_client.list_collections(),
            mf_client.list_creators(),
            mf_client.list_tags(),
        )
    except Exception:
        pass

    avail_col_names = [c["name"] for c in collections_list if c.get("name")]
    avail_tag_names = [t["name"] for t in tags_list if t.get("name")]

    # Probe the AI server once for the whole batch instead of once per package
    ai_status = await check_ai_server_status() if req.use_ai else None
    use_images = req.use_ai_images if req.use_ai_images is not None else settings.ai_vision_enabled

    for idx, (_, target_p) in enumerate(grouped_targets.items(), start=1):
        # Metadata extraction and image reads touch the disk (and whole archives), so keep them off the event loop
        pkg = await run_in_threadpool(extract_package_metadata, target_p, group_id=f"pkg_{idx}")
        image_bytes_list = await run_in_threadpool(_gather_preview_images, pkg)

        if req.use_ai:
            ai_res = await enrich_metadata_with_ai(
                pkg,
                image_bytes_list,
                available_collections=avail_col_names,
                available_tags=avail_tag_names,
                status=ai_status,
                use_images=bool(req.use_ai and use_images),
            )
            if ai_res.get("reason"):
                ai_status_note = ai_res["reason"]

        packages.append(pkg.to_dict())

    return {
        "packages": packages,
        "ai_note": ai_status_note,
        "collections": collections_list,
        "creators": creators_list,
        "tags": tags_list,
    }


def _resolve_upload_file_paths(raw_paths: list[str]) -> list[Path]:
    """Validate/uploadable existing files for a Manyfold upload, enforcing the allow-list. Runs in a threadpool."""
    fps: list[Path] = []
    for raw_p in raw_paths:
        fp = Path(raw_p)
        if not _is_path_permitted(fp):
            raise HTTPException(status_code=403, detail=f"Path is outside allow-listed roots: {raw_p}")
        if fp.suffix.lower() in (".rar", ".7z"):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Cannot upload raw {fp.suffix.lower()} archive '{fp.name}' to Manyfold. "
                    "Convert or repackage it to .zip first."
                ),
            )
        if fp.exists() and fp.is_file():
            fps.append(fp)
    return fps


@app.post("/api/manyfold/upload")
async def api_manyfold_upload(req: ManyfoldUploadRequest) -> dict[str, Any]:
    if not req.title.strip():
        raise HTTPException(status_code=400, detail="Model Title is required")
    fps = await run_in_threadpool(_resolve_upload_file_paths, req.file_paths)
    inactive_reason = _manyfold_inactive_reason()
    if inactive_reason:
        raise HTTPException(status_code=400, detail=inactive_reason)
    if not fps and not req.existing_model_id:
        raise HTTPException(status_code=400, detail="No valid files selected for upload")

    try:
        res = await mf_client.sync_package_to_manyfold(
            title=req.title.strip(),
            file_paths=fps,
            existing_model_id=req.existing_model_id.strip(),
            creator_name=req.creator.strip(),
            collection_name=req.collection.strip(),
            tags=[t.strip() for t in req.tags if t.strip()],
            license_spdx=req.license.strip(),
            source_url=req.source_url.strip(),
            description=req.description.strip(),
            sensitive=req.sensitive,
        )
        # Remove uploaded files & job entry from the App (never touches /models or /libraries)
        cleanup = await run_in_threadpool(job_store.remove_uploaded_files, [str(fp) for fp in fps])
        res["app_cleanup"] = cleanup
        return res
    except ManyfoldPartialUploadError as exc:
        status_code = 502 if exc.upstream_status >= 500 else 400
        return JSONResponse(
            status_code=status_code,
            content={
                "detail": {
                    "message": str(exc),
                    "model_id": exc.model_id,
                    "completed_steps": exc.completed_steps,
                    "upstream_status": exc.upstream_status,
                }
            },
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Manyfold upload failed: {exc}") from exc
