from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import urllib.parse
import uuid

try:
    from compression import zstd as _zstd  # Python 3.14+ stdlib
except ImportError:
    _zstd = None

MIN_BLENDER_VERSION = (5, 2)
MAX_SAFE_GITHUB_BYTES = 95 * 1024 * 1024
WARN_LARGE_FILE_BYTES = 50 * 1024 * 1024

LOCAL_CONFIG_FILE = ".publish.local.json"
HARVEST_STATE_FILE = ".harvest-state.json"
PRIVATE_LOCAL_FILES = (
    LOCAL_CONFIG_FILE,
    HARVEST_STATE_FILE,
    "LOCAL_WORKFLOW.md",
    "AGENTS.md",
)

CATALOG_NAMESPACE = uuid.UUID("6ba7b810-9dad-11d1-80b4-00c04fd430c8")

_VERSION_RE = re.compile(r"Blender\s+(\d+)\.(\d+)(?:\.(\d+))?")
_DRIVE_PATH_RE = re.compile(
    rb"[A-Za-z]:[\\/][A-Za-z0-9 _.\-()]+(?:[\\/][A-Za-z0-9 _.\-\\/()]+|\.[A-Za-z0-9]{2,5})"
)

_GENERIC_FOLDER_NAMES = {
    "assets",
    "materials",
    "material",
    "models",
    "model",
    "geometrynodes",
    "geometry nodes",
    "compositor",
    "shaders",
    "shader",
    "nodegroups",
    "node groups",
    "brushes",
    "worlds",
    "animations",
    "blender",
    "projects",
    "textures",
}


@dataclass(frozen=True)
class BlenderInstallation:
    """Discovered Blender installation meeting the minimum version requirement."""

    path: Path
    version: tuple[int, int, int]
    is_lts: bool
    raw_banner: str


@dataclass
class HarvestCandidate:
    """Marked asset discovered in a local source project."""

    asset_key: str
    source_path: Path
    source_rel: str
    source_mtime_ns: int
    collection_attr: str
    id_type: str
    node_tree_type: str | None
    asset_name: str
    dest_rel_path: str
    status: str  # "NEW" or "UPDATE"
    source_dir: Path


def configure_stdio() -> None:
    """Ensure UTF-8 console output does not fail on Windows codepages."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


def slugify(value: str) -> str:
    """Convert an arbitrary asset name into a safe lowercase filename stem."""
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", normalized.lower()).strip("-")
    return cleaned or "asset"


def probe_blender(candidate: Path | str) -> BlenderInstallation | None:
    """Inspect a Blender executable candidate and return metadata if >= 5.2."""
    candidate_str = str(candidate)
    candidate_path = Path(candidate_str)

    if candidate_path.is_file():
        resolved = candidate_path.resolve()
    else:
        which_path = shutil.which(candidate_str)
        if not which_path:
            return None
        resolved = Path(which_path).resolve()

    try:
        res = subprocess.run(
            [str(resolved), "--version"],
            capture_output=True,
            text=True,
            timeout=15,
            shell=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if res.returncode != 0:
        return None

    first_line = (res.stdout or "").splitlines()[0].strip() if res.stdout else ""
    match = _VERSION_RE.search(first_line)
    if not match:
        return None

    major, minor, patch = (
        int(match.group(1)),
        int(match.group(2)),
        int(match.group(3) or 0),
    )
    if (major, minor) < MIN_BLENDER_VERSION:
        return None

    is_lts = bool(re.search(r"\bLTS\b", first_line))
    return BlenderInstallation(
        path=resolved,
        version=(major, minor, patch),
        is_lts=is_lts,
        raw_banner=first_line,
    )


def _collect_candidate_paths() -> list[Path | str]:
    """Collect platform-specific Blender binary candidates without hardcoding versions."""
    candidates: list[Path | str] = []

    which_blender = shutil.which("blender")
    if which_blender:
        candidates.append(Path(which_blender))

    if sys.platform == "win32":
        roots = [
            os.environ.get("ProgramFiles"),
            os.environ.get("ProgramFiles(x86)"),
            os.environ.get("LocalAppData"),
        ]
        for base in roots:
            if not base:
                continue
            base_path = Path(base)
            foundation_dirs = [
                base_path / "Blender Foundation",
                base_path / "Programs" / "Blender Foundation",
            ]
            for fdir in foundation_dirs:
                if fdir.is_dir():
                    for entry in fdir.glob("Blender*"):
                        exe = entry / "blender.exe"
                        if exe.is_file():
                            candidates.append(exe)

        prog_x86 = os.environ.get("ProgramFiles(x86)")
        if prog_x86:
            steam_exe = (
                Path(prog_x86) / "Steam" / "steamapps" / "common" / "Blender" / "blender.exe"
            )
            if steam_exe.is_file():
                candidates.append(steam_exe)

        scoop_exe = Path.home() / "scoop" / "apps" / "blender" / "current" / "blender.exe"
        if scoop_exe.is_file():
            candidates.append(scoop_exe)

    elif sys.platform == "darwin":
        for app_root in (Path("/Applications"), Path.home() / "Applications"):
            if app_root.is_dir():
                for app in app_root.glob("Blender*.app"):
                    exe = app / "Contents" / "MacOS" / "Blender"
                    if exe.is_file():
                        candidates.append(exe)

    else:
        for linux_path in (
            Path("/usr/bin/blender"),
            Path("/usr/local/bin/blender"),
            Path("/snap/bin/blender"),
            Path("/var/lib/flatpak/exports/bin/org.blender.Blender"),
        ):
            if linux_path.is_file():
                candidates.append(linux_path)

    return candidates


def _parse_major_minor(version_str: str) -> tuple[int, int]:
    parts = version_str.strip().split(".")
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        raise ValueError(f"Expected X.Y format for --blender-version, got: {version_str!r}")
    return int(parts[0]), int(parts[1])


def find_blender_binary(
    explicit_blender: str | None = None,
    target_version: str | None = None,
    prefer_lts: bool = False,
) -> BlenderInstallation:
    """Discover a compatible Blender 5.2+ executable dynamically."""
    if explicit_blender:
        inst = probe_blender(explicit_blender)
        if not inst:
            print(
                f"[-] Specified --blender binary is invalid or older than "
                f"{MIN_BLENDER_VERSION[0]}.{MIN_BLENDER_VERSION[1]}: {explicit_blender}"
            )
            sys.exit(1)
        return inst

    env_blender = os.environ.get("BLENDER_BIN", "").strip()
    if env_blender:
        inst = probe_blender(env_blender)
        if not inst:
            print(
                f"[-] BLENDER_BIN environment variable is invalid or older than "
                f"{MIN_BLENDER_VERSION[0]}.{MIN_BLENDER_VERSION[1]}: {env_blender}"
            )
            sys.exit(1)
        return inst

    seen_paths: set[Path] = set()
    installations: list[BlenderInstallation] = []

    for candidate in _collect_candidate_paths():
        inst = probe_blender(candidate)
        if inst and inst.path not in seen_paths:
            seen_paths.add(inst.path)
            installations.append(inst)

    if target_version:
        wanted = _parse_major_minor(target_version)
        installations = [i for i in installations if i.version[:2] == wanted]

    if not installations:
        req = (
            f"Blender {target_version}"
            if target_version
            else f"Blender {MIN_BLENDER_VERSION[0]}.{MIN_BLENDER_VERSION[1]}+"
        )
        print(f"[-] No compatible {req} executable found on PATH or standard install locations.")
        print("    Pass --blender <path> or set the BLENDER_BIN environment variable.")
        sys.exit(1)

    if prefer_lts:
        installations.sort(key=lambda i: (i.is_lts, i.version), reverse=True)
    else:
        installations.sort(key=lambda i: i.version, reverse=True)

    return installations[0]


def run_cmd(cmd: list[str], desc: str, cwd: Path) -> None:
    """Execute a subprocess safely without shell=True."""
    print(f"\n[+] {desc}...")
    res = subprocess.run(cmd, cwd=cwd, shell=False)
    if res.returncode != 0:
        print(f"[-] Command failed during: {desc} (exit code {res.returncode})")
        sys.exit(res.returncode)


def _register_privacy_tokens(cfg: dict, src_path: Path) -> bool:
    dirty = False
    drive = src_path.drive
    if drive:
        for variant in (f"{drive}\\", f"{drive}/"):
            if variant not in cfg["privacy_forbidden_strings"]:
                cfg["privacy_forbidden_strings"].append(variant)
                dirty = True
    clean = src_path.name.strip("\\/:")
    if len(clean) >= 5 and clean.lower() not in _GENERIC_FOLDER_NAMES:
        if clean not in cfg["privacy_forbidden_strings"]:
            cfg["privacy_forbidden_strings"].append(clean)
            dirty = True
    return dirty


def load_local_config(
    root_dir: Path,
    add_harvest_dir: str | None = None,
    add_exclude_dir: str | None = None,
) -> dict:
    """Load gitignored local config (.publish.local.json) and optionally register source/exclude dirs."""
    cfg_path = root_dir / LOCAL_CONFIG_FILE
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as ex:
            print(f"[-] Invalid JSON in {LOCAL_CONFIG_FILE}: {ex}")
            sys.exit(1)
    else:
        cfg = {
            "auto_catalogs": False,
            "catalog_root": "",
            "source_dirs": [],
            "exclude_dirs": [],
            "candidate_report_path": "",
            "privacy_forbidden_strings": [],
        }

    cfg.setdefault("auto_catalogs", False)
    cfg.setdefault("catalog_root", "")
    cfg.setdefault("source_dirs", [])
    cfg.setdefault("exclude_dirs", [])
    cfg.setdefault("candidate_report_path", "")
    cfg.setdefault("privacy_forbidden_strings", [])
    dirty = False

    if add_harvest_dir:
        src_path = Path(add_harvest_dir).expanduser().resolve()
        if not src_path.is_dir():
            print(f"[-] --harvest-dir does not exist or is not a directory: {src_path}")
            sys.exit(1)
        src_str = str(src_path)
        if src_str not in cfg["source_dirs"]:
            cfg["source_dirs"].append(src_str)
            dirty = True
        if _register_privacy_tokens(cfg, src_path):
            dirty = True
        print(f"[OK] Saved harvest source directory to {LOCAL_CONFIG_FILE}: {src_str}")

    if add_exclude_dir:
        excl = add_exclude_dir.strip()
        if excl and excl not in cfg["exclude_dirs"]:
            cfg["exclude_dirs"].append(excl)
            dirty = True
        print(f"[OK] Added excluded study folder to {LOCAL_CONFIG_FILE}: {excl}")

    if dirty:
        cfg_path.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")

    return cfg


def load_metadata(meta_path: Path) -> dict:
    """Load _asset-library-meta.json or return default placeholder structure."""
    if meta_path.is_file():
        return json.loads(meta_path.read_text(encoding="utf-8"))
    return {
        "api_versions": {},
        "name": "Your Asset Library",
        "contact": {
            "name": "Your Name",
            "url": "https://example.org/",
        },
    }


def run_bootstrap_wizard(
    root_dir: Path,
    meta_path: Path,
    meta: dict,
    local_cfg: dict,
    force: bool,
    non_interactive: bool,
    is_scan: bool,
) -> tuple[dict, dict]:
    """15-second first-time setup wizard for metadata, auto-catalogs, and harvest folders."""
    needs_init = force or (not non_interactive and not is_scan and meta.get("name") == "Your Asset Library")
    if not needs_init:
        return meta, local_cfg

    print("\n[+] Asset Library Bootstrap Setup (press Enter to keep defaults shown in brackets):")

    cur_name = meta.get("name") or "Your Asset Library"
    cur_contact = meta.get("contact") or {}
    cur_author = cur_contact.get("name") or "Your Name"
    cur_url = cur_contact.get("url") or "https://example.org/"
    cur_email = cur_contact.get("email") or ""

    lib_name = input(f"  1. Library Name [{cur_name}]: ").strip() or cur_name
    author_name = input(f"  2. Author / Studio Name [{cur_author}]: ").strip() or cur_author
    author_url = input(f"  3. Website / Social URL [{cur_url}]: ").strip() or cur_url
    email_hint = cur_email if cur_email else "optional, Enter to omit"
    raw_email = input(f"  4. Contact Email [{email_hint}]: ").strip()
    author_email = raw_email if raw_email else cur_email

    contact: dict[str, str] = {"name": author_name, "url": author_url}
    if author_email and author_email.lower() != "n/a":
        contact["email"] = author_email

    meta["name"] = lib_name
    meta["contact"] = contact
    meta_path.write_bytes((json.dumps(meta, indent=2) + "\n").encode("utf-8"))

    default_auto = "Y/n" if local_cfg.get("auto_catalogs", True) else "y/N"
    auto_ans = input(f"  5. Enable automatic catalog tree & smart keyword tagging? [{default_auto}]: ").strip().lower()
    if auto_ans in ("y", "yes"):
        auto_catalogs = True
    elif auto_ans in ("n", "no"):
        auto_catalogs = False
    else:
        auto_catalogs = bool(local_cfg.get("auto_catalogs", True))

    local_cfg["auto_catalogs"] = auto_catalogs
    if auto_catalogs:
        default_root = local_cfg.get("catalog_root") or lib_name
        local_cfg["catalog_root"] = input(f"  6. Catalog root folder name [{default_root}]: ").strip() or default_root

    cur_sources = ", ".join(local_cfg.get("source_dirs") or [])
    src_prompt = f" [{cur_sources}]" if cur_sources else " [Enter to skip]"
    raw_src = input(f"  7. Local Blender Projects folder to scan for marked assets{src_prompt}: ").strip()
    if raw_src:
        src_path = Path(raw_src.strip('"')).expanduser().resolve()
        if src_path.is_dir():
            src_str = str(src_path)
            if src_str not in local_cfg["source_dirs"]:
                local_cfg["source_dirs"].append(src_str)
            _register_privacy_tokens(local_cfg, src_path)
        else:
            print(f"  [!] Folder not found (skipped): {src_path}")

    if local_cfg.get("source_dirs"):
        cur_excl = ", ".join(local_cfg.get("exclude_dirs") or [])
        excl_hint = f" [{cur_excl}]" if cur_excl else " [e.g. Other Creators, Enter for none]"
        raw_excl = input(f"  8. Subfolders to exclude from scanning{excl_hint}: ").strip()
        if raw_excl:
            for item in raw_excl.split(","):
                clean = item.strip()
                if clean and clean not in local_cfg["exclude_dirs"]:
                    local_cfg["exclude_dirs"].append(clean)

        cur_rep = local_cfg.get("candidate_report_path") or ""
        rep_hint = f" [{cur_rep}]" if cur_rep else " [Enter to skip]"
        raw_rep = input(f"  9. Optional local Markdown candidate report path{rep_hint}: ").strip()
        if raw_rep:
            local_cfg["candidate_report_path"] = raw_rep

    cfg_path = root_dir / LOCAL_CONFIG_FILE
    cfg_path.write_text(json.dumps(local_cfg, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] Saved public metadata to {meta_path.name} and local settings to {LOCAL_CONFIG_FILE}.")
    return meta, local_cfg


def load_harvest_state(root_dir: Path) -> dict:
    """Load gitignored harvester cache (.harvest-state.json)."""
    state_path = root_dir / HARVEST_STATE_FILE
    if state_path.is_file():
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            state = {}
    else:
        state = {}
    state.setdefault("scanned_files", {})
    state.setdefault("imported", {})
    state.setdefault("ignored", [])
    return state


def save_harvest_state(root_dir: Path, state: dict) -> None:
    """Persist gitignored harvester cache (.harvest-state.json)."""
    state_path = root_dir / HARVEST_STATE_FILE
    state_path.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


def _load_existing_repo_assets(root_dir: Path) -> set[tuple[str, str]]:
    """Return set of (id_type_upper, name_lower) already indexed in _v1/assets-*.json."""
    existing: set[tuple[str, str]] = set()
    v1_dir = root_dir / "_v1"
    if not v1_dir.is_dir():
        return existing
    for page_path in sorted(v1_dir.glob("assets-*.json")):
        try:
            page = json.loads(page_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for asset in page.get("assets", []):
            id_type = str(asset.get("id_type", "")).upper()
            name = str(asset.get("name", "")).strip().lower()
            if id_type and name:
                existing.add((id_type, name))
    return existing


_SCANNER_SCRIPT = r"""
import json
import sys
import bpy

