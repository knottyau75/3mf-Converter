"""AI enrichment via configurable OpenWebUI (/api/models + /api/chat/completions) and direct Ollama (/api/tags + /api/generate)."""

import asyncio
import base64
import hashlib
import ipaddress
import json
import os
import re
import threading
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
import httpx

from cc2conv.config import settings
from cc2conv.metadata.extract import (
    APPROVED_SPDX_LICENSES,
    FieldSuggestion,
    PackageMetadata,
    normalize_spdx_license,
)


_AI_CONFIG_LOCK = threading.RLock()
_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE: dict[str, Any] = {"key": None, "expires": 0.0, "value": None}
_STATUS_CACHE_TTL = 20.0


def _normalise_url(url: Any) -> str:
    return str(url or "").strip().rstrip("/")


def _url_origin(url: Any) -> str:
    """Scheme/host/port identity of a URL, for deciding whether a stored token may be sent to it."""
    parsed = urlparse(_normalise_url(url))
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not parsed.scheme:
        return ""
    port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    return f"{parsed.scheme.lower()}://{host}:{port}"


def _validate_ai_url(url: Any, field: str) -> str:
    """Only allow AI servers on loopback/private/local addresses (this app runs on a trusted LAN).

    This stops the configure endpoint being used to point the stored OpenWebUI token, or a login
    password, at an arbitrary public host.
    """
    clean = _normalise_url(url)
    if not clean:
        return clean
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower().rstrip(".")
    if parsed.scheme.lower() not in ("http", "https") or not host or parsed.username or parsed.password:
        raise ValueError(f"Invalid {field}: {url!r}")
    allowed = host == "localhost" or host.endswith(".local")
    if not allowed:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            allowed = False
        else:
            allowed = ip.is_loopback or ip.is_private or ip.is_link_local
    if not allowed:
        raise ValueError(f"{field} must be a loopback, private or local address: {url!r}")
    return clean


def _openwebui_headers(cfg: dict[str, str]) -> dict[str, str]:
    """Authorization header for OpenWebUI, but only when the stored token belongs to the configured origin."""
    token = (cfg.get("api_key") or "").strip()
    bound_origin = _url_origin(cfg.get("api_key_origin") or cfg.get("openwebui_url") or "")
    if token and bound_origin and bound_origin == _url_origin(cfg.get("openwebui_url")):
        return {"Authorization": f"Bearer {token}"}
    return {}


def _read_saved_ai_config() -> dict[str, Any]:
    """Raw contents of the saved `ai_config.json` (empty dict when absent or unreadable)."""
    cfg_file = settings.data_dir / "ai_config.json"
    if not cfg_file.exists():
        return {}
    try:
        saved = json.loads(cfg_file.read_text(encoding="utf-8"))
        return saved if isinstance(saved, dict) else {}
    except Exception:
        return {}


# Model ids that older builds hard-coded and persisted on every save. They were never user choices.
_LEGACY_DEFAULT_MODEL_IDS = {"qwen2.5-coder-7b-instruct-q4_k_m"}


def _load_ai_runtime_config() -> dict[str, str]:
    out = {
        "ollama_url": _normalise_url(settings.ollama_url),
        "openwebui_url": _normalise_url(settings.openwebui_url),
        "api_key": settings.openwebui_api_key,
        "api_key_origin": "",
        "text_model": settings.ollama_text_model,
        "vision_model": settings.ollama_vision_model,
    }
    saved = _read_saved_ai_config()
    for k in out:
        if saved.get(k):
            out[k] = str(saved[k]).strip()
    out["ollama_url"] = _normalise_url(out["ollama_url"])
    out["openwebui_url"] = _normalise_url(out["openwebui_url"])
    for k in ("text_model", "vision_model"):
        # A stale hard-coded default saved by an older build must not mask OLLAMA_*_MODEL from the environment
        if out[k] in _LEGACY_DEFAULT_MODEL_IDS:
            out[k] = settings.ollama_text_model if k == "text_model" else settings.ollama_vision_model
    if out["api_key"] and not out["api_key_origin"]:
        # Legacy config saved before origin binding existed: bind the token to the configured OpenWebUI origin
        out["api_key_origin"] = out["openwebui_url"]
    return out


def _get_ai_runtime_config() -> dict[str, str]:
    """Load runtime AI configuration (can be updated live from the Web UI without container rebuild)."""
    with _AI_CONFIG_LOCK:
        return _load_ai_runtime_config()


def _invalidate_ai_status_cache() -> None:
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.update({"key": None, "expires": 0.0, "value": None})


