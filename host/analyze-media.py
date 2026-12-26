#!/usr/bin/env python3
"""Live WAV PCM signal analyzer, multi-resolution viewport/motion analyzer, GLES shader validator & sync QMP helper."""
import json
import math
import os
import re
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw


def analyze_wav_live(path: str, tail_sec: float = 3.0) -> dict:
    if not os.path.exists(path) or os.path.getsize(path) <= 44:
        return {"wav_exists": False, "pcm_bytes": 0, "has_audible_signal": False}

    size = os.path.getsize(path)
    with open(path, "rb") as f:
        hdr = f.read(44)
        channels, sample_rate, byte_rate, block_align, bits = struct.unpack("<HIIHH", hdr[22:36])
        if byte_rate == 0 or block_align == 0:
            channels, sample_rate, bits = 2, 44100, 16
            block_align = channels * (bits // 8)
            byte_rate = sample_rate * block_align
        pcm_total = size - 44
        window = min(pcm_total, max(block_align, int(byte_rate * tail_sec)))
        window -= window % 2
        f.seek(size - window)
        raw = f.read(window)

    count = len(raw) // 2
    if count == 0:
        return {"wav_exists": True, "pcm_bytes": pcm_total, "has_audible_signal": False}

    samples = struct.unpack(f"<{count}h", raw)
    peak = max(abs(s) for s in samples)
    nonzero = sum(1 for s in samples if abs(s) > 4)
    mean_sq = sum(s * s for s in samples) / count
    rms = math.sqrt(mean_sq) / 32768.0
    rms_dbfs = round(20.0 * math.log10(rms), 2) if rms > 1e-9 else -120.0

    return {
        "wav_exists": True,
        "sample_rate": sample_rate,
        "channels": channels,
        "recorded_sec": round(pcm_total / max(1, byte_rate), 2),
        "tail_rms_dbfs": rms_dbfs,
        "tail_peak_norm": round(peak / 32768.0, 4),
        "nonzero_sample_ratio": round(nonzero / count, 4),
        "has_audible_signal": rms_dbfs > -58.0 and (nonzero / count) > 0.01,
    }


def analyze_frames(
    img_a_path: str,
    img_b_path: str | None = None,
    expected_w: int = 640,
    expected_h: int = 480,
) -> dict:
    im1 = Image.open(img_a_path).convert("RGB")
    w, h = im1.size
    gray = im1.convert("L")
    hist = gray.histogram()
    total_px = w * h

    mean_luma = sum(i * hist[i] for i in range(256)) / total_px
    variance = sum(((i - mean_luma) ** 2) * hist[i] for i in range(256)) / total_px
    std_luma = math.sqrt(variance)
    dark_ratio = sum(hist[:12]) / total_px

    mask = gray.point(lambda p: 255 if p > 10 else 0)
    bbox = mask.getbbox()

    viewport_issue = None
    if bbox is None or std_luma < 1.5:
        viewport_issue = "blank_or_solid_screen"
    else:
        bw, bh = bbox[2] - bbox[0], bbox[3] - bbox[1]
        if bbox[2] <= int(w * 0.54) and bbox[3] <= int(h * 0.54):
            viewport_issue = "unscaled_top_left_quadrant"
        elif bw < w * 0.55 or bh < h * 0.55:
            viewport_issue = "excessive_cropping_or_tiny_viewport"

    motion_pct = None
    if img_b_path and os.path.exists(img_b_path):
        im2 = Image.open(img_b_path).convert("RGB")
        diff = ImageChops.difference(im1, im2).convert("L")
        changed = sum(diff.histogram()[6:])
        motion_pct = round((changed / total_px) * 100.0, 3)

    return {
        "resolution": f"{w}x{h}",
        "expected_resolution": f"{expected_w}x{expected_h}",
        "resolution_ok": (w == expected_w and h == expected_h),
        "mean_luma": round(mean_luma, 2),
        "luma_stddev": round(std_luma, 2),
        "dark_pixel_ratio": round(dark_ratio, 4),
        "active_bbox": list(bbox) if bbox else None,
        "viewport_warning": viewport_issue,
        "frame_motion_pct_300ms": motion_pct,
    }


def _extract_shader_stages(shader_dir: Path, tmp_dir: Path) -> list[tuple[str, Path]]:
    stages: list[tuple[str, Path]] = []
    if not shader_dir.is_dir():
        return stages
    for p in sorted(shader_dir.iterdir()):
        if not p.is_file():
            continue
        if p.suffix in (".vert", ".frag"):
            stages.append((p.name, p))
        elif p.suffix == ".shader_test":
            text = p.read_text(errors="replace")
            for header, ext in (("[vertex shader]", ".vert"), ("[fragment shader]", ".frag")):
                idx = text.find(header)
                if idx == -1:
                    continue
                body = text[idx + len(header):]
                next_sec = re.search(r"^\[[^\]]+\]", body, re.MULTILINE)
                if next_sec:
                    body = body[: next_sec.start()]
                body = body.strip()
                if not body:
                    continue
                out_path = tmp_dir / f"{p.stem}{ext}"
                out_path.write_text(body + "\n")
                stages.append((f"{p.name}:{ext[1:]}", out_path))
    return stages


def analyze_shaders(shader_dir_str: str, mali_core: str = "Mali-G31") -> dict:
    shader_dir = Path(shader_dir_str)
    malioc = shutil.which("malioc")
    glslang = shutil.which("glslangValidator")
    validator = "malioc" if malioc else ("glslangValidator" if glslang else "none")
    if validator == "none":
        return {"validator": "none", "target_core": mali_core, "shaders_checked": 0, "shader_errors": 0, "diagnostics": ""}

    errors = 0
    checked = 0
    diag_lines: list[str] = []
    with tempfile.TemporaryDirectory(prefix="pm-shdr-") as tmp:
        stages = _extract_shader_stages(shader_dir, Path(tmp))
        for label, spath in stages:
            checked += 1
            cmd = [malioc, "--core", mali_core, str(spath)] if malioc else [glslang, str(spath)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                errors += 1
                msg = (res.stdout + "\n" + res.stderr).strip().splitlines()[:6]
                diag_lines.append(f"[{label}] " + " | ".join(msg))

    return {
        "validator": validator,
        "target_core": mali_core,
        "shaders_checked": checked,
        "shader_errors": errors,
        "diagnostics": "\n".join(diag_lines[:20]),
    }


def _qmp_exec(qmp_sock: str, commands: list[dict], timeout: float = 10.0) -> list[dict]:
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    s.connect(qmp_sock)
    f = s.makefile("rwb", buffering=0)

    def read_until_reply():
        while True:
            line = f.readline()
            if not line:
                raise RuntimeError("QMP socket closed unexpectedly")
            msg = json.loads(line.decode("utf-8", errors="replace"))
            if "QMP" in msg or "return" in msg or "error" in msg:
                return msg

    try:
        read_until_reply()
        f.write(b'{"execute":"qmp_capabilities"}\n')
        r0 = read_until_reply()
        if "error" in r0:
            raise RuntimeError(f"QMP capabilities error: {r0}")
        replies = []
        for cmd in commands:
            f.write(json.dumps(cmd).encode("utf-8") + b"\n")
            rep = read_until_reply()
            if "error" in rep:
                raise RuntimeError(f"QMP {cmd.get('execute')} error: {rep}")
            replies.append(rep)
        return replies
    finally:
        f.close()
        s.close()


def qmp_screendump(qmp_sock: str, out_png: str, timeout: float = 8.0) -> dict:
    _qmp_exec(qmp_sock, [{
        "execute": "screendump",
        "arguments": {"filename": out_png, "format": "png"},
    }], timeout=timeout)
    return {"ok": True, "path": out_png, "bytes": os.path.getsize(out_png) if os.path.exists(out_png) else 0}


def qmp_hotplug_scsi(qmp_sock: str, qcow2_path: str, throttle_group: str = "sdcard_io") -> dict:
    """Hot-plug a CoW qcow2 exFAT port disk into a pre-warmed VM's virtio-scsi-pci bus in <100ms."""
    cmds = [
        {
            "execute": "blockdev-add",
            "arguments": {
                "driver": "qcow2",
                "node-name": "gamedisk_raw",
                "cache": {"direct": False, "no-flush": True},
                "file": {
                    "driver": "file",
                    "filename": qcow2_path,
                    "cache": {"direct": False, "no-flush": True},
                },
            },
        },
        {
            "execute": "blockdev-add",
            "arguments": {
                "driver": "throttle",
                "node-name": "gamedisk",
                "throttle-group": throttle_group,
                "file": "gamedisk_raw",
            },
        },
        {
            "execute": "device_add",
            "arguments": {
                "driver": "scsi-hd",
                "bus": "scsi0.0",
                "drive": "gamedisk",
                "id": "gamedev0",
            },
        },
    ]
    _qmp_exec(qmp_sock, cmds, timeout=10.0)
    return {"ok": True, "qcow2": qcow2_path}


def encode_frame(in_png: str, out_path: str, max_width: int = 960, quality: int = 82) -> dict:
    """Create a compact JPEG preview (e.g. 960x540 ~55KB instead of 2MB 1080p PNG) for fast agent loops."""
    im = Image.open(in_png).convert("RGB")
    w, h = im.size
    if max_width > 0 and w > max_width:
        new_h = max(1, int(round(h * (max_width / w))))
        im = im.resize((max_width, new_h), Image.Resampling.LANCZOS)
    im.save(out_path, "JPEG", quality=quality, optimize=True)
    return {"ok": True, "width": im.size[0], "height": im.size[1], "bytes": os.path.getsize(out_path)}


def make_strip(out_path: str, img_paths: list[str], tile_width: int = 480, quality: int = 82) -> dict:
    """Stitch up to 4 captured frames into a labeled 2x2 storyboard JPEG contact sheet (~65KB)."""
    valid = [p for p in img_paths if os.path.exists(p) and os.path.getsize(p) > 0][:4]
    if not valid:
        return {"ok": False, "tiles": 0}
    if len(valid) == 1:
        res = encode_frame(valid[0], out_path, max_width=tile_width * 2, quality=quality)
        res["tiles"] = 1
        return res

    tiles = []
    for p in valid:
        im = Image.open(p).convert("RGB")
        w, h = im.size
        th = max(1, int(round(h * (tile_width / w))))
        tiles.append(im.resize((tile_width, th), Image.Resampling.LANCZOS))

    tw, th = tiles[0].size
    cols = 2
    rows = 1 if len(tiles) <= 2 else 2
    sheet = Image.new("RGB", (tw * cols, th * rows), (12, 12, 16))
    draw = ImageDraw.Draw(sheet)
    for idx, tile in enumerate(tiles):
        cx = (idx % cols) * tw
        cy = (idx // cols) * th
        sheet.paste(tile, (cx, cy))
        draw.rectangle([cx + 4, cy + 4, cx + 38, cy + 22], fill=(0, 0, 0))
        draw.text((cx + 9, cy + 7), f"#{idx + 1}", fill=(255, 240, 120))
    sheet.save(out_path, "JPEG", quality=quality, optimize=True)
    return {"ok": True, "tiles": len(tiles), "width": sheet.size[0], "height": sheet.size[1], "bytes": os.path.getsize(out_path)}


if __name__ == "__main__":
    mode = sys.argv[1]
    if mode == "audio":
        sec = float(sys.argv[3]) if len(sys.argv) > 3 else 3.0
        print(json.dumps(analyze_wav_live(sys.argv[2], sec)))
    elif mode == "video":
        b = sys.argv[3] if len(sys.argv) > 3 and sys.argv[3] != "-" else None
        ew = int(sys.argv[4]) if len(sys.argv) > 4 else 640
        eh = int(sys.argv[5]) if len(sys.argv) > 5 else 480
        print(json.dumps(analyze_frames(sys.argv[2], b, ew, eh)))
    elif mode == "shaders":
        core = sys.argv[3] if len(sys.argv) > 3 else "Mali-G31"
        print(json.dumps(analyze_shaders(sys.argv[2], core)))
    elif mode == "qmp_shot":
        print(json.dumps(qmp_screendump(sys.argv[2], sys.argv[3])))
    elif mode == "qmp_hotplug_scsi":
        tg = sys.argv[4] if len(sys.argv) > 4 else "sdcard_io"
        print(json.dumps(qmp_hotplug_scsi(sys.argv[2], sys.argv[3], tg)))
    elif mode == "encode_frame":
        mw = int(sys.argv[4]) if len(sys.argv) > 4 else 960
        q = int(sys.argv[5]) if len(sys.argv) > 5 else 82
        print(json.dumps(encode_frame(sys.argv[2], sys.argv[3], mw, q)))
    elif mode == "make_strip":
        print(json.dumps(make_strip(sys.argv[2], sys.argv[3:])))
