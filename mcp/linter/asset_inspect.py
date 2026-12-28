"""Streaming zero-dependency inspectors for Godot .pck (GDPC), GameMaker IFF (data.win / game.droid),
LÖVE (.love ZIP), and Box64/Box86 (x86_64/i386 ELF) archives/payloads."""
from __future__ import annotations

import re
import shutil
import struct
import subprocess
import zipfile
from pathlib import Path

_LOVE_CONF_W_RE = re.compile(r"\bt\.window\.width\s*=\s*(\d+)")
_LOVE_CONF_H_RE = re.compile(r"\bt\.window\.height\s*=\s*(\d+)")
_LOVE_CONF_RESIZABLE_FALSE_RE = re.compile(r"\bt\.window\.resizable\s*=\s*false\b")
_BOX64_SYS_LIB_RE = re.compile(
    r"^(?:libSDL2-2\.0|libSDL-1\.2|libGL|libEGL|libGLESv2|libGLESv1_CM|libGLX|libGLdispatch|"
    r"libvulkan|libopenal|libasound|libpulse(?:-simple)?|libwayland-(?:client|egl)|libgbm|libdrm)\.so(?:\.\d+)*$"
)
_AVX2_MNEMONIC_RE = re.compile(
    r"\b(?:vp(?:add|sub|mul|xor|and|or|shuf|perm|blend|gather|cmpeq|cmpgt|movmsk|alignr|broadcast)[a-z0-9]*|"
    r"vfmadd[0-9a-z]+|vfmsub[0-9a-z]+|vperm2i128|vextracti128|vinserti128)\b[^\n]*%ymm\d+",
    re.IGNORECASE,
)
_AVX512_RE = re.compile(r"%zmm\d+|\{k[1-7]\}", re.IGNORECASE)

_GODOT_RT_VER_RE = re.compile(r"(?:frt|godot)[_-]?(\d+)\.(\d+)(?:\.(\d+))?", re.IGNORECASE)
_GODOT_STEX_FORMAT_MASK = 0xFF
# Godot 3 StreamTexture (GDST) / Godot 4 CompressedTexture2D (GST2) desktop BC/S3TC format enums
_GODOT3_DESKTOP_FMTS = {17, 18, 19, 20, 21, 22, 23}  # DXT1/3/5, RGTC_R/RG, BPTC_RGBA/RGBF/RGBFU
_GODOT4_DESKTOP_FMTS = {17, 18, 19, 20, 21, 22, 23, 24}  # DXT1/3/5, RGTC_R/RG, BPTC_RGBA/RGBF/RGBFU