ASSET_COLLECTIONS = (
    ("materials", "MATERIAL"),
    ("node_groups", "NODETREE"),
    ("objects", "OBJECT"),
    ("collections", "COLLECTION"),
    ("worlds", "WORLD"),
    ("actions", "ACTION"),
    ("brushes", "BRUSH"),
)


def scan_blend_file(filepath: str):
    found = []
    node_group_names = []
    with bpy.data.libraries.load(filepath, assets_only=True) as (data_from, _data_to):
        for col_attr, id_type in ASSET_COLLECTIONS:
            names = list(getattr(data_from, col_attr, []) or [])
            if col_attr == "node_groups":
                node_group_names = names
            else:
                for name in names:
                    found.append(
                        {
                            "collection_attr": col_attr,
                            "id_type": id_type,
                            "node_tree_type": None,
                            "name": name,
                        }
                    )

    if node_group_names:
        bpy.ops.wm.read_homefile(use_factory_startup=True, use_empty=True, load_ui=False)
        with bpy.data.libraries.load(filepath, assets_only=True) as (data_from, data_to):
            data_to.node_groups = list(data_from.node_groups)
        ng_type_map = {ng.name: ng.type for ng in bpy.data.node_groups if ng.asset_data}
        for name in node_group_names:
            found.append(
                {
                    "collection_attr": "node_groups",
                    "id_type": "NODETREE",
                    "node_tree_type": ng_type_map.get(name),
                    "name": name,
                }
            )
    return found


def main():
    argv = sys.argv
    cfg_path = argv[argv.index("--") + 1]
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    results = {}
    errors = {}
    files = cfg["files"]
    total = len(files)

    for idx, filepath in enumerate(files, start=1):
        print(f"[scan {idx}/{total}] {filepath}", flush=True)
        try:
            results[filepath] = scan_blend_file(filepath)
        except Exception as ex:
            errors[filepath] = str(ex)
            print(f"[!] Skipped unreadable .blend ({filepath}): {ex}", flush=True)

    with open(cfg["out_json"], "w", encoding="utf-8") as f:
        json.dump({"results": results, "errors": errors}, f, indent=2)


if __name__ == "__main__":
    main()
