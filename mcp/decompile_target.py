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


def _elf_vma_to_file_offset(bin_path: Path, vma: int, read_len: int = 16) -> tuple[int | None, str | None]:
    """Translate an ELF virtual address (VMA) to exact file offset via PT_LOAD headers and read original bytes."""
    try:
        with bin_path.open("rb") as f:
            hdr = f.read(64)
            if len(hdr) < 52 or hdr[:4] != b"\x7fELF":
                return None, None
            ei_class, ei_data = hdr[4], hdr[5]
            if ei_class not in (1, 2) or ei_data not in (1, 2):
                return None, None
            endian = "<" if ei_data == 1 else ">"
            if ei_class == 1:
                _, _, _, _, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from(f"{endian}HHIIIIIHHH", hdr, 16)
            else:
                _, _, _, _, e_phoff, _, _, _, e_phentsize, e_phnum = struct.unpack_from(f"{endian}HHIQQQIHHH", hdr, 16)
            if e_phoff == 0 or e_phnum == 0 or e_phnum > 256:
                return None, None
            f.seek(e_phoff)
            ph_raw = f.read(e_phnum * e_phentsize)
            for i in range(e_phnum):
                off = i * e_phentsize
                if ei_class == 1:
                    pt, po, pv, _, pfz = struct.unpack_from(f"{endian}IIIII", ph_raw, off)
                else:
                    pt, _, po, pv, _, pfz = struct.unpack_from(f"{endian}IIQQQQ", ph_raw, off)
                if pt == 1 and pfz > 0 and pv <= vma < pv + pfz:
                    file_off = po + (vma - pv)
                    f.seek(file_off)
                    raw = f.read(max(1, min(read_len, (pv + pfz) - vma)))
                    return file_off, raw.hex()
    except OSError:
        pass
    return None, None


def _decompile_native_elf(bin_path: Path, rva: int, max_lines: int) -> dict:
    rva = _adjust_elf_vma(bin_path, rva)
    addr_hex = hex(rva)
    file_off, orig_hex = _elf_vma_to_file_offset(bin_path, rva, 16)
    patch_meta: dict = {}
    if file_off is not None:
        patch_meta["file_offset_hex"] = hex(file_off)
    if orig_hex:
        patch_meta["orig_bytes_hex"] = orig_hex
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
                    **patch_meta,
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
                    "vma": addr_hex,
                    **patch_meta,
                    "truncated": len(lines) > max_lines,
                    "code": "\n".join(lines[:max_lines]),
                }
    return {"backend": "none", "vma": addr_hex, **patch_meta, "error": "Install r2/rizin (+ r2ghidra/rz-ghidra) or llvm-objdump/objdump on the host"}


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


def _find_default_binary(port_dir: Path, prefer_dll: bool = False) -> Path | None:
    if port_dir.is_file():
        return port_dir
    if prefer_dll:
        for cand_name in ("Assembly-CSharp.dll",):
            hit = _find_file(port_dir, cand_name)
            if hit:
                return hit
        dlls = sorted(port_dir.rglob("*.dll"), key=lambda p: p.stat().st_size if p.is_file() else 0, reverse=True)
        return dlls[0] if dlls else None
    best: tuple[int, Path] | None = None
    for p in port_dir.rglob("*"):
        if not p.is_file():
            continue
        try:
            with p.open("rb") as f:
                if f.read(4) != b"\x7fELF":
                    continue
            sz = p.stat().st_size
            if best is None or sz > best[0]:
                best = (sz, p)
        except OSError:
            continue
    return best[1] if best else None


