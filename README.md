# Elegoo Centauri Carbon 2 (CC2 + CANVAS) 3MF Converter & Manyfold Sync

A self-hosted web application and CLI that converts `.3mf` projects from **Bambu Studio**, **OrcaSlicer**, **Creality Print**, **Anycubic Slicer Next**, **PrusaSlicer / SuperSlicer**, **UltiMaker Cura**, and CAD exports into native **ElegooSlicer 1.5.x / OrcaSlicer 2.4.2** projects for the **Elegoo Centauri Carbon 2 (0.4 mm nozzle) + 4-Slot CANVAS**—and provides an integrated **3D Preview + AI Metadata Review + Tus Upload** pipeline to your **Manyfold** 3D model library.

---

## Table of Contents
1. [Key Features](#key-features)
2. [Installation Guide](#installation-guide)
   - [Option A: Docker Compose (Recommended)](#option-a-docker-compose-recommended)
   - [Option B: Local Python Installation](#option-b-local-python-installation)
3. [Configuration Guide](#configuration-guide)
   - [Web UI Settings (`⚙️ Settings`)](#web-ui-settings--settings)
   - [Environment Variables (`.env`)](#environment-variables-env)
   - [Setting Up Manyfold OAuth 2.0 Credentials](#setting-up-manyfold-oauth-20-credentials)
   - [Connecting an AI Server (Ollama or OpenWebUI)](#connecting-an-ai-server-ollama-or-openwebui)
4. [User Guide](#user-guide)
   - [Tab 1: Convert Files, Folders & Archives](#tab-1-convert-files-folders--archives)
   - [Tab 2: Conversion Jobs & Reports](#tab-2-conversion-jobs--reports)
   - [Tab 3: 3D Preview Window & Upload to Manyfold](#tab-3-3d-preview-window--upload-to-manyfold)
   - [CLI Usage](#cli-usage)

---

## Key Features
- **Hybrid Design-Intent Mapping**: Matches the nearest CC2 0.4 mm process preset (`0.12mm Fine`, `0.16mm Optimal`, `0.20mm Standard`, `0.20mm Strength`, `0.24mm Draft`, `0.28mm Extra Draft`), carries over walls, top/bottom shells, infill, supports, brim, seam, ironing, fuzzy skin, and per-object modifiers, and enforces CC2 machine dynamics.
- **Full Elegoo `@ECC2` Filament Taxonomy**: Maps Bambu, Creality, Prusa, Cura, and Generic filaments (`PLA Basic`, `PLA Matte`, `PLA Silk`, `PLA-CF`, `PETG HF`, `PETG-CF`, `ABS`, `ASA`, `PAHT-CF`, `TPU`, etc.) while keeping original hex colors and triangle-level `paint_color` data.
- **CC2 + CANVAS Safety Gate**: Clamps layer heights, line widths, bed temperatures (`<= 110 °C`), and volumetric flow rates, warning when >4 filaments require manual swaps.
- **Unified File & Archive Pipeline**: Handles loose `.3mf`, `.stl`, and `.obj` files as well as `.zip`, `.rar`, and `.7z` archives (including nested archives up to depth 3). Repackages `.rar`/`.7z` to `.zip` so Manyfold always receives `.zip` or loose files.
- **Interactive 3D Preview Window**: Side-by-side Three.js WebGL viewer (`orbit`, `zoom`, `wireframe`, `spin`, `reset`) for `.stl`, `.obj`, `.3mf`, images, and cleaned `README` text—even inside `.zip` archives.
- **Smart Metadata & Manyfold Upload**: Extracts embedded `.3mf` tags, `datapackage.json`, `README`/PDF/HTML clues (including `Source URL` fallback and ASCII/encoding cleanup), restricts AI license suggestions to Manyfold-approved SPDX IDs, translates non-English descriptions/titles to English via Ollama/OpenWebUI, provides live Manyfold tag lookup, and uploads via OAuth 2.0 + Tus 1.0.0.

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
   Edit `.env` to set your host volume paths (`MODELS_HOST_DIR`, `MANYFOLD_LIBRARIES_HOST_DIR`, `MANYFOLD_CONFIG_HOST_DIR`), Manyfold URL/OAuth keys, and optional AI Server URL. (You can also configure URLs, OAuth keys, AI settings, and paths from the Web UI later.)

3. **Create local directories** (if using the default `./models` / `./data` mounts):
   ```bash
   mkdir -p data models/converted/uploads
   ```

4. **Build and start the container**:
   ```bash
   docker compose up -d --build
   ```

5. **Verify it is running**:
   - Open `http://<your-server-ip>:8090` in your browser.
   - Health check endpoint: `http://<your-server-ip>:8090/healthz`.

> **Note**: The Docker image automatically includes official `unrar`, `unar`, `p7zip-full`, and bundled Three.js assets so `.rar` (including RAR5), `.7z`, and 3D previews work out of the box with no external internet dependency.

---

### Option B: Local Python Installation

**Prerequisites**: Python 3.11+ (plus `unrar`/`7z` installed on your `PATH` if extracting `.rar` archives).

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

2. **Install dependencies**:
   ```bash
   pip install -r requirements.txt
   ```

3. **Run the web server**:
   ```bash
   uvicorn cc2conv.web.app:app --host 0.0.0.0 --port 8090
   ```

---

## Configuration Guide

### Web UI Settings (`⚙️ Settings`)
Click **⚙️ Settings** (or the **Manyfold** / **AI Server** status pills) in the top-right header at any time to configure the app without restarting the container:

- **Manyfold Tab**:
  - **Manyfold Internal URL**: URL the converter backend uses to reach Manyfold (e.g. `http://192.168.1.50:3214` or `http://manyfold:3214`).
  - **Manyfold Public Browser URL**: URL used for "Open Manyfold" links in your browser (defaults to Internal URL if left blank).
  - **OAuth Client ID & Client Secret**: Credentials from Manyfold's OAuth Application settings. Secrets are masked in the UI and preserved if left blank on subsequent saves.
  - **Manyfold Libraries Mount & SQLite DB Path**: Optional read-only mounts used for instant live tag lookup and existing-model detection.
  - Click **🔌 Test Manyfold** to verify OAuth2 token acquisition and API connectivity.
- **AI Server Tab**:
  - **OpenWebUI URL** / **Direct Ollama URL**: Point to your OpenWebUI (`:8080`) or Ollama (`:11434`) instance.
  - Sign in with OpenWebUI Email/Password or paste an API key (Ollama requires no key).
  - **Text Model** / **Vision Model** and **Enable Vision** toggle.
- **Storage & Paths Tab**:
  - **Allowed Browse Roots**: Directories visible in the Tab 1 Server Browser (`:`-separated on Linux/Docker, `;`-separated on Windows).
  - **Uploads Staging Directory**: Temporary folder where browser-uploaded batches are converted before Manyfold upload (auto-cleaned after upload to Manyfold).
  - **Worker Threads**: Background conversion concurrency (`1–32`).

Settings saved in the UI are persisted to `DATA_DIR/app_config.json` (and `DATA_DIR/ai_config.json`) and take effect immediately.

---

### Environment Variables (`.env`)

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8090` | Host port mapped to container port `8090` |
| `DATA_DIR` | `./data` (`/app/data` in Docker) | Persistent storage for job DB (`jobs.db`) and runtime config (`app_config.json`) |
| `ALLOWED_ROOTS` | `/data/models:/libraries` | Allow-listed paths for the Server Browser & preview endpoints |
| `UPLOADS_CONVERTED_DIR` | `/data/models/converted/uploads` | Staging folder for browser uploads |
| `MANYFOLD_URL` | `http://localhost:3214` | Manyfold API base URL |
| `MANYFOLD_PUBLIC_URL` | *(same as `MANYFOLD_URL`)* | Public URL for browser links to Manyfold |
| `MANYFOLD_CLIENT_ID` | *(empty)* | Manyfold OAuth2 Application Client ID |
| `MANYFOLD_CLIENT_SECRET` | *(empty)* | Manyfold OAuth2 Application Client Secret |
| `MANYFOLD_LIBRARIES_MOUNT` | `/libraries` | Path to Manyfold's library folder inside container (optional) |
| `MANYFOLD_DB_PATH` | `/manyfold-config/manyfold.sqlite3` | Path to Manyfold SQLite DB for live tag counts (optional, read-only) |
| `OLLAMA_URL` | `http://localhost:11434` | Direct Ollama endpoint |
| `OPENWEBUI_URL` | `http://localhost:8080` | OpenWebUI endpoint (checked before direct Ollama) |
| `OPENWEBUI_API_KEY` | *(empty)* | Optional OpenWebUI Bearer token |
| `OLLAMA_TEXT_MODEL` | `qwen2.5-coder:14b` | Model used for metadata extraction & English translation |
| `OLLAMA_VISION_MODEL` | `qwen2.5vl:7b` | Vision model (used when `AI_VISION_ENABLED=1`) |
| `AI_VISION_ENABLED` | `0` | Set to `1` to send preview images to the vision model |
| `WORKERS` | `4` | Number of background conversion worker threads |

---

### Setting Up Manyfold OAuth 2.0 Credentials
1. Log in to your **Manyfold** web UI as an administrator.
2. Go to **Settings → Applications** (or `/oauth/applications`) and click **New Application**.
3. Give it a name (e.g. `CC2 Converter`), set the Redirect URI to `urn:ietf:wg:oauth:2.0:oob` (client credentials flow is used), and select scopes **`public`**, **`read`**, **`write`**, and **`upload`** (`public read write upload`). *(Optional: add `delete` only if running `tests/verify_live_e2e.py`.)*
4. Copy the generated **UID (`Client ID`)** and **Secret (`Client Secret`)** into `.env` or the **⚙️ Settings → Manyfold** modal in the app.

---

### Connecting an AI Server (Ollama or OpenWebUI)
AI enrichment is **optional**—rule-based extraction always works without it. When connected, the AI improves Titles, generates clean English Descriptions (translating German/Russian/Spanish/French/Chinese READMEs), picks from your existing Manyfold Collections & Tags, and selects only Manyfold-approved SPDX licenses.

- **Direct Ollama**: Ensure Ollama is reachable from the converter container (e.g. `http://192.168.1.50:11434` or `http://host.docker.internal:11434`) and set `OLLAMA_URL` + `OLLAMA_TEXT_MODEL`.
- **OpenWebUI**: Set `OPENWEBUI_URL` and either sign in via **⚙️ Settings → AI Server** or provide an API key.

---

## User Guide

### Tab 1: Convert Files, Folders & Archives
- **Browser Upload (Left Panel)**:
  - Drag and drop or click to choose `.3mf`, `.stl`, `.obj` files, `.zip` / `.rar` / `.7z` archives, or an entire folder (including `README`, images, and `datapackage.json`).
  - `.3mf` files are converted to `<name> - CC2.3mf` (or `<archive> - CC2.zip` for archives containing `.3mf`).
  - Loose `.stl` / `.obj` files and STL-only `.rar`/`.7z` archives pass through cleanly (repackaged to `.zip` for `.rar`/`.7z`) so everything enters the same Manyfold review pipeline.
- **Server Folder Browser (Right Panel)**:
  - Browse directories inside `ALLOWED_ROOTS`, click **🔍 Scan & Preview** to see what will be converted or skipped, and run **⚡ Convert / Prepare Selected**.

### Tab 2: Conversion Jobs & Reports
- Watch live job progress, inspect **Details** (carried settings, clamped flow/temperatures, warnings, filament slots), and download individual `- CC2.3mf` / `- CC2.zip` files or **Download All (.zip)**.
- Select any completed items and click **🚀 Send Selected to Manyfold Review**.
- Use **🗑 Clear Completed Jobs** to clean up finished jobs and temporary browser-uploaded staging files.

### Tab 3: 3D Preview Window & Upload to Manyfold
- **Left Column (Metadata Form)**:
  - Review confidence badges (**High** from 3MF/datapackage, **Medium** from README/path, **AI Suggestion**).
  - Select an existing **Collection** or create a new one, pick from **Live Manyfold Tags** (or type new tags + `Enter`), choose an **Approved SPDX License**, verify **Source URL**, and edit the **Description**.
- **Right Column (Interactive 3D Preview Window)**:
  - Automatically loads the first 3D model under 50 MB (or prompts for larger meshes).
  - Drag to rotate, scroll to zoom, right-drag to pan, and use **Reset**, **Wire**, or **Spin**.
  - Click any entry in the **Package Files** list—including `.stl`, `.obj`, `.3mf`, images, and cleaned `README` text **inside `.zip` archives**—to inspect it while editing metadata.
- Click **🚀 Confirm & Upload to Manyfold** to upload files via Tus and attach metadata. Uploaded browser-staged files are automatically cleared from the app once Manyfold confirms the upload.

### CLI Usage
You can also convert files or directories directly from the command line:
```bash
# Convert a single 3MF file
python -m cc2conv.cli convert /path/to/model.3mf

# Convert all 3MF/ZIP/RAR/7Z files in a folder recursively
python -m cc2conv.cli convert /path/to/models --recursive

# Inspect a 3MF without writing output
python -m cc2conv.cli inspect /path/to/model.3mf
```

---

## License

This project is licensed under the **GNU Affero General Public License v3.0 (AGPL-3.0)** — see the [LICENSE](LICENSE) file for details.