"""


def _destination_folder_for_asset(collection_attr: str, node_tree_type: str | None) -> str:
    if collection_attr == "materials":
        return "assets/Materials"
    if collection_attr == "node_groups":
        if node_tree_type == "GEOMETRY":
            return "assets/GeometryNodes"
        if node_tree_type == "SHADER":
            return "assets/Materials"
        if node_tree_type == "COMPOSITING":
            return "assets/Compositor"
        return "assets/NodeGroups"
    if collection_attr in ("objects", "collections"):
        return "assets/Models"
    if collection_attr == "brushes":
        return "assets/Brushes"
    if collection_attr == "worlds":
        return "assets/Worlds"
    if collection_attr == "actions":
        return "assets/Animations"
    return "assets/Other"


def _type_suffix(collection_attr: str, node_tree_type: str | None) -> str:
    if collection_attr == "node_groups":
        if node_tree_type == "GEOMETRY":
            return "geo-nodes"
        if node_tree_type == "SHADER":
            return "shader-group"
        if node_tree_type == "COMPOSITING":
            return "comp-group"
        return "node-group"
    return {
        "materials": "material",
        "objects": "object",
        "collections": "collection",
        "brushes": "brush",
        "worlds": "world",
        "actions": "action",
    }.get(collection_attr, "asset")


def _human_asset_type(collection_attr: str, node_tree_type: str | None) -> str:
    if collection_attr == "node_groups":
        if node_tree_type == "GEOMETRY":
            return "Geometry Nodes"
        if node_tree_type == "SHADER":
            return "Shader Group"
        if node_tree_type == "COMPOSITING":
            return "Compositor Group"
        return "Node Group"
    return {
        "materials": "Material",
        "objects": "Object",
        "collections": "Collection",
        "brushes": "Brush",
        "worlds": "World",
        "actions": "Action",
    }.get(collection_attr, collection_attr)


def _assign_dest_rel_path(
    root_dir: Path,
    collection_attr: str,
    node_tree_type: str | None,
    asset_name: str,
    reserved_paths: set[str],
) -> str:
    folder = _destination_folder_for_asset(collection_attr, node_tree_type)
    stem = slugify(asset_name)
    candidate = f"{folder}/{stem}.blend"
    if candidate not in reserved_paths and not (root_dir / candidate).exists():
        reserved_paths.add(candidate)
        return candidate

    typed = f"{folder}/{stem}-{_type_suffix(collection_attr, node_tree_type)}.blend"
    if typed not in reserved_paths and not (root_dir / typed).exists():
        reserved_paths.add(typed)
        return typed

    counter = 2
    while True:
        numbered = f"{folder}/{stem}-{counter}.blend"
        if numbered not in reserved_paths and not (root_dir / numbered).exists():
            reserved_paths.add(numbered)
            return numbered
        counter += 1


def _is_excluded_project_file(
    resolved_blend: Path,
    src_dir_resolved: Path,
    exclude_dirs: list[str],
) -> bool:
    """Return True if a .blend lies inside any excluded third-party/study directory."""
    if not exclude_dirs:
        return False

    try:
        rel_parts = resolved_blend.relative_to(src_dir_resolved).parts[:-1]
    except ValueError:
        rel_parts = ()

    rel_dir_posix = "/".join(rel_parts).lower()
    rel_parts_lower = {p.lower() for p in rel_parts}

    for raw_excl in exclude_dirs:
        excl = raw_excl.strip()
        if not excl:
            continue
        excl_path = Path(excl).expanduser()
        if excl_path.is_absolute():
            try:
                if resolved_blend.is_relative_to(excl_path.resolve()):
                    return True
            except OSError:
                pass
        excl_norm = excl.replace("\\", "/").strip("/").lower()
        if excl_norm in rel_parts_lower:
            return True
        if rel_dir_posix == excl_norm or rel_dir_posix.startswith(excl_norm + "/"):
            return True
    return False


def scan_source_projects(
    blender: BlenderInstallation,
    root_dir: Path,
    local_cfg: dict,
    state: dict,
    include_existing: bool = False,
) -> tuple[list[HarvestCandidate], dict[str, int]]:
    """Incrementally scan configured source directories for marked assets."""
    source_dirs = [Path(d).expanduser() for d in local_cfg.get("source_dirs", [])]
    exclude_dirs = [str(d) for d in local_cfg.get("exclude_dirs", []) if str(d).strip()]
    repo_resolved = root_dir.resolve()

    discovered_files: list[tuple[Path, Path, int, int]] = []
    seen_abs: set[str] = set()
    excluded_files_count = 0

    for src_dir in source_dirs:
        if not src_dir.is_dir():
            print(f"[!] Harvest source directory not accessible (skipped): {src_dir}")
            continue
        src_resolved = src_dir.resolve()
        for blend_path in sorted(src_dir.rglob("*.blend")):
            if ".git" in blend_path.parts:
                continue
            if any(part.endswith("_thumbnails") for part in blend_path.parts):
                continue
            if blend_path.name.startswith((".", "#")) or blend_path.name.endswith("@"):
                continue
            try:
                resolved = blend_path.resolve()
                if resolved.is_relative_to(repo_resolved):
                    continue
                if _is_excluded_project_file(resolved, src_resolved, exclude_dirs):
                    excluded_files_count += 1
                    continue
                st = resolved.stat()
            except OSError as ex:
                print(f"[!] Could not stat {blend_path}: {ex}")
                continue

            norm_abs = str(resolved)
            if norm_abs in seen_abs:
                continue
            seen_abs.add(norm_abs)
            discovered_files.append((resolved, src_resolved, st.st_mtime_ns, st.st_size))

    scanned_files: dict = state["scanned_files"]
    for cached_path in list(scanned_files.keys()):
        if cached_path not in seen_abs:
            del scanned_files[cached_path]

    to_scan: list[tuple[str, int, int]] = []
    for resolved, _src_dir, mtime_ns, size in discovered_files:
        norm_abs = str(resolved)
        cached = scanned_files.get(norm_abs)
        if not cached or cached.get("mtime_ns") != mtime_ns or cached.get("size") != size:
            to_scan.append((norm_abs, mtime_ns, size))

    if to_scan:
        print(f"\n[+] Scanning {len(to_scan)} new/updated project .blend file(s) for marked assets...")
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            scanner_py = tmp / "scanner.py"
            cfg_json = tmp / "scan_cfg.json"
            out_json = tmp / "scan_out.json"
            scanner_py.write_text(_SCANNER_SCRIPT, encoding="utf-8")
            cfg_json.write_text(
                json.dumps(
                    {
                        "files": [item[0] for item in to_scan],
                        "out_json": str(out_json),
                    },
                    indent=2,
                ),
                encoding="utf-8",
            )
            res = subprocess.run(
                [
                    str(blender.path),
                    "-b",
                    "--factory-startup",
                    "--python-exit-code",
                    "1",
                    "-P",
                    str(scanner_py),
                    "--",
                    str(cfg_json),
                ],
                cwd=root_dir,
                shell=False,
            )
            if res.returncode != 0 or not out_json.is_file():
                print("[-] Blender project scan failed.")
                sys.exit(res.returncode or 1)

            scan_payload = json.loads(out_json.read_text(encoding="utf-8"))
            results = scan_payload.get("results", {})
            errors = scan_payload.get("errors", {})

            for norm_abs, mtime_ns, size in to_scan:
                if norm_abs in results:
                    scanned_files[norm_abs] = {
                        "mtime_ns": mtime_ns,
                        "size": size,
                        "assets": results[norm_abs],
                    }
                elif norm_abs in errors:
                    scanned_files[norm_abs] = {
                        "mtime_ns": mtime_ns,
                        "size": size,
                        "assets": [],
                        "error": errors[norm_abs],
                    }

        save_harvest_state(root_dir, state)

    ignored_set = set(state.get("ignored", []))
    imported_map: dict = state.get("imported", {})
    existing_repo_assets = _load_existing_repo_assets(root_dir)

    candidates: list[HarvestCandidate] = []
    reserved_paths: set[str] = {
        entry["dest_rel_path"]
        for entry in imported_map.values()
        if isinstance(entry, dict) and entry.get("dest_rel_path")
    }

    stats = {
        "source_files": len(discovered_files),
        "excluded_files": excluded_files_count,
        "new": 0,
        "update": 0,
        "up_to_date": 0,
        "already_in_repo": 0,
        "ignored": 0,
    }

    for resolved, src_dir, mtime_ns, _size in discovered_files:
        norm_abs = str(resolved)
        entry = scanned_files.get(norm_abs, {})
        for asset in entry.get("assets", []):
            col_attr = asset["collection_attr"]
            id_type = asset["id_type"]
            nt_type = asset.get("node_tree_type")
            name = asset["name"]
            asset_key = f"{norm_abs}::{col_attr}::{name}"

            if asset_key in ignored_set:
                stats["ignored"] += 1
                continue

            if asset_key in imported_map:
                imp = imported_map[asset_key]
                dest_rel = imp["dest_rel_path"]
                dest_exists = (root_dir / dest_rel).is_file()
                if dest_exists and mtime_ns <= imp.get("source_mtime_ns", 0):
                    stats["up_to_date"] += 1
                    continue
                status = "UPDATE"
                stats["update"] += 1
            else:
                if not include_existing and (id_type.upper(), name.strip().lower()) in existing_repo_assets:
                    stats["already_in_repo"] += 1
                    continue
                dest_rel = _assign_dest_rel_path(
                    root_dir=root_dir,
                    collection_attr=col_attr,
                    node_tree_type=nt_type,
                    asset_name=name,
                    reserved_paths=reserved_paths,
                )
                status = "NEW"
                stats["new"] += 1

            try:
                rel_src = resolved.relative_to(src_dir).as_posix()
            except ValueError:
                rel_src = resolved.name

            candidates.append(
                HarvestCandidate(
                    asset_key=asset_key,
                    source_path=resolved,
                    source_rel=rel_src,
                    source_mtime_ns=mtime_ns,
                    collection_attr=col_attr,
                    id_type=id_type,
                    node_tree_type=nt_type,
                    asset_name=name,
                    dest_rel_path=dest_rel,
                    status=status,
                    source_dir=src_dir,
                )
            )

    return candidates, stats


def print_scan_report(candidates: list[HarvestCandidate], stats: dict[str, int]) -> None:
    """Display local-only scan summary and numbered list of potential new/updated assets."""
    excluded_note = (
        f", {stats['excluded_files']} excluded study file(s) skipped"
        if stats.get("excluded_files")
        else ""
    )
    print(
        f"\n[+] Project scan summary ({stats['source_files']} source .blend files tracked{excluded_note}): "
        f"{stats['new']} new, {stats['update']} updated, "
        f"{stats['up_to_date']} up to date, {stats['already_in_repo']} already in library, "
        f"{stats['ignored']} ignored."
    )
    if not candidates:
        return

    print("\nPotential new/updated marked assets (local paths shown for your review only):")
    for idx, cand in enumerate(candidates, start=1):
        kind = _human_asset_type(cand.collection_attr, cand.node_tree_type)
        print(
            f"  [{idx}] {cand.status:<6} {kind:<16} \"{cand.asset_name}\"  "
            f"(source: {cand.source_rel}) -> {cand.dest_rel_path}"
        )


def predict_catalog(
    collection_attr: str,
    node_tree_type: str | None,
    asset_name: str,
    catalog_root: str,
) -> str:
    """Predict the structured catalog path matching _CONSOLIDATE_SCRIPT routing rules."""
    blob = asset_name.lower()
    tokens = set(re.findall(r"[a-z0-9]+", blob))

    if collection_attr == "materials":
        if (tokens & {"stylized", "toon", "npr", "anime", "cel", "cartoon"}) or "non-photoreal" in blob:
            return f"{catalog_root}/Shaders/Materials/Stylized"
        if (tokens & {"photoreal", "realistic", "pbr", "real"}) or "photo-real" in blob:
            return f"{catalog_root}/Shaders/Materials/Photoreal"
        return f"{catalog_root}/Shaders/Materials"

    if collection_attr == "node_groups":
        if node_tree_type == "GEOMETRY":
            if tokens & {"selector", "select"} or "selector" in blob:
                return f"{catalog_root}/Geometry Nodes/Selectors"
            if (tokens & {"generator", "generate", "gen"}) or "generator" in blob:
                return f"{catalog_root}/Geometry Nodes/Generators"
            if "deform" in blob:
                return f"{catalog_root}/Geometry Nodes/Deformers"
            return f"{catalog_root}/Geometry Nodes"
        if node_tree_type == "SHADER":
            return f"{catalog_root}/Shaders/Node Groups"
        if node_tree_type == "COMPOSITING":
            return f"{catalog_root}/Compositor/Node Groups"
        return f"{catalog_root}/Other"

    if collection_attr in ("objects", "collections"):
        if tokens & {"other", "misc", "rig", "camera", "light"}:
            return f"{catalog_root}/Other"
        return f"{catalog_root}/Models"

    return f"{catalog_root}/Other"


def _load_published_assets_summary(root_dir: Path) -> list[dict]:
    """Read published assets from _v1/assets-*.json for local reporting."""
    v1_dir = root_dir / "_v1"
    if not v1_dir.is_dir():
        return []
    rows: list[dict] = []
    for page_path in sorted(v1_dir.glob("assets-*.json")):
        try:
            page = json.loads(page_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        for asset in page.get("assets", []):
            files = asset.get("files") or []
            meta = asset.get("meta") or {}
            rows.append(
                {
                    "name": asset.get("name", ""),
                    "id_type": asset.get("id_type", ""),
                    "file": files[0] if files else "",
                    "min_ver": (asset.get("bl_versions") or {}).get("min", "5.2"),
                    "tags": meta.get("tags") or [],
                }
            )
    return rows


def _is_gitignored(root_dir: Path, target_path: Path) -> bool:
    if not (root_dir / ".git").exists():
        return False
    res = subprocess.run(
        ["git", "check-ignore", "-q", str(target_path)],
        cwd=root_dir,
        shell=False,
    )
    return res.returncode == 0


def write_candidate_report(
    root_dir: Path,
    meta: dict,
    local_cfg: dict,
    state: dict,
    candidates: list[HarvestCandidate],
    stats: dict[str, int],
) -> None:
    """Write a local Obsidian Markdown report of pending, published, and ignored assets."""
    raw_report_path = (local_cfg.get("candidate_report_path") or "").strip()
    if not raw_report_path:
        return

    report_path = Path(raw_report_path).expanduser()
    if not report_path.is_absolute():
        report_path = (root_dir / report_path).resolve()
    else:
        report_path = report_path.resolve()

    repo_resolved = root_dir.resolve()
    if report_path.is_relative_to(repo_resolved) and not _is_gitignored(root_dir, report_path):
        print(
            f"[!] Refusing to write private candidate report inside Git repo because it is not gitignored: "
            f"{report_path}"
        )
        return

    report_path.parent.mkdir(parents=True, exist_ok=True)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M")
    source_dirs = local_cfg.get("source_dirs") or []
    exclude_dirs = local_cfg.get("exclude_dirs") or []
    auto_cats = bool(local_cfg.get("auto_catalogs", False))
    catalog_root = local_cfg.get("catalog_root") or meta.get("name") or "Asset Library"

    lines: list[str] = [
        "---",
        "tags: [blender, asset-library, harvest]",
        f'updated: "{now_str}"',
        "---",
        "",
        "# Harvest Candidates",
        "",
        "Back to [[00 - Blender Workspace Hub]] | [[01 - How To Publish Assets]]",
        "",
        "> [!NOTE] Local-Only Report",
        "> This note is automatically refreshed by `publish.py` (`--scan` or `python publish.py`) and is kept outside Git so your local project paths stay private.",
        "",
        "## Scan Summary",
        "",
        f"- **Last Scanned:** {now_str}",
        f"- **Source Folders:** {', '.join(f'`{s}`' for s in source_dirs) or 'None'}",
        f"- **Excluded Study Folders:** {', '.join(f'`{e}`' for e in exclude_dirs) or 'None'}",
        f"- **Tracked Project Files:** {stats.get('source_files', 0)} ({stats.get('excluded_files', 0)} excluded study file(s) skipped)",
        f"- **Candidates:** {stats.get('new', 0)} new, {stats.get('update', 0)} updated, {stats.get('up_to_date', 0)} up to date, {stats.get('already_in_repo', 0)} already in library, {stats.get('ignored', 0)} ignored",
        "",
        "## Pending Marked Assets (Not Yet Imported)",
        "",
    ]

    if candidates:
        lines.extend(
            [
                "| # | Status | Type | Asset Name | Source `.blend` (Local Projects) | Target in `assets/` | Catalog |",
                "| :---: | :--- | :--- | :--- | :--- | :--- | :--- |",
            ]
        )
        for idx, cand in enumerate(candidates, start=1):
            kind = _human_asset_type(cand.collection_attr, cand.node_tree_type)
            cat = (
                predict_catalog(cand.collection_attr, cand.node_tree_type, cand.asset_name, catalog_root)
                if auto_cats
                else "Manual (Asset Browser)"
            )
            lines.append(
                f"| {idx} | `{cand.status}` | {kind} | `{cand.asset_name}` | `{cand.source_rel}` | `{cand.dest_rel_path}` | `{cat}` |"
            )
    else:
        lines.append("_No pending new or updated marked assets found._")

    published = _load_published_assets_summary(root_dir)
    lines.extend(["", "## Currently Published Assets", ""])
    if published:
        lines.extend(
            [
                "| Asset Name | Type | `.blend` File | Min Blender | Tags |",
                "| :--- | :--- | :--- | :---: | :--- |",
            ]
        )
        for row in published:
            tags_str = ", ".join(row["tags"])
            lines.append(
                f"| `{row['name']}` | `{row['id_type']}` | `{row['file']}` | `{row['min_ver']}+` | {tags_str} |"
            )
    else:
        lines.append("_No published assets indexed in `_v1/` yet._")

    ignored_keys = state.get("ignored") or []
    lines.extend(["", f"## Remembered Ignored Assets ({len(ignored_keys)})", ""])
    if ignored_keys:
        lines.extend(
            [
                "| Asset Name | Collection | Source File |",
                "| :--- | :--- | :--- |",
            ]
        )
        for key in ignored_keys:
            parts = key.split("::", 2)
            if len(parts) == 3:
                src_p, col_a, a_name = parts
                lines.append(f"| `{a_name}` | `{col_a}` | `{src_p}` |")
            else:
                lines.append(f"| `{key}` | — | — |")
    else:
        lines.append("_None yet._")

    lines.extend(
        [
            "",
            "## Quick Commands",
            "",
            "```bash",
            f'cd "{root_dir}"',
            "python publish.py --scan       # Refresh this list without changing any repo files",
            "python publish.py              # Pick numbers to import (declined ones are remembered)",
            "python publish.py --reset-ignored  # Clear ignored list above if you change your mind",
            "```",
            "",
        ]
    )

    report_path.write_text("\n".join(lines), encoding="utf-8")
    print(f"[OK] Updated candidate report: {report_path}")


def _parse_index_tokens(expr: str, max_index: int) -> list[int]:
    indices: list[int] = []
    for part in re.split(r"[\s,]+", expr.strip()):
        if not part:
            continue
        if "-" in part:
            bounds = part.split("-", 1)
            if len(bounds) == 2 and bounds[0].isdigit() and bounds[1].isdigit():
                start, end = int(bounds[0]), int(bounds[1])
                if 1 <= start <= end <= max_index:
                    indices.extend(range(start, end + 1))
                    continue
            raise ValueError(f"Invalid range: {part!r}")
        if part.isdigit():
            val = int(part)
            if 1 <= val <= max_index:
                indices.append(val)
                continue
        raise ValueError(f"Invalid selection index: {part!r}")
    return indices


def prompt_harvest_selection(
    candidates: list[HarvestCandidate],
) -> tuple[list[HarvestCandidate], list[HarvestCandidate]]:
    """Interactively ask which candidates to harvest; unselected/declined items are remembered."""
    max_idx = len(candidates)
    print(
        "\nSelect assets to harvest:\n"
        "  * Numbers (e.g. 1,2 or 7-12) : harvest chosen & remember the rest as ignored\n"
        "  * all                        : harvest all listed\n"
        "  * none                       : harvest none & remember all listed as ignored\n"
        "  * ignore <nums>              : ignore specific numbers only (keep others for later)\n"
        "  * only <nums>                : harvest chosen without ignoring the rest\n"
        "  * later (or press Enter)     : skip for now without ignoring"
    )
    while True:
        raw = input("Choice: ").strip()
        lower_raw = raw.lower()
        if not raw or lower_raw in ("later", "l", "skip", "defer"):
            return [], []
        if lower_raw in ("none", "n"):
            return [], list(candidates)
        if lower_raw in ("all", "a"):
            return list(candidates), []

        to_import_idx: list[int] = []
        to_ignore_idx: list[int] = []
        keep_others = False
        has_positive_selection = False
        try:
            for clause in raw.split(";"):
                clause = clause.strip()
                if not clause:
                    continue
                lower = clause.lower()
                if lower in ("all", "a"):
                    has_positive_selection = True
                    to_import_idx.extend(range(1, max_idx + 1))
                elif lower.startswith("ignore "):
                    to_ignore_idx.extend(_parse_index_tokens(clause[7:], max_idx))
                else:
                    if lower.startswith("only "):
                        keep_others = True
                        clause = clause[5:].strip()
                    elif re.search(r"\bkeep\b", lower):
                        keep_others = True
                        clause = re.sub(r"\bkeep\b", "", clause, flags=re.IGNORECASE).strip()
                    has_positive_selection = True
                    to_import_idx.extend(_parse_index_tokens(clause, max_idx))
        except ValueError as ex:
            print(f"[-] {ex}. Try again.")
            continue

        ignore_set = set(to_ignore_idx)
        selected_nums = [i for i in dict.fromkeys(to_import_idx) if i not in ignore_set]
        selected = [candidates[i - 1] for i in selected_nums]

        if has_positive_selection and not keep_others:
            selected_num_set = set(selected_nums)
            ignored = [c for idx, c in enumerate(candidates, start=1) if idx not in selected_num_set]
        else:
            ignored = [candidates[i - 1] for i in dict.fromkeys(to_ignore_idx)]

        return selected, ignored


_SCRUB_HELPERS = r"""
import os
import re
import tempfile
import unicodedata
from pathlib import Path
import bpy


