#!/usr/bin/env python3
"""Fast pre-flight PortMaster package linter (run locally before booting QEMU)."""
import json
import os
import re
import shlex
import shutil
import struct
import subprocess
import sys
import xml.etree.ElementTree as ET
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
    repo_root = Path(__file__).resolve().parent.parent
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


def _join_sh_continuations(txt: str) -> list[str]:
    lines: list[str] = []
    buf = ""
    for raw in txt.splitlines():
        if buf:
            buf += raw.lstrip()
        else:
            buf = raw
        if buf.endswith("\\") and not buf.endswith("\\\\"):
            buf = buf[:-1]
            continue
        lines.append(buf)
        buf = ""
    if buf:
        lines.append(buf)
    return lines


def _strip_sh_comment(line: str) -> str:
    in_sq = False
    in_dq = False
    esc = False
    for idx, ch in enumerate(line):
        if esc:
            esc = False
            continue
        if ch == "\\" and not in_sq:
            esc = True
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif ch == "#" and not in_sq and not in_dq and (idx == 0 or line[idx - 1].isspace() or line[idx - 1] in ";|&"):
            return line[:idx]
    return line


def _find_case_insensitive_rel(base_dir: Path, rel_str: str) -> tuple[bool, str | None]:
    parts = [p for p in Path(rel_str).parts if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return False, None
    cur = base_dir
    exact = True
    resolved_parts: list[str] = []
    for part in parts:
        exact_child = cur / part
        if exact_child.exists():
            resolved_parts.append(part)
            cur = exact_child
            continue
        if not cur.is_dir():
            return False, None
        match = None
        for entry in cur.iterdir():
            if entry.name.lower() == part.lower():
                match = entry
                break
        if match is None:
            return False, None
        exact = False
        resolved_parts.append(match.name)
        cur = match
    return exact, "/".join(resolved_parts)


def _audit_gptokeyb_script(sh_name: str, txt: str, pdir: Path) -> tuple[list[str], list[str]]:
    """Static audit of $GPTOKEYB / $GPTOKEYB2 calls: background '&', -c .gptk path/case, and 15-byte comm limit."""
    errs: list[str] = []
    warns: list[str] = []
    vars_map: dict[str, str] = {}

    for logical in _join_sh_continuations(txt):
        clean = _strip_sh_comment(logical).strip()
        if not clean:
            continue
        m_assign = re.match(r'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=("[^"]*"|\'[^\']*\'|[^\s;&|]+)$', clean)
        if m_assign:
            val = m_assign.group(2)
            if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
                val = val[1:-1]
            vars_map[m_assign.group(1)] = val
            continue

        # Split on ';' / '&&' / '||' while preserving trailing '&'
        segments = re.split(r";|\&\&|\|\|", clean)
        for seg in segments:
            s = seg.strip()
            if not s:
                continue
            has_bg = bool(re.search(r"(?:^|[\s\)\"'])\&\s*$", s)) and not s.endswith("&&") and not re.search(r">&\d+\s*$", s)
            s_nobg = re.sub(r"\s*&\s*$", "", s) if has_bg else s
            # Strip trailing shell redirections before tokenization
            s_cmd = re.sub(r"(?:\d*>>?|\d*<&|\d*>&|&>>?)\s*\S+", "", s_nobg).strip()
            if not s_cmd:
                continue
            try:
                tokens = shlex.split(s_cmd, comments=False, posix=True)
            except ValueError:
                tokens = s_cmd.split()
            if not tokens:
                continue

            # Skip leading shell flow keywords & env assignments (e.g. then SDL_GAMECONTROLLERCONFIG=... $GPTOKEYB ...)
            idx = 0
            while idx < len(tokens) and (
                tokens[idx] in ("then", "do", "else", "nohup", "exec", "time")
                or re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", tokens[idx])
            ):
                idx += 1
            if idx >= len(tokens):
                continue
            cmd = tokens[idx]
            cmd_base = cmd.rsplit("/", 1)[-1]
            is_gptk_cmd = cmd_base in ("$GPTOKEYB", "${GPTOKEYB}", "$GPTOKEYB2", "${GPTOKEYB2}", "gptokeyb", "gptokeyb2")
            if not is_gptk_cmd:
                continue

            args = tokens[idx + 1 :]
            if args and args[-1] in ("fi", "done"):
                if len(args) >= 2 and args[-2] == "&":
                    has_bg = True
                    args = args[:-2]
                else:
                    args = args[:-1]
            is_textinput = any(a.lower() in ("textinput", "-t", "--textinput") for a in args)
            if not has_bg and not is_textinput:
                errs.append(
                    f"{sh_name}: '{cmd}' invocation is missing trailing '&' (blocks script before game launches)"
                )

            # Parse -c <gptk_path> and first positional process name
            cfg_path = None
            proc_name = None
            i = 0
            while i < len(args):
                a = args[i]
                if a in ("-c", "--config") and i + 1 < len(args):
                    cfg_path = args[i + 1]
                    i += 2
                    continue
                if a.startswith("-c") and len(a) > 2:
                    cfg_path = a[2:]
                    i += 1
                    continue
                if a in ("-k", "-x", "-g", "-1", "-p", "--profile", "--kill"):
                    i += 1
                    continue
                if a.startswith("-"):
                    i += 1
                    continue
                if proc_name is None:
                    proc_name = a
                i += 1

            def _resolve_var(val: str) -> str:
                m_v = re.match(r"^\$\{?([A-Za-z_][A-Za-z0-9_]*)\}?$", val)
                if m_v and m_v.group(1) in vars_map:
                    return vars_map[m_v.group(1)]
                return val

            if cfg_path:
                cfg_resolved = cfg_path
                for prefix in ("$GAMEDIR/", "${GAMEDIR}/", "./"):
                    if cfg_resolved.startswith(prefix):
                        cfg_resolved = cfg_resolved[len(prefix) :]
                        break
                if (
                    cfg_resolved
                    and not cfg_resolved.startswith("/")
                    and "$" not in cfg_resolved
                    and "*" not in cfg_resolved
                ):
                    exact_ok, matched_rel = _find_case_insensitive_rel(pdir, cfg_resolved)
                    if not exact_ok:
                        if matched_rel:
                            errs.append(
                                f"{sh_name}: gptokeyb -c '{cfg_path}' case mismatch on ext4 (actual file: '{matched_rel}')"
                            )
                        else:
                            errs.append(
                                f"{sh_name}: gptokeyb -c '{cfg_path}' target file not found in port directory"
                            )

            if proc_name is not None:
                proc_res = _resolve_var(proc_name).strip()
                if proc_res and "$" not in proc_res and proc_res.lower() not in ("xbox360", "textinput"):
                    if proc_res.endswith(".sh"):
                        warns.append(
                            f"{sh_name}: gptokeyb targets shell script '{proc_res}' instead of actual runtime/game binary (hotkeys/mapping may not attach)"
                        )
                    elif "/" in proc_res:
                        warns.append(
                            f"{sh_name}: gptokeyb process argument '{proc_res}' contains '/' (pass bare process comm name, not path)"
                        )
                    elif len(proc_res.encode("utf-8")) > 15:
                        warns.append(
                            f"{sh_name}: gptokeyb process name '{proc_res}' exceeds Linux 15-byte /proc/<pid>/comm limit "
                            f"(TASK_COMM_LEN-1; truncate to '{proc_res[:15]}' or verify gptokeyb2 cmdline matching)"
                        )

    return errs, warns


_CFW_BASE_SYSTEM_LIBS_RE = re.compile(
    r"^(?:"
    r"ld-linux[^.]*\.so\.\d+|"
    r"libc\.so\.6|libm\.so\.6|libpthread\.so\.0|libdl\.so\.2|librt\.so\.1|libresolv\.so\.2|libutil\.so\.1|"
    r"libnsl\.so\.\d+|libcrypt\.so\.\d+|libanl\.so\.1|libmvec\.so\.1|"
    r"libstdc\+\+\.so\.6|libgcc_s\.so\.1|libatomic\.so\.1|libgomp\.so\.1|"
    r"libz\.so\.1|libbz2\.so\.\d+|liblzma\.so\.5|libzstd\.so\.1|"
    r"libEGL\.so\.1|libGLESv2\.so\.2|libGLESv1_CM\.so\.1|libGL\.so\.1|libGLX\.so\.0|libGLdispatch\.so\.0|"
    r"libvulkan\.so\.1|libgbm\.so\.1|libdrm\.so\.2|"
    r"libwayland-(?:client|server|egl|cursor)\.so\.\d+|libxkbcommon\.so\.0|"
    r"libasound\.so\.2|libpulse(?:-simple)?\.so\.0|libpipewire-0\.3\.so\.0|libopenal\.so\.1|"
    r"libSDL2-2\.0\.so\.0|libSDL-1\.2\.so\.0|libevdev\.so\.2|libudev\.so\.1|libdbus-1\.so\.3|"
    r"libX11(?:-xcb)?\.so\.6|libXext\.so\.6|libXrandr\.so\.2|libXi\.so\.6|libXcursor\.so\.1|libXfixes\.so\.3|"
    r"libXrender\.so\.1|libXss\.so\.1|libXxf86vm\.so\.1|libxcb(?:-[a-z0-9]+)?\.so\.\d+|"
    r"libexpat\.so\.1|libffi\.so\.\d+|libfreetype\.so\.6|libfontconfig\.so\.1|"
    r"libpng16\.so\.16|libjpeg\.so\.\d+|libssl\.so\.\d+|libcrypto\.so\.\d+|libcurl\.so\.4|"
    r"libglib-2\.0\.so\.0|libgobject-2\.0\.so\.0|libgio-2\.0\.so\.0|libgmodule-2\.0\.so\.0|libgthread-2\.0\.so\.0|"
    r"libogg\.so\.0|libvorbis(?:file|enc)?\.so\.\d+|libncursesw?\.so\.\d+|libtinfo\.so\.\d+|"
    r"libuuid\.so\.1|libpcre2?-[0-9]+\.so\.\d+|libreadline\.so\.\d+|libsqlite3\.so\.0"
    r")$"
)

_HARDCODED_SD_PATH_RE = re.compile(
    r"(?:/roms2?/ports/|/storage/roms/ports/|/mnt/SDCARD/Roms/ports/|/mnt/mmc/ROMS/Ports/|/userdata/roms/ports/)"
)

_MUOS_NON_PORTABLE_CMD_RE = re.compile(
    r"(?:^|[;&|(\s])(systemctl|busctl|journalctl|pactl|paplay|pw-cli)(?=$|[\s;&|)])"
)
_MUOS_FORCED_DRIVER_RE = re.compile(
    r"\b(?:SDL_AUDIODRIVER=(?:['\"]?)(pulseaudio|pulse)(?:['\"]?)|SDL_VIDEODRIVER=(?:['\"]?)(wayland)(?:['\"]?))\b"
)
_SH_GUARD_RE = re.compile(r"\b(?:command\s+-v|which|if|elif)\b|\|\|\s*(?:true|:)|\[\[?\s+-[xfezn]\b")


def _audit_muos_portability(sh_name: str, txt: str) -> list[str]:
    """Flag unguarded systemd/PulseAudio/PipeWire/Wayland assumptions that fail on muOS / pure-ALSA CFWs."""
    warns: list[str] = []
    seen: set[str] = set()
    for raw in txt.splitlines():
        clean = _strip_sh_comment(raw).strip()
        if not clean or _SH_GUARD_RE.search(clean):
            continue
        for m in _MUOS_NON_PORTABLE_CMD_RE.finditer(clean):
            cmd = m.group(1)
            key = f"cmd:{cmd}"
            if key not in seen:
                seen.add(key)
                warns.append(
                    f"MUOS_NON_PORTABLE_LAUNCHER: {sh_name}: unguarded '{cmd}' call fails on non-systemd/pure-ALSA CFWs "
                    f"(muOS/TrimUI/ArkOS); guard with 'command -v {cmd} >/dev/null && ... || true'"
                )
        for m in _MUOS_FORCED_DRIVER_RE.finditer(clean):
            drv = m.group(1) or m.group(2)
            key = f"drv:{drv}"
            if key not in seen:
                seen.add(key)
                if drv in ("pulseaudio", "pulse"):
                    warns.append(
                        f"MUOS_NON_PORTABLE_LAUNCHER: {sh_name}: hardcoded SDL_AUDIODRIVER={drv} breaks pure-ALSA CFWs "
                        "(muOS/Arch-R/spruceOS); leave unset or probe daemon availability first"
                    )
                else:
                    warns.append(
                        f"MUOS_NON_PORTABLE_LAUNCHER: {sh_name}: hardcoded SDL_VIDEODRIVER=wayland breaks kmsdrm/fbdev CFWs "
                        "(muOS/Arch-R/spruceOS); only set when WAYLAND_DISPLAY is non-empty"
                    )
    return warns


def _audit_hardcoded_sd_paths(sh_name: str, txt: str) -> list[str]:
    """Detect hardcoded single-CFW/SD1 port paths outside standard PortMaster controlfolder bootstrap."""
    warns: list[str] = []
    seen: set[str] = set()
    for raw in txt.splitlines():
        clean = _strip_sh_comment(raw).strip()
        if not clean:
            continue
        if any(tok in clean for tok in ("controlfolder", "PortMaster", "XDG_DATA_HOME", "PORTS_DIR", "directory=")):
            continue
        m = _HARDCODED_SD_PATH_RE.search(clean)
        if m and m.group(0) not in seen:
            seen.add(m.group(0))
            warns.append(
                f"{sh_name}: hardcoded path '{m.group(0)}' breaks dual-SD/multi-CFW installs; prefer '$GAMEDIR' or '$directory/ports'"
            )
    return warns


def lint_port_dir(root_path: str, max_glibc: str | None = None, profile: str | None = None) -> dict:
    root = Path(root_path).expanduser().resolve()
    errors, warnings = [], []
    resolved_glibc = max_glibc or resolve_profile_max_glibc(profile) or "2.36"
    max_glibc_limit = _parse_ver_tuple(resolved_glibc) if resolved_glibc else None

    if not root.is_dir():
        return {"ok": False, "errors": [f"Not a directory: {root}"], "warnings": []}

    sh_files = sorted(root.glob("*.sh"))
    port_dirs = sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith("."))

    if not sh_files:
        errors.append("No top-level .sh launcher script found")
    elif len(sh_files) > 1:
        warnings.append(f"Multi-launcher pack ({len(sh_files)} top-level .sh scripts found)")

    if len(port_dirs) != 1:
        warnings.append(f"Expected 1 port subdirectory, found {[p.name for p in port_dirs]}")

    pdir = port_dirs[0] if len(port_dirs) == 1 else root
    if pdir != root and not re.match(r"^[a-z0-9][a-z0-9._-]*$", pdir.name):
        errors.append(f"Invalid port folder name '{pdir.name}' (must be lowercase a-z0-9._-)")

    text_exts = {".sh", ".gptk", ".ini", ".json", ".xml", ".txt", ".cfg"}
    exfat_bad_chars_re = re.compile(r'[\x00-\x1f:*?"<>|\\]')
    bundled_sdl2_re = re.compile(r"^libSDL2-2\.0\.so(\.\d+)*$")
    forbidden_sys_drv_re = re.compile(
        r"^(libEGL|libGLESv2|libGLESv1_CM|libGLdispatch|libgbm|libdrm|libdrm_[a-z0-9_]+|libwayland-client|libwayland-egl|libmali)\.so(\.\d+)*$"
    )
    host_rpath_prefixes = ("/home/", "/tmp/", "/root/", "/build/", "/Users/", "/var/tmp/")
    has_licenses = False
    elf_checked = 0
    elf_arches: list[tuple[Path, str]] = []
    bundled_sonames: set[str] = set()
    elf_needed: list[tuple[Path, str]] = []
    elf_glibcxx_records: list[tuple[Path, tuple[int, ...], list[str]]] = []
    has_bundled_stdcpp = False
    seen_lower: dict[str, Path] = {}
    highest_glibc: tuple[int, ...] | None = None
    highest_glibcxx: tuple[int, ...] | None = None

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        if dp.name == "licenses":
            has_licenses = any((dp / f).is_file() for f in filenames)
        for name in dirnames + filenames:
            full = dp / name
            rel = full.relative_to(root)
            rel_lower = rel.as_posix().lower()
            if rel_lower in seen_lower and seen_lower[rel_lower] != rel:
                errors.append(
                    f"Case-insensitive collision (breaks on exFAT vs ext4): '{seen_lower[rel_lower]}' vs '{rel}'"
                )
            else:
                seen_lower[rel_lower] = rel
            if full.is_symlink():
                errors.append(f"Symlink forbidden (breaks on exFAT/Batocera): {rel}")
                continue
            if exfat_bad_chars_re.search(name) or name.endswith(".") or name.endswith(" "):
                errors.append(
                    f"Filename invalid on exFAT/FAT32 microSD (illegal char or trailing dot/space): {rel}"
                )
            if not full.is_file():
                continue
            if name == ".gitkeep":
                errors.append(f"Remove .gitkeep file: {rel}")
            sz = full.stat().st_size
            if sz > 90 * 1024 * 1024:
                warnings.append(f"File exceeds 90 MB GitHub/PortMaster limit ({sz // 1048576} MB): {rel}")
            if full.suffix.lower() in text_exts and sz < 2 * 1024 * 1024:
                raw = full.read_bytes()
                if b"\r\n" in raw:
                    errors.append(f"CRLF line endings detected (causes black screen): {rel}")
                if raw.startswith(b"\xef\xbb\xbf"):
                    if full.suffix.lower() == ".sh" or raw.startswith(b"\xef\xbb\xbf#!"):
                        errors.append(f"UTF-8 BOM before shebang (causes Exec format error): {rel}")
                    elif full.suffix.lower() in {".gptk", ".json"}:
                        warnings.append(f"UTF-8 BOM detected (may break gptokeyb/jq): {rel}")

            if name == "libstdc++.so.6" or name.startswith("libstdc++.so.6."):
                has_bundled_stdcpp = True

            if forbidden_sys_drv_re.match(name):
                errors.append(
                    f"Forbidden system GPU/display library bundled in port (breaks real handheld libmali/Wayland): {rel}"
                )
            elif bundled_sdl2_re.match(name):
                warnings.append(
                    f"BUNDLED_SDL2_ROTATION_RISK: bundled '{rel}' overrides CFW system libSDL2 "
                    "(breaks portrait MIPI-DSI rotation and handheld controller mappings on kmsdrm CFWs)"
                )

            with full.open("rb") as f:
                magic = f.read(4)
            if magic == b"\x7fELF":
                elf_checked += 1
                vn_info = inspect_elf_verneed(full)
                bin_glibc = vn_info["max_glibc"] if vn_info else None
                bin_glibcxx = vn_info["max_glibcxx"] if vn_info else None
                if shutil.which("readelf"):
                    hdr = subprocess.run(["readelf", "-h", "-d", "-V", str(full)], capture_output=True, text=True)
                    if "X86-64" in hdr.stdout or "Intel 80386" in hdr.stdout:
                        errors.append(f"x86/x86_64 ELF binary shipped inside ARM port: {rel}")
                    elif re.search(r"Machine:\s+AArch64\b", hdr.stdout):
                        elf_arches.append((rel, "aarch64"))
                    elif re.search(r"Machine:\s+ARM\b", hdr.stdout):
                        elf_arches.append((rel, "armhf"))
                    if ".so" in name:
                        bundled_sonames.add(name)
                        m = re.search(r"Library soname: \[([^\]]+)\]", hdr.stdout)
                        if m:
                            bundled_sonames.add(m.group(1))
                            if m.group(1) != name:
                                warnings.append(f"Library filename '{name}' differs from SONAME '{m.group(1)}': {rel}")
                    for m_need in re.finditer(r"\(NEEDED\)\s+Shared library:\s+\[([^\]]+)\]", hdr.stdout):
                        elf_needed.append((rel, m_need.group(1)))
                    for m_rp in re.finditer(r"\((?:RPATH|RUNPATH)\)\s+Library (?:rpath|runpath):\s+\[([^\]]+)\]", hdr.stdout):
                        bad_rp = [p for p in m_rp.group(1).split(":") if p.startswith(host_rpath_prefixes)]
                        if bad_rp:
                            warnings.append(f"{rel}: hardcoded build-host RPATH/RUNPATH detected: {', '.join(bad_rp)}")
                    re_glibc, re_glibcxx = parse_elf_symbol_versions(hdr.stdout)
                    if re_glibc and (bin_glibc is None or re_glibc > bin_glibc):
                        bin_glibc = re_glibc
                    if re_glibcxx and (bin_glibcxx is None or re_glibcxx > bin_glibcxx):
                        bin_glibcxx = re_glibcxx
                elif vn_info:
                    if vn_info["e_machine"] in (3, 62):
                        errors.append(f"x86/x86_64 ELF binary shipped inside ARM port: {rel}")
                    elif vn_info["e_machine"] == 183:
                        elf_arches.append((rel, "aarch64"))
                    elif vn_info["e_machine"] == 40:
                        elf_arches.append((rel, "armhf"))

                if bin_glibc:
                    if highest_glibc is None or bin_glibc > highest_glibc:
                        highest_glibc = bin_glibc
                    if max_glibc_limit and bin_glibc > max_glibc_limit:
                        offenders: list[str] = []
                        if vn_info:
                            for v_t, syms in sorted(vn_info["glibc_by_ver"].items(), reverse=True):
                                if v_t > max_glibc_limit and syms:
                                    offenders.extend(syms[:3])
                        sym_note = f" [{', '.join(dict.fromkeys(offenders))}]" if offenders else ""
                        warnings.append(
                            f"{rel}: requires GLIBC_{_fmt_ver(bin_glibc)}{sym_note} (> {resolved_glibc}; may fail on older CFWs)"
                        )
                if bin_glibcxx:
                    if highest_glibcxx is None or bin_glibcxx > highest_glibcxx:
                        highest_glibcxx = bin_glibcxx
                    if bin_glibcxx > (3, 4, 28):
                        gx_syms = vn_info["glibcxx_by_ver"].get(bin_glibcxx, []) if vn_info else []
                        elf_glibcxx_records.append((rel, bin_glibcxx, gx_syms[:3]))

    if not has_bundled_stdcpp:
        for rel_elf, gx_ver, gx_syms in elf_glibcxx_records:
            sym_note = f" [{', '.join(dict.fromkeys(gx_syms))}]" if gx_syms else ""
            warnings.append(
                f"{rel_elf}: requires GLIBCXX_{_fmt_ver(gx_ver)}{sym_note} without bundled libstdc++.so.6 in libs/"
            )

    if not has_licenses:
        warnings.append("Missing or empty licenses/ directory inside port folder")

    # Check all top-level launchers + shared helper scripts inside port dir
    scripts_to_check = list(sh_files)
    for helper in pdir.glob("*.sh"):
        scripts_to_check.append(helper)

    combined_sh_text = "\n".join(s.read_text(encoding="utf-8", errors="replace") for s in scripts_to_check)
    for req in ("control.txt", "get_controls", "pm_finish"):
        if req not in combined_sh_text:
            errors.append(f"Launch scripts missing mandatory '{req}' call")
    if (
        "get_controls" in combined_sh_text
        and "SDL_GAMECONTROLLERCONFIG" not in combined_sh_text
        and "sdl_controllerconfig" not in combined_sh_text
    ):
        warnings.append(
            "SDL_GAMECONTROLLERCONFIG_MISSING: launch scripts call get_controls without exporting "
            'SDL_GAMECONTROLLERCONFIG="$sdl_controllerconfig" (SDL2/native ports may ignore handheld gamepads)'
        )

    for sh in scripts_to_check:
        txt = sh.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\bpkill\s+-9\s+gptokeyb", txt):
            warnings.append(f"{sh.name}: avoid 'pkill -9 gptokeyb', let pm_finish clean up")
        g_errs, g_warns = _audit_gptokeyb_script(sh.name, txt, pdir)
        errors.extend(g_errs)
        warnings.extend(g_warns)
        warnings.extend(_audit_hardcoded_sd_paths(sh.name, txt))
        warnings.extend(_audit_muos_portability(sh.name, txt))
        if re.search(r"\bln\s+-s", txt):
            warnings.append(f"{sh.name}: raw 'ln -s' fails on exFAT; prefer bind_directories / bind_files")
        if (
            re.search(r"(?:\$HOME|\$\{HOME\}|~)/\.(?:config|local/share)", txt)
            and "bind_directories" not in combined_sh_text
            and "bind_files" not in combined_sh_text
            and not re.search(r"\b(?:XDG_CONFIG_HOME|XDG_DATA_HOME|HOME)=", combined_sh_text)
        ):
            warnings.append(
                f"{sh.name}: references $HOME/.config or $HOME/.local/share without bind_directories/bind_files or XDG/HOME redirect (potential save leak)"
            )
        if shutil.which("shellcheck"):
            sc = subprocess.run(["shellcheck", "-S", "error", str(sh)], capture_output=True, text=True)
            if sc.returncode != 0:
                errors.append(f"shellcheck errors in {sh.name}:\n{sc.stdout.strip()}")

    has_declared_runtime = False
    meta_base = pdir if (pdir / "port.json").exists() else root
    pj = meta_base / "port.json"
    if not pj.exists():
        errors.append("Missing port.json")
    else:
        try:
            pdata = json.loads(pj.read_text(encoding="utf-8"))
            for key in ("version", "items", "attr"):
                if key not in pdata:
                    errors.append(f"port.json missing '{key}'")
            runtimes = pdata.get("attr", {}).get("runtime")
            if isinstance(runtimes, str):
                runtimes = [runtimes] if runtimes.strip() else []
            elif not isinstance(runtimes, list):
                runtimes = []
            has_declared_runtime = bool([r for r in runtimes if isinstance(r, str) and r.strip()])
            for rt in runtimes:
                if not isinstance(rt, str) or not rt.strip():
                    continue
                rt_name = rt.strip()
                rt_stem = Path(rt_name).stem
                rt_prefix = re.split(r"[-_]\d", rt_stem, maxsplit=1)[0]
                if rt_name not in combined_sh_text and rt_stem not in combined_sh_text and rt_prefix not in combined_sh_text:
                    warnings.append(
                        f"port.json attr.runtime declares '{rt_name}', but no launch .sh references or mounts it"
                    )
                elif rt_name.endswith(".squashfs") and "libs/" not in combined_sh_text:
                    warnings.append(
                        f"port.json attr.runtime declares squashfs '{rt_name}', but launch .sh does not reference '$controlfolder/libs/'"
                    )
            declared_arches = pdata.get("attr", {}).get("arch")
            if isinstance(declared_arches, list) and declared_arches:
                arch_set = {str(a).strip().lower() for a in declared_arches if isinstance(a, str) and a.strip()}
                if arch_set <= {"aarch64", "armhf"} and len(arch_set) == 1:
                    expected_arch = next(iter(arch_set))
                    for rel_elf, found_arch in elf_arches:
                        parts_l = {p.lower() for p in rel_elf.parts}
                        if found_arch != expected_arch and not (parts_l & {"libs.armhf", "libs.aarch64", "armhf", "aarch64"}):
                            warnings.append(
                                f"{rel_elf}: ELF arch '{found_arch}' mismatches port.json attr.arch {sorted(arch_set)}"
                            )
        except Exception as exc:
            errors.append(f"Invalid JSON in port.json: {exc}")

    # Audit DT_NEEDED dependencies against port-bundled libs/ and minimal CFW base libraries
    missing_needed_seen: set[tuple[str, str]] = set()
    missing_needed_emitted = 0
    for rel_elf, dep_so in elf_needed:
        if dep_so in bundled_sonames or _CFW_BASE_SYSTEM_LIBS_RE.match(dep_so):
            continue
        key_pair = (str(rel_elf), dep_so)
        if key_pair in missing_needed_seen or missing_needed_emitted >= 12:
            continue
        missing_needed_seen.add(key_pair)
        missing_needed_emitted += 1
        rt_note = " (verify provided by declared runtime)" if has_declared_runtime else " (may be missing on minimal CFWs like muOS/CrossMix)"
        warnings.append(f"{rel_elf}: unresolved DT_NEEDED '{dep_so}' not bundled in port libs/{rt_note}")

    gi = meta_base / "gameinfo.xml"
    if not gi.exists():
        warnings.append("Missing gameinfo.xml")
    else:
        try:
            tree = ET.parse(gi)
            for tag in ("path", "image"):
                el = tree.find(f".//{tag}")
                if el is not None and el.text and not el.text.startswith("./"):
                    warnings.append(f"gameinfo.xml <{tag}> should start with './': {el.text}")
        except Exception as exc:
            errors.append(f"Invalid XML in gameinfo.xml: {exc}")

    shots = list(meta_base.glob("screenshot.png")) + list(meta_base.glob("screenshot.jpg"))
    if not shots:
        warnings.append("Missing screenshot.png / screenshot.jpg")
    else:
        shot = shots[0]
        if shot.stat().st_size > 100 * 1024:
            warnings.append(f"{shot.name} exceeds 100 KB ({shot.stat().st_size // 1024} KB)")
        dims = read_png_jpeg_dims(shot)
        if dims and dims != (640, 480):
            warnings.append(f"{shot.name} dimensions are {dims[0]}x{dims[1]} (expected 640x480)")

    return {
        "ok": len(errors) == 0,
        "target_profile": profile,
        "max_glibc_limit": resolved_glibc,
        "launchers": [s.name for s in sh_files],
        "elf_binaries_checked": elf_checked,
        "max_glibc_required": _fmt_ver(highest_glibc),
        "max_glibcxx_required": _fmt_ver(highest_glibcxx),
        "errors": errors,
        "warnings": warnings,
    }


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


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "errors": ["Usage: lint_port.py <port_dir> [max_glibc_or_profile]"]}))
        sys.exit(1)
    arg2 = sys.argv[2] if len(sys.argv) >= 3 else None
    if arg2 and re.match(r"^\d+\.\d+", arg2):
        res = lint_port_dir(sys.argv[1], max_glibc=arg2)
    else:
        res = lint_port_dir(sys.argv[1], profile=arg2)
    print(json.dumps(res, ensure_ascii=False, indent=2))