def inspect_godot_pck(path: str | Path, max_entries: int = 25000, max_tex_probes: int = 48) -> dict:
    """Inspect a Godot .pck (GDPC) archive via streaming seek() without loading payloads into RAM."""
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "error": f"File not found: {p}"}
    fsize = p.stat().st_size
    try:
        with p.open("rb") as f:
            hdr = f.read(20)
            if len(hdr) < 20:
                return {"ok": False, "error": "File too short for GDPC header"}
            magic, pack_ver, maj, minor, patch = struct.unpack("<4sIIII", hdr)
            if magic != b"GDPC":
                return {"ok": False, "error": f"Not a Godot .pck archive (magic={magic!r})"}
            if pack_ver > 4:
                return {"ok": False, "error": f"Unsupported GDPC pack_version={pack_ver}"}

            flags = 0
            file_base = 0
            if pack_ver >= 2:
                extra = f.read(12)
                if len(extra) < 12:
                    return {"ok": False, "error": "Truncated GDPC v2+ header"}
                flags, file_base = struct.unpack("<IQ", extra)
            # 16 reserved uint32s (64 bytes)
            f.seek(64, 1)
            cnt_raw = f.read(4)
            if len(cnt_raw) < 4:
                return {"ok": False, "error": "Truncated GDPC file count"}
            (file_count,) = struct.unpack("<I", cnt_raw)

            scanned = min(file_count, max_entries)
            stex_entries: list[tuple[str, int, int]] = []
            import_entries: list[tuple[str, int, int]] = []
            total_payload_bytes = 0
            gd_scripts = 0
            shaders = 0
            encrypted_dir = bool(flags & 1)

            if not encrypted_dir:
                for _ in range(scanned):
                    plen_raw = f.read(4)
                    if len(plen_raw) < 4:
                        break
                    (plen,) = struct.unpack("<I", plen_raw)
                    if plen == 0 or plen > 4096:
                        break
                    epath = f.read(plen).rstrip(b"\x00").decode("utf-8", errors="replace")
                    meta_sz = 36 if pack_ver >= 2 else 32
                    mraw = f.read(meta_sz)
                    if len(mraw) < meta_sz:
                        break
                    eoff, esize = struct.unpack_from("<QQ", mraw, 0)
                    total_payload_bytes += esize
                    low = epath.lower()
                    if low.endswith((".stex", ".ctex")):
                        if len(stex_entries) < max_tex_probes:
                            stex_entries.append((epath, file_base + eoff, esize))
                    elif low.endswith(".import"):
                        if esize <= 8192 and len(import_entries) < max_tex_probes:
                            import_entries.append((epath, file_base + eoff, esize))
                    elif low.endswith((".gd", ".gdc")):
                        gd_scripts += 1
                    elif low.endswith(".gdshader"):
                        shaders += 1

            desktop_tex_hits: list[str] = []
            etc2_astc_count = 0
            for epath, abs_off, esize in stex_entries:
                if abs_off + 24 > fsize or esize < 24:
                    continue
                f.seek(abs_off)
                thdr = f.read(48)
                if thdr.startswith(b"GDST") and len(thdr) >= 24:
                    # Godot 3 StreamTexture: GDST (4) + w (2) + sw (2) + h (2) + sh (2) + flags (4) + data_fmt (4)
                    data_fmt = struct.unpack_from("<I", thdr, 16)[0]
                    if data_fmt & 0x00100000:  # FORMAT_BIT_STREAM / Image format in next uint32
                        img_fmt = struct.unpack_from("<I", thdr, 20)[0] & _GODOT_STEX_FORMAT_MASK
                        if img_fmt in _GODOT3_DESKTOP_FMTS:
                            desktop_tex_hits.append(epath)
                        elif img_fmt >= 24:
                            etc2_astc_count += 1
                elif thdr.startswith(b"GST2") and len(thdr) >= 44:
                    # Godot 4 CompressedTexture2D: GST2(4) + ver(4) + w(4) + h(4) + flags(4) + limit(4) + reserved(12) + data_fmt(4) + img_fmt(4)
                    data_fmt, img_fmt = struct.unpack_from("<II", thdr, 36)
                    if data_fmt == 0:  # IMAGE_FORMAT_RAW/COMPRESSED
                        if (img_fmt & _GODOT_STEX_FORMAT_MASK) in _GODOT4_DESKTOP_FMTS:
                            desktop_tex_hits.append(epath)
                        elif (img_fmt & _GODOT_STEX_FORMAT_MASK) >= 25:
                            etc2_astc_count += 1

            import_desktop_only = 0
            for epath, abs_off, esize in import_entries:
                if abs_off + esize > fsize:
                    continue
                f.seek(abs_off)
                txt = f.read(esize).decode("utf-8", errors="ignore").lower()
                if "import_s3tc" in txt and "vram_compression" in txt:
                    has_s3tc = "import_s3tc=true" in txt or "import_s3tc_bptc=true" in txt
                    no_etc = "import_etc2=false" in txt or "import_etc2_astc=false" in txt
                    if has_s3tc and no_etc:
                        import_desktop_only += 1
                        if len(desktop_tex_hits) < 16:
                            desktop_tex_hits.append(epath)

            return {
                "ok": True,
                "backend": "godot-pck",
                "format": "GDPC",
                "file": str(p),
                "file_size_mb": round(fsize / 1048576.0, 2),
                "pack_version": pack_ver,
                "engine_version": f"{maj}.{minor}.{patch}",
                "engine_major": maj,
                "engine_minor": minor,
                "engine_patch": patch,
                "encrypted_directory": encrypted_dir,
                "file_count": file_count,
                "scanned_entries": 0 if encrypted_dir else scanned,
                "total_payload_mb": round(total_payload_bytes / 1048576.0, 2),
                "gd_scripts": gd_scripts,
                "gdshaders": shaders,
                "textures_probed": len(stex_entries),
                "etc2_astc_textures": etc2_astc_count,
                "desktop_compressed_textures": len(desktop_tex_hits),
                "import_desktop_only_count": import_desktop_only,
                "desktop_texture_samples": desktop_tex_hits[:8],
                "godot_desktop_tex_risk": len(desktop_tex_hits) > 0,
            }
    except Exception as exc:
        return {"ok": False, "error": f"Failed reading GDPC {p.name}: {exc}"}


