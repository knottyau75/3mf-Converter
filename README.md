# Elegoo Centauri Carbon 2 (CC2 + CANVAS) 3MF Converter & Manyfold Sync

A self-hosted 3D model processing pipeline built for **Elegoo Centauri Carbon 2 (CC2)** owners. It accepts single files (`.3mf`, `.stl`, `.obj`) as well as compressed archives (`.zip`, `.rar`, `.7z`) and converts them into native **ElegooSlicer / OrcaSlicer** projects tuned for the **Elegoo CC2 + 4-Slot CANVAS**. Once processed, it can repackage your models for **Manyfold**, automatically populating model metadata using built-in `README` and file parsing or an optional external AI model (Ollama / OpenWebUI)—while letting you select and reuse tags that already exist in your Manyfold library.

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
- **Unified File & Archive Pipeline**: Handles loose `.3mf`, `.stl`, and `.obj` files as well as `.zip`, `.rar` (including RAR5 when `unrar` is available), and `.7z` archives (nested up to depth 3), repackaging `.rar`/`.7z` to `.zip` for Manyfold. Encrypted/password-protected archives are rejected, and archives/3MFs are bounded by default limits of 5,000 members, 4 GiB uncompressed/streamed bytes, and 200x compression ratio (browser uploads default to 512 MiB / 200 files / 4 concurrent uploads).
- **Interactive 3D Preview Window**: Side-by-side Three.js WebGL viewer (`Reset`, `Wire`, `Spin`, orbit/zoom/pan) for `.stl`, `.obj`, `.3mf`, images, and cleaned `README` text—including browsing inside `.zip` archives (auto-loads models under 50 MB; preview backend enforces a 200 MiB file limit).
- **Smart Metadata & Manyfold Upload**: Extracts `.3mf` tags, `datapackage.json` (including ZIP-embedded), `README`/PDF/HTML clues (with URL fallback and encoding/ASCII cleanup), enforces Manyfold-approved SPDX licenses on AI suggestions, translates non-English READMEs/low-confidence titles to English via Ollama/OpenWebUI (high-confidence 3MF/datapackage titles and descriptions are preserved as authoritative), supports WAL-safe live Manyfold tag lookup, and uploads via OAuth 2.0 + Tus 1.0.0.

---

## Security Notice
> **Important**: By default (`CC2_ADMIN_TOKEN` unset), all `/api/*` endpoints are unauthenticated for convenient home-LAN use. **Do not expose this service directly to the internet or untrusted networks** without either:
> 1. Setting a strong `CC2_ADMIN_TOKEN` in `.env` (enforced across all `/api/*` routes; the Web UI prompts for the token and stores it in an `HttpOnly`, `SameSite=Strict` cookie), **or**
> 2. Placing it behind an authenticated reverse proxy (Authelia, Authentik, Cloudflare Access, etc.).
>
> **Cookie `Secure` flag & TLS reverse proxies**: The admin session cookie is marked `Secure` **only when the app itself receives HTTPS directly** (`request.url.scheme == "https"`). Because the app does not blindly trust `X-Forwarded-Proto`, when running behind a TLS-terminating reverse proxy (where the app sees HTTP) the cookie will not be marked `Secure` unless your reverse proxy adds/rewrites the `Secure` attribute on `Set-Cookie` headers or terminates TLS and forwards HTTPS to the upstream.
>
> **Outbound URL restrictions**: Runtime `POST /api/config` updates for `MANYFOLD_URL`, `OLLAMA_URL`, and `OPENWEBUI_URL` permit only loopback, RFC1918/ULA private IPs, mDNS `*.local` hostnames (while rejecting lookalike public suffixes), `host.docker.internal`, and hosts explicitly listed in `CC2_ALLOWED_OUTBOUND_HOSTS`. Link-local and cloud-metadata addresses (`169.254.169.254`, `fe80::/10`, `fd00:ec2::254`, and IPv4-mapped IPv6 equivalents) are always rejected, and outbound HTTP clients for Manyfold and AI do not follow redirects. Startup environment variables and manual `app_config.json` edits are treated as trusted administrative configuration. Stored Manyfold and OpenWebUI credentials are origin-bound and automatically cleared if their target URL changes, preventing credential exfiltration.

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
   - **Linux / macOS (bash)**:
     ```bash
     cp .env.example .env
     ```
   - **Windows (PowerShell)**:
     ```powershell
     Copy-Item .env.example .env
     ```
   Edit `.env` to configure:
   - `PUID` and `PGID`: `compose.yaml` runs the container as `${PUID:-1000}:${PGID:-1000}`. On Linux, set `PUID` to `$(id -u)` and `PGID` to `$(id -g)` so the container matches the owner of your bind-mounted directories (a root-owned bind mount will cause startup to fail when creating `DATA_DIR/cc2_jobs.sqlite3`).
   - Host directories: `MODELS_HOST_DIR`, `MANYFOLD_LIBRARIES_HOST_DIR`, `MANYFOLD_CONFIG_HOST_DIR`
   - Container URLs: Remember that inside a Docker container, `localhost` refers to **the converter container itself**, not your host machine. Point `MANYFOLD_URL`, `OLLAMA_URL`, and `OPENWEBUI_URL` to your server's LAN IP (e.g. `http://192.168.1.50:3214`), `http://host.docker.internal:3214`, or a Docker Compose service name (adding any custom service name to `CC2_ALLOWED_OUTBOUND_HOSTS`).
   - `CC2_ADMIN_TOKEN` (recommended if accessible beyond a private LAN).