def slugify(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value).encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", normalized.lower()).strip("-")
    return cleaned or "asset"


def make_all_local():
    for attr in dir(bpy.data):
        if attr.startswith("_") or attr == "libraries":
            continue
        col = getattr(bpy.data, attr, None)
        if col is None or not hasattr(col, "__iter__"):
            continue
        try:
            items = list(col)
        except TypeError:
            continue
        for db in items:
            if getattr(db, "library", None) is not None and hasattr(db, "make_local"):
                try:
                    db.make_local()
                except Exception:
                    pass


def _strip_png_text_chunks(raw_bytes: bytes) -> bytes:
    # Remove PNG tEXt/iTXt/zTXt metadata chunks that can leak Blender render file paths.
    sig = b"\x89PNG\r\n\x1a\n"
    if not raw_bytes.startswith(sig):
        return raw_bytes
    out = bytearray(sig)
    pos = len(sig)
    total = len(raw_bytes)
    while pos + 12 <= total:
        length = int.from_bytes(raw_bytes[pos : pos + 4], "big")
        chunk_end = pos + 12 + length
        if chunk_end > total:
            return raw_bytes
        chunk_type = raw_bytes[pos + 4 : pos + 8]
        if chunk_type not in (b"tEXt", b"iTXt", b"zTXt"):
            out.extend(raw_bytes[pos:chunk_end])
        pos = chunk_end
        if chunk_type == b"IEND":
            break
    return bytes(out)


def scrub_image(img, idx: int):
    if img.source not in {"FILE", "SEQUENCE", "TILED", "MOVIE"}:
        return

    raw_name = Path(img.name).stem
    ext = Path(img.filepath).suffix or Path(img.name).suffix or ".png"
    safe_name = f"{slugify(raw_name)}-{idx}{ext.lower()}"

    if not img.packed_file and img.filepath.strip():
        try:
            img.pack()
        except Exception as ex:
            print(f"[!] Could not pack image '{img.name}': {ex}")

    if img.packed_file:
        raw_bytes = _strip_png_text_chunks(bytes(img.packed_file.data))
        img.unpack(method="REMOVE")
        img.filepath_raw = "_" * 1023
        img.filepath_raw = f"//packed/{safe_name}"
        if any(ch in img.name for ch in ("/", "\\", ":")):
            img.name = safe_name
        img.pack(data=raw_bytes, data_len=len(raw_bytes))
    else:
        img.filepath_raw = "_" * 1023
        img.filepath_raw = f"//missing/{safe_name}"


def scrub_packable_file(db, idx: int, kind: str, src_blend_dir: Path, temp_dir: Path):
    raw_name = Path(db.name).stem
    ext = Path(db.filepath).suffix or Path(db.name).suffix or (".ttf" if kind == "font" else ".wav")
    safe_name = f"{slugify(raw_name)}-{idx}{ext.lower()}"

    data_bytes = None
    if getattr(db, "packed_file", None):
        data_bytes = bytes(db.packed_file.data)
        try:
            db.unpack(method="REMOVE")
        except Exception:
            pass
    elif db.filepath.strip():
        candidate = Path(bpy.path.abspath(db.filepath))
        if not candidate.is_file():
            rel_candidate = src_blend_dir / db.filepath.lstrip("/\\")
            if rel_candidate.is_file():
                candidate = rel_candidate
        if candidate.is_file():
            data_bytes = candidate.read_bytes()

    if data_bytes is not None:
        tmp_file = temp_dir / safe_name
        tmp_file.write_bytes(data_bytes)
        prev_cwd = os.getcwd()
        try:
            os.chdir(str(temp_dir))
            db.filepath = "_" * 1023
            db.filepath = safe_name
            db.pack()
        finally:
            os.chdir(prev_cwd)
        db.filepath = "_" * 1023
        db.filepath = f"//packed/{safe_name}"
    else:
        db.filepath = "_" * 1023
        db.filepath = f"//missing/{safe_name}"


def scrub_external_paths(src_blend_path: Path):
    src_dir = src_blend_path.parent
    for idx, img in enumerate(list(bpy.data.images), start=1):
        scrub_image(img, idx)

    with tempfile.TemporaryDirectory() as tmp:
        temp_dir = Path(tmp)
        for idx, font in enumerate(list(bpy.data.fonts), start=1):
            if font.filepath.strip() and font.filepath != "<builtin>":
                scrub_packable_file(font, idx, "font", src_dir, temp_dir)
        for idx, snd in enumerate(list(bpy.data.sounds), start=1):
            if snd.filepath.strip():
                scrub_packable_file(snd, idx, "sound", src_dir, temp_dir)

    for col_name in ("movieclips", "volumes", "cache_files"):
        col = getattr(bpy.data, col_name, None)
        if not col:
            continue
        for idx, item in enumerate(list(col), start=1):
            if hasattr(item, "filepath") and item.filepath.strip():
                item.filepath = "_" * 1023
                item.filepath = f"//external/{slugify(item.name)}-{idx}"
"""

_HARVEST_SCRIPT = (
    "import json, sys\n"
    + _SCRUB_HELPERS
    + r"""