def save_ai_runtime_config(updates: dict[str, Any]) -> dict[str, str]:
    with _AI_CONFIG_LOCK:
        cfg = _load_ai_runtime_config()
        previous_openwebui_url = _normalise_url(cfg.get("openwebui_url"))

        if updates.get("ollama_url") is not None:
            cfg["ollama_url"] = _validate_ai_url(updates["ollama_url"], "ollama_url")
        if updates.get("openwebui_url") is not None:
            cfg["openwebui_url"] = _validate_ai_url(updates["openwebui_url"], "openwebui_url")

        if updates.get("api_key") is not None:
            cfg["api_key"] = str(updates["api_key"]).strip()
            # A token is minted for one OpenWebUI origin; record which one so it is never replayed elsewhere
            cfg["api_key_origin"] = cfg["openwebui_url"] if cfg["api_key"] else ""
        elif _normalise_url(cfg["openwebui_url"]) != previous_openwebui_url:
            # The OpenWebUI origin changed without a replacement token: drop the old token rather
            # than sending it to the new host on the next status/enrichment call.
            cfg["api_key"] = ""
            cfg["api_key_origin"] = ""

        for k in ("text_model", "vision_model"):
            if updates.get(k) is not None:
                cfg[k] = str(updates[k]).strip()

        # Persist only explicit choices for the model names. Writing the effective (environment-derived)
        # values would make a later OLLAMA_*_MODEL change in the environment be masked by the saved file.
        saved = _read_saved_ai_config()
        persisted = {k: cfg[k] for k in ("ollama_url", "openwebui_url", "api_key", "api_key_origin")}
        for k in ("text_model", "vision_model"):
            if updates.get(k) is not None:
                persisted[k] = str(updates[k]).strip()
            elif str(saved.get(k) or "").strip() not in ("", *_LEGACY_DEFAULT_MODEL_IDS):
                persisted[k] = str(saved[k]).strip()  # keep an explicit choice saved earlier

        cfg_file = settings.data_dir / "ai_config.json"
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_file = cfg_file.with_name(f".{cfg_file.name}.{os.getpid()}.{threading.get_ident()}.tmp")
        try:
            tmp_file.write_text(json.dumps(persisted, indent=2), encoding="utf-8")
            os.replace(tmp_file, cfg_file)
        finally:
            try:
                tmp_file.unlink(missing_ok=True)
            except Exception:
                pass
        _invalidate_ai_status_cache()
        return cfg


def _ai_status_cache_key(cfg: dict[str, str]) -> tuple[str, str, str, str]:
    token_fp = hashlib.sha256((cfg.get("api_key") or "").encode("utf-8")).hexdigest()[:12] if cfg.get("api_key") else ""
    return (cfg.get("openwebui_url", ""), cfg.get("ollama_url", ""), token_fp, cfg.get("text_model", ""))


async def check_ai_server_status() -> dict[str, Any]:
    """Status probe, cached briefly so polling/per-package enrichment does not re-probe on every call."""
    cfg = _get_ai_runtime_config()
    key = _ai_status_cache_key(cfg)
    with _STATUS_CACHE_LOCK:
        if _STATUS_CACHE.get("key") == key and _STATUS_CACHE.get("expires", 0.0) > time.time() and _STATUS_CACHE.get("value") is not None:
            return _STATUS_CACHE["value"]
    result = await _check_ai_server_status_uncached(cfg)
    with _STATUS_CACHE_LOCK:
        _STATUS_CACHE.update({"key": key, "expires": time.time() + _STATUS_CACHE_TTL, "value": result})
    return result