3. **Create local directories (and set ownership on Linux)** before running `docker compose up`:
   - **Linux / macOS (bash)**:
     ```bash
     mkdir -p data models/converted/uploads manyfold-libraries manyfold-config
     chown -R "$(id -u):$(id -g)" data models manyfold-libraries manyfold-config
     ```
     *(If you omit `mkdir` on Linux, Docker auto-creates missing bind mounts as `root:root`, causing SQLite initialization in `data/` to fail with a permission error.)*
   - **Windows (PowerShell)**:
     ```powershell
     New-Item -ItemType Directory -Force data, models/converted/uploads, manyfold-libraries, manyfold-config | Out-Null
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
   - **Linux / macOS (bash)**:
     ```bash
     git clone https://github.com/knottyau75/3mf-Converter.git
     cd 3mf-Converter
     python3 -m venv .venv
     source .venv/bin/activate
     pip install -r requirements.txt
     ```
   - **Windows (PowerShell)**:
     ```powershell
     git clone https://github.com/knottyau75/3mf-Converter.git
     cd 3mf-Converter
     python -m venv .venv
     .\.venv\Scripts\Activate.ps1
     pip install -r requirements.txt
     ```

2. **Linux / macOS Local Run (bash)**:
   When `/data/models` does not exist and `UPLOADS_CONVERTED_DIR` / `ALLOWED_ROOTS` are unset, local runs default to `DATA_DIR/uploads` and `CWD:DATA_DIR/uploads` so startup and uploads are writable without root permissions. Note that `uvicorn` does not load `.env` automatically unless `--env-file .env` is passed. You can also export paths explicitly:
   ```bash
   mkdir -p "$HOME/3mf-converter/data" "$HOME/3DModels/converted/uploads"
   export DATA_DIR="$HOME/3mf-converter/data"
   export ALLOWED_ROOTS="$HOME/3DModels:$HOME/ManyfoldLibraries"
   export UPLOADS_CONVERTED_DIR="$HOME/3DModels/converted/uploads"
   export MANYFOLD_URL="http://127.0.0.1:3214"
   export OLLAMA_URL="http://127.0.0.1:11434"
   export CC2_ADMIN_TOKEN="replace-with-a-strong-token"
   uvicorn cc2conv.web.app:app --host 127.0.0.1 --port 8090
   ```

3. **Windows Local Run (PowerShell)**:
   On Windows, `ALLOWED_ROOTS` uses `;` as the path separator so drive letters like `C:\` are preserved. If `ALLOWED_ROOTS` is left unset on Windows, it falls back to the current working directory.
   ```powershell
   $env:DATA_DIR = "C:\3mf-converter\data"
   $env:ALLOWED_ROOTS = "C:\3DModels;D:\ManyfoldLibraries"
   $env:UPLOADS_CONVERTED_DIR = "C:\3DModels\converted\uploads"
   $env:MANYFOLD_URL = "http://192.168.1.50:3214"
   $env:OLLAMA_URL = "http://127.0.0.1:11434"
   $env:CC2_ADMIN_TOKEN = "replace-with-a-strong-token"
   uvicorn cc2conv.web.app:app --host 127.0.0.1 --port 8090
   ```

---

## Configuration Guide

### Web UI Settings (`Settings`)
Click **Settings** (or the **Manyfold** / **AI Server** status pills) in the top-right header to configure connections at runtime:

- **Manyfold Tab**: **Enable Manyfold integration** checkbox (uncheck to disable the Upload to Manyfold page and buttons even when credentials are saved; the page and buttons also auto-disable whenever Internal URL, OAuth Client ID, or Client Secret are not filled out), Internal URL, Public Browser URL (leave blank to use the Internal URL—stays blank when saved so "Open Manyfold" follows Internal URL changes), OAuth Client ID & Secret (masked once saved; automatically cleared if you change the Manyfold URL), Libraries Mount, SQLite DB Path, plus **Test Connection**.
- **AI Server Tab**: OpenWebUI URL, Direct Ollama URL, OpenWebUI Email/Password Sign-In or API Key (with option to clear stored key), Text Model, Vision Model, and Enable Vision toggle.
- **Storage & Paths Tab**: `ALLOWED_ROOTS`, `UPLOADS_CONVERTED_DIR`, and `WORKERS` (`1–32`).

Click **Save Settings** to validate all fields atomically and persist them to `DATA_DIR/app_config.json` (and OpenWebUI credentials exclusively to `DATA_DIR/ai_config.json`) with `0600` permissions on POSIX. Invalid fields abort the save with no partial updates. Changing `WORKERS` dynamically creates a new background thread pool for subsequent jobs while allowing any currently running jobs to finish safely.

> **Configuration Precedence**: Values saved from the Settings UI into `DATA_DIR/app_config.json` (and OpenWebUI credentials in `DATA_DIR/ai_config.json`) **override `.env` on the next startup**. Changing `.env` alone will not undo a setting that was saved from the UI. To reset to `.env` defaults, delete `DATA_DIR/app_config.json` (and/or `DATA_DIR/ai_config.json`) and restart, or update and re-save the setting in the Settings UI.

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
| `ALLOWED_ROOTS` | `/data/models:/libraries` (non-Windows) / current working directory (Windows) | Allow-listed roots for Server Browser & previews (`:` on Linux/Docker, `;` on Windows). See `/libraries` warning below. |
| `UPLOADS_CONVERTED_DIR` | `/data/models/converted/uploads` | Staging folder for browser uploads (container path default; set a host path for local Linux/macOS runs) |
| `MANYFOLD_LIBRARIES_HOST_DIR` | `./manyfold-libraries` | Host path to Manyfold libraries mounted at `MANYFOLD_LIBRARIES_MOUNT` |
| `MANYFOLD_CONFIG_HOST_DIR` | `./manyfold-config` | Host path containing Manyfold's SQLite DB (and `-wal`/`-shm` files), mounted read-only at `/manyfold-config` |
| `MANYFOLD_LIBRARIES_MOUNT` | `/libraries` | Container path to Manyfold libraries (optional fallback for tag scan & existing-model detection) |
| `MANYFOLD_DB_PATH` | `/manyfold-config/manyfold.sqlite3` | Container path to Manyfold's SQLite DB for live tag lookup |
| `MANYFOLD_ENABLED` | `1` | Set to `0` (or uncheck in Settings) to disable the Upload to Manyfold tab and buttons |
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

> **Warning about `/libraries` in `ALLOWED_ROOTS`**: By default, `ALLOWED_ROOTS` includes `/libraries` and `compose.yaml` mounts `${MANYFOLD_LIBRARIES_HOST_DIR}:/libraries` **read-write** so you can convert existing library models in place if desired. Converting inside `/libraries` writes `<name> - CC2.3mf` directly into your Manyfold library directory. For a safer layout where browsing and conversion only touch your staging area, set `ALLOWED_ROOTS=/data/models` and leave `MANYFOLD_LIBRARIES_MOUNT=/libraries` strictly for tag-scan fallback and existing-model detection.

---

### Setting Up Manyfold OAuth 2.0 Credentials
1. Log in to your **Manyfold** web UI as an administrator.
2. Go to **Settings → Applications** (or `/oauth/applications`) and click **New Application**.
3. Give it a name (e.g. `CC2 Converter`) and select scopes **`public`**, **`read`**, **`write`**, and **`upload`** (`public read write upload`).
   - *Note*: The converter uses OAuth 2.0 **Client Credentials** flow, which does not use a redirect URI. If Manyfold's web form requires a value in the Redirect URI field, enter `urn:ietf:wg:oauth:2.0:oob`.
   - *(Optional: add `delete` only if running `tests/verify_live_e2e.py`. If `CC2_ADMIN_TOKEN` is enabled on the converter, export `CC2_ADMIN_TOKEN` in your shell before running `tests/verify_live_e2e.py` so it authenticates via `X-Admin-Token`.)*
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
- **Left Column (Metadata Form)**: Review confidence badges (**3MF / datapackage**, **README / Path**, **AI Suggestion**, **Missing**), choose a **Collection**, search/add **Tags**, pick an approved **SPDX License**, verify **Source URL**, and edit the **Description**.
- **Right Column (Preview Window)**: Auto-loads the first 3D model under 50 MB (or prompts for larger meshes). Use **Reset**, **Wire**, and **Spin**, and click any file in **Package Files** (including `.stl`, `.obj`, `.3mf`, images, and cleaned `README` text inside `.zip` archives) to inspect it while editing metadata.
- Click **Upload to Manyfold** to upload files via Tus and attach metadata. Uploaded browser-staged files are removed after a successful upload; a staged batch directory is only removed once no running jobs or remaining unselected model files remain inside it.

### CLI Usage
The CLI supports `.3mf`, `.stl`, `.obj`, `.zip`, `.rar`, `.7z`, and folders. Recursion is enabled by default for directories; pass `--no-recursive` to scan only the top-level directory, `--force` / `-f` to re-convert even if `- CC2` output already exists, `--output` / `-o` to specify an explicit output file path for a single file, and `--dry-run` (optionally with `--json`) to inspect targets without writing files:

```bash
# Convert a single .3mf, .stl, .obj, .zip, .rar, or .7z file
python -m cc2conv.cli convert /path/to/model.3mf

