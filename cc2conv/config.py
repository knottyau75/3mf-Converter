"""Configuration settings for CC2 3MF Converter."""

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
from typing import Any


def _parse_roots(raw: str) -> list[Path]:
    sep = ";" if ";" in raw else ":"
    roots: list[Path] = []
    for p in raw.split(sep):
        p = p.strip()
        if p:
            roots.append(Path(p))
    return roots


@dataclass
class Settings:
    allowed_roots: list[Path] = field(default_factory=list)
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get("DATA_DIR", "./data")).resolve())
    uploads_converted_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("UPLOADS_CONVERTED_DIR", "/data/models/converted/uploads"))
    )
    manyfold_url: str = field(default_factory=lambda: os.environ.get("MANYFOLD_URL", "http://localhost:3214").rstrip("/"))
    manyfold_public_url: str = field(
        default_factory=lambda: os.environ.get("MANYFOLD_PUBLIC_URL", "").rstrip("/")
    )
    manyfold_client_id: str = field(default_factory=lambda: os.environ.get("MANYFOLD_CLIENT_ID", ""))
    manyfold_client_secret: str = field(default_factory=lambda: os.environ.get("MANYFOLD_CLIENT_SECRET", ""))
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
    workers: int = field(default_factory=lambda: int(os.environ.get("WORKERS", "4")))
    ai_vision_enabled: bool = field(
        default_factory=lambda: os.environ.get("AI_VISION_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")
    )
    max_zip_depth: int = 3
    max_zip_members: int = 5000
    max_zip_uncompressed_bytes: int = 4 * 1024 * 1024 * 1024  # 4 GB
    max_zip_ratio: float = 200.0

    def __post_init__(self):
        if not self.allowed_roots:
            raw = os.environ.get("ALLOWED_ROOTS", "/data/models:/libraries")
            self.allowed_roots = _parse_roots(raw)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.load_runtime_config()

    @property
    def runtime_config_path(self) -> Path:
        return self.data_dir / "app_config.json"

    def effective_manyfold_public_url(self) -> str:
        return (self.manyfold_public_url or self.manyfold_url).rstrip("/")

    def apply_updates(self, updates: dict[str, Any]) -> None:
        if "manyfold_url" in updates and str(updates["manyfold_url"]).strip():
            self.manyfold_url = str(updates["manyfold_url"]).strip().rstrip("/")
        if "manyfold_public_url" in updates:
            self.manyfold_public_url = str(updates["manyfold_public_url"]).strip().rstrip("/")
        if "manyfold_client_id" in updates:
            self.manyfold_client_id = str(updates["manyfold_client_id"]).strip()
        if "manyfold_client_secret" in updates and str(updates["manyfold_client_secret"]).strip():
            self.manyfold_client_secret = str(updates["manyfold_client_secret"]).strip()
        if "manyfold_libraries_mount" in updates and str(updates["manyfold_libraries_mount"]).strip():
            self.manyfold_libraries_mount = Path(str(updates["manyfold_libraries_mount"]).strip())
        if "manyfold_db_path" in updates and str(updates["manyfold_db_path"]).strip():
            self.manyfold_db_path = Path(str(updates["manyfold_db_path"]).strip())
        if "ollama_url" in updates and str(updates["ollama_url"]).strip():
            self.ollama_url = str(updates["ollama_url"]).strip().rstrip("/")
        if "openwebui_url" in updates and str(updates["openwebui_url"]).strip():
            self.openwebui_url = str(updates["openwebui_url"]).strip().rstrip("/")
        if "openwebui_api_key" in updates and str(updates["openwebui_api_key"]).strip():
            self.openwebui_api_key = str(updates["openwebui_api_key"]).strip()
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
            try:
                w = int(updates["workers"])
                if 1 <= w <= 32:
                    self.workers = w
            except Exception:
                pass

    def load_runtime_config(self) -> None:
        cfg_file = self.runtime_config_path
        if not cfg_file.exists():
            return
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self.apply_updates(data)
        except Exception:
            pass

    def save_runtime_config(self, updates: dict[str, Any]) -> dict[str, Any]:
        existing: dict[str, Any] = {}
        if self.runtime_config_path.exists():
            try:
                raw = json.loads(self.runtime_config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    existing = raw
            except Exception:
                existing = {}

        # Merge updates without clobbering stored secrets when blank
        for k, v in updates.items():
            if k in ("manyfold_client_secret", "openwebui_api_key") and not str(v or "").strip():
                continue
            existing[k] = v

        self.apply_updates(existing)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_config_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
        return self.get_sanitized_config()

    def get_sanitized_config(self) -> dict[str, Any]:
        sep = ";" if os.name == "nt" else ":"
        return {
            "manyfold_url": self.manyfold_url,
            "manyfold_public_url": self.effective_manyfold_public_url(),
            "manyfold_client_id": self.manyfold_client_id,
            "has_manyfold_secret": bool(self.manyfold_client_secret),
            "manyfold_libraries_mount": str(self.manyfold_libraries_mount),
            "manyfold_db_path": str(self.manyfold_db_path),
            "ollama_url": self.ollama_url,
            "openwebui_url": self.openwebui_url,
            "has_openwebui_api_key": bool(self.openwebui_api_key),
            "ollama_text_model": self.ollama_text_model,
            "ollama_vision_model": self.ollama_vision_model,
            "ai_vision_enabled": self.ai_vision_enabled,
            "allowed_roots": sep.join(str(r) for r in self.allowed_roots),
            "uploads_converted_dir": str(self.uploads_converted_dir),
            "workers": self.workers,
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
