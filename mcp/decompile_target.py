#!/usr/bin/env python3
"""Headless targeted decompilation router for PortMaster QEMU Bench MCP (`pm_decompile_target`).

Routes a `module+0xRVA` (from pm-glstats Flight Recorder / passes.json / crash_report / tcg-cache.log)
or `Assembly-CSharp.dll::Namespace.Type.Method` to the fastest local headless backend:
  - Native ELF (aarch64 / armhf / x86_64): rizin/r2 + ghidra (`pdg`) -> `pdc` -> `pdf` -> objdump
  - Unity IL2CPP (`libil2cpp.so` + `global-metadata.dat`): SHA256-cached `Il2CppDumper` `script.json` + native ELF
  - Managed .NET / Unity Mono / FNA (`.dll`): `ilspycmd` (auto-discovered in PATH and `~/.dotnet/tools`)
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
from pathlib import Path

_RVA_SPEC_RE = re.compile(r"^([^+]+)\+(0x[0-9a-fA-F]+|\d+)$")
_EXTRA_BIN_DIRS = (
    Path.home() / ".local" / "bin",
    Path.home() / ".dotnet" / "tools",
    Path("/home/linuxbrew/.linuxbrew/bin"),
    Path("/usr/local/bin"),
)


def _find_tool(name: str) -> str | None:
    hit = shutil.which(name)
    if hit:
        return hit
    for d in _EXTRA_BIN_DIRS:
        cand = d / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _find_file(port_dir: Path, name: str) -> Path | None:
    direct = port_dir / name
    if direct.is_file():
        return direct
    for p in port_dir.rglob(name):
        if p.is_file():
            return p
    return None


def _lookup_il2cpp_symbol(port_dir: Path, so_path: Path, rva: int) -> dict | None:
    """Resolve C# signature & method entry RVA for Unity IL2CPP via cached script.json."""
    meta = _find_file(port_dir, "global-metadata.dat")
    if not meta:
        return None
    h = hashlib.sha256()
    h.update(str(so_path.stat().st_size).encode())
    h.update(meta.read_bytes()[:65536])
    cache_dir = Path(os.environ.get("PM_IL2CPP_CACHE", "/tmp/pm-il2cpp-cache")) / h.hexdigest()[:16]
    script_json = cache_dir / "script.json"

    if not script_json.is_file():
        dumper = _find_tool("Il2CppDumper")
        if dumper:
            cache_dir.mkdir(parents=True, exist_ok=True)
            subprocess.run(
                [dumper, str(so_path), str(meta), str(cache_dir)],
                capture_output=True, text=True, timeout=90, check=False,
            )
    if not script_json.is_file():
        return None

    try:
        data = json.loads(script_json.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    best = None
    for m in data.get("ScriptMethod", []):
        addr = m.get("Address", 0)
        if addr <= rva and (best is None or addr > best["Address"]):
            best = m
    if best and (rva - best["Address"]) < 0x8000:
        return {
            "method_signature": best.get("Signature") or best.get("Name"),
            "method_entry_rva": hex(best["Address"]),
            "offset_in_method": hex(rva - best["Address"]),
        }
    return None


def _adjust_elf_vma(bin_path: Path, rva: int) -> int:
    """If bin_path is a non-PIE ET_EXEC ELF and rva is base-relative (< min PT_LOAD vaddr), rebase to VMA."""
    try:
        with bin_path.open("rb") as f:
            hdr = f.read(64)
            if len(hdr) < 52 or hdr[:4] != b"\x7fELF":
                return rva
            ei_class, ei_data = hdr[4], hdr[5]
            if ei_class not in (1, 2) or ei_data not in (1, 2):
                return rva
            endian = "<" if ei_data == 1 else ">"
            if ei_class == 1:
                e_type, _, _, _, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from(f"{endian}HHIIIIIHHH", hdr, 16)
            else:
                e_type, _, _, _, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from(f"{endian}HHIQQQIHHH", hdr, 16)
            if e_type != 2 or e_phoff == 0 or e_phnum == 0 or e_phnum > 256:
                return rva
            f.seek(e_phoff)
            ph_raw = f.read(e_phnum * e_phentsize)
            min_va: int | None = None
            for i in range(e_phnum):
                off = i * e_phentsize
                if ei_class == 1:
                    pt, _, pv, _, pfz = struct.unpack_from(f"{endian}IIIII", ph_raw, off)
                else:
                    pt, _, _, pv, _, pfz = struct.unpack_from(f"{endian}IIQQQQ", ph_raw, off)
                if pt == 1 and pfz > 0:
                    if min_va is None or pv < min_va:
                        min_va = pv
            if min_va is not None and min_va > 0 and rva < min_va:
                return rva + min_va
    except OSError:
        pass
    return rva


def _decompile_native_elf(bin_path: Path, rva: int, max_lines: int) -> dict:
    rva = _adjust_elf_vma(bin_path, rva)
    addr_hex = hex(rva)
    rz = _find_tool("rizin") or _find_tool("r2")
    if rz:
        base_tool = os.path.basename(rz)
        # Targeted per-function analysis (`af @ addr`) avoids multi-minute `aaa` stalls on 80 MB Unity/IL2CPP blobs
        for suffix, cmd_op in (
            ("ghidra", f"e scr.color=0; e bin.relocs.apply=true; s {addr_hex}; af @ {addr_hex}; pdg @ {addr_hex}"),
            ("pseudo", f"e scr.color=0; s {addr_hex}; af @ {addr_hex}; pdc @ {addr_hex}"),
            ("disasm", f"e scr.color=0; s {addr_hex}; af @ {addr_hex}; pdf @ {addr_hex}"),
            ("disasm-raw", f"e scr.color=0; s {addr_hex}; pd {min(max_lines, 40)} @ {addr_hex}"),
        ):
            try:
                proc = subprocess.run(
                    [rz, "-e", "scr.interactive=false", "-2", "-q", "-c", cmd_op, str(bin_path)],
                    capture_output=True, text=True, timeout=25, check=False,
                )
            except subprocess.TimeoutExpired:
                continue
            out = (proc.stdout or "").strip()
            if (
                out
                and "Cannot find function" not in out
                and "Unknown command" not in out
                and "unknown command" not in out.lower()
                and "Invalid command" not in out
                and "No function at" not in out
            ):
                lines = out.splitlines()
                return {
                    "backend": f"{base_tool}+{suffix}",
                    "vma": addr_hex,
                    "truncated": len(lines) > max_lines,
                    "code": "\n".join(lines[:max_lines]),
                }

    for tool in ("llvm-objdump", "aarch64-linux-gnu-objdump", "arm-linux-gnueabihf-objdump", "objdump"):
        objd = _find_tool(tool)
        if objd:
            start = max(0, rva - 64)
            stop = rva + 256
            try:
                proc = subprocess.run(
                    [objd, "-d", f"--start-address={hex(start)}", f"--stop-address={hex(stop)}", str(bin_path)],
                    capture_output=True, text=True, timeout=15, check=False,
                )
            except subprocess.TimeoutExpired:
                continue
            if proc.returncode == 0 and (proc.stdout or "").strip():
                lines = proc.stdout.strip().splitlines()
                return {
                    "backend": tool,
                    "truncated": len(lines) > max_lines,
                    "code": "\n".join(lines[:max_lines]),
                }
    return {"backend": "none", "error": "Install r2/rizin (+ r2ghidra/rz-ghidra) or llvm-objdump/objdump on the host"}


def _decompile_managed_dll(dll_path: Path, selector: str, max_lines: int) -> dict:
    ilspy = _find_tool("ilspycmd")
    if not ilspy:
        return {"backend": "none", "error": "ilspycmd not found in PATH or ~/.dotnet/tools"}

    # Try exact type first; if selector looks like Namespace.Type.Method, fall back to Namespace.Type + method filter
    candidates = [(selector, "")]
    if "." in selector:
        parent, _, leaf = selector.rpartition(".")
        candidates.append((parent, leaf))

    last_err = "Type not found"
    for type_name, method_name in candidates:
        try:
            proc = subprocess.run(
                [ilspy, "-t", type_name, str(dll_path)],
                capture_output=True, text=True, timeout=30, check=False,
            )
        except subprocess.TimeoutExpired:
            return {"backend": "ilspycmd", "error": "ilspycmd timed out"}
        text = (proc.stdout or "").strip()
        if not text:
            last_err = (proc.stderr or last_err).strip()
            continue
        lines = text.splitlines()
        if method_name:
            for idx, line in enumerate(lines):
                if f" {method_name}(" in line or f".{method_name}(" in line:
                    start = max(0, idx - 3)
                    return {
                        "backend": "ilspycmd",
                        "type": type_name,
                        "method_filter": method_name,
                        "truncated": (len(lines) - start) > max_lines,
                        "code": "\n".join(lines[start : start + max_lines]),
                    }
        return {
            "backend": "ilspycmd",
            "type": type_name,
            "truncated": len(lines) > max_lines,
            "code": "\n".join(lines[:max_lines]),
        }
    return {"backend": "ilspycmd", "error": last_err}


def decompile_target(port_dir_str: str, target: str, max_lines: int = 90) -> dict:
    port_dir = Path(port_dir_str).expanduser().resolve()
    if not port_dir.exists():
        return {"ok": False, "error": f"Port directory not found: {port_dir}"}
    max_lines = max(10, min(int(max_lines), 400))

    if "::" in target and ".dll" in target.lower():
        dll_name, _, selector = target.partition("::")
        dll_path = _find_file(port_dir, dll_name.strip())
        if not dll_path:
            return {"ok": False, "error": f"DLL '{dll_name.strip()}' not found under {port_dir}"}
        res = _decompile_managed_dll(dll_path, selector.strip(), max_lines)
        return {"ok": "error" not in res, "target": target, "file": str(dll_path), **res}

    # Strip trailing " (symbol_name)" suffix when agent passes a caller string straight from pm-glstats
    clean_target = target.split(" ", 1)[0].strip()
    m = _RVA_SPEC_RE.match(clean_target)
    if not m:
        return {
            "ok": False,
            "error": "Expected target format 'module.so+0xRVA' or 'Assembly-CSharp.dll::Namespace.Type.Method'",
        }

    mod_name, rva_raw = m.group(1), m.group(2)
    rva = int(rva_raw, 16) if rva_raw.lower().startswith("0x") else int(rva_raw, 10)
    bin_path = port_dir if port_dir.is_file() else _find_file(port_dir, mod_name)
    if not bin_path or not bin_path.is_file():
        return {"ok": False, "error": f"Binary '{mod_name}' not found under {port_dir}"}

    il2cpp_meta = None
    if "il2cpp" in mod_name.lower() and port_dir.is_dir():
        il2cpp_meta = _lookup_il2cpp_symbol(port_dir, bin_path, rva)
        if il2cpp_meta and "method_entry_rva" in il2cpp_meta:
            rva = int(il2cpp_meta["method_entry_rva"], 16)

    res = _decompile_native_elf(bin_path, rva, max_lines)
    out = {"ok": "error" not in res, "target": target, "file": str(bin_path), "resolved_rva": hex(rva), **res}
    if il2cpp_meta:
        out["il2cpp"] = il2cpp_meta
    return out


if __name__ == "__main__":
    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "Usage: decompile_target.py <port_dir> <target> [max_lines=90]"}))
        sys.exit(1)
    ml = int(sys.argv[3]) if len(sys.argv) >= 4 else 90
    print(json.dumps(decompile_target(sys.argv[1], sys.argv[2], ml), ensure_ascii=False, indent=2))
