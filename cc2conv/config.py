"""Configuration settings, URL validation, and atomic runtime persistence for CC2 3MF Converter."""

from dataclasses import dataclass, field
import ipaddress
import json
import os
from pathlib import Path
import threading
from typing import Any
from urllib.parse import urlparse


_CONFIG_TX_LOCK = threading.RLock()


def _parse_roots(raw: str, platform_is_windows: bool | None = None) -> list[Path]:
    """Parse ALLOWED_ROOTS cleanly on Windows (`;`-only) and POSIX (`:` via os.pathsep)."""
    is_win = (os.name == "nt") if platform_is_windows is None else platform_is_windows
    sep = ";" if is_win else ":"
    roots: list[Path] = []
    seen: set[str] = set()
    for p in (raw or "").split(sep):
        cleaned = p.strip()
        if not cleaned:
            continue
        key = cleaned.lower() if is_win else cleaned
        if key not in seen:
            seen.add(key)
            roots.append(Path(cleaned))
    return roots


def normalise_url(url: Any) -> str:
    return str(url or "").strip().rstrip("/")


def url_origin(url: Any) -> str:
    """Scheme/host/port identity of a URL, for binding stored secrets to an exact origin."""
    parsed = urlparse(normalise_url(url))
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or not parsed.scheme:
        return ""
    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return ""
    return f"{parsed.scheme.lower()}://{host}:{port}"


def _allowed_outbound_hosts() -> set[str]:
    raw = os.environ.get("CC2_ALLOWED_OUTBOUND_HOSTS", "")
    hosts: set[str] = set()
    for part in raw.replace(";", ",").replace(" ", ",").split(","):
        h = part.strip().lower().rstrip(".")
        if h:
            hosts.add(h)
    return hosts


_RFC1918_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_IPV6_ULA_NET = ipaddress.ip_network("fc00::/7")
_CLOUD_METADATA_IPS = frozenset({
    ipaddress.ip_address("169.254.169.254"),
    ipaddress.ip_address("fd00:ec2::254"),
})


def _is_valid_dot_local_host(host: str) -> bool:
    """True only for genuine mDNS `.local` hostnames (e.g. `nas.local`), not `.local` or public suffixes."""
    if not host.endswith(".local") or len(host) <= len(".local"):
        return False
    labels = host.split(".")
    return len(labels) >= 2 and all(bool(lbl) for lbl in labels)