def _search_elf_strings(bin_path: Path, pattern: str, max_hits: int = 12) -> dict:
    """Search string occurrences in a native ELF and resolve function xrefs via r2/rizin (with Python fallback)."""
    mod_name = bin_path.name
    rz = _find_tool("rizin") or _find_tool("r2")
    matches: list[dict] = []
    backend = "python-scan"
    if rz and pattern:
        safe_pat = pattern.replace(";", "").replace("\n", "").replace("\r", "")
        try:
            proc = subprocess.run(
                [rz, "-e", "scr.interactive=false", "-2", "-q", "-c", f"e scr.color=0; /j {safe_pat}", str(bin_path)],
                capture_output=True, text=True, timeout=20, check=False,
            )
            raw = (proc.stdout or "").strip()
            idx = raw.find("[")
            hits = json.loads(raw[idx:]) if idx >= 0 else []
            if isinstance(hits, list) and hits:
                backend = f"{os.path.basename(rz)}+search"
                # Batch xref lookups for the first N hits in a single r2 invocation
                top_hits = hits[:max_hits]
                xref_cmds = ["e scr.color=0", "aa", "aar"]
                for h in top_hits:
                    off = int(h.get("offset", 0))
                    xref_cmds.append(f"?e ===HIT:{hex(off)}===")
                    xref_cmds.append(f"axtj @ {hex(off)}")
                xp = subprocess.run(
                    [rz, "-e", "scr.interactive=false", "-2", "-q", "-c", "; ".join(xref_cmds), str(bin_path)],
                    capture_output=True, text=True, timeout=30, check=False,
                )
                xref_map: dict[str, list[str]] = {}
                cur_key = ""
                for line in (xp.stdout or "").splitlines():
                    s = line.strip()
                    if s.startswith("===HIT:") and s.endswith("==="):
                        cur_key = s[7:-3]
                        xref_map[cur_key] = []
                    elif cur_key and s.startswith("["):
                        try:
                            arr = json.loads(s)
                            for xr in arr[:6]:
                                frm = xr.get("from")
                                fn = xr.get("fcn_name") or ""
                                if isinstance(frm, int):
                                    entry = f"{mod_name}+0x{frm:x}" + (f" ({fn})" if fn else "")
                                    if entry not in xref_map[cur_key]:
                                        xref_map[cur_key].append(entry)
                        except Exception:
                            pass
                for h in top_hits:
                    off = int(h.get("offset", 0))
                    k = hex(off)
                    matches.append({
                        "vma": k,
                        "data": str(h.get("data", ""))[:160],
                        "xrefs": xref_map.get(k, []),
                    })
        except Exception:
            matches = []

    if not matches and pattern:
        try:
            blob = bin_path.read_bytes()
            needle = pattern.encode("utf-8", errors="ignore")
            pos = 0
            while len(matches) < max_hits:
                idx = blob.find(needle, pos)
                if idx < 0:
                    break
                start = max(0, idx - 16)
                end = min(len(blob), idx + len(needle) + 48)
                snip = blob[start:end].decode("ascii", errors="replace")
                snip = re.sub(r"[^\x20-\x7e]+", " ", snip).strip()
                matches.append({"file_offset": hex(idx), "data": snip[:160], "xrefs": []})
                pos = idx + max(1, len(needle))
        except OSError:
            pass

    return {"backend": backend, "pattern": pattern, "match_count": len(matches), "matches": matches}


