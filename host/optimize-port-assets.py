#!/usr/bin/env python3
"""Transactional PortMaster asset optimizer (`host/optimize-port-assets.py`) for 1 GB zram=0 handhelds.

Automates the most frequent resource fixes flagged by pm_lint_port / pm_session_close, always creating
`.orig` backups (which host/package-port.py strips at release time) and logging every mutation into
`optimize.manifest.json` for clean one-command `--revert`:
  1. `--fix-love`: inspects `.love` ZIP archives, warns on precompiled LuaJIT `\\x1bLJ` bytecode, and
     rewrites `conf.lua` (`t.window.resizable = true`, clamps desktop `width`/`height` <= `--max-win`).
  2. `--downscale-tex <max_dim>`: downscales oversized external `.png`/`.jpg`/`.jpeg` textures/atlases
     exceeding `<max_dim>` (e.g. 4096 for Mali Utgard/Bifrost or 2048 for strict 1 GB zram=0) preserving
     aspect ratio via Pillow LANCZOS.
  3. `--wav-to-adpcm`: transcodes uncompressed PCM16 `.wav` files (`>= --min-wav-mb`) in-place into
     4-bit IMA ADPCM inside the same `.wav` container (`ffmpeg -c:a adpcm_ima_wav`), shrinking size & RAM
     ~3.5-4x while preserving exact `.wav` filenames for closed-source binaries & SDL_mixer/OpenAL/FMOD.
  4. `--wav-to-ogg`: transcodes large external uncompressed `.wav` files (`>= --min-wav-mb`) into `.ogg`
     via `ffmpeg` or `oggenc`, backing up the original `.wav` as `.wav.orig`.

Usage:
  ./host/optimize-port-assets.py <port_dir> --fix-love --downscale-tex 4096 [--wav-to-adpcm] [--dry-run]
  ./host/optimize-port-assets.py <port_dir> --revert [--dry-run]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

_LOVE_W_RE = re.compile(r"(\bt\.window\.width\s*=\s*)(\d+)")
_LOVE_H_RE = re.compile(r"(\bt\.window\.height\s*=\s*)(\d+)")
_LOVE_RES_FALSE_RE = re.compile(r"(\bt\.window\.resizable\s*=\s*)false\b", re.I)


def _load_manifest(path: Path) -> dict:
    if path.is_file():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(d, dict) and isinstance(d.get("actions"), list):
                return d
        except Exception:
            pass
    return {"version": 1, "actions": []}


def _save_manifest(path: Path, doc: dict) -> None:
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _patch_love_conf_text(txt: str, max_w: int = 1280, max_h: int = 720) -> tuple[str, list[str]]:
    changes: list[str] = []
    out = txt

    def _repl_w(m: re.Match) -> str:
        val = int(m.group(2))
        if val > max_w:
            changes.append(f"width:{val}->{max_w}")
            return f"{m.group(1)}{max_w}"
        return m.group(0)

    def _repl_h(m: re.Match) -> str:
        val = int(m.group(2))
        if val > max_h:
            changes.append(f"height:{val}->{max_h}")
            return f"{m.group(1)}{max_h}"
        return m.group(0)

    out = _LOVE_W_RE.sub(_repl_w, out)
    out = _LOVE_H_RE.sub(_repl_h, out)
    if _LOVE_RES_FALSE_RE.search(out):
        out = _LOVE_RES_FALSE_RE.sub(r"\1true", out)
        changes.append("resizable:false->true")
    elif "t.window.resizable" not in out and "function love.conf" in out:
        # Inject t.window.resizable = true right after first t.window.width/height assignment if present
        m_ins = re.search(r"([ \t]*t\.window\.(?:width|height)\s*=\s*\d+[^\n]*\n)", out)
        if m_ins:
            indent = re.match(r"^[ \t]*", m_ins.group(1)).group(0)  # type: ignore[union-attr]
            out = out[: m_ins.end()] + f"{indent}t.window.resizable = true\n" + out[m_ins.end() :]
            changes.append("resizable:added=true")
    return out, changes


def optimize_love_file(
    love_path: Path,
    *,
    max_w: int = 1280,
    max_h: int = 720,
    dry_run: bool = False,
) -> dict:
    """Inspect .love ZIP for LuaJIT bytecode and patch conf.lua desktop window settings transactionally."""
    luajit_entries: list[str] = []
    patched_entries: list[dict] = []
    new_contents: dict[str, bytes] = {}
    try:
        with zipfile.ZipFile(love_path, "r") as zf:
            for zi in zf.infolist():
                if zi.is_dir():
                    continue
                low = zi.filename.lower()
                if low.endswith((".lua", ".luac")):
                    with zf.open(zi, "r") as ef:
                        head = ef.read(4)
                    if head.startswith(b"\x1bLJ"):
                        luajit_entries.append(zi.filename)
                if (low == "conf.lua" or low.endswith("/conf.lua")) and zi.file_size <= 262144:
                    raw = zf.read(zi.filename)
                    txt = raw.decode("utf-8", errors="ignore")
                    new_txt, changes = _patch_love_conf_text(txt, max_w=max_w, max_h=max_h)
                    if changes:
                        patched_entries.append({"entry": zi.filename, "changes": changes})
                        new_contents[zi.filename] = new_txt.encode("utf-8")

        if patched_entries and not dry_run:
            backup = Path(str(love_path) + ".orig")
            if not backup.exists():
                shutil.copy2(love_path, backup)
            fd, tmp_name = tempfile.mkstemp(prefix=f".{love_path.name}.opt_", dir=str(love_path.parent))
            os.close(fd)
            try:
                with zipfile.ZipFile(love_path, "r") as zin, zipfile.ZipFile(tmp_name, "w") as zout:
                    for zi in zin.infolist():
                        data = new_contents.get(zi.filename, zin.read(zi.filename))
                        zout.writestr(zi, data)
                os.replace(tmp_name, love_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

        return {
            "kind": "love_fix",
            "file": str(love_path),
            "modified": bool(patched_entries),
            "patched_entries": patched_entries,
            "luajit_bytecode_warning_entries": luajit_entries[:12],
            "backup": str(love_path) + ".orig" if patched_entries else None,
        }
    except Exception as exc:
        return {"kind": "love_fix", "file": str(love_path), "modified": False, "error": str(exc)}


def downscale_texture_file(img_path: Path, max_dim: int, *, dry_run: bool = False) -> dict | None:
    """Downscale external PNG/JPG exceeding max_dim on either axis, backing up .orig first."""
    try:
        from PIL import Image
    except ImportError:
        return {"kind": "downscale_tex", "file": str(img_path), "modified": False, "error": "Pillow not installed"}

    try:
        with Image.open(img_path) as im:
            w, h = im.size
            if max(w, h) <= max_dim:
                return None
            scale = float(max_dim) / float(max(w, h))
            nw = max(1, int(round(w * scale)))
            nh = max(1, int(round(h * scale)))
            if not dry_run:
                backup = Path(str(img_path) + ".orig")
                if not backup.exists():
                    shutil.copy2(img_path, backup)
                resized = im.resize((nw, nh), Image.Resampling.LANCZOS)
                fd, tmp_name = tempfile.mkstemp(prefix=f".{img_path.name}.opt_", suffix=img_path.suffix, dir=str(img_path.parent))
                os.close(fd)
                try:
                    fmt = im.format or ("PNG" if img_path.suffix.lower() == ".png" else "JPEG")
                    save_kw = {"optimize": True} if fmt == "PNG" else {"quality": 90}
                    if fmt == "JPEG" and resized.mode not in ("RGB", "L"):
                        resized = resized.convert("RGB")
                    resized.save(tmp_name, format=fmt, **save_kw)
                    os.replace(tmp_name, img_path)
                except Exception:
                    try:
                        os.unlink(tmp_name)
                    except OSError:
                        pass
                    raise
        return {
            "kind": "downscale_tex",
            "file": str(img_path),
            "modified": True,
            "orig_size": f"{w}x{h}",
            "new_size": f"{nw}x{nh}",
            "backup": str(img_path) + ".orig",
        }
    except Exception as exc:
        return {"kind": "downscale_tex", "file": str(img_path), "modified": False, "error": str(exc)}


def _read_wav_format_tag(wav_path: Path) -> int | None:
    """Return RIFF WAVE wFormatTag (1=PCM, 17/0x11=IMA ADPCM) or None if not a valid WAV."""
    try:
        with wav_path.open("rb") as f:
            hdr = f.read(12)
            if len(hdr) < 12 or hdr[:4] != b"RIFF" or hdr[8:12] != b"WAVE":
                return None
            for _ in range(32):
                ch = f.read(8)
                if len(ch) < 8:
                    return None
                cid, clen = struct.unpack("<4sI", ch)
                if cid == b"fmt " and clen >= 2:
                    (tag,) = struct.unpack("<H", f.read(2))
                    return tag
                f.seek(clen + (clen & 1), os.SEEK_CUR)
    except OSError:
        return None
    return None


def transcode_wav_to_adpcm(
    wav_path: Path,
    *,
    min_wav_mb: float = 2.0,
    dry_run: bool = False,
) -> dict | None:
    """Compress uncompressed PCM .wav in-place to 4-bit IMA ADPCM (.wav) preserving filename & .orig backup."""
    sz_mb = wav_path.stat().st_size / 1048576.0
    if sz_mb < min_wav_mb:
        return None
    fmt_tag = _read_wav_format_tag(wav_path)
    if fmt_tag == 0x0011:  # Already IMA ADPCM
        return None
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return {
            "kind": "wav_to_adpcm",
            "file": str(wav_path),
            "modified": False,
            "error": "ffmpeg not found in PATH (required for --wav-to-adpcm)",
        }
    out_mb: float | None = None
    if not dry_run:
        backup = Path(str(wav_path) + ".orig")
        if not backup.exists():
            shutil.copy2(wav_path, backup)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{wav_path.name}.adpcm_", suffix=".wav", dir=str(wav_path.parent))
        os.close(fd)
        try:
            cmd = [ffmpeg, "-y", "-v", "error", "-i", str(wav_path), "-c:a", "adpcm_ima_wav", tmp_name]
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
            if proc.returncode != 0 or not Path(tmp_name).is_file():
                return {
                    "kind": "wav_to_adpcm",
                    "file": str(wav_path),
                    "modified": False,
                    "error": (proc.stderr or proc.stdout or f"ffmpeg rc={proc.returncode}").strip(),
                }
            os.replace(tmp_name, wav_path)
            out_mb = round(wav_path.stat().st_size / 1048576.0, 2)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    return {
        "kind": "wav_to_adpcm",
        "file": str(wav_path),
        "modified": True,
        "codec": "adpcm_ima_wav",
        "orig_mb": round(sz_mb, 2),
        "new_mb": out_mb,
        "backup": str(wav_path) + ".orig",
    }


def transcode_wav_to_ogg(
    wav_path: Path,
    *,
    min_wav_mb: float = 2.0,
    ogg_quality: int = 4,
    dry_run: bool = False,
) -> dict | None:
    """Convert large external WAV audio files to OGG Vorbis (keeping .wav.orig for --revert)."""
    sz_mb = wav_path.stat().st_size / 1048576.0
    if sz_mb < min_wav_mb:
        return None
    ffmpeg = shutil.which("ffmpeg")
    oggenc = shutil.which("oggenc")
    if not ffmpeg and not oggenc:
        return {
            "kind": "wav_to_ogg",
            "file": str(wav_path),
            "modified": False,
            "error": "Neither ffmpeg nor oggenc found in PATH",
        }
    ogg_path = wav_path.with_suffix(".ogg")
    if not dry_run:
        backup = Path(str(wav_path) + ".orig")
        if not backup.exists():
            shutil.copy2(wav_path, backup)
        if ffmpeg:
            cmd = [ffmpeg, "-y", "-v", "error", "-i", str(wav_path), "-c:a", "libvorbis", "-q:a", str(ogg_quality), str(ogg_path)]
        else:
            assert oggenc is not None
            cmd = [oggenc, "-Q", "-q", str(ogg_quality), "-o", str(ogg_path), str(wav_path)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
        if proc.returncode != 0 or not ogg_path.is_file():
            return {
                "kind": "wav_to_ogg",
                "file": str(wav_path),
                "modified": False,
                "error": (proc.stderr or proc.stdout or f"encoder rc={proc.returncode}").strip(),
            }
        wav_path.unlink(missing_ok=True)
        out_mb = round(ogg_path.stat().st_size / 1048576.0, 2)
    else:
        out_mb = None

    return {
        "kind": "wav_to_ogg",
        "file": str(wav_path),
        "output_file": str(ogg_path),
        "modified": True,
        "orig_mb": round(sz_mb, 2),
        "new_mb": out_mb,
        "backup": str(wav_path) + ".orig",
    }


def revert_optimizations(port_dir: str | Path, *, dry_run: bool = False) -> dict:
    """Restore every file recorded in optimize.manifest.json from its .orig backup."""
    root = Path(port_dir).expanduser().resolve()
    man_path = root / "optimize.manifest.json"
    if not man_path.is_file():
        return {"ok": False, "error": f"Manifest not found: {man_path}"}
    doc = _load_manifest(man_path)
    reverted: list[str] = []
    for act in reversed(doc.get("actions", [])):
        if act.get("reverted") or not act.get("modified"):
            continue
        f_p = Path(act["file"])
        bak = Path(act["backup"]) if act.get("backup") else Path(str(f_p) + ".orig")
        if not bak.is_file():
            return {"ok": False, "error": f"Backup missing during revert: {bak}"}
        if not dry_run:
            shutil.copy2(bak, f_p)
            if act.get("kind") == "wav_to_ogg" and act.get("output_file"):
                Path(act["output_file"]).unlink(missing_ok=True)
            act["reverted"] = True
            act["reverted_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        reverted.append(str(f_p))
    if not dry_run:
        _save_manifest(man_path, doc)
    return {"ok": True, "dry_run": dry_run, "manifest": str(man_path), "reverted_count": len(reverted), "reverted": reverted}


def optimize_port_assets(
    port_dir: str | Path,
    *,
    fix_love: bool = False,
    max_win_w: int = 1280,
    max_win_h: int = 720,
    downscale_tex: int = 0,
    wav_to_adpcm: bool = False,
    wav_to_ogg: bool = False,
    min_wav_mb: float = 2.0,
    ogg_quality: int = 4,
    dry_run: bool = False,
) -> dict:
    root = Path(port_dir).expanduser().resolve()
    if not root.is_dir():
        return {"ok": False, "error": f"Port directory not found: {root}"}
    man_path = root / "optimize.manifest.json"
    actions: list[dict] = []
    warnings: list[str] = []

    for dp, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in ("__pycache__", "licenses"))
        for fn in sorted(filenames):
            if fn.endswith(".orig"):
                continue
            full = Path(dp) / fn
            if full.is_symlink() or not full.is_file():
                continue
            low = fn.lower()
            if fix_love and low.endswith(".love"):
                res = optimize_love_file(full, max_w=max_win_w, max_h=max_win_h, dry_run=dry_run)
                if res.get("luajit_bytecode_warning_entries"):
                    warnings.append(
                        f"LOVE_LUAJIT_BYTECODE_RISK: {full.relative_to(root)} contains precompiled LuaJIT bytecode "
                        f"({res['luajit_bytecode_warning_entries'][:3]}) — replace with plain .lua source"
                    )
                if res.get("modified") or res.get("error"):
                    actions.append(res)
            elif downscale_tex > 0 and low.endswith((".png", ".jpg", ".jpeg")) and low not in ("screenshot.png", "screenshot.jpg", "cover.png", "cover.jpg"):
                res = downscale_texture_file(full, downscale_tex, dry_run=dry_run)
                if res:
                    actions.append(res)
            elif wav_to_adpcm and low.endswith(".wav"):
                res = transcode_wav_to_adpcm(full, min_wav_mb=min_wav_mb, dry_run=dry_run)
                if res:
                    actions.append(res)
            elif wav_to_ogg and low.endswith(".wav"):
                res = transcode_wav_to_ogg(full, min_wav_mb=min_wav_mb, ogg_quality=ogg_quality, dry_run=dry_run)
                if res:
                    actions.append(res)

    modified = [a for a in actions if a.get("modified")]
    errors = [a["error"] for a in actions if a.get("error")]
    if modified and not dry_run:
        doc = _load_manifest(man_path)
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        for a in modified:
            doc["actions"].append({**a, "applied_at": ts, "reverted": False})
        _save_manifest(man_path, doc)

    return {
        "ok": len(errors) == 0,
        "port_dir": str(root),
        "dry_run": dry_run,
        "modified_count": len(modified),
        "actions": actions,
        "warnings": warnings,
        "errors": errors,
        "manifest": str(man_path) if (modified and not dry_run) else None,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Transactional PortMaster asset optimizer (LÖVE conf.lua, PNG/JPG atlas downscale, WAV->OGG)")
    ap.add_argument("port_dir", help="Target unpacked port directory")
    ap.add_argument("--fix-love", action="store_true", help="Patch .love conf.lua desktop window dimensions & resizable=true")
    ap.add_argument("--max-win", default="1280x720", help="Maximum window dimensions for --fix-love (default: 1280x720)")
    ap.add_argument("--downscale-tex", type=int, default=0, help="Downscale external PNG/JPG exceeding N pixels (e.g. 4096 or 2048)")
    ap.add_argument("--wav-to-adpcm", action="store_true", help="Compress large PCM .wav in-place to 4-bit IMA ADPCM (.wav) keeping exact filename")
    ap.add_argument("--wav-to-ogg", action="store_true", help="Transcode large external .wav files to .ogg")
    ap.add_argument("--min-wav-mb", type=float, default=2.0, help="Minimum WAV size in MB for --wav-to-ogg (default: 2.0)")
    ap.add_argument("--ogg-quality", type=int, default=4, help="Ogg Vorbis quality level 0..10 (default: 4)")
    ap.add_argument("--dry-run", action="store_true", help="Preview optimizations without modifying files")
    ap.add_argument("--revert", action="store_true", help="Revert all recorded optimizations from optimize.manifest.json")
    args = ap.parse_args(argv)

    if args.revert:
        res = revert_optimizations(args.port_dir, dry_run=args.dry_run)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    mw, mh = 1280, 720
    if "x" in args.max_win.lower():
        parts = args.max_win.lower().split("x", 1)
        mw, mh = int(parts[0]), int(parts[1])

    res = optimize_port_assets(
        args.port_dir,
        fix_love=args.fix_love,
        max_win_w=mw,
        max_win_h=mh,
        downscale_tex=args.downscale_tex,
        wav_to_adpcm=args.wav_to_adpcm,
        wav_to_ogg=args.wav_to_ogg,
        min_wav_mb=args.min_wav_mb,
        ogg_quality=args.ogg_quality,
        dry_run=args.dry_run,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
