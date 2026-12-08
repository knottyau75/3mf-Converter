"""Manyfold OAuth 2.0 Client Credentials + Tus 1.0.0 Resumable Upload + REST API v0 Client."""

import asyncio
import base64
import json
import logging
import mimetypes
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any
import unicodedata
import httpx

from cc2conv.config import settings, url_origin

logger = logging.getLogger(__name__)
ACCEPT_V0 = "application/vnd.manyfold.v0+json"


def _slugify_manyfold(name: str) -> str:
    """Compute a Rails/Manyfold-compatible ASCII slug for creator/collection lookup."""
    ascii_str = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", "-", ascii_str.lower()).strip("-")


class ManyfoldPartialUploadError(RuntimeError):
    """Raised when Manyfold model creation succeeded but a follow-up step failed."""

    def __init__(
        self,
        message: str,
        *,
        model_id: str,
        completed_steps: list[str],
        upstream_status: int = 502,
    ) -> None:
        super().__init__(message)
        self.model_id = model_id
        self.completed_steps = completed_steps
        self.upstream_status = upstream_status


class ManyfoldClient:
    def __init__(
        self,
        base_url: str | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
    ):
        self.base_url = (base_url or settings.manyfold_url).rstrip("/")
        self.client_id = client_id if client_id is not None else settings.manyfold_client_id
        self.client_secret = (
            client_secret if client_secret is not None else settings.effective_manyfold_secret()
        )
        self.secret_origin = (
            url_origin(self.base_url) if client_secret else settings.manyfold_secret_origin
        )
        self._token: str = ""
        self._token_expiry: float = 0.0
        self._token_origin: str = url_origin(self.base_url)
        self._token_generation: int = 0
        self._config_generation: int = 0
        # asyncio locks are bound to the loop that first awaits them, and this client can be used from
        # more than one loop over its lifetime (e.g. TestClient), so keep one lock per running loop.
        self._token_locks: dict[int, asyncio.Lock] = {}
        self._named_cache: dict[str, tuple[float, list[dict[str, str]]]] = {}

    def reload_from_settings(self) -> None:
        """Refresh URL/OAuth credentials from `settings` and clear cached tokens/lists if changed."""
        new_url = settings.manyfold_url.rstrip("/")
        new_id = settings.manyfold_client_id
        new_sec = settings.effective_manyfold_secret()
        new_origin = settings.manyfold_secret_origin
        if (new_url, new_id, new_sec, new_origin) != (
            self.base_url,
            self.client_id,
            self.client_secret,
            self.secret_origin,
        ):
            self.base_url = new_url
            self.client_id = new_id
            self.client_secret = new_sec
            self.secret_origin = new_origin
            self._config_generation += 1
            self._token = ""
            self._token_expiry = 0.0
            self._token_origin = ""
            self._token_generation = -1
            self._named_cache.clear()

    def _token_lock(self) -> asyncio.Lock:
        loop = asyncio.get_running_loop()
        return self._token_locks.setdefault(id(loop), asyncio.Lock())

    def _has_valid_cached_token(self) -> bool:
        return (
            bool(self._token)
            and time.time() < self._token_expiry - 60
            and self._token_generation == self._config_generation
            and self._token_origin == url_origin(self.base_url)
        )

    async def get_token(self) -> str:
        if self._has_valid_cached_token():
            return self._token
        if not self.client_id or not self.client_secret:
            raise RuntimeError("Manyfold OAuth client_id / client_secret are not configured.")
        if self.secret_origin and url_origin(self.secret_origin) != url_origin(self.base_url):
            raise RuntimeError("Manyfold OAuth credentials must be re-entered for this Manyfold URL.")
        async with self._token_lock():
            # Re-check inside the lock: a concurrent caller may have refreshed the token while we waited
            if self._has_valid_cached_token():
                return self._token
            req_url = self.base_url
            req_origin = url_origin(req_url)
            req_gen = self._config_generation
            req_cid = self.client_id
            req_csec = self.client_secret
            if not req_cid or not req_csec:
                raise RuntimeError("Manyfold OAuth client_id / client_secret are not configured.")
            if self.secret_origin and url_origin(self.secret_origin) != req_origin:
                raise RuntimeError("Manyfold OAuth credentials must be re-entered for this Manyfold URL.")
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                resp = await client.post(
                    f"{req_url}/oauth/token",
                    data={
                        "grant_type": "client_credentials",
                        "client_id": req_cid,
                        "client_secret": req_csec,
                        "scope": os.environ.get("MANYFOLD_OAUTH_SCOPES", "public read write upload"),
                    },
                )
                resp.raise_for_status()
                data = resp.json()
                if self._config_generation != req_gen or url_origin(self.base_url) != req_origin:
                    raise RuntimeError("Manyfold configuration changed while refreshing OAuth token.")
                self._token = data["access_token"]
                self._token_expiry = time.time() + float(data.get("expires_in", 3600))
                self._token_origin = req_origin
                self._token_generation = req_gen
                return self._token

    async def check_connection(self) -> dict[str, Any]:
        try:
            tok = await self.get_token()
            async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
                resp = await client.get(
                    f"{self.base_url}/models",
                    headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                )
                resp.raise_for_status()
                body = resp.json()
                raw_total = body.get("totalItems", 0)
                try:
                    total_models = max(0, int(raw_total))
                except (TypeError, ValueError):
                    total_models = 0
                return {
                    "online": True,
                    "url": self.base_url,
                    "total_models": total_models,
                }
        except Exception as exc:
            return {"online": False, "url": self.base_url, "error": str(exc)}

    async def _list_named_resources(self, resource: str) -> list[dict[str, str]]:
        """List creators/collections of any size, briefly cached.

        Pagination does not assume a page size: it stops on an empty page, when the advertised
        total has been collected, or when a page contributes no new ids (a server ignoring `page`).
        A per-item detail request is only made when the list entry itself carries no name.
        """
        cached = self._named_cache.get(resource)
        if cached and cached[0] > time.time():
            return [dict(item) for item in cached[1]]

        tok = await self.get_token()
        items_by_id: dict[str, dict[str, str]] = {}
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            page = 1
            while page <= 100:
                resp = await client.get(
                    f"{self.base_url}/{resource}",
                    params={"page": page},
                    headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                )
                if resp.status_code != 200:
                    break
                body = resp.json()
                members = body.get("member", []) if isinstance(body, dict) else []
                if not members:
                    break
                total_items: int | None = None
                if isinstance(body, dict):
                    raw_total = body.get("totalItems", body.get("total"))
                    try:
                        total_items = int(raw_total) if raw_total is not None else None
                    except (TypeError, ValueError):
                        total_items = None

                new_on_page = 0
                for item in members:
                    if not isinstance(item, dict):
                        continue
                    item_id = str(item.get("@id", "") or "")
                    if not item_id or item_id in items_by_id:
                        continue
                    items_by_id[item_id] = {"id": item_id, "name": str(item.get("name") or "")}
                    new_on_page += 1
                if new_on_page == 0:
                    break
                if total_items is not None and len(items_by_id) >= total_items:
                    break
                page += 1

            missing_names = [entry for entry in items_by_id.values() if not entry["name"]]
            if missing_names:
                semaphore = asyncio.Semaphore(8)

                async def _fetch_name(entry: dict[str, str]) -> None:
                    async with semaphore:
                        try:
                            d_resp = await client.get(
                                f"{self.base_url}/{entry['id'].lstrip('/')}",
                                headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                            )
                        except Exception:
                            return
                        if d_resp.status_code == 200:
                            d_item = d_resp.json()
                            if isinstance(d_item, dict):
                                entry["id"] = str(d_item.get("@id", entry["id"]))
                                entry["name"] = str(d_item.get("name", "") or "")

                await asyncio.gather(*(_fetch_name(entry) for entry in missing_names))

        result = sorted(items_by_id.values(), key=lambda x: x["name"].lower())
        self._named_cache[resource] = (time.time() + 60.0, [dict(item) for item in result])
        return [dict(item) for item in result]

    async def list_creators(self) -> list[dict[str, str]]:
        return await self._list_named_resources("creators")

    async def _find_or_create_named_resource(
        self,
        resource: str,
        name: str,
        existing: list[dict[str, str]],
    ) -> str:
        """Find an existing creator/collection by name or slug, or create it (with slug-collision fallback)."""
        name = (name or "").strip()
        if not name:
            return ""
        slug = _slugify_manyfold(name)
        for item in existing:
            item_slug = item["id"].rstrip("/").split("/")[-1].lower()
            if item["name"].lower() == name.lower() or (slug and item_slug == slug):
                return item["id"]

        tok = await self.get_token()
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
            if slug:
                chk = await client.get(
                    f"{self.base_url}/{resource}/{slug}",
                    headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                )
                if chk.status_code == 200:
                    self._named_cache.pop(resource, None)
                    return chk.json().get("@id", f"/{resource}/{slug}")

            resp = await client.post(
                f"{self.base_url}/{resource}",
                headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0, "Content-Type": ACCEPT_V0},
                json={"name": name},
            )
            if resp.status_code in (422, 500) and slug:
                chk2 = await client.get(
                    f"{self.base_url}/{resource}/{slug}",
                    headers={"Authorization": f"Bearer {tok}", "Accept": ACCEPT_V0},
                )
                if chk2.status_code == 200:
                    self._named_cache.pop(resource, None)
                    return chk2.json().get("@id", f"/{resource}/{slug}")
            resp.raise_for_status()
            self._named_cache.pop(resource, None)
            return resp.json().get("@id", "")

    async def find_or_create_creator(self, name: str) -> str:
        """Returns the `@id` URL (or path) of the creator matching `name`, creating one if needed."""
        name = (name or "").strip()
        if not name:
            return ""
        existing = await self.list_creators()
        return await self._find_or_create_named_resource("creators", name, existing)

    async def list_collections(self) -> list[dict[str, str]]:
        return await self._list_named_resources("collections")

    async def find_or_create_collection(self, name: str) -> str:
        """Returns the `@id` URL of the collection matching `name`, creating one if needed."""
        name = (name or "").strip()
        if not name:
            return ""
        existing = await self.list_collections()
        return await self._find_or_create_named_resource("collections", name, existing)

    async def list_tags(self, query: str = "") -> list[dict[str, Any]]:
        """Return live Manyfold tags. The SQLite read / library scan blocks, so it runs in a worker thread."""
        return await asyncio.to_thread(self._list_tags_blocking, query)

    def _list_tags_blocking(self, query: str = "") -> list[dict[str, Any]]:
        """
        Return live tags from Manyfold (`manyfold.sqlite3` read-only mount, with fallback to
        scanning `/libraries/**/datapackage.json`), sorted by usage count then name.
        """
        tags: list[dict[str, Any]] = []
        db_path = settings.manyfold_db_path
        if db_path.exists():
            try:
                uri = f"{db_path.resolve().as_uri()}?mode=ro"
                conn = sqlite3.connect(uri, uri=True, timeout=2.0)
                try:
                    if query.strip():
                        q_like = f"%{query.strip()}%"
                        rows = conn.execute(
                            "SELECT name, taggings_count FROM tags WHERE name LIKE ? ORDER BY taggings_count DESC, LOWER(name) ASC LIMIT 100",
                            (q_like,),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT name, taggings_count FROM tags ORDER BY taggings_count DESC, LOWER(name) ASC"
                        ).fetchall()
                    tags = [{"name": r[0], "count": int(r[1] or 0)} for r in rows if r[0]]
                    return tags
                finally:
                    conn.close()
            except Exception as exc:
                logger.warning(
                    "Manyfold SQLite tag lookup failed for %s (%s); falling back to datapackage.json scan",
                    db_path,
                    exc,
                )

        # Fallback: scan datapackage.json files under /libraries
        lib_dir = settings.manyfold_libraries_mount
        if lib_dir.exists():
            counts: dict[str, int] = {}
            for dp in lib_dir.rglob("datapackage.json"):
                try:
                    data = json.loads(dp.read_text(encoding="utf-8", errors="ignore"))
                    for kw in data.get("keywords", []):
                        k = str(kw).strip()
                        if k:
                            counts[k] = counts.get(k, 0) + 1
                except Exception:
                    continue
            q_low = query.strip().lower()
            for k, cnt in sorted(counts.items(), key=lambda x: (-x[1], x[0].lower())):
                if not q_low or q_low in k.lower():
                    tags.append({"name": k, "count": cnt})
        return tags

    def invalidate_token(self) -> None:
        self._token = ""
        self._token_expiry = 0.0
        self._token_origin = ""
        self._token_generation = -1

    async def _request_with_auth_retry(
        self,
        client: httpx.AsyncClient,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        **kwargs: Any,
    ) -> httpx.Response:
        tok = await self.get_token()
        req_headers = dict(headers or {})
        req_headers["Authorization"] = f"Bearer {tok}"
        resp = await getattr(client, method)(url, headers=req_headers, **kwargs)
        if resp.status_code == 401:
            self.invalidate_token()
            tok = await self.get_token()
            req_headers["Authorization"] = f"Bearer {tok}"
            resp = await getattr(client, method)(url, headers=req_headers, **kwargs)
        return resp

    async def tus_upload_file(self, file_path: Path | str, filename: str | None = None) -> dict[str, Any]:
        """
        Upload a binary file to Manyfold's `/upload` endpoint via Tus 1.0.0 protocol.
        Returns `{"id": upload_id, "name": filename, "type": mime_type, "size": size}` ready for
        `POST /models` or `POST /models/{id}/model_files`.
        """
        p = Path(file_path)
        fname = filename or p.name
        size = p.stat().st_size
        mime_type = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        if fname.lower().endswith(".3mf"):
            mime_type = "model/3mf"
        elif fname.lower().endswith(".stl"):
            mime_type = "model/stl"

        b64_name = base64.b64encode(fname.encode("utf-8")).decode("ascii")
        b64_type = base64.b64encode(mime_type.encode("utf-8")).decode("ascii")
        tus_meta = f"filename {b64_name},filetype {b64_type}"

        async with httpx.AsyncClient(timeout=120.0, follow_redirects=False) as client:
            # 1. Create Tus upload resource
            create_resp = await self._request_with_auth_retry(
                client,
                "post",
                f"{self.base_url}/upload",
                headers={
                    "Tus-Resumable": "1.0.0",
                    "Upload-Length": str(size),
                    "Upload-Metadata": tus_meta,
                },
            )
            create_resp.raise_for_status()
            loc = create_resp.headers.get("Location") or create_resp.headers.get("location") or ""
            if not loc:
                raise RuntimeError("Manyfold Tus POST /upload did not return a Location header")
            upload_url = loc if loc.startswith("http") else f"{self.base_url}/{loc.lstrip('/')}"
            # Fix host if Manyfold returned localhost:3214
            if "/upload/" in upload_url:
                upload_id = upload_url.rstrip("/").split("/upload/")[-1]
                upload_url = f"{self.base_url}/upload/{upload_id}"
            else:
                upload_id = upload_url.rstrip("/").split("/")[-1]

            # 2. Stream bytes in chunks via PATCH, reading off the event loop
            chunk_size = 4 * 1024 * 1024
            offset = 0
            with open(p, "rb") as f:
                while offset < size:
                    chunk = await asyncio.to_thread(f.read, chunk_size)
                    if not chunk:
                        break
                    patch_resp = await self._request_with_auth_retry(
                        client,
                        "patch",
                        upload_url,
                        headers={
                            "Tus-Resumable": "1.0.0",
                            "Upload-Offset": str(offset),
                            "Content-Type": "application/offset+octet-stream",
                        },
                        content=chunk,
                    )
                    patch_resp.raise_for_status()
                    offset += len(chunk)
                    reported_offset = patch_resp.headers.get("Upload-Offset") or patch_resp.headers.get("upload-offset")
                    if reported_offset is not None:
                        try:
                            reported = int(reported_offset)
                        except (TypeError, ValueError):
                            reported = offset
                        if reported != offset:
                            raise RuntimeError(
                                f"Manyfold Tus upload offset mismatch: server at {reported}, expected {offset}"
                            )

        return {"id": upload_id, "name": fname, "type": mime_type, "size": size}

    async def sync_package_to_manyfold(
        self,
        title: str,
        file_paths: list[Path],
        existing_model_id: str = "",
        creator_name: str = "",
        collection_name: str = "",
        tags: list[str] | None = None,
        license_spdx: str = "",
        source_url: str = "",
        description: str = "",
        sensitive: bool = False,
    ) -> dict[str, Any]:
        """
        Either adds files to an existing Manyfold model (`existing_model_id`) or creates a brand-new
        Manyfold model and PATCHes full metadata (creator, collection, tags, license, links, description, sensitive).
        """
        tok = await self.get_token()
        creator_uri, collection_uri = await asyncio.gather(
            self.find_or_create_creator(creator_name) if creator_name else asyncio.sleep(0, result=""),
            self.find_or_create_collection(collection_name) if collection_name else asyncio.sleep(0, result=""),
        )

        uploaded_files = []
        for fp in file_paths:
            if fp.exists() and fp.is_file():
                u_item = await self.tus_upload_file(fp)
                uploaded_files.append(u_item)

        if not uploaded_files and not existing_model_id:
            raise ValueError("No valid files selected for upload to Manyfold")

        completed_steps: list[str] = ["tus_upload"] if uploaded_files else []
        async with httpx.AsyncClient(timeout=60.0, follow_redirects=False) as client:
            model_id = existing_model_id
            if model_id:
                # Add any uploaded files to existing model
                if uploaded_files:
                    resp = await self._request_with_auth_retry(
                        client,
                        "post",
                        f"{self.base_url}/models/{model_id}/model_files",
                        headers={"Accept": ACCEPT_V0, "Content-Type": ACCEPT_V0},
                        json={"files": uploaded_files},
                    )
                    if resp.status_code >= 400:
                        raise ManyfoldPartialUploadError(
                            f"Manyfold rejected attaching files to existing model (HTTP {resp.status_code}): {resp.text}",
                            model_id=model_id,
                            completed_steps=completed_steps,
                            upstream_status=resp.status_code,
                        )
                    completed_steps.append("attach_files")
            else:
                # Create new model via POST /models with the primary file first (prevents multi-archive auto-split)
                create_payload: dict[str, Any] = {
                    "name": title,
                    "files": [uploaded_files[0]],
                    "sensitive": bool(sensitive),
                }
                if creator_uri:
                    create_payload["creator"] = {"@id": creator_uri, "@type": "Organization"}
                if collection_uri:
                    create_payload["isPartOf"] = [{"@id": collection_uri, "@type": "Collection"}]
                if tags:
                    create_payload["keywords"] = tags
                if license_spdx:
                    create_payload["spdx:license"] = {"@type": "spdx:License", "licenseId": license_spdx}

                c_resp = await self._request_with_auth_retry(
                    client,
                    "post",
                    f"{self.base_url}/models",
                    headers={"Accept": ACCEPT_V0, "Content-Type": ACCEPT_V0},
                    json=create_payload,
                )
                if c_resp.status_code >= 400:
                    raise ValueError(f"Manyfold rejected model creation (HTTP {c_resp.status_code}): {c_resp.text}")
                loc = c_resp.headers.get("Location") or c_resp.headers.get("location") or ""
                if "/models/" in loc:
                    model_id = loc.rstrip("/").split("/models/")[-1].split("/")[0]
                if not model_id:
                    try:
                        created = c_resp.json()
                    except Exception:
                        created = {}
                    if isinstance(created, dict):
                        body_id = str(created.get("@id") or created.get("id") or "")
                        if "/models/" in body_id:
                            model_id = body_id.rstrip("/").split("/models/")[-1].split("/")[0]
                        elif body_id:
                            model_id = body_id.rstrip("/").split("/")[-1]
                if not model_id:
                    raise ValueError("Manyfold model creation response did not include a model ID or Location header")
                completed_steps.append("create_model")

                # Attach any additional files (e.g. both original .zip and - CC2.zip) to the same model
                if model_id and len(uploaded_files) > 1:
                    mf_resp = await self._request_with_auth_retry(
                        client,
                        "post",
                        f"{self.base_url}/models/{model_id}/model_files",
                        headers={"Accept": ACCEPT_V0, "Content-Type": ACCEPT_V0},
                        json={"files": uploaded_files[1:]},
                    )
                    if mf_resp.status_code >= 400:
                        raise ManyfoldPartialUploadError(
                            f"Manyfold rejected attaching extra files (HTTP {mf_resp.status_code}): {mf_resp.text}",
                            model_id=model_id,
                            completed_steps=completed_steps,
                            upstream_status=mf_resp.status_code,
                        )
                    completed_steps.append("attach_extra_files")

            # Follow-up PATCH /models/{model_id} to set description, links, collection, creator, tags, license
            if model_id:
                patch_payload: dict[str, Any] = {
                    "name": title,
                    "sensitive": bool(sensitive),
                }
                if description:
                    patch_payload["description"] = description
                if source_url:
                    patch_payload["links"] = [{"url": source_url}]
                if creator_uri:
                    patch_payload["creator"] = {"@id": creator_uri, "@type": "Organization"}
                if existing_model_id:
                    if collection_uri:
                        patch_payload["isPartOf"] = [{"@id": collection_uri, "@type": "Collection"}]
                    else:
                        patch_payload["isPartOf"] = []
                if tags is not None:
                    patch_payload["keywords"] = tags
                if license_spdx:
                    patch_payload["spdx:license"] = {"@type": "spdx:License", "licenseId": license_spdx}

                p_resp = await self._request_with_auth_retry(
                    client,
                    "patch",
                    f"{self.base_url}/models/{model_id}",
                    headers={"Accept": ACCEPT_V0, "Content-Type": ACCEPT_V0},
                    json=patch_payload,
                )
                if p_resp.status_code >= 400:
                    raise ManyfoldPartialUploadError(
                        f"Manyfold rejected metadata update (HTTP {p_resp.status_code}): {p_resp.text}",
                        model_id=model_id,
                        completed_steps=completed_steps,
                        upstream_status=p_resp.status_code,
                    )
                completed_steps.append("patch_metadata")

        pub_url = settings.effective_manyfold_public_url()
        return {
            "status": "uploaded",
            "model_id": model_id,
            "model_url": f"{pub_url}/models/{model_id}" if model_id else pub_url,
            "files_uploaded": [u["name"] for u in uploaded_files],
        }