def _search_elf_xrefs(bin_path: Path, query: str, max_hits: int = 20) -> dict:
    """Resolve callers (xrefs) to a symbol name (e.g. glReadPixels) or hex RVA inside a native ELF."""
    mod_name = bin_path.name
    rz = _find_tool("rizin") or _find_tool("r2")
    if not rz:
        return {"backend": "none", "error": "r2/rizin required for xref search"}

    target_addrs: list[tuple[int, str]] = []
    if re.match(r"^0x[0-9a-fA-F]+$", query):
        target_addrs.append((_adjust_elf_vma(bin_path, int(query, 16)), query))
    else:
        try:
            proc = subprocess.run(
                [rz, "-e", "scr.interactive=false", "-2", "-q", "-c", "e scr.color=0; isj; ?e ===IMP===; iij", str(bin_path)],
                capture_output=True, text=True, timeout=20, check=False,
            )
            parts = (proc.stdout or "").split("===IMP===")
            q_low = query.lower()
            for part in parts:
                idx = part.find("[")
                if idx < 0:
                    continue
                try:
                    items = json.loads(part[idx:])
                except Exception:
                    continue
                for it in items:
                    nm = str(it.get("name") or it.get("realname") or "")
                    vaddr = it.get("vaddr") or it.get("plt") or 0
                    if vaddr and (nm == query or nm.endswith(f".{query}") or q_low in nm.lower()):
                        target_addrs.append((int(vaddr), nm))
                        if len(target_addrs) >= 6:
                            break
        except Exception:
            pass

    if not target_addrs:
        return {"backend": f"{os.path.basename(rz)}+xref", "query": query, "match_count": 0, "xrefs": []}

    cmds = ["e scr.color=0", "aa", "aar"]
    for addr, _ in target_addrs[:4]:
        cmds.append(f"?e ===SYM:{hex(addr)}===")
        cmds.append(f"axtj @ {hex(addr)}")
    proc = subprocess.run(
        [rz, "-e", "scr.interactive=false", "-2", "-q", "-c", "; ".join(cmds), str(bin_path)],
        capture_output=True, text=True, timeout=30, check=False,
    )
    sym_labels = {hex(a): nm for a, nm in target_addrs[:4]}
    xrefs: list[dict] = []
    cur_sym = ""
    for line in (proc.stdout or "").splitlines():
        s = line.strip()
        if s.startswith("===SYM:") and s.endswith("==="):
            cur_sym = s[7:-3]
        elif cur_sym and s.startswith("["):
            try:
                arr = json.loads(s)
                for xr in arr:
                    frm = xr.get("from")
                    if not isinstance(frm, int):
                        continue
                    fcn_addr = xr.get("fcn_addr")
                    caller_rva = int(fcn_addr) if isinstance(fcn_addr, int) and fcn_addr > 0 else frm
                    xrefs.append({
                        "symbol": sym_labels.get(cur_sym, cur_sym),
                        "callsite": f"{mod_name}+0x{frm:x}",
                        "function_target": f"{mod_name}+0x{caller_rva:x}",
                        "function_name": xr.get("fcn_name") or "",
                        "type": xr.get("type") or "",
                    })
                    if len(xrefs) >= max_hits:
                        break
            except Exception:
                pass
    return {"backend": f"{os.path.basename(rz)}+xref", "query": query, "match_count": len(xrefs), "xrefs": xrefs}


def _search_managed_dll(dll_path: Path, query: str, max_lines: int) -> dict:
    """Search for matching type/string/symbol references inside a .NET/Mono DLL via ilspycmd."""
    ilspy = _find_tool("ilspycmd")
    if not ilspy:
        return {"backend": "none", "error": "ilspycmd not found in PATH or ~/.dotnet/tools"}
    q_low = query.lower()
    # First check type names cheaply (`ilspycmd -l c,s,i`)
    try:
        lp = subprocess.run([ilspy, "-l", "c,s,i", str(dll_path)], capture_output=True, text=True, timeout=20, check=False)
        type_hits = [ln.strip() for ln in (lp.stdout or "").splitlines() if q_low in ln.lower()][:25]
    except subprocess.TimeoutExpired:
        type_hits = []

    # Then search full decompiled source (bounded) for string/method call occurrences
    code_hits: list[str] = []
    try:
        dp = subprocess.run([ilspy, str(dll_path)], capture_output=True, text=True, timeout=45, check=False)
        cur_type = ""
        for lineno, line in enumerate((dp.stdout or "").splitlines(), 1):
            m_t = re.match(r"^\s*(?:public|internal|private)?\s*(?:static\s+|sealed\s+|abstract\s+)?(?:class|struct|interface)\s+([A-Za-z0-9_]+)", line)
            if m_t:
                cur_type = m_t.group(1)
            if q_low in line.lower():
                prefix = f"{dll_path.name}::{cur_type}" if cur_type else dll_path.name
                code_hits.append(f"[{prefix}:L{lineno}] {line.strip()[:160]}")
                if len(code_hits) >= max_lines:
                    break
    except subprocess.TimeoutExpired:
        pass
    return {
        "backend": "ilspycmd+search",
        "query": query,
        "matching_types": type_hits,
        "match_count": len(code_hits),
        "matches": code_hits,
    }


