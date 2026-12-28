"""Audio RMS/underrun, HUD/Vulkan FPS, perceptual frame dHash, viewport/motion, and JPEG/strip helpers."""
import math
import os
import re
import struct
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
    mean_val = sum(samples) / count
    mean_sq = sum(s * s for s in samples) / count
    rms = math.sqrt(mean_sq) / 32768.0
    rms_dbfs = round(20.0 * math.log10(rms), 2) if rms > 1e-9 else -120.0
    clip_cnt = sum(1 for s in samples if abs(s) >= 32760)
    clip_ratio = round(clip_cnt / count, 4)
    dc_offset_norm = round(abs(mean_val) / 32768.0, 4)

    # Detect ALSA XRUN / audio dropouts: short near-zero gaps (2..25 ms) flanked by active audio (> -42 dBFS)
    ch = max(1, channels)
    ch0 = samples[0::ch]
    zcr = 0.0
    if len(ch0) > 1:
        zc = sum(1 for i in range(1, len(ch0)) if (ch0[i] >= 0) != (ch0[i - 1] >= 0))
        zcr = round(zc / (len(ch0) - 1), 4)
    has_audible = rms_dbfs > -58.0 and (nonzero / count) > 0.01
    static_noise_warn = bool(
        has_audible and (clip_ratio >= 0.15 or dc_offset_norm >= 0.25 or (rms_dbfs > -6.0 and zcr > 0.35))
    )
    ms_samples = max(ch, (max(8000, sample_rate) // 1000) * ch)
    ms_peaks: list[int] = []
    for i in range(0, count - ms_samples + 1, ms_samples):
        seg = samples[i : i + ms_samples]
        ms_peaks.append(max(abs(min(seg)), abs(max(seg))))

    dropout_events = 0
    dropout_total_ms = 0
    idx = 0
    n_ms = len(ms_peaks)
    while idx < n_ms:
        if ms_peaks[idx] <= 4:
            start = idx
            while idx < n_ms and ms_peaks[idx] <= 4:
                idx += 1
            gap_ms = idx - start
            if 2 <= gap_ms <= 25:
                pre_active = any(p >= 256 for p in ms_peaks[max(0, start - 5) : start])
                post_active = any(p >= 256 for p in ms_peaks[idx : min(n_ms, idx + 5)])
                if pre_active and post_active:
                    dropout_events += 1
                    dropout_total_ms += gap_ms
        else:
            idx += 1

    return {
        "wav_exists": True,
        "sample_rate": sample_rate,
        "channels": channels,
        "recorded_sec": round(pcm_total / max(1, byte_rate), 2),
        "tail_rms_dbfs": rms_dbfs,
        "tail_peak_norm": round(peak / 32768.0, 4),
        "nonzero_sample_ratio": round(nonzero / count, 4),
        "has_audible_signal": has_audible,
        "clip_ratio": clip_ratio,
        "dc_offset_norm": dc_offset_norm,
        "zero_crossing_rate": zcr,
        "audio_static_noise_warning": static_noise_warn,
        "dropout_events": dropout_events,
        "dropout_total_ms": dropout_total_ms,
        "audio_underrun_warning": dropout_events >= 2,
    }


def _parse_hud_series(raw_text: str, min_val: float, max_val: float, tail_n: int = 0) -> list[float]:
    vals: list[float] = []
    for line in raw_text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = re.search(r"[-+]?\d+(?:\.\d+)?", s)
        if not m:
            continue
        try:
            v = float(m.group(0))
        except ValueError:
            continue
        if min_val <= v <= max_val:
            vals.append(v)
    if tail_n > 0 and len(vals) > tail_n:
        vals = vals[-tail_n:]
    return vals


def parse_gallium_hud_fps(
    raw_text: str,
    tail_n: int = 0,
    raw_draw_calls: str = "",
    raw_frametime_ms: str = "",
) -> dict | None:
    """Parse numeric FPS (plus optional frametime_ms / draw-calls) from Mesa GALLIUM_HUD_DUMP_DIR."""
    vals = _parse_hud_series(raw_text, 0.1, 1000.0, tail_n)
    if not vals:
        return None
    svals = sorted(vals)
    p1_idx = max(0, min(len(svals) - 1, int(len(svals) * 0.01)))
    out = {
        "samples": len(vals),
        "avg": round(sum(vals) / len(vals), 1),
        "min": round(svals[0], 1),
        "p1_low": round(svals[p1_idx], 1),
        "max": round(svals[-1], 1),
        "last": round(vals[-1], 1),
    }
    if raw_frametime_ms:
        ft_vals = _parse_hud_series(raw_frametime_ms, 0.1, 5000.0, tail_n)
        if ft_vals:
            sft = sorted(ft_vals)
            p99_idx = max(0, min(len(sft) - 1, int(len(sft) * 0.99)))
            out["frametime_avg_ms"] = round(sum(ft_vals) / len(ft_vals), 2)
            out["frametime_p99_ms"] = round(sft[p99_idx], 2)
    if raw_draw_calls:
        dvals = _parse_hud_series(raw_draw_calls, 1.0, 1000000.0, tail_n)
        if dvals:
            out["draw_calls_avg"] = round(sum(dvals) / len(dvals), 1)
            out["draw_calls_max"] = round(max(dvals), 1)
    return out


def parse_vk_overlay_csv(raw_csv: str, tail_n: int = 0) -> dict | None:
    """Parse Mesa VK_LAYER_MESA_overlay CSV dump into the standard fps_hud schema."""
    lines = [ln.strip() for ln in (raw_csv or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if not lines:
        return None
    header = [h.strip().lower() for h in lines[0].split(",")]
    fps_idx = next((i for i, h in enumerate(header) if h in ("fps", "avg_fps")), None)
    ft_idx = next((i for i, h in enumerate(header) if h in ("frame_timing", "frametime", "frametime_ms", "frame_time")), None)
    draw_idx = next((i for i, h in enumerate(header) if h in ("draw", "draws", "draw_calls")), None)
    start_row = 1 if (fps_idx is not None or ft_idx is not None or draw_idx is not None) else 0
    if start_row == 0:
        fps_idx = 0

    fps_vals: list[float] = []
    ft_vals: list[float] = []
    draw_vals: list[float] = []
    for ln in lines[start_row:]:
        cols = [c.strip() for c in ln.split(",")]
        if fps_idx is not None and fps_idx < len(cols):
            try:
                v = float(cols[fps_idx])
                if 0.1 <= v <= 1000.0:
                    fps_vals.append(v)
            except ValueError:
                pass
        if ft_idx is not None and ft_idx < len(cols):
            try:
                v = float(cols[ft_idx])
                if v > 5000.0:
                    v /= 1000.0  # Mesa overlay may emit microseconds
                if 0.1 <= v <= 5000.0:
                    ft_vals.append(v)
            except ValueError:
                pass
        if draw_idx is not None and draw_idx < len(cols):
            try:
                v = float(cols[draw_idx])
                if 1.0 <= v <= 1000000.0:
                    draw_vals.append(v)
            except ValueError:
                pass

    if not fps_vals and ft_vals:
        fps_vals = [1000.0 / ft for ft in ft_vals if ft > 0.1]
    if not fps_vals:
        return None
    if tail_n > 0:
        fps_vals = fps_vals[-tail_n:]
        ft_vals = ft_vals[-tail_n:]
        draw_vals = draw_vals[-tail_n:]

    svals = sorted(fps_vals)
    p1_idx = max(0, min(len(svals) - 1, int(len(svals) * 0.01)))
    out: dict = {
        "source": "vk_mesa_overlay",
        "samples": len(fps_vals),
        "avg": round(sum(fps_vals) / len(fps_vals), 1),
        "min": round(svals[0], 1),
        "p1_low": round(svals[p1_idx], 1),
        "max": round(svals[-1], 1),
        "last": round(fps_vals[-1], 1),
    }
    if ft_vals:
        sft = sorted(ft_vals)
        p99_idx = max(0, min(len(sft) - 1, int(len(sft) * 0.99)))
        out["frametime_avg_ms"] = round(sum(ft_vals) / len(ft_vals), 2)
        out["frametime_p99_ms"] = round(sft[p99_idx], 2)
    if draw_vals:
        out["draw_calls_avg"] = round(sum(draw_vals) / len(draw_vals), 1)
        out["draw_calls_max"] = round(max(draw_vals), 1)
    return out


def fps_from_glstats_vk(gl_stats: dict | None) -> dict | None:
    """Derive standard fps_hud telemetry from pm-glstats.so Vulkan vkQueuePresentKHR timings."""
    if not isinstance(gl_stats, dict) or not gl_stats.get("vk_active"):
        return None
    samples = int(gl_stats.get("vk_fps_samples") or 0)
    avg = float(gl_stats.get("vk_fps_avg") or 0.0)
    if samples <= 0 or avg <= 0.0:
        return None
    out: dict = {
        "source": "pm_glstats_vk",
        "samples": samples,
        "avg": round(avg, 1),
        "min": round(float(gl_stats.get("vk_fps_min") or avg), 1),
        "p1_low": round(float(gl_stats.get("vk_fps_p1_low") or avg), 1),
        "max": round(float(gl_stats.get("vk_fps_max") or avg), 1),
        "last": round(float(gl_stats.get("vk_fps_last") or avg), 1),
    }
    if float(gl_stats.get("vk_frametime_avg_ms") or 0.0) > 0.0:
        out["frametime_avg_ms"] = round(float(gl_stats["vk_frametime_avg_ms"]), 2)
    if float(gl_stats.get("vk_frametime_p99_ms") or 0.0) > 0.0:
        out["frametime_p99_ms"] = round(float(gl_stats["vk_frametime_p99_ms"]), 2)
    if float(gl_stats.get("draw_calls_avg") or 0.0) > 0.0:
        out["draw_calls_avg"] = round(float(gl_stats["draw_calls_avg"]), 1)
        out["draw_calls_max"] = round(float(gl_stats.get("draw_calls_max") or gl_stats["draw_calls_avg"]), 1)
    return out


def compute_frame_dhash(img_path: str) -> str | None:
    """Compute a resolution-independent 64-bit perceptual dHash (16 hex chars) in ~1.5ms."""
    if not img_path or not os.path.exists(img_path) or os.path.getsize(img_path) == 0:
        return None
    try:
        im = Image.open(img_path).convert("L").resize((9, 8), Image.Resampling.BILINEAR)
        px = im.tobytes()
        if not px or (max(px) - min(px)) < 8:
            return None
        bits = 0
        for y in range(8):
            row = y * 9
            for x in range(8):
                bits = (bits << 1) | (1 if px[row + x] > px[row + x + 1] else 0)
        return f"{bits:016x}"
    except Exception:
        return None


def dhash_hamming(h1: str | None, h2: str | None) -> int:
    """Bitwise Hamming distance between two 16-hex-char 64-bit dHashes."""
    if not h1 or not h2 or len(h1) != 16 or len(h2) != 16:
        return 64
    try:
        return (int(h1, 16) ^ int(h2, 16)).bit_count()
    except ValueError:
        return 64


# Crash/box64/TCG plugin resolvers live in host/analyzer/crash_tcg.py (re-exported above).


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

    # Detect Unity Hidden/InternalErrorShader pure #FF00FF magenta fallback surfaces
    probe_rgb = im1 if w <= 640 else im1.resize((640, max(1, int(h * 640 / w))), Image.Resampling.NEAREST)
    raw_rgb = probe_rgb.tobytes()
    n_probe = max(1, len(raw_rgb) // 3)
    mag_cnt = sum(1 for i in range(0, len(raw_rgb), 3) if raw_rgb[i] >= 248 and raw_rgb[i + 1] <= 6 and raw_rgb[i + 2] >= 248)
    mag_ratio = round(mag_cnt / n_probe, 4)
    mag_risk = mag_ratio >= 0.005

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
        "magenta_pixel_ratio": mag_ratio,
        "magenta_shader_fallback_risk": mag_risk,
        "frame_motion_pct_300ms": motion_pct,
    }


# Shader extraction & malioc/glslang validation live in host/analyzer/shaders.py (re-exported above).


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


