#!/usr/bin/env python3
"""Safe PortMaster-New release packager (`host/package-port.py`) with non-RTR asset leak protection.

Builds a clean `<portname>.zip` ready for PortMaster PR submission:
  1. Excludes agent/debug scratch artifacts (`.orig`, `patches.manifest.json`, `*.trace.json`,
     `pass_prog_*`, `*.spv`, `*.log`, `__pycache__`, `.git`, `.DS_Store`, `*.qcow2`).
  2. Hard copyright guard (`NON_RTR_ASSET_LEAK_ERROR`): when `port.json` declares `"rtr": false`,
     blocks zip creation if proprietary commercial archives remain (`*.pck`, `data.win`, `game.droid`,
     `game.unx`, `Assembly-CSharp.dll`, `*.assets`, `*.resource`, `*.resS`, `*.bank`, `*.pak`,
     `*.wad`, `*.rgss*`, `*.rpgmvp`, or large data blobs > 10 MB unless allowlisted).
  3. Optionally runs `lint_port_dir()` pre-flight verification before writing the archive.
  4. Optionally generates a GitHub-Flavored Markdown verified compatibility table for the port's
     `README.md` from a `pm_bench_matrix` JSON report (`--matrix-report`, `--update-readme`).

Usage:
  ./host/package-port.py <port_dir> -o <out.zip> [--matrix-report matrix.json] [--update-readme]
  ./host/package-port.py <port_dir> --dry-run [--allow-asset "custom_splash.png"]
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import sys
import zipfile
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _SCRIPT_DIR.parent
if str(_REPO_ROOT / "mcp") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "mcp"))

_EXCLUDED_DIR_NAMES = frozenset({"__pycache__", ".git", ".svn", ".hg", ".pytest_cache", ".vscode", ".idea"})
_EXCLUDED_FILE_GLOBS = (
    "*.orig",
    "patches.manifest.json",
    "optimize.manifest.json",
    "*.trace.json",
    "*.latest.json",
    "pass_prog_*.vert",
    "pass_prog_*.frag",
    "vk_mod_*.spv",
    "*.log",
    "*.qcow2",
    ".DS_Store",
    "Thumbs.db",
    ".gitkeep",
    "*.swp",
    "*.tmp",
)

# Proprietary commercial game assets that MUST NOT ship inside an `rtr: false` PortMaster zip
_NON_RTR_FORBIDDEN_GLOBS = (
    "*.pck",
    "data.win",
    "game.droid",
    "game.unx",
    "game.ios",
    "Assembly-CSharp.dll",
    "Assembly-CSharp-firstpass.dll",
    "globalgamemanagers",
    "globalgamemanagers.assets",
    "resources.assets",
    "sharedassets*.assets",
    "*.assets",
    "*.resource",
    "*.resS",
    "*.bank",
    "*.pak",
    "*.wad",
    "*.rgss*",
    "*.rpgmvp",
    "*.rpgmvo",
    "*.love",
)
_NON_RTR_BLOB_MAX_BYTES = 10 * 1024 * 1024  # 10 MB threshold for suspicious media/asset blobs
_NON_RTR_BLOB_EXTS = frozenset({".ogg", ".wav", ".mp3", ".flac", ".mp4", ".webm", ".ogv", ".dat", ".bin", ".unity3d", ".bundle"})

_README_START = "<!-- pm-bench-compat-start -->"
_README_END = "<!-- pm-bench-compat-end -->"


def _matches_any(name: str, rel: str, patterns: tuple[str, ...] | list[str]) -> bool:
    low_n = name.lower()
    low_r = rel.lower()
    for pat in patterns:
        lp = pat.lower()
        if fnmatch.fnmatch(low_n, lp) or fnmatch.fnmatch(low_r, lp):
            return True
    return False


def _find_port_json(root: Path) -> Path | None:
    if (root / "port.json").is_file():
        return root / "port.json"
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith(".") and (child / "port.json").is_file():
            return child / "port.json"
    return None


def render_matrix_markdown(matrix_data: dict) -> str:
    """Render a compact PortMaster README compatibility table from a pm_bench_matrix JSON report."""
    rows = matrix_data.get("matrix") or matrix_data.get("rows") or []
    lines = [
        _README_START,
        "### Verified Compatibility (`portmaster-bench`)",
        "",
        "| Profile | Device / CFW | FPS (Avg / p1) | Est. HW FPS (AOT / JIT) | Peak UMA VRAM | Status |",
        "|---|---|---:|---:|---:|---|",
    ]
    for r in rows:
        if not isinstance(r, dict):
            continue
        prof = str(r.get("profile") or r.get("target") or "unknown")
        dev = str(r.get("device") or r.get("cfw") or prof)
        fps_avg = r.get("fps_avg")
        fps_p1 = r.get("fps_p1_low")
        fps_s = f"{fps_avg:.1f} / {fps_p1:.1f}" if (fps_avg is not None and fps_p1 is not None) else (f"{fps_avg:.1f}" if fps_avg is not None else "n/a")
        ea = r.get("est_hw_fps_aot")
        ej = r.get("est_hw_fps_jit")
        est_s = f"{ea:.1f} / {ej:.1f}" if (ea is not None and ej is not None) else "n/a"
        vram = r.get("uma_vram_peak_mb")
        vram_s = f"{vram:.0f} MB" if vram is not None else "n/a"
        risks = r.get("risks") or []
        ok = bool(r.get("ok", True)) and not any(k in ("GUEST_OOM_KILLED", "UMA_OOM_RISK") for k in risks)
        status = "PASS" if ok else f"FAIL ({', '.join(str(x) for x in risks[:2]) or 'error'})"
        lines.append(f"| `{prof}` | {dev} | {fps_s} | {est_s} | {vram_s} | {status} |")
    reqs = matrix_data.get("recommended_attr_reqs")
    if isinstance(reqs, list) and reqs:
        lines.append("")
        lines.append(f"Recommended `port.json` `attr.reqs`: `{', '.join(str(x) for x in reqs)}`")
    lines.append(_README_END)
    return "\n".join(lines) + "\n"


def update_readme_compat(readme_path: Path, md_block: str) -> None:
    if readme_path.is_file():
        old = readme_path.read_text(encoding="utf-8", errors="replace")
        if _README_START in old and _README_END in old:
            new_txt = re.sub(
                re.escape(_README_START) + r".*?" + re.escape(_README_END) + r"\n?",
                md_block,
                old,
                count=1,
                flags=re.S,
            )
        else:
            sep = "\n" if old.endswith("\n") else "\n\n"
            new_txt = old + sep + md_block
    else:
        new_txt = md_block
    readme_path.write_text(new_txt, encoding="utf-8")


def package_port(
    port_dir: str | Path,
    out_zip: str | Path | None = None,
    *,
    allow_assets: list[str] | None = None,
    run_lint: bool = True,
    dry_run: bool = False,
    matrix_report: str | Path | None = None,
    update_readme: bool = False,
) -> dict:
    root = Path(port_dir).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "error": f"Port directory not found: {root}"}

    pj_path = _find_port_json(root)
    rtr_flag: bool | None = None
    port_name = root.name
    if pj_path:
        try:
            pdata = json.loads(pj_path.read_text(encoding="utf-8"))
            attr = pdata.get("attr") if isinstance(pdata.get("attr"), dict) else {}
            if isinstance(attr.get("rtr"), bool):
                rtr_flag = attr["rtr"]
            if pj_path.parent != root:
                port_name = pj_path.parent.name
        except Exception as exc:
            return {"ok": False, "error": f"Invalid port.json ({pj_path}): {exc}"}

    allow_list = list(allow_assets or [])
    excluded_files: list[str] = []
    included_files: list[tuple[Path, str]] = []
    leaked_assets: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        dirnames[:] = sorted(d for d in dirnames if d not in _EXCLUDED_DIR_NAMES)
        for fname in sorted(filenames):
            full = dp / fname
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                excluded_files.append(f"{rel} (symlink)")
                continue
            if _matches_any(fname, rel, _EXCLUDED_FILE_GLOBS):
                excluded_files.append(rel)
                continue
            if rtr_flag is False and not _matches_any(fname, rel, allow_list):
                sz = full.stat().st_size
                if _matches_any(fname, rel, _NON_RTR_FORBIDDEN_GLOBS):
                    leaked_assets.append(f"{rel} ({round(sz / 1048576.0, 2)} MB)")
                    continue
                if full.suffix.lower() in _NON_RTR_BLOB_EXTS and sz >= _NON_RTR_BLOB_MAX_BYTES:
                    leaked_assets.append(f"{rel} ({round(sz / 1048576.0, 2)} MB large media/data blob)")
                    continue
            included_files.append((full, rel))

    if leaked_assets:
        return {
            "ok": False,
            "error_code": "NON_RTR_ASSET_LEAK_ERROR",
            "error": (
                f"Blocked packaging of rtr=false port '{port_name}': {len(leaked_assets)} commercial game "
                f"asset(s) found inside {root}. Remove them (or pass --allow-asset for free/original files)."
            ),
            "rtr": rtr_flag,
            "leaked_assets": leaked_assets,
            "excluded_scratch_files": excluded_files,
        }

    lint_result = None
    if run_lint:
        try:
            from lint_port import lint_port_dir
            lint_result = lint_port_dir(str(root))
            if not lint_result.get("ok"):
                return {
                    "ok": False,
                    "error_code": "LINT_FAILED",
                    "error": f"Static lint failed with {len(lint_result.get('errors') or [])} error(s)",
                    "lint": lint_result,
                }
        except Exception:
            lint_result = None

    compat_md = None
    readme_updated = None
    if matrix_report:
        mp = Path(matrix_report).expanduser().resolve()
        if mp.is_file():
            mdata = json.loads(mp.read_text(encoding="utf-8"))
            compat_md = render_matrix_markdown(mdata)
            if update_readme and not dry_run:
                rp = (pj_path.parent if pj_path else root) / "README.md"
                update_readme_compat(rp, compat_md)
                readme_updated = str(rp)
                rel_rp = rp.relative_to(root).as_posix()
                if all(r != rel_rp for _, r in included_files):
                    included_files.append((rp, rel_rp))

    zip_path = Path(out_zip).expanduser().resolve() if out_zip else (root.parent / f"{port_name}.zip")
    total_bytes = sum(p.stat().st_size for p, _ in included_files)
    if not dry_run:
        zip_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_zip = zip_path.with_suffix(".zip.tmp")
        with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for full, rel in included_files:
                zi = zipfile.ZipInfo(rel)
                st = full.stat()
                # Preserve executable permission bits for .sh / binaries inside zip
                zi.external_attr = (st.st_mode & 0xFFFF) << 16
                zf.writestr(zi, full.read_bytes(), compress_type=zipfile.ZIP_DEFLATED)
        tmp_zip.replace(zip_path)

    return {
        "ok": True,
        "port_name": port_name,
        "rtr": rtr_flag,
        "dry_run": dry_run,
        "out_zip": str(zip_path),
        "zip_size_kb": round(zip_path.stat().st_size / 1024.0, 1) if (not dry_run and zip_path.is_file()) else 0.0,
        "included_count": len(included_files),
        "included_uncompressed_mb": round(total_bytes / 1048576.0, 2),
        "excluded_scratch_files": excluded_files,
        "readme_updated": readme_updated,
        "compat_markdown": compat_md,
        "lint_warnings": len((lint_result or {}).get("warnings") or []) if lint_result else None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Safe PortMaster-New release zip packager with non-RTR asset leak guard")
    ap.add_argument("port_dir", help="Path to staged port directory containing <Port>.sh and <portname>/")
    ap.add_argument("-o", "--output", default=None, help="Output .zip path (default: <parent>/<portname>.zip)")
    ap.add_argument("--allow-asset", action="append", default=[], help="Allowlist glob for free/original files in rtr=false ports (repeatable)")
    ap.add_argument("--matrix-report", default=None, help="Optional pm_bench_matrix JSON report to generate README compatibility table")
    ap.add_argument("--update-readme", action="store_true", help="Write/update compatibility table in port README.md")
    ap.add_argument("--skip-lint", action="store_true", help="Skip pre-packaging lint_port_dir() gate")
    ap.add_argument("--dry-run", action="store_true", help="Validate & list included/excluded files without writing .zip")
    args = ap.parse_args()

    res = package_port(
        args.port_dir,
        args.output,
        allow_assets=args.allow_asset,
        run_lint=not args.skip_lint,
        dry_run=args.dry_run,
        matrix_report=args.matrix_report,
        update_readme=args.update_readme,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if res.get("ok"):
        return 0
    return 2 if res.get("error_code") == "NON_RTR_ASSET_LEAK_ERROR" else 1


if __name__ == "__main__":
    sys.exit(main())
