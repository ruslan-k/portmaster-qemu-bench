"""ELF ABI / .gnu.version_r / GLIBC ceiling resolver and PNG/JPEG dimension reader."""
from __future__ import annotations

import json
import re
import struct
from pathlib import Path
from typing import BinaryIO


def read_png_jpeg_dims(p: Path):
    data = p.read_bytes()
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w = int.from_bytes(data[16:20], "big")
        h = int.from_bytes(data[20:24], "big")
        return w, h
    if data[:2] == b"\xff\xd8":
        i = 2
        while i < len(data) - 9:
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xC0, 0xC1, 0xC2):
                h = int.from_bytes(data[i + 5 : i + 7], "big")
                w = int.from_bytes(data[i + 7 : i + 9], "big")
                return w, h
            if marker in (0xD8, 0xD9):
                i += 2
            else:
                seg_len = int.from_bytes(data[i + 2 : i + 4], "big")
                i += 2 + seg_len
    return None


def parse_elf_symbol_versions(readelf_v_output: str) -> tuple[tuple[int, ...] | None, tuple[int, ...] | None]:
    """Return (max_glibc_tuple, max_glibcxx_tuple) from `readelf -V` output."""
    glibc = [
        tuple(int(x) for x in m.split("."))
        for m in re.findall(r"Name:\s+GLIBC_(\d+\.\d+(?:\.\d+)?)", readelf_v_output)
    ]
    glibcxx = [
        tuple(int(x) for x in m.split("."))
        for m in re.findall(r"Name:\s+GLIBCXX_(\d+\.\d+(?:\.\d+)?)", readelf_v_output)
    ]
    return (max(glibc) if glibc else None, max(glibcxx) if glibcxx else None)


def _parse_ver_tuple(ver: str) -> tuple[int, ...]:
    parts = [int(p) for p in re.findall(r"\d+", ver)]
    return tuple(parts) if parts else (2, 36)


def _fmt_ver(ver: tuple[int, ...] | None) -> str | None:
    return ".".join(str(x) for x in ver) if ver else None


_SHT_DYNSYM = 11
_SHT_GNU_VERNEED = 0x6FFFFFFE
_SHT_GNU_VERSYM = 0x6FFFFFFF
_PT_LOAD = 1
_PT_DYNAMIC = 2
_DT_NULL = 0
_DT_STRTAB = 5
_DT_STRSZ = 10
_DT_VERNEED = 0x6FFFFFFE
_DT_VERNEEDNUM = 0x6FFFFFFF
_MAX_ELF_SEC_READ = 32 * 1024 * 1024
_VER_TAG_RE = re.compile(r"^(GLIBC|GLIBCXX)_(\d+(?:\.\d+)+)$")


def _read_cstr(buf: bytes, off: int) -> str:
    if off < 0 or off >= len(buf):
        return ""
    end = buf.find(b"\x00", off)
    return buf[off : (end if end >= 0 else len(buf))].decode("utf-8", errors="replace")


def _read_elf_slice(f: BinaryIO, file_size: int, off: int, size: int) -> bytes:
    if off < 0 or size <= 0 or off >= file_size:
        return b""
    f.seek(off)
    return f.read(min(size, file_size - off, _MAX_ELF_SEC_READ))


def _walk_verneed_table(vn_bytes: bytes, str_bytes: bytes, endian: str, max_entries: int = 256) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    off = 0
    seen_vn: set[int] = set()
    for _ in range(max_entries):
        if off < 0 or off + 16 > len(vn_bytes) or off in seen_vn:
            break
        seen_vn.add(off)
        _ver, vn_cnt, vn_file, vn_aux, vn_next = struct.unpack_from(f"{endian}HHIII", vn_bytes, off)
        soname = _read_cstr(str_bytes, vn_file)
        aux_off = off + vn_aux
        seen_aux: set[int] = set()
        for _ in range(min(vn_cnt, 512)):
            if aux_off < 0 or aux_off + 16 > len(vn_bytes) or aux_off in seen_aux:
                break
            seen_aux.add(aux_off)
            _h, _fl, vna_other, vna_name, vna_next = struct.unpack_from(f"{endian}IHHII", vn_bytes, aux_off)
            tag = _read_cstr(str_bytes, vna_name)
            if tag:
                out.append((soname, tag, vna_other & 0x7FFF))
            if vna_next == 0:
                break
            aux_off += vna_next
        if vn_next == 0:
            break
        off += vn_next
    return out