def check_godot_runtime_compatibility(pck_info: dict, declared_runtimes: list[str]) -> list[str]:
    """Compare Godot .pck engine_version against port.json attr.runtime (frt_3.x / godot_4.x)."""
    if not pck_info.get("ok") or not declared_runtimes:
        return []
    maj = int(pck_info.get("engine_major") or 0)
    minor = int(pck_info.get("engine_minor") or 0)
    patch = int(pck_info.get("engine_patch") or 0)
    if maj <= 0:
        return []
    godot_rts: list[tuple[str, int, int, int]] = []
    for rt in declared_runtimes:
        m = _GODOT_RT_VER_RE.search(str(rt))
        if m:
            godot_rts.append((str(rt), int(m.group(1)), int(m.group(2)), int(m.group(3) or 0)))
    if not godot_rts:
        return []

    warns: list[str] = []
    pck_name = Path(str(pck_info.get("file") or "game.pck")).name
    for rt, rmaj, rmin, rpat in godot_rts:
        if rmaj != maj:
            warns.append(
                f"GODOT_RUNTIME_MISMATCH: {pck_name} targets Godot {maj}.{minor}.{patch} "
                f"but port.json declares runtime '{rt}' (major {rmaj}.x != {maj}.x; game will exit immediately)"
            )
        elif (maj, minor) > (rmaj, rmin):
            warns.append(
                f"GODOT_RUNTIME_MISMATCH: {pck_name} targets Godot {maj}.{minor}.{patch} "
                f"which is newer than declared runtime '{rt}' ({rmaj}.{rmin}.{rpat}); update attr.runtime"
            )
    return warns


def _read_cstr(f, offset: int, fsize: int) -> str:
    if offset <= 0 or offset >= fsize:
        return ""
    pos = f.tell()
    try:
        f.seek(offset)
        raw = f.read(128)
        nul = raw.find(b"\x00")
        if nul >= 0:
            raw = raw[:nul]
        return raw.decode("utf-8", errors="ignore").strip()
    finally:
        f.seek(pos)


def _probe_gm_texture_blob(f, blob_off: int, fsize: int) -> tuple[str, int, int] | None:
    if blob_off <= 0 or blob_off + 24 > fsize:
        return None
    f.seek(blob_off)
    hdr = f.read(24)
    if len(hdr) < 12:
        return None
    # PNG (\x89PNG\r\n\x1a\n) -> IHDR width, height at offset 16
    if hdr[:8] == b"\x89PNG\r\n\x1a\n" and len(hdr) >= 24:
        w, h = struct.unpack_from(">II", hdr, 16)
        return ("png", w, h)
    # Standard QOI ("qoif") -> width, height at offset 4 (big-endian)
    if hdr[:4] == b"qoif":
        w, h = struct.unpack_from(">II", hdr, 4)
        return ("qoi", w, h)
    # GameMaker custom QOI ("fioq" little-endian) or BZ2+QOI ("2zoq") -> uint16 width, uint16 height at +4..+8
    if hdr[:4] in (b"2zoq", b"fioq"):
        w, h = struct.unpack_from("<HH", hdr, 4)
        fmt = "bz2_qoi" if hdr[:4] == b"2zoq" else "gm_qoi"
        return (fmt, w, h)
    return None