def _is_allowed_private_ip(raw_ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Allow loopback, RFC1918 IPv4, and IPv6 ULA; reject link-local and cloud-metadata IPs."""
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address = raw_ip
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip in _CLOUD_METADATA_IPS or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
        return False
    # Check loopback before is_reserved (Python 3.11 marks IPv6 ::1 as both loopback and reserved)
    if ip.is_loopback:
        return True
    if ip.is_reserved:
        return False
    if isinstance(ip, ipaddress.IPv4Address):
        return any(ip in net for net in _RFC1918_NETS)
    return ip in _IPV6_ULA_NET


def validate_outbound_url(url: Any, field_name: str, allow_empty: bool = False) -> str:
    """Validate backend outbound service URLs (Manyfold, OpenWebUI, Ollama).

    Requires http/https, rejects embedded credentials and fragments, rejects link-local
    and cloud-metadata addresses (including IPv4-mapped IPv6), and permits only
    loopback, RFC1918/ULA private IPs, mDNS `*.local`, `host.docker.internal`, or hosts
    explicitly listed in `CC2_ALLOWED_OUTBOUND_HOSTS`.
    """
    clean = normalise_url(url)
    if not clean:
        if allow_empty:
            return ""
        raise ValueError(f"{field_name} cannot be empty")
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not host
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError(f"Invalid {field_name}: {url!r}")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in {field_name}: {url!r}") from exc

    allowed_hosts = _allowed_outbound_hosts()
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None

    if ip is not None:
        # Never permit link-local or cloud-metadata IPs even via allow-list overrides
        unwrapped = ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None else ip
        if unwrapped in _CLOUD_METADATA_IPS or unwrapped.is_link_local:
            allowed = False
        else:
            allowed = _is_allowed_private_ip(ip) or host in allowed_hosts
    else:
        allowed = (
            host in ("localhost", "host.docker.internal")
            or _is_valid_dot_local_host(host)
            or host in allowed_hosts
        )

    if not allowed:
        raise ValueError(
            f"{field_name} must be a loopback, RFC1918/ULA private, *.local, host.docker.internal, "
            f"or CC2_ALLOWED_OUTBOUND_HOSTS address (link-local and metadata IPs are blocked): {url!r}"
        )
    return clean


def validate_public_url(url: Any, field_name: str = "manyfold_public_url") -> str:
    """Validate browser-facing public URL (allows public domains; rejects non-http, creds, fragments)."""
    clean = normalise_url(url)
    if not clean:
        return ""
    parsed = urlparse(clean)
    host = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not host
        or parsed.username
        or parsed.password
        or parsed.fragment
    ):
        raise ValueError(f"Invalid {field_name}: {url!r}")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError(f"Invalid port in {field_name}: {url!r}") from exc
    return clean


def write_secure_json(path: Path, payload: dict[str, Any]) -> None:
    """Atomically write JSON with 0600 permissions on POSIX."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_file = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp_file, 0o600)
        os.replace(tmp_file, path)
    finally:
        try:
            tmp_file.unlink(missing_ok=True)
        except Exception:
            pass


@dataclass
class Settings:
    allowed_roots: list[Path] = field(default_factory=list)
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "./data")).resolve())
    uploads_converted_dir: Path | None = field(
        default_factory=lambda: (
            Path(os.environ["UPLOADS_CONVERTED_DIR"])
            if os.environ.get("UPLOADS_CONVERTED_DIR", "").strip()
            else None
        )
    )
    manyfold_enabled: bool = field(
        default_factory=lambda: os.environ.get("MANYFOLD_ENABLED", "1").strip().lower() not in ("0", "false", "no", "off")
    )
    manyfold_url: str = field(default_factory=lambda: os.environ.get("MANYFOLD_URL", "http://localhost:3214").rstrip("/"))
    manyfold_public_url: str = field(
        default_factory=lambda: os.environ.get("MANYFOLD_PUBLIC_URL", "").rstrip("/")
    )
    manyfold_client_id: str = field(default_factory=lambda: os.environ.get("MANYFOLD_CLIENT_ID", ""))
    manyfold_client_secret: str = field(default_factory=lambda: os.environ.get("MANYFOLD_CLIENT_SECRET", ""))
    manyfold_secret_origin: str = field(default="")
    manyfold_libraries_mount: Path = field(
        default_factory=lambda: Path(os.environ.get("MANYFOLD_LIBRARIES_MOUNT", "/libraries"))
    )
    manyfold_db_path: Path = field(
        default_factory=lambda: Path(os.environ.get("MANYFOLD_DB_PATH", "/manyfold-config/manyfold.sqlite3"))
    )
    ollama_url: str = field(default_factory=lambda: os.environ.get("OLLAMA_URL", "http://localhost:11434").rstrip("/"))
    openwebui_url: str = field(default_factory=lambda: os.environ.get("OPENWEBUI_URL", "http://localhost:8080").rstrip("/"))
    openwebui_api_key: str = field(default_factory=lambda: os.environ.get("OPENWEBUI_API_KEY", ""))
    ollama_text_model: str = field(default_factory=lambda: os.environ.get("OLLAMA_TEXT_MODEL", "qwen2.5-coder:14b"))
    ollama_vision_model: str = field(default_factory=lambda: os.environ.get("OLLAMA_VISION_MODEL", "qwen2.5vl:7b"))
    workers: int = field(default_factory=lambda: max(1, min(32, int(os.environ.get("WORKERS", "4")))))
    upload_retention_hours: int = field(
        default_factory=lambda: max(0, min(8760, int(os.environ.get("UPLOAD_RETENTION_HOURS", "72"))))
    )
    ai_vision_enabled: bool = field(
        default_factory=lambda: os.environ.get("AI_VISION_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
    )
    max_zip_depth: int = 3
    max_zip_members: int = 5000
    max_zip_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024  # 4 GB
    max_zip_ratio: float = 200.0
    max_upload_bytes: int = field(default_factory=lambda: max(1, int(os.environ.get("MAX_UPLOAD_BYTES", str(512 * 1024 * 1024)))))
    max_upload_files: int = field(default_factory=lambda: max(1, int(os.environ.get("MAX_UPLOAD_FILES", "200"))))
    max_concurrent_uploads: int = field(default_factory=lambda: max(1, int(os.environ.get("MAX_CONCURRENT_UPLOADS", "4"))))

    def __post_init__(self):
        if self.uploads_converted_dir is None:
            if Path("/data/models").exists():
                self.uploads_converted_dir = Path("/data/models/converted/uploads")
            else:
                self.uploads_converted_dir = self.data_dir / "uploads"
        if not self.allowed_roots:
            if os.name == "nt":
                default_roots = [Path.cwd(), self.uploads_converted_dir]
                default_raw = ";".join(str(p) for p in default_roots)
            elif Path("/data/models").exists():
                default_raw = "/data/models:/libraries"
            else:
                default_raw = f"{Path.cwd()}:{self.uploads_converted_dir}"
            raw = os.environ.get("ALLOWED_ROOTS", default_raw)
            self.allowed_roots = _parse_roots(raw)
        if self.manyfold_client_secret and not self.manyfold_secret_origin:
            self.manyfold_secret_origin = url_origin(self.manyfold_url)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.load_runtime_config()

    @property
    def runtime_config_path(self) -> Path:
        return self.data_dir / "app_config.json"

    def effective_admin_token(self) -> str:
        return os.environ.get("CC2_ADMIN_TOKEN", "").strip()

    def effective_manyfold_public_url(self) -> str:
        return (self.manyfold_public_url or self.manyfold_url).rstrip("/")

    def effective_manyfold_secret(self) -> str:
        """Return Manyfold OAuth secret ONLY if it is bound to the current Manyfold origin."""
        secret = (self.manyfold_client_secret or "").strip()
        if not secret:
            return ""
        bound = url_origin(self.manyfold_secret_origin) if self.manyfold_secret_origin else ""
        if bound and bound != url_origin(self.manyfold_url):
            return ""
        return secret

    def is_manyfold_configured(self) -> bool:
        """True when Manyfold Internal URL, OAuth Client ID, and a valid origin-bound Client Secret are set."""
        return bool(
            self.manyfold_url.strip()
            and self.manyfold_client_id.strip()
            and self.effective_manyfold_secret()
        )

    def is_manyfold_active(self) -> bool:
        """True when Manyfold integration is enabled AND required OAuth settings are filled out."""
        return bool(self.manyfold_enabled and self.is_manyfold_configured())

    def snapshot_state(self) -> dict[str, Any]:
        return {
            "allowed_roots": list(self.allowed_roots),
            "uploads_converted_dir": self.uploads_converted_dir,
            "manyfold_enabled": self.manyfold_enabled,
            "manyfold_url": self.manyfold_url,
            "manyfold_public_url": self.manyfold_public_url,
            "manyfold_client_id": self.manyfold_client_id,
            "manyfold_client_secret": self.manyfold_client_secret,
            "manyfold_secret_origin": self.manyfold_secret_origin,
            "manyfold_libraries_mount": self.manyfold_libraries_mount,
            "manyfold_db_path": self.manyfold_db_path,
            "ollama_url": self.ollama_url,
            "openwebui_url": self.openwebui_url,
            "ollama_text_model": self.ollama_text_model,
            "ollama_vision_model": self.ollama_vision_model,
            "workers": self.workers,
            "upload_retention_hours": self.upload_retention_hours,
            "ai_vision_enabled": self.ai_vision_enabled,
        }

    def restore_state(self, snap: dict[str, Any]) -> None:
        for k, v in snap.items():
            setattr(self, k, v)

    def validate_updates(self, updates: dict[str, Any]) -> dict[str, Any]:
        """Validate all incoming settings fields before mutating state or disk."""
        validated: dict[str, Any] = {}
        if "manyfold_enabled" in updates and updates["manyfold_enabled"] is not None:
            v = updates["manyfold_enabled"]
            validated["manyfold_enabled"] = (
                v if isinstance(v, bool) else str(v).strip().lower() not in ("0", "false", "no", "off")
            )
        if "manyfold_url" in updates and updates["manyfold_url"] is not None:
            raw_mf = str(updates["manyfold_url"]).strip()
            if raw_mf:
                validated["manyfold_url"] = validate_outbound_url(raw_mf, "manyfold_url")
        if "manyfold_public_url" in updates and updates["manyfold_public_url"] is not None:
            validated["manyfold_public_url"] = validate_public_url(updates["manyfold_public_url"], "manyfold_public_url")
        if "manyfold_client_id" in updates and updates["manyfold_client_id"] is not None:
            validated["manyfold_client_id"] = str(updates["manyfold_client_id"]).strip()
        if "manyfold_client_secret" in updates and updates["manyfold_client_secret"] is not None:
            validated["manyfold_client_secret"] = str(updates["manyfold_client_secret"]).strip()
        if "manyfold_libraries_mount" in updates and updates["manyfold_libraries_mount"] is not None:
            val = str(updates["manyfold_libraries_mount"]).strip()
            if val:
                validated["manyfold_libraries_mount"] = val
        if "manyfold_db_path" in updates and updates["manyfold_db_path"] is not None:
            val = str(updates["manyfold_db_path"]).strip()
            if val:
                validated["manyfold_db_path"] = val
        if "ollama_url" in updates and updates["ollama_url"] is not None:
            validated["ollama_url"] = validate_outbound_url(updates["ollama_url"], "ollama_url", allow_empty=True)
        if "openwebui_url" in updates and updates["openwebui_url"] is not None:
            validated["openwebui_url"] = validate_outbound_url(updates["openwebui_url"], "openwebui_url", allow_empty=True)
        if "ollama_text_model" in updates and updates["ollama_text_model"] is not None:
            val = str(updates["ollama_text_model"]).strip()
            if val:
                validated["ollama_text_model"] = val
        if "ollama_vision_model" in updates and updates["ollama_vision_model"] is not None:
            val = str(updates["ollama_vision_model"]).strip()
            if val:
                validated["ollama_vision_model"] = val
        if "ai_vision_enabled" in updates and updates["ai_vision_enabled"] is not None:
            v = updates["ai_vision_enabled"]
            validated["ai_vision_enabled"] = (
                v if isinstance(v, bool) else str(v).strip().lower() in ("1", "true", "yes", "on")
            )
        if "allowed_roots" in updates and updates["allowed_roots"] is not None:
            raw_roots = str(updates["allowed_roots"]).strip()
            if not raw_roots:
                raise ValueError("allowed_roots cannot be empty")
            parsed = _parse_roots(raw_roots)
            if not parsed:
                raise ValueError("allowed_roots must contain at least one valid path")
            validated["allowed_roots"] = raw_roots
        if "uploads_converted_dir" in updates and updates["uploads_converted_dir"] is not None:
            val = str(updates["uploads_converted_dir"]).strip()
            if not val:
                raise ValueError("uploads_converted_dir cannot be empty")
            validated["uploads_converted_dir"] = val
        if "workers" in updates and updates["workers"] is not None:
            try:
                w = int(updates["workers"])
            except Exception as exc:
                raise ValueError(f"Invalid workers value: {updates['workers']!r}") from exc
            if not (1 <= w <= 32):
                raise ValueError("workers must be between 1 and 32")
            validated["workers"] = w
        if "upload_retention_hours" in updates and updates["upload_retention_hours"] is not None:
            try:
                rh = int(updates["upload_retention_hours"])
            except Exception as exc:
                raise ValueError(
                    f"Invalid upload_retention_hours value: {updates['upload_retention_hours']!r}"
                ) from exc
            if not (0 <= rh <= 8760):
                raise ValueError("upload_retention_hours must be between 0 and 8760")
            validated["upload_retention_hours"] = rh
        return validated

    def apply_updates(self, updates: dict[str, Any]) -> bool:
        """Apply updates in memory. Returns True if Manyfold URL changed without a new secret."""
        prev_mf_origin = url_origin(self.manyfold_url)
        new_mf_url = str(updates.get("manyfold_url", "")).strip().rstrip("/")
        mf_url_changed = bool(new_mf_url) and url_origin(new_mf_url) != prev_mf_origin

        if "manyfold_enabled" in updates and updates["manyfold_enabled"] is not None:
            val = updates["manyfold_enabled"]
            self.manyfold_enabled = (
                val if isinstance(val, bool) else str(val).strip().lower() not in ("0", "false", "no", "off")
            )
        if new_mf_url:
            self.manyfold_url = new_mf_url
        if "manyfold_public_url" in updates:
            self.manyfold_public_url = str(updates["manyfold_public_url"]).strip().rstrip("/")
        if "manyfold_client_id" in updates:
            self.manyfold_client_id = str(updates["manyfold_client_id"]).strip()

        mf_creds_cleared = False
        new_secret = str(updates.get("manyfold_client_secret", "")).strip() if "manyfold_client_secret" in updates else ""
        if new_secret:
            self.manyfold_client_secret = new_secret
            self.manyfold_secret_origin = url_origin(updates.get("manyfold_secret_origin") or self.manyfold_url)
        elif mf_url_changed:
            # Origin changed without a replacement secret: clear stored secret to prevent exfiltration
            self.manyfold_client_secret = ""
            self.manyfold_secret_origin = ""
            mf_creds_cleared = True
        elif "manyfold_client_secret" in updates and updates["manyfold_client_secret"] == "" and updates.get("manyfold_secret_origin") == "":
            # Explicitly cleared state loaded from app_config.json
            self.manyfold_client_secret = ""
            self.manyfold_secret_origin = ""
        elif "manyfold_secret_origin" in updates and updates["manyfold_secret_origin"]:
            self.manyfold_secret_origin = url_origin(updates["manyfold_secret_origin"])

        if "manyfold_libraries_mount" in updates and str(updates["manyfold_libraries_mount"]).strip():
            self.manyfold_libraries_mount = Path(str(updates["manyfold_libraries_mount"]).strip())
        if "manyfold_db_path" in updates and str(updates["manyfold_db_path"]).strip():
            self.manyfold_db_path = Path(str(updates["manyfold_db_path"]).strip())
        if "ollama_url" in updates:
            self.ollama_url = str(updates["ollama_url"]).strip().rstrip("/")
        if "openwebui_url" in updates:
            self.openwebui_url = str(updates["openwebui_url"]).strip().rstrip("/")
        if "ollama_text_model" in updates and str(updates["ollama_text_model"]).strip():
            self.ollama_text_model = str(updates["ollama_text_model"]).strip()
        if "ollama_vision_model" in updates and str(updates["ollama_vision_model"]).strip():
            self.ollama_vision_model = str(updates["ollama_vision_model"]).strip()
        if "ai_vision_enabled" in updates:
            val = updates["ai_vision_enabled"]
            self.ai_vision_enabled = val if isinstance(val, bool) else str(val).strip().lower() in ("1", "true", "yes", "on")
        if "allowed_roots" in updates and str(updates["allowed_roots"]).strip():
            parsed = _parse_roots(str(updates["allowed_roots"]))
            if parsed:
                self.allowed_roots = parsed
        if "uploads_converted_dir" in updates and str(updates["uploads_converted_dir"]).strip():
            self.uploads_converted_dir = Path(str(updates["uploads_converted_dir"]).strip())
        if "workers" in updates:
            w = int(updates["workers"])
            if 1 <= w <= 32:
                self.workers = w
        if "upload_retention_hours" in updates:
            rh = int(updates["upload_retention_hours"])
            if 0 <= rh <= 8760:
                self.upload_retention_hours = rh
        return mf_creds_cleared

    def load_runtime_config(self) -> None:
        cfg_file = self.runtime_config_path
        if not cfg_file.exists():
            return
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                # Never load openwebui_api_key from app_config.json (ai_config.json is the single source of truth)
                data.pop("openwebui_api_key", None)
                self.apply_updates(data)
        except Exception:
            pass

    def save_runtime_config(self, updates: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        """Validate, apply, and persist non-OpenWebUI-key settings atomically.

        Returns `(sanitized_config, manyfold_credentials_required)`.
        """
        with _CONFIG_TX_LOCK:
            validated = self.validate_updates(updates)
            existing: dict[str, Any] = {}
            if self.runtime_config_path.exists():
                try:
                    raw = json.loads(self.runtime_config_path.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        existing = raw
                except Exception:
                    existing = {}

            # Remove any legacy openwebui_api_key from app_config.json (single source of truth is ai_config.json)
            existing.pop("openwebui_api_key", None)

            prev_mf_origin = url_origin(self.manyfold_url)
            new_mf_url = validated.get("manyfold_url")
            mf_url_changed = bool(new_mf_url) and url_origin(new_mf_url) != prev_mf_origin
            new_mf_secret = validated.get("manyfold_client_secret", "")

            for k, v in validated.items():
                if k == "manyfold_client_secret":
                    if v:
                        existing["manyfold_client_secret"] = v
                        existing["manyfold_secret_origin"] = url_origin(new_mf_url or self.manyfold_url)
                    continue
                existing[k] = v

            mf_creds_required = False
            if mf_url_changed and not new_mf_secret:
                existing["manyfold_client_secret"] = ""
                existing["manyfold_secret_origin"] = ""
                mf_creds_required = True

            self.apply_updates(existing)
            write_secure_json(self.runtime_config_path, existing)
            return self.get_sanitized_config(), mf_creds_required

    def get_sanitized_config(self) -> dict[str, Any]:
        sep = ";" if os.name == "nt" else ":"
        # Check ai_config.json for OpenWebUI token presence so UI reflects single source of truth
        has_ow_key = False
        try:
            from cc2conv.metadata.ai import _get_ai_runtime_config, _openwebui_headers

            ai_cfg = _get_ai_runtime_config()
            has_ow_key = bool(_openwebui_headers(ai_cfg))
        except Exception:
            has_ow_key = bool(self.openwebui_api_key)

        return {
            "manyfold_enabled": self.manyfold_enabled,
            "manyfold_configured": self.is_manyfold_configured(),
            "manyfold_active": self.is_manyfold_active(),
            "manyfold_url": self.manyfold_url,
            "manyfold_public_url": self.manyfold_public_url,
            "effective_manyfold_public_url": self.effective_manyfold_public_url(),
            "manyfold_client_id": self.manyfold_client_id,
            "has_manyfold_secret": bool(self.effective_manyfold_secret()),
            "manyfold_libraries_mount": str(self.manyfold_libraries_mount),
            "manyfold_db_path": str(self.manyfold_db_path),
            "ollama_url": self.ollama_url,
            "openwebui_url": self.openwebui_url,
            "has_openwebui_api_key": has_ow_key,
            "ollama_text_model": self.ollama_text_model,
            "ollama_vision_model": self.ollama_vision_model,
            "ai_vision_enabled": self.ai_vision_enabled,
            "allowed_roots": sep.join(str(r) for r in self.allowed_roots),
            "uploads_converted_dir": str(self.uploads_converted_dir),
            "workers": self.workers,
            "upload_retention_hours": self.upload_retention_hours,
            "auth_enabled": bool(self.effective_admin_token()),
        }

    def is_path_allowed(self, target: Path) -> bool:
        try:
            resolved = target.resolve()
        except Exception:
            return False
        for root in self.allowed_roots:
            try:
                r_root = root.resolve()
                if resolved == r_root or r_root in resolved.parents:
                    return True
            except Exception:
                continue
        return False


settings = Settings()
