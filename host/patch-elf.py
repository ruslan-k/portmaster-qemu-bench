#!/usr/bin/env python3
"""Transactional, verified ARM64/armhf ELF binary patcher paired with pm_decompile_target().

Verifies exact `orig_bytes_hex` at `file_offset_hex`, enforces 4-byte instruction alignment on
ARM64/ARM (unless --allow-unaligned), optionally assembles mnemonics via `rasm2`, creates a
`.orig` backup, atomically replaces the target ELF, logs every patch in `patches.manifest.json`,
and supports clean LIFO `--revert`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _clean_hex(val: str, field_name: str) -> bytes:
    cleaned = "".join(val.strip().lower().replace("0x", "").split())
    if not cleaned or (len(cleaned) % 2) != 0:
        raise ValueError(f"Invalid hex string for {field_name}: {val!r}")
    try:
        return bytes.fromhex(cleaned)
    except ValueError as exc:
        raise ValueError(f"Invalid hex string for {field_name}: {exc}") from exc


def _parse_offset(offset_str: str) -> int:
    s = str(offset_str).strip().lower()
    val = int(s, 16) if s.startswith("0x") else int(s, 0)
    if val < 0:
        raise ValueError(f"Offset must be non-negative: {offset_str}")
    return val


def _find_rasm2() -> str | None:
    hit = shutil.which("rasm2")
    if hit:
        return hit
    for cand in (Path.home() / ".local" / "bin" / "rasm2", Path("/usr/local/bin/rasm2")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def assemble_with_rasm2(asm_text: str, arch: str = "arm64") -> bytes:
    """Assemble ARM64 or ARM32 instruction(s) via radare2's rasm2."""
    rasm2 = _find_rasm2()
    if not rasm2:
        raise RuntimeError("rasm2 not found in PATH or ~/.local/bin (install radare2 or pass --hex)")
    a = arch.strip().lower()
    if a in ("arm64", "aarch64"):
        bits = "64"
        arch_arg = "arm"
    elif a in ("arm", "armhf", "arm32"):
        bits = "32"
        arch_arg = "arm"
    elif a in ("x86_64", "x64"):
        bits = "64"
        arch_arg = "x86"
    else:
        raise ValueError(f"Unsupported arch for rasm2: {arch}")
    res = subprocess.run(
        [rasm2, "-a", arch_arg, "-b", bits, asm_text],
        capture_output=True,
        text=True,
        timeout=15,
    )
    if res.returncode != 0 or not res.stdout.strip():
        raise RuntimeError(f"rasm2 failed ({res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    return _clean_hex(res.stdout.strip(), "rasm2_output")


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    st = target.stat()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.pmpatch_", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, st.st_mode)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_manifest(manifest_path: Path) -> dict:
    if manifest_path.is_file():
        try:
            doc = json.loads(manifest_path.read_text(encoding="utf-8"))
            if isinstance(doc, dict) and isinstance(doc.get("patches"), list):
                return doc
        except Exception:
            pass
    return {"version": 1, "patches": []}


def _save_manifest(manifest_path: Path, doc: dict) -> None:
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = manifest_path.with_suffix(manifest_path.suffix + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, manifest_path)


def apply_elf_patch(
    elf_path: str,
    offset_hex: str,
    expect_hex: str,
    patch_hex: str | None = None,
    asm: str | None = None,
    arch: str = "arm64",
    dry_run: bool = False,
    allow_unaligned: bool = False,
    manifest_path: str | None = None,
    note: str = "",
) -> dict:
    """Verify orig_bytes_hex at file_offset_hex and transactionally apply a binary patch."""
    target = Path(elf_path).expanduser().resolve()
    if not target.is_file():
        return {"ok": False, "error": f"Target ELF not found: {target}"}

    data = bytearray(target.read_bytes())
    if len(data) < 52 or bytes(data[:4]) != b"\x7fELF":
        return {"ok": False, "error": f"Not an ELF file: {target}"}

    try:
        offset = _parse_offset(offset_hex)
        expect_bytes = _clean_hex(expect_hex, "expect_hex")
        if asm and patch_hex:
            return {"ok": False, "error": "Specify either patch_hex or asm, not both"}
        if asm:
            new_bytes = assemble_with_rasm2(asm, arch=arch)
        elif patch_hex:
            new_bytes = _clean_hex(patch_hex, "patch_hex")
        else:
            return {"ok": False, "error": "Either patch_hex or asm is required"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}

    arch_l = arch.strip().lower()
    if not allow_unaligned and arch_l in ("arm64", "aarch64", "arm", "armhf", "arm32"):
        if (offset % 4) != 0:
            return {"ok": False, "error": f"Unaligned {arch} offset 0x{offset:x} (must be 4-byte aligned)"}
        if (len(new_bytes) % 4) != 0:
            return {"ok": False, "error": f"Patch length {len(new_bytes)} bytes is not a 4-byte {arch} instruction multiple"}

    if offset + max(len(expect_bytes), len(new_bytes)) > len(data):
        return {"ok": False, "error": f"Patch range [0x{offset:x}..0x{offset + len(new_bytes):x}] exceeds ELF size 0x{len(data):x}"}

    actual_expect_window = bytes(data[offset : offset + len(expect_bytes)])
    if actual_expect_window != expect_bytes:
        return {
            "ok": False,
            "error": (
                f"Expected bytes mismatch at 0x{offset:x}: "
                f"expected={expect_bytes.hex()} actual={actual_expect_window.hex()} "
                "(already patched or wrong file offset)"
            ),
            "file_offset_hex": f"0x{offset:x}",
            "expected_hex": expect_bytes.hex(),
            "actual_hex": actual_expect_window.hex(),
        }

    orig_slice = bytes(data[offset : offset + len(new_bytes)])
    sha_before = _sha256_bytes(bytes(data))
    man_p = Path(manifest_path).expanduser().resolve() if manifest_path else (target.parent / "patches.manifest.json")
    backup_p = target.with_name(target.name + ".orig")

    patch_id = f"p-{uuid.uuid4().hex[:8]}"
    record = {
        "id": patch_id,
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "file": str(target),
        "file_offset_hex": f"0x{offset:x}",
        "arch": arch_l,
        "asm": asm or "",
        "orig_bytes_hex": orig_slice.hex(),
        "new_bytes_hex": new_bytes.hex(),
        "note": note,
        "sha256_before": sha_before,
        "reverted": False,
    }

    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "manifest": str(man_p),
            "backup_path": str(backup_p),
            "patch": record,
        }

    if not backup_p.exists():
        shutil.copy2(target, backup_p)

    data[offset : offset + len(new_bytes)] = new_bytes
    new_blob = bytes(data)
    _atomic_write_bytes(target, new_blob)
    record["sha256_after"] = _sha256_bytes(new_blob)

    manifest = _load_manifest(man_p)
    manifest["patches"].append(record)
    _save_manifest(man_p, manifest)

    return {
        "ok": True,
        "dry_run": False,
        "manifest": str(man_p),
        "backup_path": str(backup_p),
        "patch": record,
    }


