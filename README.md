# Elegoo Centauri Carbon 2 (CC2 + CANVAS) 3MF Converter & Manyfold Sync

A self-hosted web application and CLI that converts `.3mf` projects from **Bambu Studio**, **OrcaSlicer**, **Creality Print**, **Anycubic Slicer Next**, **PrusaSlicer / SuperSlicer**, **UltiMaker Cura**, and CAD exports into native **ElegooSlicer 1.5.x / OrcaSlicer 2.4.2** projects for the **Elegoo Centauri Carbon 2 (0.4 mm nozzle) + 4-Slot CANVAS**—and provides an integrated **3D Preview + AI Metadata Review + Tus Upload** pipeline to your **Manyfold** 3D model library.

---

## Table of Contents
1. [Key Features](#key-features)
2. [Security Notice](#security-notice)
3. [Installation Guide](#installation-guide)
   - [Option A: Docker Compose (Recommended)](#option-a-docker-compose-recommended)
   - [Option B: Local Python Installation (Linux / macOS / Windows)](#option-b-local-python-installation-linux--macos--windows)
4. [Configuration Guide](#configuration-guide)
   - [Web UI Settings (`Settings`)](#web-ui-settings-settings)
   - [Environment Variables (`.env`)](#environment-variables-env)
   - [Setting Up Manyfold OAuth 2.0 Credentials](#setting-up-manyfold-oauth-20-credentials)
   - [Finding & Mounting Manyfold's SQLite Database](#finding--mounting-manyfolds-sqlite-database)
   - [Connecting an AI Server (Ollama or OpenWebUI)](#connecting-an-ai-server-ollama-or-openwebui)
5. [User Guide](#user-guide)
   - [Tab 1: Convert Files & Archives](#tab-1-convert-files--archives)
   - [Tab 2: Conversion Jobs & Reports](#tab-2-conversion-jobs--reports)
   - [Tab 3: Upload to Manyfold & 3D Preview Window](#tab-3-upload-to-manyfold--3d-preview-window)
   - [CLI Usage](#cli-usage)
6. [Development & Testing](#development--testing)
7. [License](#license)

---

## Key Features
- **Hybrid Design-Intent Mapping**: Matches the nearest CC2 0.4 mm process preset (`0.12mm Fine`, `0.16mm Optimal`, `0.20mm Standard`, `0.20mm Strength`, `0.24mm Draft`, `0.28mm Extra Draft`), carries over walls, top/bottom shells, infill, supports, brim, seam, ironing, fuzzy skin, and per-object modifiers, and enforces CC2 machine dynamics.
- **Full Elegoo `@ECC2` Filament Taxonomy**: Maps Bambu, Creality, Prusa, Cura, and Generic filaments while preserving original hex colors and triangle-level `paint_color` data.
- **CC2 + CANVAS Safety Gate**: Clamps layer heights, line widths, bed temperatures (`<= 110 °C`), and volumetric flow rates, warning when >4 filaments require manual swaps.
- **Unified File & Archive Pipeline**: Handles loose `.3mf`, `.stl`, and `.obj` files as well as `.zip`, `.rar` (including RAR5), and `.7z` archives (nested up to depth 3), repackaging `.rar`/`.7z` to `.zip` for Manyfold.
- **Interactive 3D Preview Window**: Side-by-side Three.js WebGL viewer (`Reset`, `Wire`, `Spin`, orbit/zoom/pan) for `.stl`, `.obj`, `.3mf`, images, and cleaned `README` text—including browsing inside `.zip` archives.
- **Smart Metadata & Manyfold Upload**: Extracts `.3mf` tags, `datapackage.json`, `README`/PDF/HTML clues (with URL fallback and encoding/ASCII cleanup), enforces Manyfold-approved SPDX licenses on AI suggestions, translates non-English titles/descriptions to English via Ollama/OpenWebUI, supports WAL-safe live Manyfold tag lookup, and uploads via OAuth 2.0 + Tus 1.0.0.

---

## Security Notice
> **Important**: By default (`CC2_ADMIN_TOKEN` unset), all `/api/*` endpoints are unauthenticated for convenient home-LAN use. **Do not expose this service directly to the internet or untrusted networks** without either:
> 1. Setting a strong `CC2_ADMIN_TOKEN` in `.env` (enforced across all `/api/*` routes; the Web UI prompts for the token and stores it in an `HttpOnly`, `SameSite=Strict` cookie), **or**
> 2. Placing it behind an authenticated reverse proxy (Authelia, Authentik, Cloudflare Access, etc.).
>
> Outbound URLs (`MANYFOLD_URL`, `OLLAMA_URL`, `OPENWEBUI_URL`) are restricted to loopback, private LAN IPs, `*.local`, `host.docker.internal`, or hostnames explicitly listed in `CC2_ALLOWED_OUTBOUND_HOSTS`. Stored Manyfold and OpenWebUI credentials are origin-bound and automatically cleared if their target URL changes, preventing credential exfiltration.

---

## Installation Guide

### Option A: Docker Compose (Recommended)

**Prerequisites**: Docker and Docker Compose v2+.

1. **Clone the repository**:
   ```bash
   git clone https://github.com/knottyau75/3mf-Converter.git
   cd 3mf-Converter
   ```

2. **Create your `.env` file**:
   ```bash
   cp .env.example .env
   ```
   Edit `.env` to configure:
   - Host directories: `MODELS_HOST_DIR`, `MANYFOLD_LIBRARIES_HOST_DIR`, `MANYFOLD_CONFIG_HOST_DIR`
   - Container URLs: Remember that inside a Docker container, `localhost` refers to **the converter container itself**, not your host machine. Point `MANYFOLD_URL`, `OLLAMA_URL`, and `OPENWEBUI_URL` to your server's LAN IP (e.g. `http://192.168.1.50:3214`), `http://host.docker.internal:3214`, or a Docker Compose service name (adding any custom service name to `CC2_ALLOWED_OUTBOUND_HOSTS`).
   - `CC2_ADMIN_TOKEN` (recommended if accessible beyond a private LAN).

3. **Create local directories** (if using the default `./models` / `./data` mounts):
   ```bash
   mkdir -p data models/converted/uploads manyfold-libraries manyfold-config
   ```

4. **Build and start the container**:
   ```bash
   docker compose up -d --build
   ```

5. **Verify it is running**:
   - Open `http://<your-server-ip>:8090` in your browser.
   - Health check endpoint: `http://<your-server-ip>:8090/healthz`.

> **Note**: The Docker image bundles `unrar`, `unar`, `p7zip-full`, and local Three.js assets so `.rar` (including RAR5), `.7z`, and 3D previews work offline.

---

### Option B: Local Python Installation (Linux / macOS / Windows)

**Prerequisites**: Python 3.11+ (plus `unrar`/`7z` on `PATH` if extracting `.rar` archives).

1. **Clone and create a virtual environment**:
   ```bash
   git clone https://github.com/knottyau75/3mf-Converter.git
   cd 3mf-Converter
   python -m venv .venv
   # Linux/macOS:
   source .venv/bin/activate
   # Windows PowerShell:
   .\.venv\Scripts\Activate.ps1
   ```

2. **Install runtime dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

3. **Windows Local Environment Example** (PowerShell):
   On Windows, `ALLOWED_ROOTS` uses `;` as the path separator so drive letters like `C:\` are preserved:
   ```powershell
   $env:DATA_DIR = "C:\3mf-converter\data"
   $env:ALLOWED_ROOTS = "C:\3DModels;D:\ManyfoldLibraries"
   $env:UPLOADS_CONVERTED_DIR = "C:\3DModels\converted\uploads"
   $env:MANYFOLD_URL = "http://192.168.1.50:3214"
   $env:OLLAMA_URL = "http://127.0.0.1:11434"
   $env:CC2_ADMIN_TOKEN = "replace-with-a-strong-token"
   uvicorn cc2conv.web.app:app --host 127.0.0.1 --port 8090
   ```

4. **Linux/macOS Local Run**:
   ```bash
   uvicorn cc2conv.web.app:app --host 0.0.0.0 --port 8090
   ```

---

## Configuration Guide

### Web UI Settings (`Settings`)
Click **Settings** (or the **Manyfold** / **AI Server** status pills) in the top-right header to configure connections at runtime:

- **Manyfold Tab**: Internal URL, Public Browser URL (defaults to Internal URL if blank), OAuth Client ID & Secret (masked once saved; automatically cleared if you change the Manyfold URL), Libraries Mount, SQLite DB Path, plus **Test Connection**.
- **AI Server Tab**: OpenWebUI URL, Direct Ollama URL, OpenWebUI Email/Password Sign-In or API Key (with option to clear stored key), Text Model, Vision Model, and Enable Vision toggle.
- **Storage & Paths Tab**: `ALLOWED_ROOTS`, `UPLOADS_CONVERTED_DIR`, and `WORKERS` (`1–32`).

Click **Save Settings** to validate all fields atomically and persist them to `DATA_DIR/app_config.json` (and OpenWebUI credentials exclusively to `DATA_DIR/ai_config.json`) with `0600` permissions on POSIX. Invalid fields abort the save with no partial updates. Changing `WORKERS` dynamically creates a new background thread pool for subsequent jobs while allowing any currently running jobs to finish safely.

---

### Environment Variables (`.env`)

| Variable | Default | Description |
|---|---|---|
| `PUID` / `PGID` | `1000` / `1000` | Container UID/GID in `compose.yaml` |
| `PORT` | `8090` | Host port mapped to container port `8090` |
| `TZ` | `UTC` | Container timezone |
| `DATA_DIR` | `./data` (`/app/data` in Docker) | Persistent storage for job DB (`cc2_jobs.sqlite3`) and runtime config (`app_config.json`, `ai_config.json`) |
| `CC2_ADMIN_TOKEN` | *(empty)* | Shared admin token enforcing auth on all `/api/*` routes (`X-Admin-Token`, `Authorization: Bearer`, or UI session cookie) |
| `CC2_ALLOWED_OUTBOUND_HOSTS` | *(empty)* | Comma-separated allow-list of non-private or Docker service hostnames allowed for Manyfold / AI URLs |
| `MODELS_HOST_DIR` | `./models` | Host path mounted to `MODELS_CONTAINER_DIR` in `compose.yaml` |
| `MODELS_CONTAINER_DIR` | `/data/models` | Container mount path for models. **Warning**: if you change this, also update `ALLOWED_ROOTS` and `UPLOADS_CONVERTED_DIR` or server browsing will break |
| `ALLOWED_ROOTS` | `/data/models:/libraries` | Allow-listed roots for Server Browser & previews (`:` on Linux/Docker, `;` on Windows) |
| `UPLOADS_CONVERTED_DIR` | `/data/models/converted/uploads` | Staging folder for browser uploads |
| `MANYFOLD_LIBRARIES_HOST_DIR` | `./manyfold-libraries` | Host path to Manyfold libraries mounted at `MANYFOLD_LIBRARIES_MOUNT` |
| `MANYFOLD_CONFIG_HOST_DIR` | `./manyfold-config` | Host path containing Manyfold's SQLite DB (and `-wal`/`-shm` files), mounted read-only at `/manyfold-config` |
| `MANYFOLD_LIBRARIES_MOUNT` | `/libraries` | Container path to Manyfold libraries (optional fallback for tag scan & existing-model detection) |
| `MANYFOLD_DB_PATH` | `/manyfold-config/manyfold.sqlite3` | Container path to Manyfold's SQLite DB for live tag lookup |
| `MANYFOLD_URL` | `http://host.docker.internal:3214` (`http://localhost:3214` outside Docker) | Manyfold API base URL |
| `MANYFOLD_PUBLIC_URL` | *(falls back to `MANYFOLD_URL`)* | Public URL used for browser links ("Open Manyfold" / "View in Manyfold") |
| `MANYFOLD_CLIENT_ID` | *(empty)* | Manyfold OAuth2 Application Client ID |
| `MANYFOLD_CLIENT_SECRET` | *(empty)* | Manyfold OAuth2 Application Client Secret |
| `MANYFOLD_OAUTH_SCOPES` | `public read write upload` | OAuth scopes requested during token exchange |
| `OLLAMA_URL` | `http://host.docker.internal:11434` (`http://localhost:11434` outside Docker) | Direct Ollama endpoint |
| `OPENWEBUI_URL` | `http://host.docker.internal:8080` (`http://localhost:8080` outside Docker) | OpenWebUI endpoint (checked before direct Ollama) |
| `OPENWEBUI_API_KEY` | *(empty)* | Optional OpenWebUI Bearer token |
| `OLLAMA_TEXT_MODEL` | `qwen2.5-coder:14b` | Model for metadata extraction & English translation |
| `OLLAMA_VISION_MODEL` | `qwen2.5vl:7b` | Vision model (used when `AI_VISION_ENABLED=1`) |
| `AI_VISION_ENABLED` | `0` | Set to `1` to enable vision-model image hints by default |
| `WORKERS` | `4` | Background conversion worker thread count (`1–32`) |

---

### Setting Up Manyfold OAuth 2.0 Credentials
1. Log in to your **Manyfold** web UI as an administrator.
2. Go to **Settings → Applications** (or `/oauth/applications`) and click **New Application**.
3. Give it a name (e.g. `CC2 Converter`) and select scopes **`public`**, **`read`**, **`write`**, and **`upload`** (`public read write upload`).
   - *Note*: The converter uses OAuth 2.0 **Client Credentials** flow, which does not use a redirect URI. If Manyfold's web form requires a value in the Redirect URI field, enter `urn:ietf:wg:oauth:2.0:oob`.
   - *(Optional: add `delete` only if running `tests/verify_live_e2e.py`.)*
4. Copy the generated **UID (`Client ID`)** and **Secret (`Client Secret`)** into `.env` or **Settings → Manyfold**, then click **Test Connection**.

---

### Finding & Mounting Manyfold's SQLite Database
Live tag lookup reads Manyfold's SQLite database directly in read-only mode (with a fallback scan of `datapackage.json` files under `MANYFOLD_LIBRARIES_MOUNT`):

1. Locate Manyfold's SQLite file inside your Manyfold container—commonly `/config/manyfold.sqlite3` or `/data/production.sqlite3` (check with `docker exec manyfold find /config /data -name '*.sqlite3'`).
2. Point `MANYFOLD_CONFIG_HOST_DIR` in `.env` to the host directory containing that `.sqlite3` file and set `MANYFOLD_DB_PATH` to `/manyfold-config/<filename>.sqlite3`.
3. **WAL Mode Permissions**: Manyfold runs SQLite in WAL mode, which stores recent writes in `<db>-wal` and `<db>-shm` alongside the `.sqlite3` file. Ensure the host directory and those sidecar files are readable by the converter container's `PUID:PGID` (and note that mounting the directory read-only works only if `-shm` already exists and is readable; otherwise SQLite falls back cleanly to scanning `datapackage.json` and logs a warning).

---

### Connecting an AI Server (Ollama or OpenWebUI)
AI enrichment is **optional**—rule-based extraction always works without it. When connected, the AI improves Titles, translates non-English READMEs/titles into clean English Descriptions, chooses from your existing Manyfold Collections & Tags, and restricts license suggestions to Manyfold-approved SPDX IDs.

- **Direct Ollama**: Set `OLLAMA_URL` to a reachable address (e.g. `http://192.168.1.50:11434`, `http://host.docker.internal:11434`, or a Docker service name added to `CC2_ALLOWED_OUTBOUND_HOSTS`) and set `OLLAMA_TEXT_MODEL`.
- **OpenWebUI**: Set `OPENWEBUI_URL` and either sign in via **Settings → AI Server** or paste an API key.

---

## User Guide

### Tab 1: Convert Files & Archives
- **Upload Files or Folder (Left Card)**: Drag and drop or click to choose `.3mf`, `.stl`, `.obj` files, `.zip` / `.rar` / `.7z` archives, or click **Select Folder**.
- **Server Folder Browser (Right Card)**: Browse directories inside `ALLOWED_ROOTS`, click **Scan Folder** to dry-run and preview actions, then click **Convert Selected** (or **Convert Ready Files** in the scan preview).

### Tab 2: Conversion Jobs & Reports
- Monitor live job progress in **Recent Conversion Batches** (automatically synchronized as jobs complete), click **Refresh**, or click **Clear Completed** to remove completed jobs and temporary browser-uploaded staging files.
- Click **Inspect Reports** to inspect per-file status, **Details** (carried settings, clamped flow/temperatures, warnings, filament slots), **Download**, or **Download Batch (.zip)**.
- Select items and click **Send to Manyfold**.

### Tab 3: Upload to Manyfold & 3D Preview Window
- **Left Column (Metadata Form)**: Review confidence badges (**High**, **Medium**, **AI Suggestion**), choose a **Collection**, search/add **Tags**, pick an approved **SPDX License**, verify **Source URL**, and edit the **Description**.
- **Right Column (Preview Window)**: Auto-loads the first 3D model under 50 MB (or prompts for larger meshes). Use **Reset**, **Wire**, and **Spin**, and click any file in **Package Files** (including `.stl`, `.obj`, `.3mf`, images, and cleaned `README` text inside `.zip` archives) to inspect it while editing metadata.
- Click **Upload to Manyfold** to upload files via Tus and attach metadata. Browser-staged upload batches are automatically cleaned up after a successful upload.

### CLI Usage
Recursion is enabled by default for directories; pass `--no-recursive` to scan only the top-level directory. Use `--dry-run` (optionally with `--json`) to inspect what would be converted without writing files:

```bash
# Convert a single 3MF, ZIP, RAR, or 7Z file
python -m cc2conv.cli convert /path/to/model.3mf

# Convert all supported files in a directory recursively (default)
python -m cc2conv.cli convert /path/to/models

# Convert only the top-level directory without recursing into subfolders
python -m cc2conv.cli convert /path/to/models --no-recursive

# Dry-run / inspect targets without writing output (add --json for machine-readable output)
python -m cc2conv.cli convert /path/to/models --dry-run --json
```

---

## Development & Testing

Install development dependencies (includes `pytest`, kept out of production `requirements.txt`):
```bash
pip install -r requirements-dev.txt
```

Run bytecode compilation check and unit/API tests:
```bash
python -m compileall -q cc2conv
pytest -q
```

- **Binary Test Fixtures**: Large sample `.3mf` files under `tests/fixtures/` are gitignored and not committed to the repository. On a fresh clone, golden-fixture tests automatically skip cleanly while all unit, security, XML, WAL, config, archive, and API tests run and pass.
- To run the golden-fixture tests locally, place sample `.3mf` files (`bambu_motormounts.3mf`, `elegoo_walker_holder.3mf`, `prusa_multicolor_spider.3mf`, `freecad_plain.3mf`, and optionally `creality_axolotl.3mf`) in `tests/fixtures/` and re-run `pytest -q`.

---

## License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see the [LICENSE](LICENSE) file for details.
