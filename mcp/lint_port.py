#!/usr/bin/env python3
"""Fast pre-flight PortMaster package linter (run locally before booting QEMU)."""
import json
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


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


def resolve_profile_max_glibc(profile: str | None) -> str | None:
    """Resolve MAX_GLIBC_VER from profiles/<profile>/fingerprint.json first, then profile.env / templates."""
    if not profile or not re.match(r"^[a-zA-Z0-9._-]+$", profile):
        return None
    repo_root = Path(__file__).resolve().parent.parent
    fp_file = repo_root / "profiles" / profile / "fingerprint.json"
    if fp_file.is_file():
        try:
            fp_data = json.loads(fp_file.read_text(encoding="utf-8", errors="replace"))
            gv = str(fp_data.get("abi", {}).get("max_glibc") or "").strip()
            if re.match(r"^\d+\.\d+", gv):
                return gv
        except Exception:
            pass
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
    return None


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
    forbidden_sys_drv_re = re.compile(
        r"^(libEGL|libGLESv2|libGLESv1_CM|libGLdispatch|libgbm|libdrm|libdrm_[a-z0-9_]+|libwayland-client|libwayland-egl|libmali)\.so(\.\d+)*$"
    )
    host_rpath_prefixes = ("/home/", "/tmp/", "/root/", "/build/", "/Users/", "/var/tmp/")
    has_licenses = False
    elf_checked = 0
    elf_arches: list[tuple[Path, str]] = []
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

            if forbidden_sys_drv_re.match(name):
                errors.append(
                    f"Forbidden system GPU/display library bundled in port (breaks real handheld libmali/Wayland): {rel}"
                )

            with full.open("rb") as f:
                magic = f.read(4)
            if magic == b"\x7fELF" and shutil.which("readelf"):
                elf_checked += 1
                hdr = subprocess.run(["readelf", "-h", "-d", "-V", str(full)], capture_output=True, text=True)
                if "X86-64" in hdr.stdout or "Intel 80386" in hdr.stdout:
                    errors.append(f"x86/x86_64 ELF binary shipped inside ARM port: {rel}")
                elif re.search(r"Machine:\s+AArch64\b", hdr.stdout):
                    elf_arches.append((rel, "aarch64"))
                elif re.search(r"Machine:\s+ARM\b", hdr.stdout):
                    elf_arches.append((rel, "armhf"))
                if ".so" in name:
                    m = re.search(r"Library soname: \[([^\]]+)\]", hdr.stdout)
                    if m and m.group(1) != name:
                        warnings.append(f"Library filename '{name}' differs from SONAME '{m.group(1)}': {rel}")
                for m_rp in re.finditer(r"\((?:RPATH|RUNPATH)\)\s+Library (?:rpath|runpath):\s+\[([^\]]+)\]", hdr.stdout):
                    bad_rp = [p for p in m_rp.group(1).split(":") if p.startswith(host_rpath_prefixes)]
                    if bad_rp:
                        warnings.append(f"{rel}: hardcoded build-host RPATH/RUNPATH detected: {', '.join(bad_rp)}")
                bin_glibc, bin_glibcxx = parse_elf_symbol_versions(hdr.stdout)
                if bin_glibc:
                    if highest_glibc is None or bin_glibc > highest_glibc:
                        highest_glibc = bin_glibc
                    if max_glibc_limit and bin_glibc > max_glibc_limit:
                        warnings.append(
                            f"{rel}: requires GLIBC_{_fmt_ver(bin_glibc)} (> {resolved_glibc}; may fail on older CFWs)"
                        )
                if bin_glibcxx and (highest_glibcxx is None or bin_glibcxx > highest_glibcxx):
                    highest_glibcxx = bin_glibcxx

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

    for sh in scripts_to_check:
        txt = sh.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\bpkill\s+-9\s+gptokeyb", txt):
            warnings.append(f"{sh.name}: avoid 'pkill -9 gptokeyb', let pm_finish clean up")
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