# Convert a single file to an explicit output path and overwrite existing output
python -m cc2conv.cli convert /path/to/model.3mf -o /path/to/custom-cc2.3mf --force

# Convert all supported files in a directory recursively (default)
python -m cc2conv.cli convert /path/to/models

# Force re-conversion on only the top-level directory without recursing
python -m cc2conv.cli convert /path/to/models --no-recursive -f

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

- **Binary Test Fixtures & Compatibility Scope**: Large sample `.3mf` files under `tests/fixtures/` are gitignored and not committed to the repository. On a fresh clone without fixtures, golden-fixture tests as well as the 7z/RAR repackaging and loose/ZIP preview tests that look up `tests/fixtures/bambu_motormounts.3mf` skip cleanly, while all synthetic unit, security, geometry, XML, WAL, config, archive, and API tests run and pass. Note: compatibility with OrcaSlicer, Anycubic Slicer Next, SuperSlicer, RAR5 extraction, and ElegooSlicer desktop import is verified via structural/unit tests when those external binaries/fixtures are absent.
- **Profile Bundle Regeneration**: `scripts/build_profile_bundle.py` requires ElegooSlicer/OrcaSlicer profiles (and `ELEGOO_KEYS_FILE` if outside standard install paths) and refuses to overwrite `cc2_profiles_bundle.json` if machine, process, or filament results are empty.
- **Live E2E Script**: `tests/verify_live_e2e.py` supports `CC2_URL`, `MANYFOLD_URL`, `CC2_ADMIN_TOKEN`, and `MANYFOLD_OAUTH_SCOPES` (needs `delete` for cleanup).
- To run the golden-fixture tests locally, place sample `.3mf` files (`bambu_motormounts.3mf`, `elegoo_walker_holder.3mf`, `prusa_multicolor_spider.3mf`, `freecad_plain.3mf`, and optionally `creality_axolotl.3mf`) in `tests/fixtures/` and re-run `pytest -q`.

---

## License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for details.