def status_elf_patches(elf_path: str, manifest_path: str | None = None) -> dict:
    """Inspect backup & active patch manifest records for an ELF binary."""
    target = Path(elf_path).expanduser().resolve()
    man_p = Path(manifest_path).expanduser().resolve() if manifest_path else (target.parent / "patches.manifest.json")
    backup_p = Path(str(target) + ".orig")
    manifest = _load_manifest(man_p) if man_p.is_file() else {"version": 1, "patches": []}
    active = [p for p in manifest.get("patches", []) if not p.get("reverted") and str(p.get("file")) == str(target)]
    return {
        "ok": True,
        "file": str(target),
        "manifest": str(man_p),
        "has_backup_orig": backup_p.is_file(),
        "active_patches": active,
        "active_count": len(active),
    }


def revert_elf_patches(manifest_path: str, patch_id: str | None = None, dry_run: bool = False) -> dict:
    """Revert one patch by ID or all active patches in reverse LIFO order."""
    man_p = Path(manifest_path).expanduser().resolve()
    if not man_p.is_file():
        return {"ok": False, "error": f"Manifest not found: {man_p}"}

    manifest = _load_manifest(man_p)
    entries = manifest.get("patches") or []
    targets = [
        p for p in reversed(entries)
        if not p.get("reverted") and (patch_id is None or p.get("id") == patch_id)
    ]
    if not targets:
        return {"ok": False, "error": f"No active patch found in {man_p}" + (f" matching id={patch_id}" if patch_id else "")}

    reverted_ids: list[str] = []
    for rec in targets:
        fpath = Path(rec["file"])
        if not fpath.is_file():
            return {"ok": False, "error": f"Patched file missing during revert: {fpath}"}
        offset = _parse_offset(rec["file_offset_hex"])
        orig_bytes = _clean_hex(rec["orig_bytes_hex"], "orig_bytes_hex")
        new_bytes = _clean_hex(rec["new_bytes_hex"], "new_bytes_hex")
        data = bytearray(fpath.read_bytes())
        cur_slice = bytes(data[offset : offset + len(new_bytes)])
        if cur_slice != new_bytes:
            return {
                "ok": False,
                "error": (
                    f"Cannot cleanly revert {rec['id']} at 0x{offset:x}: "
                    f"current bytes {cur_slice.hex()} != patched {new_bytes.hex()}"
                ),
            }
        if not dry_run:
            data[offset : offset + len(orig_bytes)] = orig_bytes
            _atomic_write_bytes(fpath, bytes(data))
            rec["reverted"] = True
            rec["reverted_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        reverted_ids.append(rec["id"])

    if not dry_run:
        _save_manifest(man_p, manifest)

    return {
        "ok": True,
        "dry_run": dry_run,
        "manifest": str(man_p),
        "reverted_ids": reverted_ids,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Transactional verified ARM64/armhf ELF binary patcher")
    ap.add_argument("--file", help="Target ELF binary path")
    ap.add_argument("--offset", help="Exact PT_LOAD file_offset_hex from pm_decompile_target")
    ap.add_argument("--expect", help="Expected orig_bytes_hex prefix at offset")
    ap.add_argument("--hex", dest="patch_hex", help="Replacement machine-code bytes in hex")
    ap.add_argument("--asm", help="Replacement ARM64/ARM assembly (assembled via rasm2)")
    ap.add_argument("--arch", default="arm64", choices=["arm64", "aarch64", "arm", "armhf", "x86_64"])
    ap.add_argument("--allow-unaligned", action="store_true", help="Allow non-4-byte aligned data patches")
    ap.add_argument("--manifest", help="Path to patches.manifest.json (defaults to <elf_dir>/patches.manifest.json)")
    ap.add_argument("--note", default="", help="Optional human-readable patch description")
    ap.add_argument("--dry-run", action="store_true", help="Verify and preview patch without modifying ELF")
    ap.add_argument("--revert", action="store_true", help="Revert applied patch(es) from --manifest in LIFO order")
    ap.add_argument("--id", dest="patch_id", help="Specific patch ID to revert (optional with --revert)")
    args = ap.parse_args(argv)

    if args.revert:
        if not args.manifest:
            if args.file:
                args.manifest = str(Path(args.file).expanduser().resolve().parent / "patches.manifest.json")
            else:
                print(json.dumps({"ok": False, "error": "--manifest or --file is required with --revert"}))
                return 1
        res = revert_elf_patches(args.manifest, patch_id=args.patch_id, dry_run=args.dry_run)
    else:
        if not args.file or not args.offset or not args.expect:
            print(json.dumps({"ok": False, "error": "--file, --offset, and --expect are required"}))
            return 1
        res = apply_elf_patch(
            elf_path=args.file,
            offset_hex=args.offset,
            expect_hex=args.expect,
            patch_hex=args.patch_hex,
            asm=args.asm,
            arch=args.arch,
            dry_run=args.dry_run,
            allow_unaligned=args.allow_unaligned,
            manifest_path=args.manifest,
            note=args.note,
        )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