def main():
    argv = sys.argv
    cfg_path = argv[argv.index("--") + 1]
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    for item in cfg["items"]:
        src_path = Path(item["source_path"])
        dest_path = Path(item["dest_path"])
        col_attr = item["collection_attr"]
        asset_name = item["asset_name"]
        nt_type = item.get("node_tree_type")

        bpy.ops.wm.read_homefile(use_factory_startup=True, use_empty=True, load_ui=False)

        with bpy.data.libraries.load(str(src_path), assets_only=True, link=False) as (df, dt):
            available = list(getattr(df, col_attr, []) or [])
            if asset_name not in available:
                raise RuntimeError(f"Marked asset '{asset_name}' no longer found in {src_path.name}")
            setattr(dt, col_attr, [asset_name])

        make_all_local()

        target_db = None
        for db in getattr(bpy.data, col_attr):
            if db.name == asset_name and db.asset_data:
                if col_attr == "node_groups" and nt_type and getattr(db, "type", None) != nt_type:
                    continue
                target_db = db
                break

        if target_db is None:
            raise RuntimeError(f"Failed to load marked asset '{asset_name}' from {src_path.name}")

        scrub_external_paths(src_path)

        if not target_db.preview or target_db.preview.image_size[0] == 0:
            try:
                target_db.asset_generate_preview()
            except Exception as ex:
                print(f"[!] Preview generation skipped for '{asset_name}': {ex}")

        dest_path.parent.mkdir(parents=True, exist_ok=True)
        bpy.data.libraries.write(
            str(dest_path),
            {target_db},
            fake_user=True,
            compress=True,
        )
        print(f"[+] Extracted clean-room asset '{asset_name}' -> {item['dest_rel_path']}")


if __name__ == "__main__":
    main()
"""
)

_SCRUB_EXISTING_SCRIPT = (
    "import json, shutil, sys\n"
    + _SCRUB_HELPERS
    + r"""

ASSET_COLLECTIONS = (
    "materials",
    "node_groups",
    "objects",
    "collections",
    "worlds",
    "actions",
    "brushes",
)


