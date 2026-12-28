"""Launcher script audits (gptokeyb, muOS, dual-SD), PortMaster PR metadata checks, and lint_port_dir()."""
from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

from .asset_inspect import (
    check_godot_runtime_compatibility,
    inspect_box64_elf,
    inspect_gamemaker_iff,
    inspect_godot_pck,
    inspect_love_archive,
)
from .elf_abi import (
    _fmt_ver,
    _parse_ver_tuple,
    inspect_elf_verneed,
    parse_elf_symbol_versions,
    read_png_jpeg_dims,
    resolve_profile_max_glibc,
)


_PORTMASTER_VALID_GENRES = frozenset({
    "action", "adventure", "arcade", "casino/card", "fps", "other",
    "platformer", "puzzle", "racing", "rhythm", "rpg", "simulation",
    "sports", "strategy", "visual novel",
})
_PORTMASTER_VALID_REQS = frozenset({
    "!lowres", "lowres", "hires", "power", "!power", "ultra", "opengl",
    "wide", "analog_0", "analog_1", "analog_2", "2gb", "4gb", "64bit", "32bit",
})
_UNESCAPED_AMP_RE = re.compile(r"&(?!amp;|lt;|gt;|quot;|apos;|#\d+;|#x[0-9a-fA-F]+;)")