def inspect_gamemaker_iff(path: str | Path, max_tex_limit: int = 8192, wav_oom_warn_mb: float = 120.0) -> dict:
    """Streaming IFF (FORM) inspector for GameMaker data.win / game.droid / game.unx via seek()."""
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "error": f"File not found: {p}"}
    fsize = p.stat().st_size
    try:
        with p.open("rb") as f:
            top = f.read(8)
            if len(top) < 8:
                return {"ok": False, "error": "File too short for GameMaker IFF header"}
            magic, form_len = struct.unpack("<4sI", top)
            if magic != b"FORM":
                return {"ok": False, "error": f"Not a GameMaker IFF archive (magic={magic!r})"}
            form_end = min(fsize, 8 + form_len)

            chunks: dict[str, tuple[int, int]] = {}
            pos = 8
            while pos + 8 <= form_end:
                f.seek(pos)
                ch = f.read(8)
                if len(ch) < 8:
                    break
                cid_b, clen = struct.unpack("<4sI", ch)
                cid = cid_b.decode("ascii", errors="replace")
                chunks[cid] = (pos + 8, clen)
                pos += 8 + clen
                if len(chunks) > 128:
                    break

            if "GEN8" not in chunks:
                return {"ok": False, "error": "IFF FORM missing GEN8 chunk (not a GameMaker archive)"}

            # 1. GEN8 metadata (bytecode version, game name, default window resolution)
            g_off, g_len = chunks["GEN8"]
            f.seek(g_off)
            graw = f.read(min(g_len, 128))
            bytecode_ver = graw[1] if len(graw) >= 2 else 0
            game_name = ""
            if len(graw) >= 44:
                name_ptr = struct.unpack_from("<I", graw, 40)[0]
                game_name = _read_cstr(f, name_ptr, fsize)
            win_w, win_h = 0, 0
            if len(graw) >= 68:
                win_w, win_h = struct.unpack_from("<II", graw, 60)

            # 2. CODE chunk -> VM bytecode vs native YYC
            code_entries = 0
            if "CODE" in chunks and chunks["CODE"][1] >= 4:
                f.seek(chunks["CODE"][0])
                (code_entries,) = struct.unpack("<I", f.read(4))
            build_type = "VM" if code_entries > 0 else "YYC"

            # 3. TXTR chunk -> stream texture page headers (PNG / QOI / BZ2+QOI)
            tex_pages = 0
            max_w = 0
            max_h = 0
            over_4096 = 0
            over_8192 = 0
            tex_formats: dict[str, int] = {}
            oversized_samples: list[dict] = []
            if "TXTR" in chunks and chunks["TXTR"][1] >= 4:
                t_off, t_len = chunks["TXTR"]
                t_end = min(fsize, t_off + t_len)
                f.seek(t_off)
                (t_cnt,) = struct.unpack("<I", f.read(4))
                t_cnt = min(t_cnt, 4096)
                t_ptrs = struct.unpack(f"<{t_cnt}I", f.read(t_cnt * 4)) if t_cnt > 0 else ()
                tex_pages = t_cnt
                for idx, ep in enumerate(t_ptrs):
                    if ep < t_off or ep + 8 > t_end:
                        continue
                    f.seek(ep)
                    # GMS1/2/2022+ texture entry stores 2..6 uint32 fields where one is the blob offset inside TXTR
                    eraw = f.read(min(28, t_end - ep))
                    n_u32 = len(eraw) // 4
                    vals = struct.unpack_from(f"<{n_u32}I", eraw, 0)
                    hit = None
                    for cand in reversed(vals):
                        if t_off < cand < t_end:
                            hit = _probe_gm_texture_blob(f, cand, t_end)
                            if hit:
                                break
                    if hit:
                        fmt, tw, th = hit
                        tex_formats[fmt] = tex_formats.get(fmt, 0) + 1
                        if tw > max_w:
                            max_w = tw
                        if th > max_h:
                            max_h = th
                        if max(tw, th) > 4096:
                            over_4096 += 1
                        if max(tw, th) > 8192:
                            over_8192 += 1
                        if max(tw, th) > max_tex_limit and len(oversized_samples) < 12:
                            oversized_samples.append({"page": idx, "width": tw, "height": th, "format": fmt})

            # 4. AUDO chunk -> sum embedded uncompressed WAV vs OGG audio banks
            audo_entries = 0
            wav_count = 0
            ogg_count = 0
            wav_bytes = 0
            ogg_bytes = 0
            other_audio_bytes = 0
            if "AUDO" in chunks and chunks["AUDO"][1] >= 4:
                a_off, a_len = chunks["AUDO"]
                a_end = min(fsize, a_off + a_len)
                f.seek(a_off)
                (a_cnt,) = struct.unpack("<I", f.read(4))
                a_cnt = min(a_cnt, 16384)
                a_ptrs = struct.unpack(f"<{a_cnt}I", f.read(a_cnt * 4)) if a_cnt > 0 else ()
                audo_entries = a_cnt
                for ap in a_ptrs:
                    if ap < a_off or ap + 8 > a_end:
                        continue
                    f.seek(ap)
                    ahdr = f.read(8)
                    if len(ahdr) < 8:
                        continue
                    (alen,) = struct.unpack_from("<I", ahdr, 0)
                    amagic = ahdr[4:8]
                    if amagic == b"RIFF":
                        wav_count += 1
                        wav_bytes += alen
                    elif amagic == b"OggS":
                        ogg_count += 1
                        ogg_bytes += alen
                    else:
                        other_audio_bytes += alen

            max_dim = max(max_w, max_h)
            wav_mb = round(wav_bytes / 1048576.0, 2)
            ogg_mb = round(ogg_bytes / 1048576.0, 2)
            total_audo_mb = round((wav_bytes + ogg_bytes + other_audio_bytes) / 1048576.0, 2)
            return {
                "ok": True,
                "backend": "gamemaker-iff",
                "format": "IFF/FORM",
                "file": str(p),
                "file_size_mb": round(fsize / 1048576.0, 2),
                "game_name": game_name,
                "bytecode_version": bytecode_ver,
                "build_type": build_type,
                "code_entries": code_entries,
                "default_resolution": f"{win_w}x{win_h}" if win_w > 0 and win_h > 0 else None,
                "chunks": sorted(chunks.keys()),
                "txtr": {
                    "pages": tex_pages,
                    "max_width": max_w,
                    "max_height": max_h,
                    "max_tex_dim": max_dim,
                    "pages_over_4096": over_4096,
                    "pages_over_8192": over_8192,
                    "formats": tex_formats,
                    "oversized_samples": oversized_samples,
                    "mali_tex_size_risk": max_dim > max_tex_limit,
                },
                "audo": {
                    "entries": audo_entries,
                    "wav_count": wav_count,
                    "wav_total_mb": wav_mb,
                    "ogg_count": ogg_count,
                    "ogg_total_mb": ogg_mb,
                    "total_mb": total_audo_mb,
                    "uma_oom_risk": wav_mb >= wav_oom_warn_mb,
                },
            }
    except Exception as exc:
        return {"ok": False, "error": f"Failed reading GameMaker IFF {p.name}: {exc}"}


