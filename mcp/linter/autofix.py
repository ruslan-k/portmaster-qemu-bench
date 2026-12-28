"""Deterministic safe PortMaster package autofixer (BOM/CRLF, host RPATH, two-step case renames)."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path


def _safe_resolve_under(base: Path, rel_path: str) -> Path | None:
    rel_clean = rel_path.strip().lstrip("/")
    if not rel_clean:
        return None
    parts = Path(rel_clean).parts
    if not parts or any(p in ("..", "") for p in parts):
        return None
    cand = (base / Path(*parts)).resolve(strict=False)
    try:
        cand.relative_to(base)
    except ValueError:
        return None
    return cand


def autofix_port_dir(
    root_path: str,
    dry_run: bool = True,
    case_mismatches: list[dict] | None = None,
) -> dict:
    """Deterministic safe port autofixer: strip UTF-8 BOM + CRLF, remove host RPATH via patchelf, and fix case mismatches."""
    root = Path(root_path).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "dry_run": dry_run, "error": f"Not a directory: {root}"}

    text_exts = {".sh", ".gptk", ".ini", ".json", ".xml", ".txt", ".cfg"}
    host_rpath_prefixes = ("/home/", "/tmp/", "/root/", "/build/", "/Users/", "/var/tmp/")
    has_readelf = bool(shutil.which("readelf"))
    has_patchelf = bool(shutil.which("patchelf"))

    planned: list[dict] = []
    applied: list[dict] = []
    skipped: list[dict] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d != ".git")
        dp = Path(dirpath)
        for name in sorted(filenames):
            full = dp / name
            if full.is_symlink() or not full.is_file():
                continue
            rel = full.relative_to(root).as_posix()
            sz = full.stat().st_size

            # 1. Strip UTF-8 BOM & CRLF on text/launcher/config files
            if full.suffix.lower() in text_exts and sz < 2 * 1024 * 1024:
                raw = full.read_bytes()
                has_bom = raw.startswith(b"\xef\xbb\xbf")
                has_crlf = b"\r\n" in raw
                if has_bom or has_crlf:
                    item = {"action": "normalize_text", "path": rel, "strip_bom": has_bom, "strip_crlf": has_crlf}
                    planned.append(item)
                    if not dry_run:
                        fixed = raw[3:] if has_bom else raw
                        if has_crlf:
                            fixed = fixed.replace(b"\r\n", b"\n")
                        mode = full.stat().st_mode
                        full.write_bytes(fixed)
                        os.chmod(full, mode)
                        applied.append(item)

            # 2. Strip hardcoded build-host RPATH/RUNPATH from ELF binaries
            if has_readelf and sz >= 52:
                try:
                    with full.open("rb") as f:
                        magic = f.read(4)
                except OSError:
                    continue
                if magic == b"\x7fELF":
                    hdr = subprocess.run(["readelf", "-d", str(full)], capture_output=True, text=True)
                    bad_rps: list[str] = []
                    for m_rp in re.finditer(
                        r"\((?:RPATH|RUNPATH)\)\s+Library (?:rpath|runpath):\s+\[([^\]]+)\]", hdr.stdout
                    ):
                        bad_rps.extend(p for p in m_rp.group(1).split(":") if p.startswith(host_rpath_prefixes))
                    if bad_rps:
                        item = {"action": "remove_host_rpath", "path": rel, "rpaths": bad_rps}
                        if not has_patchelf:
                            skipped.append({**item, "reason": "patchelf not installed on host"})
                        else:
                            planned.append(item)
                            if not dry_run:
                                res = subprocess.run(["patchelf", "--remove-rpath", str(full)], capture_output=True, text=True)
                                if res.returncode == 0:
                                    applied.append(item)
                                else:
                                    skipped.append({**item, "reason": res.stderr.strip() or f"patchelf exit {res.returncode}"})

    # 3. Safe two-step case renames from gl_stats.exfat_case_mismatches (or caller list)
    port_dirs = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))
    pdir = port_dirs[0] if len(port_dirs) == 1 else root
    for entry in case_mismatches or []:
        if not isinstance(entry, dict):
            continue
        req_rel = str(entry.get("requested") or "").strip()
        act_rel = str(entry.get("actual") or "").strip()
        if not req_rel or not act_rel:
            continue
        if req_rel == act_rel or req_rel.lower() != act_rel.lower():
            skipped.append({"action": "case_rename", "actual": act_rel, "requested": req_rel, "reason": "not a pure case-only rename"})
            continue
        # Match relative to root first, then relative to single port subdir
        src_path = _safe_resolve_under(root, act_rel)
        dst_path = _safe_resolve_under(root, req_rel)
        if (src_path is None or not src_path.exists()) and pdir != root:
            src_path = _safe_resolve_under(pdir, act_rel)
            dst_path = _safe_resolve_under(pdir, req_rel)
        if src_path is None or dst_path is None or not src_path.exists():
            skipped.append({"action": "case_rename", "actual": act_rel, "requested": req_rel, "reason": "source path not found inside port"})
            continue
        if src_path.parent != dst_path.parent:
            skipped.append({"action": "case_rename", "actual": act_rel, "requested": req_rel, "reason": "parent directory case differs; rename directory explicitly"})
            continue
        item = {
            "action": "case_rename",
            "actual": src_path.relative_to(root).as_posix(),
            "requested": dst_path.relative_to(root).as_posix(),
        }
        planned.append(item)
        if not dry_run:
            tmp_path = src_path.with_name(f".{src_path.name}.pm_casefix_{os.getpid()}")
            src_path.rename(tmp_path)
            tmp_path.rename(dst_path)
            applied.append(item)

    return {
        "ok": True,
        "dry_run": dry_run,
        "planned_count": len(planned),
        "applied_count": len(applied),
        "planned_changes": planned,
        "applied_changes": applied,
        "skipped": skipped,
    }