def _audit_portmaster_pr_metadata(meta_base: Path, pdata: dict | None, gi_path: Path) -> list[str]:
    """Validate PortMaster catalog PR requirements: genres, reqs, rtr/inst, gameinfo.xml escaping & cover art."""
    warns: list[str] = []
    if isinstance(pdata, dict):
        attr = pdata.get("attr") if isinstance(pdata.get("attr"), dict) else {}
        genres = attr.get("genres")
        if isinstance(genres, list):
            bad_genres = [str(g) for g in genres if str(g).strip().lower() not in _PORTMASTER_VALID_GENRES]
            if bad_genres:
                warns.append(
                    f"PORTMASTER_PR_METADATA: port.json attr.genres contains non-standard genre(s) {bad_genres} "
                    f"(allowed: {sorted(_PORTMASTER_VALID_GENRES)})"
                )
        reqs = attr.get("reqs")
        if isinstance(reqs, list):
            bad_reqs = [str(r) for r in reqs if str(r).strip().lower() not in _PORTMASTER_VALID_REQS]
            if bad_reqs:
                warns.append(f"PORTMASTER_PR_METADATA: port.json attr.reqs contains unknown flag(s) {bad_reqs}")
        if "rtr" in attr and not isinstance(attr.get("rtr"), bool):
            warns.append("PORTMASTER_PR_METADATA: port.json attr.rtr should be boolean (true/false)")
        if attr.get("rtr") is False and not str(attr.get("inst") or "").strip():
            warns.append("PORTMASTER_PR_METADATA: port.json attr.rtr is false but attr.inst installation instructions are empty")

    if gi_path.is_file():
        raw_xml = gi_path.read_text(encoding="utf-8", errors="replace")
        if _UNESCAPED_AMP_RE.search(raw_xml):
            warns.append("PORTMASTER_PR_METADATA: gameinfo.xml contains unescaped '&' (use '&amp;' for valid XML)")

    covers = list(meta_base.glob("cover.png")) + list(meta_base.glob("cover.jpg"))
    if covers:
        cdims = read_png_jpeg_dims(covers[0])
        if cdims and (cdims[0] < 128 or cdims[1] < 128):
            warns.append(f"PORTMASTER_PR_METADATA: {covers[0].name} resolution {cdims[0]}x{cdims[1]} is too small (< 128px)")
    return warns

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
    godot_pcks: list[dict] = []
    gamemaker_iffs: list[dict] = []
    love_files: list[tuple[Path, Path]] = []
    x86_elfs: list[tuple[Path, Path]] = []
    love_archives: list[dict] = []
    box64_elfs: list[dict] = []
    gm_wav_warn_mb = 80.0 if (profile in ("h700-muos", "r36s-archr")) else 120.0
    gm_tex_limit = 4096 if (profile in ("r36s-archr",)) else 8192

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
            low_name = name.lower()
            if magic == b"GDPC" and low_name.endswith(".pck"):
                pck_info = inspect_godot_pck(full)
                if pck_info.get("ok"):
                    godot_pcks.append(pck_info)
                    if pck_info.get("godot_desktop_tex_risk"):
                        warnings.append(
                            f"GODOT_DESKTOP_TEX_RISK: {rel} (Godot {pck_info['engine_version']}) contains desktop S3TC/BPTC "
                            f"textures ({pck_info['desktop_compressed_textures']} hit(s), e.g. {pck_info['desktop_texture_samples'][:2]}) "
                            "that fail or show black on Mali-G31/G52/G57 without ETC2/ASTC export"
                        )
            elif magic == b"FORM" and (low_name in ("data.win", "game.droid", "game.unx", "game.ios") or low_name.endswith((".win", ".droid", ".unx"))):
                gm_info = inspect_gamemaker_iff(full, max_tex_limit=gm_tex_limit, wav_oom_warn_mb=gm_wav_warn_mb)
                if gm_info.get("ok"):
                    gamemaker_iffs.append(gm_info)
                    tx = gm_info.get("txtr") or {}
                    au = gm_info.get("audo") or {}
                    if tx.get("mali_tex_size_risk"):
                        warnings.append(
                            f"GAMEMAKER_TEX_SIZE_RISK: {rel} ({gm_info['build_type']}) has texture atlas up to "
                            f"{tx['max_width']}x{tx['max_height']} (> {gm_tex_limit}px limit; "
                            f"{tx['pages_over_8192']} pages > 8192, {tx['pages_over_4096']} pages > 4096)"
                        )
                    if au.get("uma_oom_risk"):
                        warnings.append(
                            f"GAMEMAKER_AUDO_OOM_RISK: {rel} embeds {au['wav_total_mb']} MB of uncompressed WAV in AUDO "
                            f"({au['wav_count']} banks; gmloader loads AUDO into RAM -> OOM risk on 1 GB / zram=0 handhelds; convert to external OGG)"
                        )
            elif magic == b"PK\x03\x04" and low_name.endswith(".love"):
                love_files.append((rel, full))
            if magic == b"\x7fELF":
                elf_checked += 1
                vn_info = inspect_elf_verneed(full)
                bin_glibc = vn_info["max_glibc"] if vn_info else None
                bin_glibcxx = vn_info["max_glibcxx"] if vn_info else None
                if shutil.which("readelf"):
                    hdr = subprocess.run(["readelf", "-h", "-d", "-V", str(full)], capture_output=True, text=True)
                    if "X86-64" in hdr.stdout or "Intel 80386" in hdr.stdout:
                        x86_elfs.append((rel, full))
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
                        x86_elfs.append((rel, full))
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
    declared_runtimes_list: list[str] = []
    pdata = None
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
            declared_runtimes_list = [r.strip() for r in runtimes if isinstance(r, str) and r.strip()]
            has_declared_runtime = bool(declared_runtimes_list)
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
            for pck_info in godot_pcks:
                warnings.extend(check_godot_runtime_compatibility(pck_info, [str(r) for r in runtimes if isinstance(r, str)]))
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

    # Audit LÖVE .love archives (LuaJIT bytecode & desktop window conf.lua)
    for rel_love, full_love in love_files:
        linfo = inspect_love_archive(full_love, declared_runtimes=declared_runtimes_list)
        if linfo.get("ok"):
            love_archives.append(linfo)
            if linfo.get("love_luajit_bytecode_risk"):
                sample_branch = (linfo.get("luajit_bytecode_samples") or [{}])[0].get("branch", "LuaJIT")
                rt_note = f"; {linfo['luajit_runtime_note']}" if linfo.get("luajit_runtime_note") else ""
                warnings.append(
                    f"LOVE_LUAJIT_BYTECODE_RISK: {rel_love} contains {linfo['luajit_bytecode_count']} precompiled "
                    f"{sample_branch} bytecode file(s){rt_note} — ship plain .lua source for ARM64 portability"
                )
            if linfo.get("love_desktop_window_risk"):
                cw = linfo.get("conf_window") or {}
                warnings.append(
                    f"LOVE_DESKTOP_WINDOW_RISK: {rel_love} ({cw.get('entry', 'conf.lua')}) sets desktop window "
                    f"{cw.get('width', 0)}x{cw.get('height', 0)} (resizable_false={cw.get('resizable_false')}) — "
                    "patch conf.lua to fullscreen/resizable for handheld screens"
                )

    # Classify discovered x86/x86_64 ELFs: error on native ARM ports, deep Box64/Box86 audit on Box64 ports
    is_box64_port = bool(
        re.search(r"\b(?:box64|box86)\b", combined_sh_text, re.I)
        or any(re.search(r"box(?:64|86)", rt, re.I) for rt in declared_runtimes_list)
    )
    x86_elf_rels = {rel for rel, _ in x86_elfs}
    for rel_x86, full_x86 in x86_elfs:
        if not is_box64_port:
            errors.append(f"x86/x86_64 ELF binary shipped inside ARM port: {rel_x86}")
            continue
        binfo = inspect_box64_elf(full_x86)
        if binfo.get("ok"):
            box64_elfs.append(binfo)
            if binfo.get("emulated_sys_lib_risk"):
                warnings.append(
                    f"BOX64_EMULATED_SYS_LIB_RISK: {rel_x86} ({binfo['arch']}) is a bundled x86/x86_64 system library "
                    "that shadows Box64/Box86 native ARM wrapping — remove it or set BOX64_PREFER_WRAPPED=1"
                )
            if binfo.get("avx_instruction_risk"):
                warnings.append(
                    f"BOX64_AVX_INSTRUCTION_RISK: {rel_x86} ({binfo['arch']}) uses AVX2/AVX-512 instructions "
                    f"(avx2={binfo['avx2_hits']}, avx512={binfo['avx512_hits']}) — may crash (SIGILL) or crawl under Box64"
                )

    # Audit DT_NEEDED dependencies against port-bundled libs/ and minimal CFW base libraries
    missing_needed_seen: set[tuple[str, str]] = set()
    missing_needed_emitted = 0
    for rel_elf, dep_so in elf_needed:
        if is_box64_port and rel_elf in x86_elf_rels:
            continue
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
    warnings.extend(_audit_portmaster_pr_metadata(meta_base, pdata, gi))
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

    out_res = {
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
    if godot_pcks:
        out_res["godot_pck_audit"] = godot_pcks
    if gamemaker_iffs:
        out_res["gamemaker_iff_audit"] = gamemaker_iffs
    if love_archives:
        out_res["love_archive_audit"] = love_archives
    if box64_elfs:
        out_res["box64_elf_audit"] = box64_elfs
    return out_res