def inspect_love_archive(path: str | Path, declared_runtimes: list[str] | None = None) -> dict:
    """Streaming inspector for LÖVE .love (ZIP) archives without extracting to disk.

    Detects:
      - Precompiled LuaJIT bytecode (`\\x1bLJ` header, version 1=LJ2.0 vs 2=LJ2.1, arch/FFI/FR2 flags)
        which crashes immediately on ARM64 or mismatched LuaJIT runtime versions (`LOVE_LUAJIT_BYTECODE_RISK`).
      - Hardcoded desktop window dimensions in `conf.lua` (`t.window.width > 1280` or `resizable = false`
        at HD+ sizes -> `LOVE_DESKTOP_WINDOW_RISK`).
    """
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "error": f"File not found: {p}"}
    try:
        with zipfile.ZipFile(p, "r") as zf:
            infos = zf.infolist()
            lua_files = 0
            luajit_hits: list[dict] = []
            conf_window: dict = {}
            desktop_win_risk = False

            for zi in infos[:8000]:
                if zi.is_dir():
                    continue
                low = zi.filename.lower()
                if low.endswith((".lua", ".luac")):
                    lua_files += 1
                    with zf.open(zi, "r") as ef:
                        head = ef.read(8)
                    if head.startswith(b"\x1bLJ") and len(head) >= 5:
                        ver = head[3]
                        flags = head[4]
                        # LuaJIT bytecode flags: 0x01=BE, 0x02=STRIP, 0x04=FFI, 0x08=FR2 (GC64/2.1)
                        lj_branch = "LuaJIT 2.0" if ver == 1 else ("LuaJIT 2.1" if ver == 2 else f"LuaJIT v{ver}")
                        if len(luajit_hits) < 16:
                            luajit_hits.append({
                                "entry": zi.filename,
                                "bytecode_version": ver,
                                "branch": lj_branch,
                                "ffi_flag": bool(flags & 0x04),
                                "fr2_gc64": bool(flags & 0x08),
                                "big_endian": bool(flags & 0x01),
                            })
                    if low == "conf.lua" or low.endswith("/conf.lua"):
                        if zi.file_size <= 262144:
                            with zf.open(zi, "r") as cf:
                                ctxt = cf.read().decode("utf-8", errors="ignore")
                            mw = _LOVE_CONF_W_RE.search(ctxt)
                            mh = _LOVE_CONF_H_RE.search(ctxt)
                            res_false = bool(_LOVE_CONF_RESIZABLE_FALSE_RE.search(ctxt))
                            w = int(mw.group(1)) if mw else 0
                            h = int(mh.group(1)) if mh else 0
                            conf_window = {"entry": zi.filename, "width": w, "height": h, "resizable_false": res_false}
                            if (w > 1280 or h > 720) or (res_false and (w >= 1280 or h >= 720)):
                                desktop_win_risk = True

            rt_mismatch_note = ""
            if luajit_hits and declared_runtimes:
                vers = {h["bytecode_version"] for h in luajit_hits}
                rt_joined = " ".join(str(r).lower() for r in declared_runtimes)
                if 1 in vers and "love_11" in rt_joined:
                    rt_mismatch_note = "LuaJIT 2.0 bytecode conflicts with LÖVE 11.x (LuaJIT 2.1)"
                elif any(h["ffi_flag"] for h in luajit_hits):
                    rt_mismatch_note = "LuaJIT bytecode has FFI/x86-specific layout flag set"

            return {
                "ok": True,
                "backend": "love-zip",
                "format": "LOVE/ZIP",
                "file": str(p),
                "file_size_mb": round(p.stat().st_size / 1048576.0, 2),
                "entries": len(infos),
                "lua_files": lua_files,
                "luajit_bytecode_count": len(luajit_hits),
                "luajit_bytecode_samples": luajit_hits[:8],
                "love_luajit_bytecode_risk": len(luajit_hits) > 0,
                "luajit_runtime_note": rt_mismatch_note or None,
                "conf_window": conf_window or None,
                "love_desktop_window_risk": desktop_win_risk,
            }
    except zipfile.BadZipFile:
        return {"ok": False, "error": f"Not a valid ZIP/.love archive: {p.name}"}
    except Exception as exc:
        return {"ok": False, "error": f"Failed reading LÖVE archive {p.name}: {exc}"}


