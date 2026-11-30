# 🚀 Blender Remote Asset Library Template

A turnkey, zero-identifier starter template for hosting free, self-updating remote asset libraries for **Blender 5.2+** (`5.2 LTS`, `5.3`, and newer) using **GitHub Pages**—complete with a **15-second bootstrap wizard**, **privacy-safe clean-room project harvester**, **optional auto-catalogs**, SHA-256 validation, and a live searchable web gallery.

---

## ✨ What You Get Out of the Box

* **15-Second New-PC Bootstrap (`--init`):** Clone the repo on a fresh machine, run `python publish.py`, answer a few quick prompts (library name, author, optional auto-catalogs, and optional Blender projects folder), and start publishing immediately.
* **Zero-Backend GitHub Pages Hosting:** Streams `.blend` files and `.webp` previews directly to Blender's Asset Browser using Blender's native `asset_listing` format (`_asset-library-meta.json` + `_v1/`).
* **Two Asset Workflows (Manual Drop or Project Harvester):** Drop `.blend` files straight into `assets/`, *or* point `publish.py` at your main working Blender projects folder and selectively extract marked assets into tiny, standalone `.blend` files.
* **Privacy-First Binary Scrubbing:** Keeps your local working directories, project filenames, PNG render paths (`tEXt` chunks), and client paths out of GitHub (including wiping Blender's 1024-byte C filepath buffers inside packed `.blend` files).
* **Optional Auto-Catalogs & Smart Tagging:** Opt in during setup (`auto_catalogs: true`) to automatically build a deterministic UUIDv5 `blender_assets.cats.txt` hierarchy and normalize tags, or leave it off to organize catalogs manually inside Blender.
* **Dynamic Searchable Web Gallery (`index.html`):** Auto-brands itself from `_asset-library-meta.json` and lets visitors search assets, filter by catalog, preview thumbnails, and copy your library URL in one click.
* **Automated CI & Validation (`--validate`):** Catches broken hashes, missing `.nojekyll`, unindexed `.blend` files, or embedded local drive paths before they go live.

---

## 🛠️ Quick Start Guide (For Creators & New PCs)

### Step 1: Create & Clone Your Repository
1. Click **"Use this template"** on GitHub to create a copy under your own account.
2. Clone your repository locally:
   ```bash
   git clone https://github.com/<YOUR-USERNAME>/<YOUR-REPO-NAME>.git
   cd <YOUR-REPO-NAME>
   ```

### Step 2: Run the 15-Second Bootstrap Setup
Run:
```bash
python publish.py --init
```
*(Or simply run `python publish.py`—it launches the wizard automatically on first run!)*

The wizard configures:
1. **Public Metadata (`_asset-library-meta.json`):** Library Name, Author/Studio Name, Website URL, and optional Email.
2. **Optional Auto-Catalogs (`.publish.local.json`):** Whether to auto-generate a structured `blender_assets.cats.txt` tree (`Models`, `Geometry Nodes`, `Shaders`, `Compositor`, `Other`) and normalize tags.
3. **Optional Project Harvester (`.publish.local.json`):** Your local Blender working projects folder, any third-party/study subfolders to exclude (e.g., `Other Creators`), and an optional local Markdown report path.

### Step 3: Add Assets (Choose Either Workflow)

#### Option A — Clean-Room Project Harvester (Recommended)
Keep working normally in your main Blender projects folder (with heavy scenes, cameras, client files, and scratch meshes):
1. Right-click any Material, Geometry Node group, Shader group, Model, or Collection in Blender and click **Mark as Asset** (give the datablock a clean public name).
2. Preview candidates anytime with `python publish.py --scan`.
3. Run `python publish.py` (or `Ctrl + Shift + B` in VS Code) to pick which assets to extract, scrub, index, and push.

#### Option B — Direct Drop into `assets/`
Save `.blend` files directly into `assets/Materials/`, `assets/GeometryNodes/`, `assets/Models/`, `assets/Brushes/`, or custom subfolders.
> **Tip:** Run `python publish.py --scrub-existing --build-only` anytime to clean-room repackage manually saved `.blend` files in `assets/`—stripping scene clutter and embedded `C:\Users\...` paths automatically.

### Step 4: Enable GitHub Pages
1. Open your repository on GitHub and go to **Settings → Pages**.
2. Under **Build and deployment → Source**, choose **Deploy from a branch**.
3. Select branch **`main`** and folder **`/(root)`**, then click **Save**.
4. Your live Blender library URL & web gallery will be:
   ```text
   https://<YOUR-USERNAME>.github.io/<YOUR-REPO-NAME>/
   ```

---

## 🔍 How the Interactive Project Harvester Works

When one or more source folders are registered in `.publish.local.json`, `publish.py` performs an incremental scan (caching file timestamps and sizes in gitignored `.harvest-state.json` so untouched projects aren't re-opened):

```text
[+] Project scan summary (42 source .blend files tracked, 7 excluded study file(s) skipped): 2 new, 1 updated, 5 up to date, 0 already in library, 3 ignored.

Potential new/updated marked assets (local paths shown for your review only):
  [1] NEW     Material        "Iridescent Glass"   (source: GlassStudy/v3.blend) -> assets/Materials/iridescent-glass.blend
  [2] NEW     Geometry Nodes  "Cable Generator"    (source: AlleyScene.blend)     -> assets/GeometryNodes/cable-generator.blend
  [3] UPDATE  Material        "Brushed Brass"      (source: BrassTest.blend)      -> assets/Materials/brushed-brass.blend

Select assets to harvest:
  * Numbers (e.g. 1,2 or 7-12) : harvest chosen & remember the rest as ignored
  * all                        : harvest all listed
  * none                       : harvest none & remember all listed as ignored
  * ignore <nums>              : ignore specific numbers only (keep others for later)
  * only <nums>                : harvest chosen without ignoring the rest
  * later (or press Enter)     : skip for now without ignoring
Choice:
```

* **`1,2`** or **`7-12`** — Extract and publish the chosen items, and **automatically remember any unselected items from that list as ignored** so you aren't asked about them again.
* **`all`** — Extract all listed candidates.
* **`none`** — Harvest nothing and **remember all listed candidates as ignored** (great for skipping downloaded study files).
* **`Enter`** or **`later`** — Skip for now without ignoring (they will appear again on the next run).
* **`only 1,2`** — Extract `1` and `2` *without* marking the rest as ignored.
* **`ignore 3`** — Ignore only item `3` while keeping other items for later (`--reset-ignored` clears the ignore list anytime).
* **`--exclude-dir "<subfolder>"`** — Permanently skip a folder of third-party/learning `.blend` files from ever being scanned.

---

## 🔒 How Data Privacy Is Protected

Working project folders often contain client names, personal drive paths, and unrelated scene objects. The pipeline protects your privacy across five layers:

1. **Gitignored Local Config & State:** `.publish.local.json`, `.harvest-state.json`, `LOCAL_WORKFLOW.md`, and `AGENTS.md` are in `.gitignore` and verified untracked by `--validate`.
2. **Public Datablock Slugs Only:** Extracted `.blend` files are named strictly after the asset datablock's own name (e.g., `assets/Materials/iridescent-glass.blend`), never your source folder or project filename.
3. **Clean-Room Isolation (`libraries.load` + `libraries.write`):** Only the chosen asset datablock and its direct dependencies are loaded into an empty factory-startup Blender session—leaving cameras, lights, render output paths, and unrelated meshes behind.
4. **C-Buffer & PNG Metadata Scrubbing:** Packed textures, fonts, and sounds have their 1024-byte C filepath buffers overwritten with `//packed/<safe-name>`, and packed PNGs have Blender's `tEXt`/`iTXt`/`zTXt` render-path chunks stripped cleanly.
5. **Strict Binary Leak Gate:** Both harvesting and `--validate` decompress `.blend` payloads (Zstd) and abort if any drive path (`C:\...`, `G:\...`) or forbidden source string exists anywhere in the repository.

---

## 📥 How to Install in Blender (For End Users)

Share these steps with anyone connecting to your library:

1. In Blender **5.2+**, go to **Edit → Preferences → Asset Libraries**.
2. Click the **`+`** icon and select **Add Remote Asset Library**.
3. Enter your library details:
   * **Name:** `<Your Library Name>`
   * **URL:** `https://<YOUR-USERNAME>.github.io/<YOUR-REPO-NAME>/`
4. Open the **Asset Browser** (`Shift + F1`) and choose your library from the top-left dropdown.

### Import Method (`APPEND` Default)
In Blender 5.x, remote libraries default to **Pack** (locked library links) unless an asset specifies otherwise. By default, `publish.py` stamps `preferred_import_method = APPEND` on assets that haven't configured one, so dragging assets while the Asset Browser is on **Follow Asset or Preferences** brings in unlocked, editable datablocks automatically. Pass `--keep-import-method` if you prefer leaving import preferences untouched.

---

## 🧰 CLI Reference & VS Code Tasks

| Command | Purpose |
| :--- | :--- |
| `python publish.py` | Full interactive workflow: bootstrap on first run, harvest menu, optional auto-catalogs, index/thumbnail build, validation, and git push. |
| `python publish.py --init` | Re-run the interactive bootstrap setup wizard anytime. |
| `python publish.py --scan` | Dry-run scan of configured `--harvest-dir` folders; lists new/updated marked assets without modifying repo files. |
| `python publish.py --harvest-dir "<path>"` | Registers a local Blender projects folder in `.publish.local.json` and scans it. |
| `python publish.py --exclude-dir "<subfolder>"` | Excludes a third-party or study subfolder from scans (saved in `.publish.local.json`). |
| `python publish.py --no-harvest` | Skips scanning external project folders and builds directly from `assets/`. |
| `python publish.py --scrub-existing` | Clean-room repackages existing `.blend` files in `assets/` to strip hidden local paths and scene clutter. |
| `python publish.py --reclassify` | Re-runs keyword catalog routing (when `auto_catalogs` is enabled) even on already-categorized assets. |
| `python publish.py --reset-ignored` | Clears ignored harvest items in `.harvest-state.json`. |
| `python publish.py --include-existing` | Shows marked project assets even if an asset with the same name already exists in `_v1/`. |
| `python publish.py --build-only` | Builds `_v1/` JSON indexes, exports `.webp` thumbnails, and validates locally without `git commit`/`push`. |
| `python publish.py --pack-external` | Packs any unpacked external images, fonts, or sounds into `.blend` files inside `assets/`. |
| `python publish.py --keep-import-method` | Leaves existing `preferred_import_method` settings untouched instead of defaulting unset assets to `APPEND`. |
| `python publish.py --prefer-lts` | Prefers the newest installed Blender LTS release (`>= 5.2`) over newer non-LTS releases. |
| `python publish.py --blender-version 5.3` | Targets a specific installed Blender minor version (`--blender <path>` and `BLENDER_BIN` env var also supported). |
| `python publish.py --validate` | Pure-Python check of `.nojekyll`, JSON schemas, SHA-256 hashes, thumbnails, `.blend` coverage, and binary privacy (runs in CI). |
| `python publish.py --non-interactive` | Skips interactive prompts (uses default commit message unless `-m "..."` is passed). |

**VS Code Tasks (`.vscode/tasks.json`):**
* **Initialize / Configure Library** (`python publish.py --init`)
* **Publish Blender Asset Library** (`Ctrl + Shift + B` default)
* **Scan Projects for New Assets (Dry Run)**
* **Build Asset Library (Local Only)**
* **Validate Asset Library Index**

---

## ⚠️ Hosting Limits & Troubleshooting

* **GitHub 100 MiB Limit & Why Not Git LFS:** GitHub rejects pushes containing files `>= 100 MiB`, and `publish.py` warns automatically if any `.blend` exceeds `50 MiB`. Do **not** track `.blend` files with Git LFS for standard GitHub Pages, because GitHub Pages serves the small text LFS pointer instead of the raw binary `.blend` asset.
* **Missing `_v1/` on GitHub Pages (404 errors):** Ensure the 0-byte `.nojekyll` **file** remains at the repository root so GitHub Pages serves underscore-prefixed files (`_asset-library-meta.json`, `_v1/`).
* **Previewing `index.html` Locally:** Opening `index.html` via `file://` blocks `fetch()` due to browser CORS rules. Run `python -m http.server 8000` in the repo root and visit `http://localhost:8000/` to test the live web gallery locally.

---

## 📂 Repository Structure

```text
blender-remote-template/
├── .github/
│   └── workflows/
│       └── validate.yml        # Automated CI check on push & PR
├── .vscode/
│   └── tasks.json              # VS Code init, publish, scan, local-build, and validate tasks
├── _v1/
│   └── asset-index.json        # Generated remote library index
├── assets/
│   ├── Brushes/                # Sculpt & texture brushes (.blend)
│   ├── GeometryNodes/          # Modifiers & procedural node rigs (.blend)
│   ├── Materials/              # Shaders & surface setups (.blend)
│   └── Models/                 # Props, kits, and assemblies (.blend)
├── .gitignore                  # Blocks .blend1 backups, temp scripts, and local harvest configs
├── .nojekyll                   # Required so GitHub Pages serves _v1/ & _asset-library-meta.json
├── _asset-library-meta.json    # Library name, contact info, and API version pointer
├── ARCHITECTURE.md             # Protocol, privacy scrubbing & Blender LTS/5.3+ versioning guide
├── index.html                  # Dynamic searchable web preview & setup card
├── LICENSE                     # MIT License (template code; creators retain asset rights)
├── publish.py                  # Bootstrap, harvester, Blender 5.2+ indexer, validator & git sync
└── README.md
```

For details on the remote asset protocol, clean-room binary scrubbing, and upgrading across Blender versions (`5.2 LTS`, `5.3`, and beyond), see **[ARCHITECTURE.md](ARCHITECTURE.md)**.