async def _check_ai_server_status_uncached(cfg: dict[str, str]) -> dict[str, Any]:
    """
    Check if the AI Server is online via:
    1. OpenWebUI OpenAI-compatible API (`<openwebui_url>/api/models` with Bearer token)
    2. Direct Ollama (`<ollama_url>/api/tags`)
    """
    headers = _openwebui_headers(cfg)

    # 1. Try OpenWebUI /api/models first
    try:
        async with httpx.AsyncClient(timeout=3.5) as client:
            ver_resp = await client.get(f"{cfg['openwebui_url']}/api/version")
            ow_reachable = ver_resp.status_code == 200
            if ow_reachable and headers:
                m_resp = await client.get(f"{cfg['openwebui_url']}/api/models", headers=headers)
                if m_resp.status_code == 200:
                    models = [m.get("id", "") for m in m_resp.json().get("data", []) if m.get("id")]
                    # Report the model the app will actually use (the configured one when served),
                    # not whichever model happens to be listed first on the server.
                    configured_model = cfg["text_model"]
                    chosen_model = configured_model if configured_model in models else (models[0] if models else configured_model)
                    return {
                        "online": True,
                        "mode": "openwebui_openai",
                        "base_api": f"{cfg['openwebui_url']}/api",
                        "url": cfg["openwebui_url"],
                        "models": models,
                        "text_model": chosen_model,
                    }
            if ow_reachable:
                return {
                    "online": False,
                    "needs_auth": True,
                    "mode": "openwebui_openai",
                    "url": cfg["openwebui_url"],
                    "error": f"OpenWebUI ({cfg['openwebui_url']}) is online; click to link OpenWebUI login/API key.",
                    "models": [],
                }
    except Exception:
        pass

    # 2. Try direct Ollama endpoint (:11434)
    try:
        async with httpx.AsyncClient(timeout=2.5) as client:
            # Never send the OpenWebUI token to the direct-Ollama endpoint
            resp = await client.get(f"{cfg['ollama_url']}/api/tags")
            if resp.status_code == 200:
                models = [m.get("name", "") for m in resp.json().get("models", [])]
                return {
                    "online": True,
                    "mode": "ollama_direct",
                    "base_api": f"{cfg['ollama_url']}/api",
                    "url": cfg["ollama_url"],
                    "models": models,
                    "text_model": cfg["text_model"],
                }
    except Exception as exc:
        return {"online": False, "url": cfg["openwebui_url"], "error": str(exc), "models": []}

    return {"online": False, "url": cfg["openwebui_url"], "models": []}


async def login_openwebui_and_save_token(email: str, password: str) -> dict[str, Any]:
    """Authenticate against OpenWebUI (`POST /api/v1/auths/signin`) and store the JWT token for AI requests."""
    cfg = _get_ai_runtime_config()
    _validate_ai_url(cfg["openwebui_url"], "openwebui_url")
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{cfg['openwebui_url']}/api/v1/auths/signin",
            json={"email": email.strip(), "password": password},
        )
        if resp.status_code != 200:
            raise ValueError(f"OpenWebUI login failed (HTTP {resp.status_code}): {resp.text}")
        token = resp.json().get("token", "")
        if not token:
            raise ValueError("OpenWebUI did not return a token")
        await asyncio.to_thread(save_ai_runtime_config, {"api_key": token})
    return await check_ai_server_status()


def _extract_json_block(raw_text: str) -> dict[str, Any]:
    s = (raw_text or "").strip()
    if not s:
        return {}
    # Strip markdown code fences if present
    m = re.search(r"\{.*\}", s, flags=re.DOTALL)
    if m:
        s = m.group(0)
    try:
        d = json.loads(s)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _image_media_type(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "application/octet-stream"


async def _apply_vision_hint(
    pkg: PackageMetadata,
    image_bytes_list: list[bytes],
    cfg: dict[str, str],
    status: dict[str, Any],
) -> str:
    """
    Second, optional pass: ask the configured vision model what the object is from its preview
    images, and use that only as a hint for fields without an authoritative value.
    Returns a short human-readable note for the UI (empty when nothing was attempted).
    """
    vision_model = (cfg.get("vision_model") or "").strip()
    models_avail = status.get("models") or []
    if not vision_model:
        return "Vision hint skipped: no vision model is configured."
    if models_avail and vision_model not in models_avail:
        return f"Vision hint skipped: '{vision_model}' is not served by the AI server."
    if pkg.title.confidence == "high":
        return ""  # authoritative title already known; no need to spend a slow vision call

    prompt = (
        "You are identifying a 3D-printable model from preview image(s) of it. "
        "Return ONLY a valid JSON object (no markdown, no explanation) with keys: "
        '{"title": "...", "description": "1-2 sentence summary of what the object is", "tags": ["tag1", "tag2"]}. '
        f"Filename for context: {Path(pkg.package_path).name}"
    )
    headers = _openwebui_headers(cfg) if status.get("mode") == "openwebui_openai" else {}
    data: dict[str, Any] = {}
    try:
        async with httpx.AsyncClient(timeout=180.0) as client:
            if status.get("mode") == "openwebui_openai":
                user_content: Any = [{"type": "text", "text": prompt}] + [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:{_image_media_type(img)};base64,{base64.b64encode(img).decode('ascii')}"},
                    }
                    for img in image_bytes_list
                ]
                resp = await client.post(
                    f"{status['base_api']}/chat/completions",
                    headers=headers,
                    json={
                        "model": vision_model,
                        "messages": [
                            {"role": "system", "content": "You output only valid JSON objects."},
                            {"role": "user", "content": user_content},
                        ],
                        "temperature": 0.1,
                        "max_tokens": 250,
                        "stream": False,
                    },
                )
            else:
                resp = await client.post(
                    f"{status['base_api']}/generate",
                    headers=headers,
                    json={
                        "model": vision_model,
                        "prompt": prompt,
                        "images": [base64.b64encode(img).decode("ascii") for img in image_bytes_list],
                        "stream": False,
                        "format": "json",
                    },
                )
        if resp.status_code != 200:
            return f"Vision hint failed: AI Server HTTP {resp.status_code}."
        if status.get("mode") == "openwebui_openai":
            choices = resp.json().get("choices", [])
            data = _extract_json_block(choices[0].get("message", {}).get("content", "")) if choices else {}
        else:
            data = _extract_json_block(resp.json().get("response", "{}"))
    except Exception as exc:
        return f"Vision hint failed: {type(exc).__name__}."

    if not data:
        return f"Vision ({vision_model}) returned no fields."
    applied: list[str] = []
    if data.get("title") and pkg.title.confidence != "high":
        pkg.title = FieldSuggestion(str(data["title"]).strip(), "ai_vision", "ai")
        applied.append("title")
    if data.get("description") and pkg.description.confidence in ("empty", "medium"):
        pkg.description = FieldSuggestion(str(data["description"]).strip(), "ai_vision", "ai")
        applied.append("description")
    if isinstance(data.get("tags"), list) and data["tags"]:
        merged_tags = list(
            dict.fromkeys([*(pkg.tags.value or []), *[str(t).lower().strip() for t in data["tags"] if t]])
        )
        pkg.tags = FieldSuggestion(merged_tags[:12], "ai_vision", "ai")
        applied.append("tags")
    return f"🟣 Vision hint applied via {vision_model} ({', '.join(applied)})." if applied else f"Vision ({vision_model}) suggested nothing new."


