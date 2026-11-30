# 🚀 Blender Remote Asset Library Template

A turnkey starter template for hosting free, self-updating remote asset libraries for **Blender 5.2+** (`5.2 LTS`, `5.3`, and newer) using **GitHub Pages**.

> **Live Example Built From This Architecture:** [Augury 3D Asset Library](https://augury-b.github.io/blender-assets/) ([repo](https://github.com/augury-b/blender-assets))

---

## 🛠️ Quick Start Guide (For Creators)

### 1. Generate Your Repository
Click the green **"Use this template"** button on GitHub to create a copy under your own account.

### 2. Add Assets & Build Locally
1. Clone your new repository locally:
   ```bash
   git clone https://github.com/<YOUR-USERNAME>/<YOUR-REPO-NAME>.git
   cd <YOUR-REPO-NAME>
   ```

2. Drop your `.blend` files into the `assets/` subfolders (`assets/Materials/`, `assets/GeometryNodes/`, `assets/Models/`, `assets/Brushes/`, or custom subfolders).
   > **Tip:** Enable **File → External Data → Automatically Pack Resources** in Blender before saving, or run `python publish.py --pack-external` so textures/fonts are bundled inside your `.blend` files.

3. Run the publisher script:
   ```bash
   python publish.py
   ```
   *(Or press **`Ctrl + Shift + B`** in VS Code to run the default build task.)*

   On first run, `publish.py` walks you through setting your **Library Name**, **Author/Studio**, and **URL** in `_asset-library-meta.json`, checks your `.blend` files, stamps `APPEND` as the default import method for unset assets, generates `_v1/` JSON indexes and `.webp` thumbnails, validates everything, and pushes to GitHub.

### 3. Enable GitHub Pages
1. Go to your repository on GitHub and navigate to **Settings → Pages**.
2. Under **Build and deployment → Source**, select **Deploy from a branch**.
3. Choose branch **`main`** and folder **`/(root)`**, then click **Save**.
4. Your live library URL (and searchable web gallery!) will be:
   ```text
   https://<YOUR-USERNAME>.github.io/<YOUR-REPO-NAME>/
   ```

---

## 📥 How to Install in Blender (For Users)

Share these steps with anyone who wants to connect to your library:

1. In Blender **5.2+**, go to **Edit → Preferences → Asset Libraries**.
2. Click the **`+`** icon and select **Add Remote Asset Library**.
3. Enter your library details:
   * **Name:** `<Your Library Name>`
   * **URL:** `https://<YOUR-USERNAME>.github.io/<YOUR-REPO-NAME>/`
4. Open the **Asset Browser** (`Shift + F1`) and select your library from the top-left dropdown.

### Import Method
By default, `publish.py` stamps `preferred_import_method = APPEND` on assets that haven't set one, so dragging assets into a scene brings in an independent, editable copy automatically. You can override this per asset in Blender's Asset Browser or pass `--keep-import-method` to `publish.py`.

---

## 🧰 CLI Options & VS Code Tasks

* `python publish.py --build-only` — Build `_v1/` index, export thumbnails, and validate locally without committing or pushing.
* `python publish.py --pack-external` — Automatically pack any unpacked external images, fonts, or sounds into `.blend` files.
* `python publish.py --keep-import-method` — Leave each asset's `preferred_import_method` untouched.
* `python publish.py --prefer-lts` — Prefer the newest installed Blender LTS release (e.g., `5.2 LTS`) over newer non-LTS releases (`5.3+`).
* `python publish.py --blender-version 5.3` or `--blender <path>` — Target a specific Blender executable (`BLENDER_BIN` env var is also supported).
* `python publish.py --validate` — Verify `.nojekyll`, JSON schemas, SHA-256 hashes, thumbnails, and `.blend` coverage without launching Blender (also runs automatically in `.github/workflows/validate.yml`).

> **File Size Note:** GitHub rejects files `>= 100 MiB`, and Git LFS pointer files do not stream raw `.blend` binaries over standard GitHub Pages. `publish.py` warns automatically if any `.blend` exceeds `50 MiB`.

---

## 📂 Repository Structure

```text
blender-remote-template/
├── .github/
│   └── workflows/
│       └── validate.yml        # Automated CI check on push & PR
├── .vscode/
│   └── tasks.json              # VS Code build, local-build, and validate tasks
├── _v1/
│   └── asset-index.json        # Generated remote library index
├── assets/
│   ├── Brushes/                # Sculpt & texture brushes (.blend)
│   ├── GeometryNodes/          # Modifiers & procedural node rigs (.blend)
│   ├── Materials/              # Shaders & surface setups (.blend)
│   └── Models/                 # Props, kits, and assemblies (.blend)
├── .gitignore                  # Blocks .blend1 backup files & temp scripts
├── .nojekyll                   # Required so GitHub Pages serves _v1/ & _asset-library-meta.json
├── _asset-library-meta.json    # Library name, contact info, and API version pointer
├── ARCHITECTURE.md             # Protocol & Blender LTS/5.3+ versioning guide
├── index.html                  # Dynamic searchable web preview & setup card
├── publish.py                  # Cross-platform Blender 5.2+ indexer, validator & git sync
└── README.md
```

For details on the remote asset protocol, customizing catalog automation, and upgrading across Blender versions (`5.2 LTS`, `5.3`, and beyond), see **[ARCHITECTURE.md](ARCHITECTURE.md)**.