def inspect_box64_elf(path: str | Path, scan_avx: bool = True, max_disasm_lines: int = 250000) -> dict:
    """Inspect an x86_64/i386 ELF payload for Box64/Box86 risks (emulated system libs & AVX2/AVX-512)."""
    p = Path(path)
    if not p.is_file():
        return {"ok": False, "error": f"File not found: {p}"}
    try:
        with p.open("rb") as f:
            hdr = f.read(24)
        if len(hdr) < 20 or hdr[:4] != b"\x7fELF":
            return {"ok": False, "error": f"Not an ELF file: {p.name}"}
        ei_class = hdr[4]
        e_machine = struct.unpack_from("<H", hdr, 18)[0]
        if e_machine not in (3, 62):
            return {"ok": False, "error": f"Not an x86/x86_64 ELF (e_machine={e_machine})"}
        arch = "x86_64" if e_machine == 62 else "i386"
        emulated_sys_lib = bool(_BOX64_SYS_LIB_RE.match(p.name))

        avx2_hits = 0
        avx512_hits = 0
        avx_samples: list[str] = []
        disasm_checked = False
        if scan_avx and e_machine == 62 and not emulated_sys_lib:
            objdump = shutil.which("objdump") or shutil.which("x86_64-linux-gnu-objdump")
            if objdump:
                try:
                    with subprocess.Popen(
                        [objdump, "-d", "-j", ".text", "--no-show-raw-insn", str(p)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.DEVNULL,
                        text=True,
                        errors="ignore",
                    ) as proc:
                        disasm_checked = True
                        assert proc.stdout is not None
                        for idx, line in enumerate(proc.stdout):
                            if idx >= max_disasm_lines:
                                break
                            if "%zmm" in line or "{k" in line:
                                if _AVX512_RE.search(line):
                                    avx512_hits += 1
                                    if len(avx_samples) < 6:
                                        avx_samples.append(line.strip()[:100])
                            elif "%ymm" in line and _AVX2_MNEMONIC_RE.search(line):
                                avx2_hits += 1
                                if len(avx_samples) < 6:
                                    avx_samples.append(line.strip()[:100])
                            if avx2_hits >= 50 and avx512_hits >= 10:
                                break
                        proc.terminate()
                        proc.wait(timeout=3)
                except Exception:
                    pass

        return {
            "ok": True,
            "backend": "box64-elf",
            "format": f"ELF{32 if ei_class == 1 else 64}/{arch}",
            "file": str(p),
            "arch": arch,
            "emulated_sys_lib_risk": emulated_sys_lib,
            "disasm_checked": disasm_checked,
            "avx2_hits": avx2_hits,
            "avx512_hits": avx512_hits,
            "avx_samples": avx_samples,
            "avx_instruction_risk": (avx2_hits > 0 or avx512_hits > 0),
        }
    except Exception as exc:
        return {"ok": False, "error": f"Failed inspecting x86 ELF {p.name}: {exc}"}
