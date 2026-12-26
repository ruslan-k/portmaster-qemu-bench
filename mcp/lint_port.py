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


def lint_port_dir(root_path: str) -> dict:
    root = Path(root_path).expanduser().resolve()
    errors, warnings = [], []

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
    has_licenses = False
    elf_checked = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        if dp.name == "licenses":
            has_licenses = any((dp / f).is_file() for f in filenames)
        for name in dirnames + filenames:
            full = dp / name
            rel = full.relative_to(root)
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

            with full.open("rb") as f:
                magic = f.read(4)
            if magic == b"\x7fELF" and shutil.which("readelf"):
                elf_checked += 1
                hdr = subprocess.run(["readelf", "-h", "-d", str(full)], capture_output=True, text=True)
                if "X86-64" in hdr.stdout or "Intel 80386" in hdr.stdout:
                    errors.append(f"x86/x86_64 ELF binary shipped inside ARM port: {rel}")
                if ".so" in name:
                    m = re.search(r"Library soname: \[([^\]]+)\]", hdr.stdout)
                    if m and m.group(1) != name:
                        warnings.append(f"Library filename '{name}' differs from SONAME '{m.group(1)}': {rel}")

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
        "launchers": [s.name for s in sh_files],
        "elf_binaries_checked": elf_checked,
        "errors": errors,
        "warnings": warnings,
    }


if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "errors": ["Usage: lint_port.py <port_dir>"]}))
        sys.exit(1)
    print(json.dumps(lint_port_dir(sys.argv[1]), ensure_ascii=False, indent=2))