def inspect_elf_verneed(path: Path) -> dict | None:
    """Zero-dependency ELF32/ELF64 .gnu.version_r + .dynsym parser (with PT_DYNAMIC fallback for sstrip'd ELFs)."""
    try:
        file_size = path.stat().st_size
        if file_size < 52:
            return None
        with path.open("rb") as f:
            hdr = f.read(64)
            if len(hdr) < 52 or hdr[:4] != b"\x7fELF":
                return None
            ei_class, ei_data = hdr[4], hdr[5]
            if ei_class not in (1, 2) or ei_data not in (1, 2):
                return None
            endian = "<" if ei_data == 1 else ">"
            if ei_class == 1:
                _, e_machine, _, _, e_phoff, e_shoff, _, _, e_phentsize, e_phnum, e_shentsize, e_shnum, _ = (
                    struct.unpack_from(f"{endian}HHIIIIIHHHHHH", hdr, 16)
                )
            else:
                _, e_machine, _, _, e_phoff, e_shoff, _, _, e_phentsize, e_phnum, e_shentsize, e_shnum, _ = (
                    struct.unpack_from(f"{endian}HHIQQQIHHHHHH", hdr, 16)
                )

            verneed: list[tuple[str, str, int]] = []
            versym_sec = None
            dynsym_sec = None
            sections: list[tuple[int, int, int, int, int]] = []

            min_shent = 40 if ei_class == 1 else 64
            if e_shoff > 0 and 0 < e_shnum <= 4096 and e_shentsize >= min_shent:
                sh_raw = _read_elf_slice(f, file_size, e_shoff, e_shnum * e_shentsize)
                if len(sh_raw) >= e_shnum * e_shentsize:
                    sh_fmt = f"{endian}IIIIIIIIII" if ei_class == 1 else f"{endian}IIQQQQIIQQ"
                    verneed_sec = None
                    for i in range(e_shnum):
                        fl = struct.unpack_from(sh_fmt, sh_raw, i * e_shentsize)
                        sec = (fl[1], fl[4], fl[5], fl[6], fl[7])
                        sections.append(sec)
                        if sec[0] == _SHT_GNU_VERNEED:
                            verneed_sec = sec
                        elif sec[0] == _SHT_GNU_VERSYM:
                            versym_sec = sec
                        elif sec[0] == _SHT_DYNSYM:
                            dynsym_sec = sec
                    if verneed_sec is not None and 0 <= verneed_sec[3] < len(sections):
                        dynstr = sections[verneed_sec[3]]
                        vn_b = _read_elf_slice(f, file_size, verneed_sec[1], verneed_sec[2])
                        st_b = _read_elf_slice(f, file_size, dynstr[1], dynstr[2])
                        verneed = _walk_verneed_table(vn_b, st_b, endian, verneed_sec[4] or 256)

            min_phent = 32 if ei_class == 1 else 56
            if not verneed and e_phoff > 0 and 0 < e_phnum <= 256 and e_phentsize >= min_phent:
                ph_raw = _read_elf_slice(f, file_size, e_phoff, e_phnum * e_phentsize)
                loads: list[tuple[int, int, int]] = []
                dyn_off, dyn_sz = 0, 0
                if len(ph_raw) >= e_phnum * e_phentsize:
                    for i in range(e_phnum):
                        base = i * e_phentsize
                        if ei_class == 1:
                            pt, po, pv, _, pfz, _, _, _ = struct.unpack_from(f"{endian}IIIIIIII", ph_raw, base)
                        else:
                            pt, _, po, pv, _, pfz, _, _ = struct.unpack_from(f"{endian}IIQQQQQQ", ph_raw, base)
                        if pt == _PT_LOAD and pfz > 0:
                            loads.append((pv, pfz, po))
                        elif pt == _PT_DYNAMIC:
                            dyn_off, dyn_sz = po, pfz

                def _va_to_off(va: int) -> int | None:
                    for v0, fsz, foff in loads:
                        if v0 <= va < v0 + fsz:
                            return foff + (va - v0)
                    return None

                if dyn_off > 0 and dyn_sz > 0:
                    dyn_b = _read_elf_slice(f, file_size, dyn_off, dyn_sz)
                    step = 8 if ei_class == 1 else 16
                    dfmt = f"{endian}II" if ei_class == 1 else f"{endian}QQ"
                    dt: dict[int, int] = {}
                    for pos in range(0, len(dyn_b) - step + 1, step):
                        tag, val = struct.unpack_from(dfmt, dyn_b, pos)
                        if tag == _DT_NULL:
                            break
                        dt[tag] = val
                    if _DT_VERNEED in dt and _DT_STRTAB in dt:
                        vno = _va_to_off(dt[_DT_VERNEED])
                        sto = _va_to_off(dt[_DT_STRTAB])
                        if vno is not None and sto is not None:
                            vn_num = dt.get(_DT_VERNEEDNUM, 64)
                            vn_b = _read_elf_slice(f, file_size, vno, max(4096, vn_num * 256))
                            st_b = _read_elf_slice(f, file_size, sto, dt.get(_DT_STRSZ, 65536))
                            verneed = _walk_verneed_table(vn_b, st_b, endian, vn_num)

            syms_by_idx: dict[int, list[str]] = {}
            if verneed and versym_sec and dynsym_sec and 0 <= dynsym_sec[3] < len(sections):
                ss = sections[dynsym_sec[3]]
                vs_b = _read_elf_slice(f, file_size, versym_sec[1], versym_sec[2])
                ds_b = _read_elf_slice(f, file_size, dynsym_sec[1], dynsym_sec[2])
                ss_b = _read_elf_slice(f, file_size, ss[1], ss[2])
                stride = 16 if ei_class == 1 else 24
                n_syms = min(len(vs_b) // 2, len(ds_b) // stride)
                wanted = {vi for _, _, vi in verneed if vi >= 2}
                for idx in range(1, n_syms):
                    vi = struct.unpack_from(f"{endian}H", vs_b, idx * 2)[0] & 0x7FFF
                    if vi in wanted:
                        bucket = syms_by_idx.setdefault(vi, [])
                        if len(bucket) < 5:
                            st_name = struct.unpack_from(f"{endian}I", ds_b, idx * stride)[0]
                            sn = _read_cstr(ss_b, st_name)
                            if sn and sn not in bucket:
                                bucket.append(sn)

            max_glibc: tuple[int, ...] | None = None
            max_glibcxx: tuple[int, ...] | None = None
            glibc_by_ver: dict[tuple[int, ...], list[str]] = {}
            glibcxx_by_ver: dict[tuple[int, ...], list[str]] = {}
            for _so, tag, vi in verneed:
                m = _VER_TAG_RE.match(tag)
                if not m:
                    continue
                fam, nums = m.group(1), tuple(int(x) for x in m.group(2).split("."))
                if fam == "GLIBC":
                    if max_glibc is None or nums > max_glibc:
                        max_glibc = nums
                    glibc_by_ver.setdefault(nums, []).extend(syms_by_idx.get(vi, []))
                elif fam == "GLIBCXX":
                    if max_glibcxx is None or nums > max_glibcxx:
                        max_glibcxx = nums
                    glibcxx_by_ver.setdefault(nums, []).extend(syms_by_idx.get(vi, []))
            return {
                "ei_class": 32 if ei_class == 1 else 64,
                "e_machine": e_machine,
                "max_glibc": max_glibc,
                "max_glibcxx": max_glibcxx,
                "glibc_by_ver": glibc_by_ver,
                "glibcxx_by_ver": glibcxx_by_ver,
            }
    except OSError:
        return None


def resolve_profile_max_glibc(profile: str | None) -> str | None:
    """Resolve MAX_GLIBC_VER from profile.env / templates first, falling back to fingerprint.json."""
    if not profile or not re.match(r"^[a-zA-Z0-9._-]+$", profile):
        return None
    repo_root = Path(__file__).resolve().parent.parent.parent
    candidates = [
        repo_root / "profiles" / profile / "profile.env",
        repo_root / "profiles" / "templates" / f"{profile}.env",
    ]
    # Also scan templates by PROFILE_ID in case filename differs (e.g. tsp-crossmix in a133p-crossmix.env)
    tpl_dir = repo_root / "profiles" / "templates"
    if tpl_dir.is_dir():
        for f in sorted(tpl_dir.glob("*.env")):
            if f not in candidates:
                candidates.append(f)
    for idx, pfile in enumerate(candidates):
        if not pfile.is_file():
            continue
        txt = pfile.read_text(encoding="utf-8", errors="replace")
        if idx >= 2:
            m_id = re.search(r'^PROFILE_ID="([^"]+)"', txt, re.MULTILINE)
            if not m_id or m_id.group(1) != profile:
                continue
        m = re.search(r'^MAX_GLIBC_VER="([^"]+)"', txt, re.MULTILINE)
        if m:
            return m.group(1).strip()
    fp_file = repo_root / "profiles" / profile / "fingerprint.json"
    if fp_file.is_file():
        try:
            fp_data = json.loads(fp_file.read_text(encoding="utf-8", errors="replace"))
            gv = str(fp_data.get("abi", {}).get("max_glibc") or "").strip()
            if re.match(r"^\d+\.\d+", gv):
                return gv
        except Exception:
            pass
    return None