def decompile_target(port_dir_str: str, target: str, max_lines: int = 90) -> dict:
    port_dir = Path(port_dir_str).expanduser().resolve()
    if not port_dir.exists():
        return {"ok": False, "error": f"Port directory not found: {port_dir}"}
    max_lines = max(10, min(int(max_lines), 400))

    # Streaming asset & payload inspection: Godot .pck (GDPC), GameMaker IFF (data.win), LÖVE .love (ZIP), Box64 ELF
    t_strip = target.strip()
    t_low = t_strip.lower()
    if t_low.startswith("box64:"):
        fname = t_strip.split(":", 1)[1].strip()
        elf_path = port_dir if port_dir.is_file() else _find_file(port_dir, fname)
        if not elf_path or not elf_path.is_file():
            return {"ok": False, "error": f"Box64 ELF '{fname}' not found under {port_dir}"}
        try:
            from linter.asset_inspect import inspect_box64_elf
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from linter.asset_inspect import inspect_box64_elf
        return inspect_box64_elf(elf_path)

    if t_low.endswith((".pck", ".win", ".droid", ".unx", ".ios", ".love")) or t_low in ("data.win", "game.droid", "game.unx"):
        asset_path = port_dir if port_dir.is_file() else _find_file(port_dir, t_strip)
        if not asset_path or not asset_path.is_file():
            return {"ok": False, "error": f"Asset archive '{t_strip}' not found under {port_dir}"}
        try:
            from linter.asset_inspect import inspect_gamemaker_iff, inspect_godot_pck, inspect_love_archive
        except ImportError:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from linter.asset_inspect import inspect_gamemaker_iff, inspect_godot_pck, inspect_love_archive
        with asset_path.open("rb") as af:
            amagic = af.read(4)
        if t_low.endswith(".love"):
            return inspect_love_archive(asset_path)
        if amagic == b"GDPC" or t_low.endswith(".pck"):
            return inspect_godot_pck(asset_path)
        return inspect_gamemaker_iff(asset_path)

    # Search selectors: "[file::]str:<pattern>" or "[file::]xref:<symbol_or_hex>"
    m_search = re.match(r"^(?:([^:]+)::)?(str|xref):(.+)$", target.strip())
    if m_search:
        file_hint, mode, query = (m_search.group(1) or "").strip(), m_search.group(2), m_search.group(3).strip()
        if not query:
            return {"ok": False, "error": f"Empty search pattern for {mode}:"}
        if file_hint:
            bin_path = port_dir if port_dir.is_file() else _find_file(port_dir, file_hint)
            if not bin_path or not bin_path.is_file():
                return {"ok": False, "error": f"Binary '{file_hint}' not found under {port_dir}"}
        else:
            bin_path = _find_default_binary(port_dir, prefer_dll=False)
            if not bin_path:
                bin_path = _find_default_binary(port_dir, prefer_dll=True)
            if not bin_path:
                return {"ok": False, "error": f"No ELF or DLL binary found under {port_dir}"}
        if bin_path.suffix.lower() == ".dll":
            res = _search_managed_dll(bin_path, query, max_lines)
        elif mode == "str":
            res = _search_elf_strings(bin_path, query, max_hits=min(20, max_lines))
        else:
            res = _search_elf_xrefs(bin_path, query, max_hits=min(30, max_lines))
        return {"ok": "error" not in res, "mode": mode, "target": target, "file": str(bin_path), **res}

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
            "error": (
                "Expected target format 'module.so+0xRVA', 'Assembly-CSharp.dll::Namespace.Type.Method', "
                "'[file::]str:<pattern>', or '[file::]xref:<symbol_or_hex>'"
            ),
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
