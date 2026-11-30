from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse

MIN_BLENDER_VERSION = (5, 2)
MAX_SAFE_GITHUB_BYTES = 95 * 1024 * 1024
WARN_LARGE_FILE_BYTES = 50 * 1024 * 1024

_VERSION_RE = re.compile(r"Blender\s+(\d+)\.(\d+)(?:\.(\d+))?")


@dataclass(frozen=True)
class BlenderInstallation:
    """Discovered Blender installation meeting the minimum version requirement."""

    path: Path
    version: tuple[int, int, int]
    is_lts: bool
    raw_banner: str


def configure_stdio() -> None:
    """Ensure UTF-8 console output does not fail on Windows codepages."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except OSError:
                pass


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


def ensure_library_metadata(meta_path: Path, non_interactive: bool) -> dict:
    """Prompt once on first run if _asset-library-meta.json still contains placeholders."""
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    else:
        meta = {
            "api_versions": {},
            "name": "Your Asset Library",
            "contact": {
                "name": "Your Name",
                "url": "https://example.org/",
            },
        }

    if non_interactive or meta.get("name") != "Your Asset Library":
        return meta

    print("\n[+] First-time setup: configure _asset-library-meta.json (press Enter to keep defaults).")
    lib_name = input("    Library Name [Your Asset Library]: ").strip() or "Your Asset Library"
    author_name = input("    Author / Studio Name [Your Name]: ").strip() or "Your Name"
    author_url = input("    Website / Social URL [https://example.org/]: ").strip() or "https://example.org/"
    author_email = input("    Contact Email (optional, Enter to omit): ").strip()

    contact: dict[str, str] = {"name": author_name, "url": author_url}
    if author_email:
        contact["email"] = author_email

    meta["name"] = lib_name
    meta["contact"] = contact
    meta_path.write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    print(f"[OK] Saved {meta_path.name}.")
    return meta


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


_ASSET_CHECK_WORKER = r"""
import json
import sys
import bpy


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


def iter_asset_datablocks():
    collections = (
        bpy.data.materials,
        bpy.data.node_groups,
        bpy.data.objects,
        bpy.data.collections,
        bpy.data.actions,
        bpy.data.worlds,
    )
    for col in collections:
        for item in col:
            if item.asset_data:
                yield item


def main():
    argv = sys.argv
    cfg_path = argv[argv.index("--") + 1]
    with open(cfg_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    updated_count = 0
    unchanged_count = 0
    default_author = cfg["default_author"]
    stamp_append = cfg["stamp_append"]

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
                    "Re-run with --pack-external or pack in Blender."
                )

        for item in iter_asset_datablocks():
            ad = item.asset_data
            before = (
                ad.author,
                ad.use_preferred_import_method,
                ad.preferred_import_method,
            )

            desired_author = ad.author.strip() or default_author or ad.author
            if stamp_append and not ad.use_preferred_import_method:
                desired_use_pref = True
                desired_pref = "APPEND"
            else:
                desired_use_pref = ad.use_preferred_import_method
                desired_pref = ad.preferred_import_method

            after = (desired_author, desired_use_pref, desired_pref)
            if after != before:
                ad.author = desired_author
                ad.use_preferred_import_method = desired_use_pref
                ad.preferred_import_method = desired_pref
                file_modified = True

        if file_modified:
            bpy.context.preferences.filepaths.save_version = 0
            bpy.ops.wm.save_mainfile(compress=True)
            updated_count += 1
            print(f"[+] Updated asset metadata & saved: {rel_path}")
        else:
            unchanged_count += 1

    print(
        f"[OK] Checked {len(cfg['blend_files'])} .blend file(s): "
        f"{updated_count} updated, {unchanged_count} already up to date."
    )


if __name__ == "__main__":
    main()
"""


def check_and_prepare_assets(
    blender: BlenderInstallation,
    root_dir: Path,
    blend_files: list[Path],
    default_author: str,
    pack_external: bool,
    keep_import_method: bool,
) -> None:
    """Inspect .blend files in a single headless session and stamp optional defaults."""
    if not blend_files:
        return

    print(f"\n[+] Inspecting {len(blend_files)} .blend file(s) in single Blender session...")
    config = {
        "default_author": default_author,
        "pack_external": pack_external,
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
        worker_py.write_text(_ASSET_CHECK_WORKER, encoding="utf-8")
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
            print("[-] Blender asset inspection pass failed.")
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


def validate_repository(root_dir: Path) -> bool:
    """Validate remote asset library metadata, hashes, thumbnails, and .blend coverage."""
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
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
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
        index_data = json.loads(index_path.read_text(encoding="utf-8"))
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
            page_data = json.loads(page_path.read_text(encoding="utf-8"))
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

    _print_validation_result(errors)
    return not errors


def _print_validation_result(errors: list[str]) -> None:
    if errors:
        print("\n[-] Repository validation FAILED:")
        for err in errors:
            print(f"    - {err}")
    else:
        print("\n[OK] Repository validation passed (metadata, hashes, thumbnails, and .nojekyll verified).")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build, validate, and publish a Blender 5.2+ Remote Asset Library."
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
        help="Validate _asset-library-meta.json, _v1/ index hashes, thumbnails, and .nojekyll without running Blender.",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Do not prompt for metadata or commit message.",
    )
    return parser.parse_args()


def main() -> None:
    configure_stdio()
    args = parse_args()
    repo_root = Path(__file__).resolve().parent

    if args.validate:
        ok = validate_repository(repo_root)
        sys.exit(0 if ok else 1)

    blender = find_blender_binary(
        explicit_blender=args.blender,
        target_version=args.blender_version,
        prefer_lts=args.prefer_lts,
    )
    print(f"[+] Using {blender.raw_banner}: {blender.path}")

    # 1. Optional first-run library metadata configuration
    meta = ensure_library_metadata(
        repo_root / "_asset-library-meta.json",
        non_interactive=args.non_interactive,
    )
    contact_name = ((meta.get("contact") or {}).get("name") or "").strip()
    default_author = "" if contact_name in ("", "Your Name") else contact_name

    # 2. Clean orphaned thumbnails & inspect .blend files
    prune_orphaned_thumbnails(repo_root)
    blend_files = list_blend_files(repo_root)
    check_blend_file_sizes(blend_files, repo_root)

    check_and_prepare_assets(
        blender=blender,
        root_dir=repo_root,
        blend_files=blend_files,
        default_author=default_author,
        pack_external=args.pack_external,
        keep_import_method=args.keep_import_method,
    )

    # 3. Generate native Blender asset listing & WebP thumbnails
    run_cmd(
        [str(blender.path), "-b", "-c", "asset_listing", "generate", "."],
        "Generating Asset Listing & Previews",
        cwd=repo_root,
    )

    # 4. Validate output integrity
    if not validate_repository(repo_root):
        sys.exit(1)

    if args.build_only:
        print("\n[OK] Local build complete (--build-only: skipped git commit and push).")
        return

    # 5. Check Git status & push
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