def main():
    argv = sys.argv
    cfg_path = argv[argv.index("--") + 1]
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    for entry in cfg["blend_files"]:
        blend_path = Path(entry["abs_path"])
        rel_path = entry["rel_path"]

        bpy.ops.wm.read_homefile(use_factory_startup=True, use_empty=True, load_ui=False)

        with bpy.data.libraries.load(str(blend_path), assets_only=True, link=False) as (df, dt):
            for col_attr in ASSET_COLLECTIONS:
                names = list(getattr(df, col_attr, []) or [])
                if names:
                    setattr(dt, col_attr, names)

        make_all_local()

        asset_dbs = set()
        for col_attr in ASSET_COLLECTIONS:
            for db in getattr(bpy.data, col_attr):
                if getattr(db, "asset_data", None):
                    asset_dbs.add(db)

        if not asset_dbs:
            print(f"[!] No marked assets in {rel_path}; skipped scrubbing.")
            continue

        scrub_external_paths(blend_path)

        for db in asset_dbs:
            if not db.preview or db.preview.image_size[0] == 0:
                try:
                    db.asset_generate_preview()
                except Exception as ex:
                    print(f"[!] Preview generation skipped for '{db.name}': {ex}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_out = Path(tmp) / blend_path.name
            bpy.data.libraries.write(
                str(tmp_out),
                asset_dbs,
                fake_user=True,
                compress=True,
            )
            shutil.move(str(tmp_out), str(blend_path))

        print(f"[+] Clean-room scrubbed: {rel_path} ({len(asset_dbs)} asset(s))")


if __name__ == "__main__":
    main()
"""
)


def _read_blend_raw_bytes(blend_path: Path) -> bytes:
    raw = blend_path.read_bytes()
    if _zstd is not None and raw.startswith(b"\x28\xb5\x2f\xfd"):
        try:
            return _zstd.decompress(raw)
        except Exception:
            return raw
    return raw


def _collect_forbidden_tokens(
    local_cfg: dict,
    state: dict | None = None,
    extra_source_path: Path | None = None,
    extra_source_dir: Path | None = None,
    public_names: set[str] | None = None,
) -> list[str]:
    tokens: list[str] = []
    safe_public = {s.lower() for s in (public_names or set())}

    def add_token(val: str) -> None:
        cleaned = val.strip()
        if len(cleaned) < 4:
            return
        lower = cleaned.lower()
        if lower in _GENERIC_FOLDER_NAMES or lower in safe_public:
            return
        if cleaned not in tokens:
            tokens.append(cleaned)

    for src in local_cfg.get("source_dirs", []):
        add_token(src)
        add_token(src.replace("\\", "/"))

    for item in local_cfg.get("privacy_forbidden_strings", []):
        add_token(item)
        add_token(item.replace("\\", "/"))

    if extra_source_path is not None:
        add_token(extra_source_path.stem)
        if extra_source_dir is not None:
            try:
                rel_parts = extra_source_path.parent.relative_to(extra_source_dir).parts
            except ValueError:
                rel_parts = ()
            for part in rel_parts:
                add_token(part)

    if state:
        for imp in state.get("imported", {}).values():
            if not isinstance(imp, dict) or not imp.get("source_path"):
                continue
            sp = Path(imp["source_path"])
            add_token(sp.stem)

    return tokens


def verify_blend_privacy(
    blend_path: Path,
    forbidden_tokens: list[str],
    check_drive_paths: bool = True,
) -> list[str]:
    """Scan a .blend payload (excluding DNA1 struct table) for private paths or tokens."""
    blob = _read_blend_raw_bytes(blend_path)
    dna_idx = blob.find(b"DNA1")
    payload = blob[:dna_idx] if dna_idx != -1 else blob
    payload_lower = payload.lower()
    hits: list[str] = []

    for tok in forbidden_tokens:
        if tok.encode("utf-8").lower() in payload_lower:
            hits.append(f"forbidden token {tok!r}")

    if check_drive_paths:
        for match in _DRIVE_PATH_RE.findall(payload):
            decoded = match.decode("utf-8", errors="replace")
            hits.append(f"embedded drive path {decoded!r}")

    return hits


def harvest_selected_assets(
    blender: BlenderInstallation,
    root_dir: Path,
    local_cfg: dict,
    state: dict,
    selected: list[HarvestCandidate],
) -> None:
    """Extract selected marked assets in a clean-room Blender pass and verify zero path leaks."""
    if not selected:
        return

    imported_map: dict = state.get("imported", {})
    reserved_paths: set[str] = {
        entry["dest_rel_path"]
        for entry in imported_map.values()
        if isinstance(entry, dict) and entry.get("dest_rel_path")
    }
    for cand in selected:
        if cand.asset_key in imported_map:
            cand.dest_rel_path = imported_map[cand.asset_key]["dest_rel_path"]
            reserved_paths.add(cand.dest_rel_path)
        else:
            cand.dest_rel_path = _assign_dest_rel_path(
                root_dir=root_dir,
                collection_attr=cand.collection_attr,
                node_tree_type=cand.node_tree_type,
                asset_name=cand.asset_name,
                reserved_paths=reserved_paths,
            )

    print(f"\n[+] Extracting {len(selected)} clean-room asset(s)...")
    items = [
        {
            "source_path": str(c.source_path),
            "dest_path": str(root_dir / c.dest_rel_path),
            "dest_rel_path": c.dest_rel_path,
            "collection_attr": c.collection_attr,
            "node_tree_type": c.node_tree_type,
            "asset_name": c.asset_name,
        }
        for c in selected
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        worker_py = tmp / "harvest.py"
        cfg_json = tmp / "harvest_cfg.json"
        worker_py.write_text(_HARVEST_SCRIPT, encoding="utf-8")
        cfg_json.write_text(json.dumps({"items": items}, indent=2), encoding="utf-8")

        res = subprocess.run(
            [
                str(blender.path),
                "-b",
                "--factory-startup",
                "-P",
                str(worker_py),
                "--",
                str(cfg_json),
            ],
            cwd=root_dir,
            shell=False,
        )
        if res.returncode != 0:
            print("[-] Clean-room asset harvest failed.")
            sys.exit(res.returncode)

    for cand in selected:
        dest_path = root_dir / cand.dest_rel_path
        public_names = {cand.asset_name, slugify(cand.asset_name)}
        forbidden = _collect_forbidden_tokens(
            local_cfg=local_cfg,
            state=state,
            extra_source_path=cand.source_path,
            extra_source_dir=cand.source_dir,
            public_names=public_names,
        )
        leaks = verify_blend_privacy(dest_path, forbidden, check_drive_paths=True)
        if leaks:
            if dest_path.exists():
                dest_path.unlink()
            print(f"[-] PRIVACY GATE ABORT: Removed {cand.dest_rel_path} because leaks were detected:")
            for leak in leaks:
                print(f"    - {leak}")
            sys.exit(1)

        state["imported"][cand.asset_key] = {
            "source_path": str(cand.source_path),
            "source_mtime_ns": cand.source_mtime_ns,
            "dest_rel_path": cand.dest_rel_path,
            "asset_name": cand.asset_name,
            "id_type": cand.id_type,
        }

    save_harvest_state(root_dir, state)
    print(f"[OK] Verified privacy & recorded {len(selected)} harvested asset(s).")


def scrub_existing_blends(
    blender: BlenderInstallation,
    root_dir: Path,
    local_cfg: dict,
    state: dict,
    blend_files: list[Path],
) -> None:
    """Clean-room repackage existing .blend files in the repo to strip hidden local paths and scene clutter."""
    if not blend_files:
        print("\n[!] No .blend files found to scrub.")
        return

    print(f"\n[+] Clean-room scrubbing {len(blend_files)} existing .blend file(s)...")
    entries = [
        {
            "abs_path": str(p),
            "rel_path": p.relative_to(root_dir).as_posix(),
        }
        for p in blend_files
    ]

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        worker_py = tmp / "scrub_existing.py"
        cfg_json = tmp / "scrub_cfg.json"
        worker_py.write_text(_SCRUB_EXISTING_SCRIPT, encoding="utf-8")
        cfg_json.write_text(json.dumps({"blend_files": entries}, indent=2), encoding="utf-8")

        res = subprocess.run(
            [
                str(blender.path),
                "-b",
                "--factory-startup",
                "-P",
                str(worker_py),
                "--",
                str(cfg_json),
            ],
            cwd=root_dir,
            shell=False,
        )
        if res.returncode != 0:
            print("[-] Clean-room scrub failed.")
            sys.exit(res.returncode)

    public_names = {p.stem for p in blend_files}
    forbidden = _collect_forbidden_tokens(local_cfg=local_cfg, state=state, public_names=public_names)
    for p in blend_files:
        leaks = verify_blend_privacy(p, forbidden, check_drive_paths=True)
        if leaks:
            rel = p.relative_to(root_dir).as_posix()
            print(f"[-] Privacy leak remained after scrub in {rel}:")
            for leak in leaks:
                print(f"    - {leak}")
            sys.exit(1)

    print("[OK] All existing .blend files passed clean-room privacy scrub.")


def list_blend_files(root_dir: Path) -> list[Path]:
    """Return sorted .blend files in the repository, excluding backups and .git."""
    blend_files = [
        p
        for p in root_dir.rglob("*.blend")
        if ".git" not in p.parts
        and not p.name.startswith((".", "#"))
        and not p.name.endswith("@")
    ]
    blend_files.sort()
    return blend_files


def check_blend_file_sizes(blend_files: list[Path], root_dir: Path) -> None:
    """Warn about large .blend files that approach or exceed GitHub Pages limits."""
    for blend in blend_files:
        size = blend.stat().st_size
        rel = blend.relative_to(root_dir).as_posix()
        size_mb = size / (1024 * 1024)
        if size > MAX_SAFE_GITHUB_BYTES:
            print(
                f"[!] WARNING: {rel} is {size_mb:.1f} MiB (> 95 MiB). "
                "GitHub rejects files >= 100 MiB, and Git LFS breaks direct GitHub Pages streaming."
            )
        elif size > WARN_LARGE_FILE_BYTES:
            print(
                f"[!] Notice: {rel} is {size_mb:.1f} MiB. Consider keeping assets compact for fast remote streaming."
            )


def prune_orphaned_thumbnails(root_dir: Path) -> int:
    """Delete *_thumbnails directories whose source .blend file no longer exists."""
    removed = 0
    for thumb_dir in sorted(root_dir.rglob("*_thumbnails")):
        if ".git" in thumb_dir.parts or not thumb_dir.is_dir():
            continue
        stem = thumb_dir.name[: -len("_thumbnails")]
        source_blend = thumb_dir.parent / f"{stem}.blend"
        if not source_blend.is_file():
            shutil.rmtree(thumb_dir)
            rel = thumb_dir.relative_to(root_dir).as_posix()
            print(f"[+] Pruned orphaned thumbnail folder: {rel}")
            removed += 1
    return removed


def build_catalog_definitions(catalog_root: str) -> dict[str, str]:
    """Build deterministic hierarchical catalog paths under catalog_root."""
    root = catalog_root.strip() or "Asset Library"
    return {
        f"{root}": root,
        f"{root}/Models": "Models",
        f"{root}/Geometry Nodes": "Geometry Nodes",
        f"{root}/Geometry Nodes/Selectors": "Selectors",
        f"{root}/Geometry Nodes/Generators": "Generators",
        f"{root}/Geometry Nodes/Deformers": "Deformers",
        f"{root}/Shaders": "Shaders",
        f"{root}/Shaders/Materials": "Materials",
        f"{root}/Shaders/Materials/Stylized": "Stylized",
        f"{root}/Shaders/Materials/Photoreal": "Photoreal",
        f"{root}/Shaders/Node Groups": "Node Groups",
        f"{root}/Compositor": "Compositor",
        f"{root}/Compositor/Node Groups": "Node Groups",
        f"{root}/Other": "Other",
    }


def sync_catalog_file(root_dir: Path, catalog_defs: dict[str, str]) -> dict[str, str]:
    """Generate blender_assets.cats.txt with deterministic UUIDv5 mappings."""
    print("\n[+] Synchronizing blender_assets.cats.txt...")
    cats_file = root_dir / "blender_assets.cats.txt"
    path_to_uuid = {
        cat_path: str(uuid.uuid5(CATALOG_NAMESPACE, cat_path))
        for cat_path in catalog_defs
    }

    lines = [
        "# This is an Asset Catalog Definition file for Blender.",
        "# Empty lines and lines starting with '#' will be ignored.",
        "# The first non-comment line must be 'VERSION <number>'.",
        "",
        "VERSION 1",
        "",
    ]
    for cat_path, display_name in catalog_defs.items():
        lines.append(f"{path_to_uuid[cat_path]}:{cat_path}:{display_name}")

    desired_content = "\n".join(lines) + "\n"
    existing_bytes = cats_file.read_bytes() if cats_file.is_file() else None
    desired_bytes = desired_content.encode("utf-8")

    if existing_bytes != desired_bytes:
        cats_file.write_bytes(desired_bytes)
        print(f"[OK] Updated {cats_file.name} ({len(catalog_defs)} catalogs).")
    else:
        print(f"[OK] {cats_file.name} already up to date ({len(catalog_defs)} catalogs).")

    return path_to_uuid


_CONSOLIDATE_SCRIPT = r"""
import json
import re
import sys
import bpy

ACRONYM_MAP = {
    "pbr": "PBR",
    "npr": "NPR",
    "hdri": "HDRI",
    "hdr": "HDR",
    "uv": "UV",
    "sss": "SSS",
    "vfx": "VFX",
    "lod": "LOD",
    "sdf": "SDF",
    "ao": "AO",
    "ior": "IOR",
    "rgb": "RGB",
    "hsv": "HSV",
    "osl": "OSL",
    "2d": "2D",
    "3d": "3D",
}


def format_tag(raw_tag: str) -> str:
    words = raw_tag.strip().split()
    formatted = []
    for word in words:
        lower = word.lower()
        if lower in ACRONYM_MAP:
            formatted.append(ACRONYM_MAP[lower])
        else:
            formatted.append(word.title())
    return " ".join(formatted)


def compute_normalized_tags(asset_data, extra_tags, default_author):
    raw_tags = [t.name.strip() for t in asset_data.tags if t.name.strip()]
    cleaned_tags = {format_tag(t) for t in raw_tags}
    for t in extra_tags:
        cleaned_tags.add(format_tag(t))
    if default_author:
        cleaned_tags.add(format_tag(default_author))
    return sorted(cleaned_tags)


def get_search_context(item):
    name_lower = item.name.lower()
    raw_tag_names = [t.name.lower().strip() for t in item.asset_data.tags]
    search_blob = name_lower + " " + " ".join(raw_tag_names)
    tokens = set(re.findall(r"[a-z0-9]+", search_blob))
    return search_blob, tokens


def route_material(mat, cat_map, root_name):
    blob, tokens = get_search_context(mat)
    extra_tags = ["Material", "Shader"]

    if (tokens & {"stylized", "toon", "npr", "anime", "cel", "cartoon"}) or "non-photoreal" in blob:
        chosen_cat = f"{root_name}/Shaders/Materials/Stylized"
        extra_tags.append("Stylized")
    elif (tokens & {"photoreal", "realistic", "pbr", "real"}) or "photo-real" in blob:
        chosen_cat = f"{root_name}/Shaders/Materials/Photoreal"
        extra_tags.append("Photoreal")
    else:
        chosen_cat = f"{root_name}/Shaders/Materials"

    if "procedural" in blob or "voronoi" in blob or "proc" in tokens:
        extra_tags.append("Procedural")

    return cat_map.get(chosen_cat, cat_map[f"{root_name}/Other"]), extra_tags


def route_node_group(ng, cat_map, root_name):
    blob, tokens = get_search_context(ng)

    if ng.type == "GEOMETRY":
        extra_tags = ["Geometry Nodes"]
        if tokens & {"selector", "select"} or "selector" in blob:
            chosen_cat = f"{root_name}/Geometry Nodes/Selectors"
            extra_tags.append("Selector")
        elif (tokens & {"generator", "generate", "gen"}) or "generator" in blob:
            chosen_cat = f"{root_name}/Geometry Nodes/Generators"
            extra_tags.append("Generator")
        elif "deform" in blob:
            chosen_cat = f"{root_name}/Geometry Nodes/Deformers"
            extra_tags.append("Deformer")
        else:
            chosen_cat = f"{root_name}/Geometry Nodes"
    elif ng.type == "SHADER":
        chosen_cat = f"{root_name}/Shaders/Node Groups"
        extra_tags = ["Shader", "Node Group"]
    elif ng.type == "COMPOSITING":
        chosen_cat = f"{root_name}/Compositor/Node Groups"
        extra_tags = ["Compositor", "Node Group"]
    else:
        chosen_cat = f"{root_name}/Other"
        extra_tags = ["Other"]

    return cat_map.get(chosen_cat, cat_map[f"{root_name}/Other"]), extra_tags


def route_model(item, cat_map, root_name):
    _blob, tokens = get_search_context(item)
    if tokens & {"other", "misc", "rig", "camera", "light"}:
        chosen_cat = f"{root_name}/Other"
        extra_tags = ["Other"]
    else:
        chosen_cat = f"{root_name}/Models"
        extra_tags = ["Model"]
    return cat_map.get(chosen_cat, cat_map[f"{root_name}/Other"]), extra_tags


def find_unpacked_dependencies():
    unpacked = []
    for img in bpy.data.images:
        if img.source in {"FILE", "SEQUENCE", "TILED", "MOVIE"} and img.filepath.strip() and not img.packed_file:
            unpacked.append(("Image", img))
    for font in bpy.data.fonts:
        if font.filepath.strip() and font.filepath != "<builtin>" and not font.packed_file:
            unpacked.append(("Font", font))
    for snd in bpy.data.sounds:
        if snd.filepath.strip() and not snd.packed_file:
            unpacked.append(("Sound", snd))
    return unpacked


def apply_asset_updates(item, target_cat_uuid, extra_tags, cfg, valid_specific_uuids):
    ad = item.asset_data
    if not ad:
        return False

    before = (
        ad.catalog_id,
        [t.name for t in ad.tags],
        ad.author,
        ad.use_preferred_import_method,
        ad.preferred_import_method,
    )

    if cfg["auto_catalogs"]:
        if not cfg["reclassify"] and ad.catalog_id in valid_specific_uuids:
            desired_cat = ad.catalog_id
        else:
            desired_cat = target_cat_uuid
        desired_tags = compute_normalized_tags(ad, extra_tags, cfg["default_author"])
    else:
        desired_cat = ad.catalog_id
        desired_tags = [t.name for t in ad.tags]

    desired_author = ad.author.strip() or cfg["default_author"] or ad.author
    if cfg["stamp_append"] and not ad.use_preferred_import_method:
        desired_use_pref = True
        desired_pref = "APPEND"
    else:
        desired_use_pref = ad.use_preferred_import_method
        desired_pref = ad.preferred_import_method

    after = (
        desired_cat,
        desired_tags,
        desired_author,
        desired_use_pref,
        desired_pref,
    )

    if after == before:
        return False

    ad.catalog_id = desired_cat
    if cfg["auto_catalogs"]:
        for old_tag in list(ad.tags):
            ad.tags.remove(old_tag)
        for tag in desired_tags:
            ad.tags.new(tag)
    ad.author = desired_author
    ad.use_preferred_import_method = desired_use_pref
    ad.preferred_import_method = desired_pref
    return True


def main():
    argv = sys.argv
    cfg_path = argv[argv.index("--") + 1]
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    cat_map = cfg["cat_map"]
    root_name = cfg["catalog_root"]
    valid_specific_uuids = {
        u
        for path, u in cat_map.items()
        if path not in (root_name, f"{root_name}/Other")
    }

    updated_count = 0
    unchanged_count = 0

    for entry in cfg["blend_files"]:
        abs_path = entry["abs_path"]
        rel_path = entry["rel_path"]
        bpy.ops.wm.open_mainfile(filepath=abs_path, load_ui=False)

        file_modified = False

        unpacked = find_unpacked_dependencies()
        if unpacked:
            if cfg["pack_external"]:
                for kind, datablock in unpacked:
                    try:
                        datablock.pack()
                        file_modified = True
                        print(f"[+] Packed external {kind}: {datablock.name} in {rel_path}")
                    except Exception as ex:
                        print(f"[!] Failed to pack {kind} '{datablock.name}' in {rel_path}: {ex}")
            else:
                names = ", ".join(f"{kind}:{db.name}" for kind, db in unpacked)
                print(
                    f"[!] WARNING: {rel_path} has unpacked external data ({names}). "
                    "Re-run with --pack-external or --scrub-existing."
                )

        if cfg["auto_catalogs"]:
            for mat in bpy.data.materials:
                if mat.asset_data:
                    cat_uuid, extra = route_material(mat, cat_map, root_name)
                    if apply_asset_updates(mat, cat_uuid, extra, cfg, valid_specific_uuids):
                        file_modified = True

            for ng in bpy.data.node_groups:
                if ng.asset_data:
                    cat_uuid, extra = route_node_group(ng, cat_map, root_name)
                    if apply_asset_updates(ng, cat_uuid, extra, cfg, valid_specific_uuids):
                        file_modified = True

            for obj in bpy.data.objects:
                if obj.asset_data:
                    cat_uuid, extra = route_model(obj, cat_map, root_name)
                    if apply_asset_updates(obj, cat_uuid, extra, cfg, valid_specific_uuids):
                        file_modified = True

            for col in bpy.data.collections:
                if col.asset_data:
                    cat_uuid, extra = route_model(col, cat_map, root_name)
                    if apply_asset_updates(col, cat_uuid, extra, cfg, valid_specific_uuids):
                        file_modified = True

            for act in bpy.data.actions:
                if act.asset_data:
                    if apply_asset_updates(act, cat_map[f"{root_name}/Other"], ["Animation"], cfg, valid_specific_uuids):
                        file_modified = True

            for wrd in bpy.data.worlds:
                if wrd.asset_data:
                    if apply_asset_updates(wrd, cat_map[f"{root_name}/Other"], ["World"], cfg, valid_specific_uuids):
                        file_modified = True
        else:
            for col in (
                bpy.data.materials,
                bpy.data.node_groups,
                bpy.data.objects,
                bpy.data.collections,
                bpy.data.actions,
                bpy.data.worlds,
            ):
                for item in col:
                    if item.asset_data:
                        if apply_asset_updates(item, "", [], cfg, valid_specific_uuids):
                            file_modified = True

        if file_modified:
            bpy.context.preferences.filepaths.save_version = 0
            bpy.ops.wm.save_mainfile(compress=True)
            updated_count += 1
            print(f"[+] Updated metadata & saved: {rel_path}")
        else:
            unchanged_count += 1

    print(
        f"[OK] Processed {len(cfg['blend_files'])} .blend file(s): "
        f"{updated_count} updated, {unchanged_count} already up to date."
    )


if __name__ == "__main__":
    main()
"""


def consolidate_and_prepare_assets(
    blender: BlenderInstallation,
    root_dir: Path,
    blend_files: list[Path],
    auto_catalogs: bool,
    catalog_root: str,
    cat_map: dict[str, str],
    default_author: str,
    reclassify: bool,
    pack_external: bool,
    keep_import_method: bool,
) -> None:
    """Run a single headless Blender pass to consolidate metadata and check dependencies."""
    if not blend_files:
        print("\n[!] No .blend files found; skipping asset metadata pass.")
        return

    mode_label = "consolidating catalogs/tags & checking" if auto_catalogs else "checking"
    print(f"\n[+] {mode_label.capitalize()} {len(blend_files)} .blend file(s) in single Blender session...")

    config = {
        "auto_catalogs": auto_catalogs,
        "catalog_root": catalog_root,
        "cat_map": cat_map,
        "reclassify": reclassify,
        "pack_external": pack_external,
        "default_author": default_author,
        "stamp_append": not keep_import_method,
        "blend_files": [
            {
                "abs_path": str(p),
                "rel_path": p.relative_to(root_dir).as_posix(),
            }
            for p in blend_files
        ],
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        worker_py = tmp / "worker.py"
        config_json = tmp / "config.json"
        worker_py.write_text(_CONSOLIDATE_SCRIPT, encoding="utf-8")
        config_json.write_text(json.dumps(config, indent=2), encoding="utf-8")

        cmd = [
            str(blender.path),
            "-b",
            "--factory-startup",
            "-P",
            str(worker_py),
            "--",
            str(config_json),
        ]
        res = subprocess.run(cmd, cwd=root_dir, shell=False)
        if res.returncode != 0:
            print("[-] Blender metadata pass failed.")
            sys.exit(res.returncode)


def _sha256_prefixed(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            digest.update(chunk)
    return f"SHA256:{digest.hexdigest()}"


def _resolve_rel_url(root_dir: Path, url_str: str) -> Path | None:
    unquoted = urllib.parse.unquote(url_str).lstrip("/")
    if not unquoted:
        return None
    candidate = (root_dir / unquoted).resolve()
    try:
        candidate.relative_to(root_dir.resolve())
    except ValueError:
        return None
    return candidate


def normalize_index_line_endings(root_dir: Path) -> None:
    """Ensure generated JSON files use LF endings and recompute SHA-256 hashes cleanly."""
    v1_dir = root_dir / "_v1"
    meta_path = root_dir / "_asset-library-meta.json"
    if not v1_dir.is_dir() or not meta_path.is_file():
        return

    for page_path in sorted(v1_dir.glob("assets-*.json")):
        raw = page_path.read_bytes()
        if b"\r\n" in raw:
            page_path.write_bytes(raw.replace(b"\r\n", b"\n"))

    index_path = v1_dir / "asset-index.json"
    if index_path.is_file():
        index_data = json.loads(index_path.read_text(encoding="utf-8"))
        for page_ref in index_data.get("pages", []):
            page_url = page_ref.get("url", "")
            page_path = _resolve_rel_url(root_dir, page_url)
            if page_path and page_path.is_file():
                page_ref["hash"] = _sha256_prefixed(page_path)
        index_path.write_bytes((json.dumps(index_data, indent=2) + "\n").encode("utf-8"))

        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        api_v1 = (meta.get("api_versions") or {}).get("v1")
        if isinstance(api_v1, dict):
            api_v1["hash"] = _sha256_prefixed(index_path)
        meta_path.write_bytes((json.dumps(meta, indent=2) + "\n").encode("utf-8"))
    else:
        raw_meta = meta_path.read_bytes()
        if b"\r\n" in raw_meta:
            meta_path.write_bytes(raw_meta.replace(b"\r\n", b"\n"))


def _check_privacy_in_repo(root_dir: Path, errors: list[str]) -> None:
    """Ensure local private files stay untracked and no forbidden paths or drive paths exist in repo."""
    if (root_dir / ".git").exists():
        try:
            tracked = subprocess.check_output(
                ["git", "ls-files"],
                cwd=root_dir,
                text=True,
                shell=False,
            ).splitlines()
            tracked_set = set(tracked)
            for priv in PRIVATE_LOCAL_FILES:
                if priv in tracked_set:
                    errors.append(f"Private local file is tracked by Git: {priv}")
        except (OSError, subprocess.SubprocessError):
            pass

    cfg_path = root_dir / LOCAL_CONFIG_FILE
    if cfg_path.is_file():
        local_cfg = load_local_config(root_dir)
        state = load_harvest_state(root_dir)
        public_names = {p.stem for p in list_blend_files(root_dir)}
        forbidden = _collect_forbidden_tokens(
            local_cfg=local_cfg,
            state=state,
            public_names=public_names,
        )
    else:
        forbidden = []

    if forbidden:
        forbidden_lower = [(tok, tok.encode("utf-8").lower()) for tok in forbidden]
        text_targets = [
            root_dir / "_asset-library-meta.json",
            root_dir / "blender_assets.cats.txt",
            root_dir / "index.html",
            root_dir / "README.md",
            root_dir / "ARCHITECTURE.md",
        ]
        v1_dir = root_dir / "_v1"
        if v1_dir.is_dir():
            text_targets.extend(sorted(v1_dir.glob("*.json")))

        for tpath in text_targets:
            if not tpath.is_file():
                continue
            blob = tpath.read_bytes().lower()
            for tok, tok_bytes in forbidden_lower:
                if tok_bytes in blob:
                    rel = tpath.relative_to(root_dir).as_posix()
                    errors.append(f"Privacy leak in {rel}: contains {tok!r}")

    for blend in list_blend_files(root_dir):
        rel = blend.relative_to(root_dir).as_posix()
        leaks = verify_blend_privacy(
            blend,
            forbidden,
            check_drive_paths=True,
        )
        for leak in leaks:
            errors.append(f"Privacy leak in {rel}: {leak}")


def validate_repository(root_dir: Path) -> bool:
    """Validate remote asset library metadata, hashes, thumbnails, .blend coverage, and privacy."""
    errors: list[str] = []

    nojekyll = root_dir / ".nojekyll"
    if not nojekyll.is_file():
        errors.append("Missing root '.nojekyll' regular file (required by GitHub Pages for _v1/ paths).")

    meta_path = root_dir / "_asset-library-meta.json"
    if not meta_path.is_file():
        errors.append("Missing '_asset-library-meta.json'.")
        _print_validation_result(errors)
        return False

    try:
        meta_bytes = meta_path.read_bytes()
        if b"\r\n" in meta_bytes:
            errors.append(
                "_asset-library-meta.json: contains CRLF (\\r\\n) line endings; "
                "run 'python publish.py --build-only' to normalize to LF."
            )
        meta = json.loads(meta_bytes.decode("utf-8"))
    except json.JSONDecodeError as ex:
        errors.append(f"Invalid JSON in _asset-library-meta.json: {ex}")
        _print_validation_result(errors)
        return False

    if not isinstance(meta.get("name"), str) or not meta["name"].strip():
        errors.append("_asset-library-meta.json: missing non-empty 'name'.")
    contact = meta.get("contact")
    if not isinstance(contact, dict) or not isinstance(contact.get("name"), str) or not contact["name"].strip():
        errors.append("_asset-library-meta.json: missing 'contact.name'.")

    api_v1 = (meta.get("api_versions") or {}).get("v1")
    if not isinstance(api_v1, dict) or not api_v1.get("url") or not api_v1.get("hash"):
        errors.append("_asset-library-meta.json: missing 'api_versions.v1.url' or 'hash'.")
        _print_validation_result(errors)
        return False

    index_path = _resolve_rel_url(root_dir, api_v1["url"])
    if not index_path or not index_path.is_file():
        errors.append(f"Missing index file referenced by meta: {api_v1['url']}")
        _print_validation_result(errors)
        return False

    actual_index_hash = _sha256_prefixed(index_path)
    if actual_index_hash != api_v1["hash"]:
        errors.append(
            f"Hash mismatch for {api_v1['url']}: expected {api_v1['hash']}, got {actual_index_hash}."
        )

    try:
        index_bytes = index_path.read_bytes()
        if b"\r\n" in index_bytes:
            errors.append(
                f"{api_v1['url']}: contains CRLF (\\r\\n) line endings; "
                "run 'python publish.py --build-only' to normalize to LF."
            )
        index_data = json.loads(index_bytes.decode("utf-8"))
    except json.JSONDecodeError as ex:
        errors.append(f"Invalid JSON in {api_v1['url']}: {ex}")
        _print_validation_result(errors)
        return False

    for req_key in ("schema_version", "asset_size_bytes", "asset_count", "file_count", "pages"):
        if req_key not in index_data:
            errors.append(f"asset-index.json: missing '{req_key}'.")

    pages = index_data.get("pages")
    if not isinstance(pages, list):
        errors.append("asset-index.json: 'pages' must be a list.")
        _print_validation_result(errors)
        return False

    indexed_blend_paths: set[str] = set()
    total_assets = 0
    total_files = 0

    for page_ref in pages:
        page_url = page_ref.get("url", "")
        page_hash = page_ref.get("hash", "")
        page_path = _resolve_rel_url(root_dir, page_url)
        if not page_path or not page_path.is_file():
            errors.append(f"Missing index page: {page_url}")
            continue

        actual_page_hash = _sha256_prefixed(page_path)
        if actual_page_hash != page_hash:
            errors.append(
                f"Hash mismatch for {page_url}: expected {page_hash}, got {actual_page_hash}."
            )

        try:
            page_bytes = page_path.read_bytes()
            if b"\r\n" in page_bytes:
                errors.append(
                    f"{page_url}: contains CRLF (\\r\\n) line endings; "
                    "run 'python publish.py --build-only' to normalize to LF."
                )
            page_data = json.loads(page_bytes.decode("utf-8"))
        except json.JSONDecodeError as ex:
            errors.append(f"Invalid JSON in {page_url}: {ex}")
            continue

        assets = page_data.get("assets", [])
        files = page_data.get("files", [])
        total_assets += len(assets)
        total_files += len(files)

        if page_data.get("asset_count") != len(assets):
            errors.append(f"{page_url}: asset_count ({page_data.get('asset_count')}) != len(assets) ({len(assets)}).")
        if page_data.get("file_count") != len(files):
            errors.append(f"{page_url}: file_count ({page_data.get('file_count')}) != len(files) ({len(files)}).")

        for file_entry in files:
            rel_file = file_entry.get("path", "")
            indexed_blend_paths.add(rel_file)
            disk_file = _resolve_rel_url(root_dir, rel_file)
            if not disk_file or not disk_file.is_file():
                errors.append(f"{page_url}: indexed .blend missing on disk: {rel_file}")
                continue
            actual_size = disk_file.stat().st_size
            if actual_size != file_entry.get("size_in_bytes"):
                errors.append(
                    f"{rel_file}: size mismatch (indexed {file_entry.get('size_in_bytes')}, disk {actual_size})."
                )
            actual_file_hash = _sha256_prefixed(disk_file)
            if actual_file_hash != file_entry.get("hash"):
                errors.append(
                    f"{rel_file}: hash mismatch (indexed {file_entry.get('hash')}, disk {actual_file_hash})."
                )

        for asset in assets:
            thumb = asset.get("thumbnail")
            if isinstance(thumb, dict) and thumb.get("url"):
                thumb_path = _resolve_rel_url(root_dir, thumb["url"])
                if not thumb_path or not thumb_path.is_file():
                    errors.append(
                        f"Asset '{asset.get('name')}': missing thumbnail {thumb['url']}"
                    )
                else:
                    actual_thumb_hash = _sha256_prefixed(thumb_path)
                    if actual_thumb_hash != thumb.get("hash"):
                        errors.append(
                            f"Thumbnail hash mismatch for {thumb['url']}: "
                            f"expected {thumb.get('hash')}, got {actual_thumb_hash}."
                        )

    if index_data.get("asset_count") != total_assets:
        errors.append(
            f"asset-index.json: asset_count ({index_data.get('asset_count')}) != sum of pages ({total_assets})."
        )
    if index_data.get("file_count") != total_files:
        errors.append(
            f"asset-index.json: file_count ({index_data.get('file_count')}) != sum of pages ({total_files})."
        )

    for blend in list_blend_files(root_dir):
        rel_blend = blend.relative_to(root_dir).as_posix()
        if rel_blend not in indexed_blend_paths:
            errors.append(
                f"Unindexed .blend file on disk: {rel_blend} (run 'python publish.py --build-only')."
            )

    _check_privacy_in_repo(root_dir, errors)
    _print_validation_result(errors)
    return not errors


def _print_validation_result(errors: list[str]) -> None:
    if errors:
        print("\n[-] Repository validation FAILED:")
        for err in errors:
            print(f"    - {err}")
    else:
        print("\n[OK] Repository validation passed (metadata, hashes, thumbnails, privacy, and .nojekyll verified).")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, harvest, scrub, validate, and publish a Blender 5.2+ Remote Asset Library."
    )
    parser.add_argument(
        "--init",
        action="store_true",
        help="Run the interactive bootstrap setup wizard for metadata, auto-catalogs, and harvest folders.",
    )
    parser.add_argument(
        "--scan",
        action="store_true",
        help="Dry-run scan of configured local source project folders for marked assets, then exit.",
    )
    parser.add_argument(
        "--harvest-dir",
        default=None,
        help="Add a local Blender projects directory to .publish.local.json and scan it.",
    )
    parser.add_argument(
        "--exclude-dir",
        default=None,
        help="Add a subfolder name or path (e.g., third-party study folder) to exclude_dirs in .publish.local.json.",
    )
    parser.add_argument(
        "--no-harvest",
        action="store_true",
        help="Skip scanning local source project directories on this run.",
    )
    parser.add_argument(
        "--reset-ignored",
        action="store_true",
        help="Clear the ignored assets list in .harvest-state.json so skipped assets appear again.",
    )
    parser.add_argument(
        "--include-existing",
        action="store_true",
        help="Include marked assets whose names already exist in _v1/assets-*.json in the candidate menu.",
    )
    parser.add_argument(
        "--scrub-existing",
        action="store_true",
        help="Clean-room repackage existing .blend files in the repo to strip hidden local paths and scene clutter.",
    )
    parser.add_argument(
        "--reclassify",
        action="store_true",
        help="Re-run keyword catalog routing (when auto_catalogs is enabled) even for already-categorized assets.",
    )
    parser.add_argument(
        "--build-only",
        "--no-push",
        action="store_true",
        help="Regenerate _v1/ index and thumbnails and validate without git commit/push.",
    )
    parser.add_argument(
        "-m",
        "--message",
        default=None,
        help="Git commit message (skips interactive prompt).",
    )
    parser.add_argument(
        "--pack-external",
        action="store_true",
        help="Automatically pack any unpacked external images, fonts, or sounds into .blend files.",
    )
    parser.add_argument(
        "--keep-import-method",
        action="store_true",
        help="Leave asset preferred_import_method untouched instead of defaulting unset assets to APPEND.",
    )
    parser.add_argument(
        "--blender",
        default=None,
        help="Explicit path to a Blender 5.2+ executable.",
    )
    parser.add_argument(
        "--blender-version",
        default=None,
        help="Prefer/require a specific installed Blender minor version (e.g., 5.2 or 5.3).",
    )
    parser.add_argument(
        "--prefer-lts",
        action="store_true",
        help="Prefer the newest installed Blender LTS release >= 5.2 over newer non-LTS releases.",
    )
    parser.add_argument(
        "--validate",
        action="store_true",
        help="Validate _asset-library-meta.json, _v1/ index hashes, thumbnails, privacy, and .nojekyll without running Blender.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Do not prompt for metadata, harvest selections, or commit message.",
    )
    return parser.parse_args()


def main() -> None:
    configure_stdio()
    args = parse_args()
    repo_root = Path(__file__).resolve().parent

    if args.validate:
        ok = validate_repository(repo_root)
        sys.exit(0 if ok else 1)

    local_cfg = load_local_config(
        repo_root,
        add_harvest_dir=args.harvest_dir,
        add_exclude_dir=args.exclude_dir,
    )
    state = load_harvest_state(repo_root)
    if args.reset_ignored:
        state["ignored"] = []
        save_harvest_state(repo_root, state)
        print("[OK] Cleared ignored assets list in .harvest-state.json.")

    meta_path = repo_root / "_asset-library-meta.json"
    meta = load_metadata(meta_path)
    meta, local_cfg = run_bootstrap_wizard(
        root_dir=repo_root,
        meta_path=meta_path,
        meta=meta,
        local_cfg=local_cfg,
        force=args.init,
        non_interactive=args.non_interactive,
        is_scan=args.scan,
    )

    if args.init:
        return

    blender = find_blender_binary(
        explicit_blender=args.blender,
        target_version=args.blender_version,
        prefer_lts=args.prefer_lts,
    )
    print(f"[+] Using {blender.raw_banner}: {blender.path}")

    has_sources = bool(local_cfg.get("source_dirs"))
    if args.scan and not has_sources:
        print(f"[-] No source directories configured in {LOCAL_CONFIG_FILE}. Pass --harvest-dir <path> or --init first.")
        sys.exit(1)

    # 1. Optional clean-room project harvester
    did_harvest_changes = False
    if has_sources and not args.no_harvest:
        candidates, stats = scan_source_projects(
            blender=blender,
            root_dir=repo_root,
            local_cfg=local_cfg,
            state=state,
            include_existing=args.include_existing,
        )
        print_scan_report(candidates, stats)
        write_candidate_report(repo_root, meta, local_cfg, state, candidates, stats)

        if args.scan:
            return

        if candidates and not args.non_interactive:
            selected, ignored = prompt_harvest_selection(candidates)
            if ignored:
                existing_ignored = set(state.get("ignored", []))
                for cand in ignored:
                    existing_ignored.add(cand.asset_key)
                state["ignored"] = sorted(existing_ignored)
                save_harvest_state(repo_root, state)
                did_harvest_changes = True
                print(
                    f"[OK] Remembered {len(ignored)} declined/ignored asset(s) "
                    "(use --reset-ignored to show again)."
                )
            if selected:
                harvest_selected_assets(
                    blender=blender,
                    root_dir=repo_root,
                    local_cfg=local_cfg,
                    state=state,
                    selected=selected,
                )
                did_harvest_changes = True

    contact_name = ((meta.get("contact") or {}).get("name") or "").strip()
    default_author = "" if contact_name in ("", "Your Name") else contact_name

    # 2. Clean orphaned thumbnails & inspect .blend files
    prune_orphaned_thumbnails(repo_root)
    blend_files = list_blend_files(repo_root)
    check_blend_file_sizes(blend_files, repo_root)

    if args.scrub_existing:
        scrub_existing_blends(
            blender=blender,
            root_dir=repo_root,
            local_cfg=local_cfg,
            state=state,
            blend_files=blend_files,
        )

    # 3. Optional auto-catalogs & metadata preparation
    auto_catalogs = bool(local_cfg.get("auto_catalogs", False))
    catalog_root = (local_cfg.get("catalog_root") or meta.get("name") or "Asset Library").strip()
    cat_map: dict[str, str] = {}
    if auto_catalogs:
        catalog_defs = build_catalog_definitions(catalog_root)
        cat_map = sync_catalog_file(repo_root, catalog_defs)

    consolidate_and_prepare_assets(
        blender=blender,
        root_dir=repo_root,
        blend_files=blend_files,
        auto_catalogs=auto_catalogs,
        catalog_root=catalog_root,
        cat_map=cat_map,
        default_author=default_author,
        reclassify=args.reclassify,
        pack_external=args.pack_external,
        keep_import_method=args.keep_import_method,
    )

    # 4. Generate native Blender asset listing & WebP thumbnails, then normalize LF line endings
    run_cmd(
        [str(blender.path), "-b", "-c", "asset_listing", "generate", "."],
        "Generating Asset Listing & Previews",
        cwd=repo_root,
    )
    normalize_index_line_endings(repo_root)

    if did_harvest_changes and has_sources:
        refreshed_cands, refreshed_stats = scan_source_projects(
            blender=blender,
            root_dir=repo_root,
            local_cfg=local_cfg,
            state=state,
            include_existing=args.include_existing,
        )
        write_candidate_report(repo_root, meta, local_cfg, state, refreshed_cands, refreshed_stats)

    # 5. Validate output integrity & privacy
    if not validate_repository(repo_root):
        sys.exit(1)

    if args.build_only:
        print("\n[OK] Local build complete (--build-only: skipped git commit and push).")
        return

    # 6. Check Git status & push
    status = subprocess.check_output(
        ["git", "status", "--porcelain"],
        cwd=repo_root,
        text=True,
        shell=False,
    ).strip()
    if not status:
        print("\n[OK] Everything is up to date. Nothing to push.")
        return

    commit_msg = args.message
    if not commit_msg:
        if args.non_interactive:
            commit_msg = "Update remote asset library"
        else:
            commit_msg = input("\nEnter commit summary (or press Enter for default): ").strip()
            if not commit_msg:
                commit_msg = "Update remote asset library"

    run_cmd(["git", "add", "-A"], "Staging files", cwd=repo_root)
    run_cmd(["git", "commit", "-m", commit_msg], "Committing changes", cwd=repo_root)
    run_cmd(["git", "push"], "Pushing to GitHub", cwd=repo_root)

    print("\n[OK] Remote asset library published successfully!")


if __name__ == "__main__":
    main()