async def enrich_metadata_with_ai(
    pkg: PackageMetadata,
    image_bytes_list: list[bytes] | None = None,
    available_collections: list[str] | None = None,
    available_tags: list[str] | None = None,
    status: dict[str, Any] | None = None,
    use_images: bool = False,
) -> dict[str, Any]:
    """
    Query configured AI Server (OpenWebUI `/api/chat/completions` or Ollama `/api/generate`)
    to suggest missing title, creator, collection, tags, license, or description.
    Never overwrites high-confidence ('3mf_meta' / 'datapackage') values.
    """
    if status is None:
        status = await check_ai_server_status()
    if not status.get("online"):
        return {
            "ai_used": False,
            "reason": status.get("error") or "AI Server is offline; using rule-based suggestions.",
        }

    cfg = _get_ai_runtime_config()
    # The OpenWebUI token is only ever sent to its bound OpenWebUI origin, never to direct Ollama
    headers = _openwebui_headers(cfg) if status.get("mode") == "openwebui_openai" else {}
    models_avail = status.get("models", [])

    # Choose the best responsive model
    text_model = cfg["text_model"]
    if models_avail and text_model not in models_avail:
        for pref in ("qwen2.5-coder-7b-instruct-q4_k_m", "llama-cpp-qwen2.5-coder-7b", "orcaslicer-3d-print-agent", "Meta-Llama-3.1-8B-Instruct-Q5_K_M"):
            if pref in models_avail:
                text_model = pref
                break
        else:
            text_model = models_avail[0]

    # Note: enrichment is text-only. `image_bytes_list` is accepted for API compatibility but preview
    # images are not sent: routing the strict-JSON extraction through a vision model is a product
    # decision (and a configured "vision" id may name a text-only model), so it is not done implicitly.
    chosen_model = text_model

    col_hint = f" Existing Manyfold collections (pick ONE exact name or empty string): {available_collections}." if available_collections else ""
    tag_hint = ""
    if available_tags:
        # Send top tags + any tags matching words in path/text so prompt stays compact and accurate
        haystack = f"{pkg.package_path} {pkg.title.value} {pkg.raw_text_snippets[:1000]}".lower()
        matched_tags = [t for t in available_tags if t.lower() in haystack]
        top_tags = [t for t in available_tags[:80] if t not in matched_tags]
        sample_tags = (matched_tags + top_tags)[:100]
        tag_hint = f" Existing Manyfold tags (prefer picking matching tags from this list when relevant, and add new ones if needed): {sample_tags}."
    license_hint = (
        " Approved SPDX Licenses (pick ONE exact ID from this list ONLY if clearly stated in text, "
        f"otherwise empty string \"\"; NEVER invent a license): {list(APPROVED_SPDX_LICENSES)}."
    )
    prompt = (
        "You are a 3D printing library metadata extractor for Manyfold."
        + col_hint
        + tag_hint
        + license_hint
        + " Always output \"title\" and \"description\" in clean, natural English (translate any non-English text such as German, Russian, Spanish, French, or Chinese into English, and ignore ASCII art/dividers). "
        + "Given the filename, path, and text snippets below, return ONLY a valid JSON object (no markdown, no explanation) with keys: "
        '{"title": "clean English title", "creator": "...", "collection": "...", "tags": ["tag1", "tag2", "tag3"], "license": "exact approved SPDX-ID or empty string", "source_url": "URL if found or empty string", "description": "1-2 sentence clean English summary of the 3D model"}. '
        f"\nPackage Path: {pkg.package_path}\nCurrent Title Guess: {pkg.title.value}\nText Snippets:\n{pkg.raw_text_snippets[:3000]}"
    )

    ai_used = False
    err_reason = ""
    data: dict[str, Any] = {}

    try:
        async with httpx.AsyncClient(timeout=90.0) as client:
            if status.get("mode") == "openwebui_openai":
                resp = await client.post(
                    f"{status['base_api']}/chat/completions",
                    headers=headers,
                    json={
                        "model": chosen_model,
                        "messages": [
                            {"role": "system", "content": "You output only valid JSON objects."},
                            {"role": "user", "content": prompt},
                        ],
                        "temperature": 0.1,
                        "max_tokens": 300,
                        "stream": False,
                    },
                )
                if resp.status_code == 200:
                    choices = resp.json().get("choices", [])
                    if choices:
                        content = choices[0].get("message", {}).get("content", "")
                        data = _extract_json_block(content)
                else:
                    err_reason = f"AI Server HTTP {resp.status_code}"
            else:
                resp = await client.post(
                    f"{status['base_api']}/generate",
                    headers=headers,
                    json={
                        "model": chosen_model,
                        "prompt": prompt,
                        "stream": False,
                        "format": "json",
                    },
                )
                if resp.status_code == 200:
                    data = _extract_json_block(resp.json().get("response", "{}"))
                else:
                    err_reason = f"AI Server HTTP {resp.status_code}"

            if data:
                ai_used = True
                if data.get("title") and pkg.title.confidence in ("empty", "medium"):
                    pkg.title = FieldSuggestion(str(data["title"]).strip(), "ai_text", "ai")
                if data.get("creator") and pkg.creator.confidence == "empty":
                    pkg.creator = FieldSuggestion(str(data["creator"]).strip(), "ai_text", "ai")
                if data.get("collection") and pkg.collection.confidence == "empty":
                    col_raw = data["collection"]
                    if isinstance(col_raw, list):
                        col_raw = col_raw[0] if col_raw else ""
                    col_str = str(col_raw).strip()
                    if col_str:
                        pkg.collection = FieldSuggestion(col_str, "ai_text", "ai")
                if data.get("license") and pkg.license.confidence == "empty":
                    spdx = normalize_spdx_license(str(data["license"]), strict=True)
                    if spdx:
                        pkg.license = FieldSuggestion(spdx, "ai_text", "ai")
                if data.get("source_url") and pkg.source_url.confidence == "empty":
                    su = str(data["source_url"]).strip()
                    if su.startswith("http"):
                        pkg.source_url = FieldSuggestion(su, "ai_text", "ai")
                if data.get("description") and pkg.description.confidence in ("empty", "medium"):
                    pkg.description = FieldSuggestion(str(data["description"]).strip(), "ai_text", "ai")
                if isinstance(data.get("tags"), list) and data["tags"]:
                    merged_tags = list(
                        dict.fromkeys([*(pkg.tags.value or []), *[str(t).lower().strip() for t in data["tags"] if t]])
                    )
                    pkg.tags = FieldSuggestion(merged_tags[:12], "ai_text", "ai")
    except Exception as exc:
        err_reason = f"AI Server ({chosen_model}) error: {type(exc).__name__}"

    vision_note = ""
    if use_images and image_bytes_list:
        vision_note = await _apply_vision_hint(pkg, image_bytes_list, cfg, status)

    reason = f"🟣 AI enrichment applied via {chosen_model}." if ai_used else (err_reason or f"AI ({chosen_model}) returned no fields.")
    if vision_note:
        reason = f"{reason} {vision_note}".strip()
    return {
        "ai_used": ai_used or "Vision hint applied" in vision_note,
        "model": chosen_model,
        "reason": reason,
    }
