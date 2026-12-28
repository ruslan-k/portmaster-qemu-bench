#!/usr/bin/env python3
"""Live WAV PCM signal analyzer, multi-resolution viewport/motion analyzer, GLES shader validator & sync QMP helper."""
import base64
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
import time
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


MALI_DRAW_CALL_BUDGET = {
    "Mali-G31": 500.0,
    "Mali-G57": 700.0,
    "Mali-G52": 900.0,
}

MALI_FBO_SWITCH_BUDGET = 12.0
MALI_MAX_TEX_DIM = {
    "Mali-400": 4096,
    "Mali-450": 4096,
    "Mali-G31": 8192,
    "Mali-G52": 8192,
    "Mali-G57": 8192,
}
_COMPOSITOR_COMMS = {"sway", "weston", "cage", "wayfire", "labwc"}


def parse_glstats(
    raw_jsonl: str,
    mem_avail_mb: float | None = None,
    uma_vram_tax_mb: float = 0.0,
    device_ram_mb: float = 0.0,
    prefer_recent: bool = True,
    mali_core: str = "",
) -> dict | None:
    """Parse per-PID JSON records from guest pm-glstats.so and evaluate Mali/UMA/ext4/Vulkan risks."""
    entries: list[dict] = []
    for line in (raw_jsonl or "").splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict) and (
                int(obj.get("frames") or 0) > 0
                or int(obj.get("desktop_gl_rejected") or 0) > 0
                or bool(obj.get("desktop_gl_context"))
                or int(obj.get("exfat_symlinks") or 0) > 0
                or int(obj.get("exfat_bad_names") or 0) > 0
            ):
                entries.append(obj)
        except Exception:
            continue
    if not entries:
        return None

    non_comp = [e for e in entries if str(e.get("comm", "")).lower() not in _COMPOSITOR_COMMS]
    pool = non_comp if non_comp else entries
    primary = max(
        pool,
        key=lambda e: (
            int(e.get("draw_calls_total") or 0),
            float(e.get("uma_vram_peak_mb") or 0.0),
            int(e.get("frames") or 0),
            int(e.get("desktop_gl_rejected") or 0),
        ),
    )

    frames = int(primary.get("frames") or 0)
    dc_avg = float(primary.get("recent_draw_calls_avg" if prefer_recent else "draw_calls_avg") or primary.get("draw_calls_avg") or 0.0)
    dc_max = float(primary.get("recent_draw_calls_max" if prefer_recent else "draw_calls_max") or primary.get("draw_calls_max") or 0.0)
    fbo_avg = float(primary.get("recent_fbo_switches_avg" if prefer_recent else "fbo_switches_avg") or primary.get("fbo_switches_avg") or 0.0)
    fbo_max = float(primary.get("recent_fbo_switches_max" if prefer_recent else "fbo_switches_max") or primary.get("fbo_switches_max") or 0.0)
    stalls_avg = float(primary.get("recent_pipeline_stalls_avg" if prefer_recent else "pipeline_stalls_avg") or primary.get("pipeline_stalls_avg") or 0.0)
    stalls_max = float(primary.get("recent_pipeline_stalls_max" if prefer_recent else "pipeline_stalls_max") or primary.get("pipeline_stalls_max") or 0.0)
    vram_cur = round(float(primary.get("uma_vram_mb") or 0.0), 1)
    vram_peak = round(float(primary.get("uma_vram_peak_mb") or vram_cur), 1)

    max_tex_dim = int(primary.get("max_tex_dim") or 0)
    d_s3tc = int(primary.get("desktop_tex_s3tc") or 0)
    d_bptc = int(primary.get("desktop_tex_bptc") or 0)
    d_rgtc = int(primary.get("desktop_tex_rgtc") or 0)
    desktop_fmts = {k: v for k, v in (("s3tc", d_s3tc), ("bptc", d_bptc), ("rgtc", d_rgtc)) if v > 0}
    desktop_gl_ctx = bool(primary.get("desktop_gl_context"))
    desktop_gl_api_calls = int(primary.get("desktop_gl_api_calls") or 0)
    desktop_gl_rejected = int(primary.get("desktop_gl_rejected") or 0)
    gl_version = str(primary.get("gl_version") or "")
    late_sh = int(primary.get("late_shader_compiles") or 0)
    late_pr = int(primary.get("late_program_links") or 0)
    vk_pso_tot = int(primary.get("vk_pipelines_total") or 0)
    vk_pso_late = int(primary.get("vk_late_pipelines") or 0)
    exfat_sym = int(primary.get("exfat_symlinks") or 0)
    exfat_bad = int(primary.get("exfat_bad_names") or 0)
    exfat_sample = str(primary.get("exfat_sample") or "")
    # Merge critical risk flags across all non-compositor child PIDs (e.g. splash -> crashed main binary)
    case_mm_seen: set[tuple[str, str]] = set()
    case_mm: list[dict] = []
    any_child_dgl_abort = False
    for entry in pool:
        if entry is not primary:
            if bool(entry.get("desktop_gl_context")):
                desktop_gl_ctx = True
            if int(entry.get("desktop_gl_rejected") or 0) > 0 and int(entry.get("frames") or 0) == 0:
                any_child_dgl_abort = True
                desktop_gl_rejected += int(entry.get("desktop_gl_rejected") or 0)
            exfat_sym += int(entry.get("exfat_symlinks") or 0)
            exfat_bad += int(entry.get("exfat_bad_names") or 0)
            if not exfat_sample and entry.get("exfat_sample"):
                exfat_sample = str(entry.get("exfat_sample"))
        for mm in entry.get("enoent_case_mismatches") or []:
            if not isinstance(mm, dict):
                continue
            k_mm = (str(mm.get("requested") or ""), str(mm.get("actual") or ""))
            if k_mm not in case_mm_seen and len(case_mm) < 16:
                case_mm_seen.add(k_mm)
                case_mm.append(mm)
    enoent_spam = primary.get("enoent_spam") or []

    surf_w = int(primary.get("surface_w") or 0)
    surf_h = int(primary.get("surface_h") or 0)
    fbo0_vp_raw = primary.get("fbo0_vp")
    fbo0_vp = [int(x) for x in fbo0_vp_raw[:4]] if (isinstance(fbo0_vp_raw, list) and len(fbo0_vp_raw) == 4) else [0, 0, 0, 0]
    vp_x, vp_y, vp_w, vp_h = fbo0_vp

    is_mali = bool(mali_core and mali_core.lower().startswith("mali"))
    tex_limit = MALI_MAX_TEX_DIM.get(mali_core, 8192 if is_mali else 0)
    desktop_tex_risk = bool(desktop_fmts) and (is_mali or not mali_core)
    desktop_gl_risk = bool(desktop_gl_ctx or any_child_dgl_abort or (desktop_gl_rejected > 0 and frames == 0))
    tex_size_risk = bool(tex_limit > 0 and max_tex_dim > tex_limit)
    stall_risk = (stalls_avg >= 0.5) or (stalls_max >= 2.0)
    late_shader_risk = (late_sh >= 5) or (late_pr >= 5) or (vk_pso_late >= 5)
    exfat_compat_risk = (exfat_sym > 0) or (exfat_bad > 0)

    vp_clip_risk = False
    vp_unscaled_risk = False
    if surf_w > 0 and surf_h > 0 and vp_w > 0 and vp_h > 0:
        vp_clip_risk = bool(
            vp_w > surf_w + 2
            or vp_h > surf_h + 2
            or (vp_x + vp_w) > surf_w + 2
            or (vp_y + vp_h) > surf_h + 2
            or vp_x < -2
            or vp_y < -2
        )
        if not vp_clip_risk:
            vp_unscaled_risk = bool(vp_w < surf_w * 0.85 and vp_h < surf_h * 0.85)

    warnings: list[str] = []
    if desktop_gl_risk:
        if desktop_gl_rejected > 0 and frames == 0:
            warnings.append(
                f"DESKTOP_GL_CONTEXT_RISK: eglBindAPI(EGL_OPENGL_API) rejected {desktop_gl_rejected}x under PM_MALI_STRICT=1 "
                f"(port aborted before frame 1; set SDL_VIDEO_GL_DRIVER / LIBGL_ES=2 or gl4es)"
            )
        else:
            warnings.append(
                f"DESKTOP_GL_CONTEXT_RISK: active context is Desktop OpenGL ('{gl_version or 'non-GLES'}', "
                f"eglBindAPI(EGL_OPENGL_API)={desktop_gl_api_calls}); libmali handhelds only support OpenGL ES"
            )
    if desktop_tex_risk:
        fmt_desc = ", ".join(f"{k.upper()}={v}" for k, v in desktop_fmts.items())
        warnings.append(
            f"MALI_DESKTOP_TEX_RISK: uploaded desktop-compressed textures ({fmt_desc}); "
            f"real {mali_core or 'Mali'} GLES lacks hardware BC/S3TC/BPTC (expect GL_INVALID_ENUM or black sprites)"
        )
    if tex_size_risk:
        warnings.append(
            f"MALI_TEX_SIZE_RISK: max texture dimension {max_tex_dim}px exceeds {mali_core} GL_MAX_TEXTURE_SIZE ({tex_limit}px)"
        )
    if vp_clip_risk:
        warnings.append(
            f"VIEWPORT_CLIP_RISK: FBO 0 glViewport({vp_x},{vp_y},{vp_w}x{vp_h}) exceeds EGL surface {surf_w}x{surf_h} (UI/scene clipped off-screen)"
        )
    if vp_unscaled_risk:
        warnings.append(
            f"VIEWPORT_UNSCALED_RISK: FBO 0 glViewport({vp_x},{vp_y},{vp_w}x{vp_h}) covers only "
            f"{round(100.0 * vp_w / surf_w)}%x{round(100.0 * vp_h / surf_h)}% of EGL surface {surf_w}x{surf_h}"
        )
    if stall_risk:
        warnings.append(
            f"MALI_PIPELINE_STALL_RISK: {stalls_avg:.2f} stalls/frame (max {stalls_max:.0f}; "
            f"glReadPixels={int(primary.get('readpixels_total') or 0)}, glFinish={int(primary.get('glfinish_total') or 0)})"
        )
    if late_shader_risk:
        if vk_pso_late >= 5 and late_sh < 5 and late_pr < 5:
            warnings.append(
                f"LATE_SHADER_STUTTER_RISK: {vk_pso_late} Vulkan PSOs compiled during active gameplay (frame >= 120)"
            )
        elif vk_pso_late >= 5:
            warnings.append(
                f"LATE_SHADER_STUTTER_RISK: {late_sh} shaders / {late_pr} programs / {vk_pso_late} Vulkan PSOs compiled during active gameplay (frame >= 120)"
            )
        else:
            warnings.append(
                f"LATE_SHADER_STUTTER_RISK: {late_sh} shaders / {late_pr} programs compiled during active gameplay (frame >= 120)"
            )
    if exfat_compat_risk:
        sample_note = f" (e.g. '{exfat_sample}')" if exfat_sample else ""
        warnings.append(
            f"EXFAT_COMPAT_RISK: runtime attempted {exfat_sym} symlink(s) and {exfat_bad} exFAT-illegal write path(s) inside ports dir{sample_note}"
        )
    if case_mm:
        warnings.append(
            f"CASE_MISMATCH_ENOENT: {len(case_mm)} asset path(s) failed ENOENT on ext4 but exist under different case "
            f"(e.g. {case_mm[0].get('requested')} -> {case_mm[0].get('actual')})"
        )
    if enoent_spam:
        warnings.append(
            f"ENOENT_POLL_SPAM: {len(enoent_spam)} missing port path(s) polled >=20x "
            f"(top: {enoent_spam[0].get('path')} x{enoent_spam[0].get('count')})"
        )

    out: dict = {
        "process": str(primary.get("comm") or "unknown"),
        "pid": int(primary.get("pid") or 0),
        "frames": frames,
        "draw_calls_avg": round(dc_avg, 1),
        "draw_calls_max": round(dc_max, 1),
        "fbo_switches_avg": round(fbo_avg, 1),
        "fbo_switches_max": round(fbo_max, 1),
        "pipeline_stalls_avg": round(stalls_avg, 2),
        "pipeline_stalls_max": round(stalls_max, 1),
        "readpixels_total": int(primary.get("readpixels_total") or 0),
        "glfinish_total": int(primary.get("glfinish_total") or 0),
        "max_tex_dim": max_tex_dim,
        "desktop_tex_formats": desktop_fmts,
        "desktop_gl_context": desktop_gl_ctx,
        "desktop_gl_api_calls": desktop_gl_api_calls,
        "desktop_gl_rejected": desktop_gl_rejected,
        "shaders_compiled_total": int(primary.get("shaders_compiled_total") or 0),
        "programs_linked_total": int(primary.get("programs_linked_total") or 0),
        "late_shader_compiles": late_sh,
        "late_program_links": late_pr,
        "mali_strict": bool(primary.get("mali_strict")),
        "mali_masked_exts": int(primary.get("mali_masked_exts") or 0),
        "mali_masked_comp_fmts": int(primary.get("mali_masked_comp_fmts") or 0),
        "mali_vk_bc_masked": int(primary.get("mali_vk_bc_masked") or 0),
        "estimated_uma_vram_mb": vram_cur,
        "estimated_uma_vram_peak_mb": vram_peak,
        "tex_mb": round(float(primary.get("tex_mb") or 0.0), 1),
        "buf_mb": round(float(primary.get("buf_mb") or 0.0), 1),
        "rb_mb": round(float(primary.get("rb_mb") or 0.0), 1),
        "uma_oom_risk": False,
        "desktop_gl_context_risk": desktop_gl_risk,
        "desktop_tex_compression_risk": desktop_tex_risk,
        "tex_size_limit_risk": tex_size_risk,
        "viewport_clip_risk": vp_clip_risk,
        "viewport_unscaled_risk": vp_unscaled_risk,
        "pipeline_stall_risk": stall_risk,
        "late_shader_stutter_risk": late_shader_risk,
        "exfat_symlinks": exfat_sym,
        "exfat_bad_names": exfat_bad,
        "exfat_compat_risk": exfat_compat_risk,
        "enoent_ports_total": int(primary.get("enoent_ports_total") or 0),
        "enoent_case_mismatches": case_mm,
        "enoent_spam": enoent_spam,
    }
    if exfat_sample:
        out["exfat_sample"] = exfat_sample
    fr_events = [e for e in (primary.get("flight_recorder") or []) if isinstance(e, dict)]
    for entry in pool:
        if entry is not primary:
            for ev in entry.get("flight_recorder") or []:
                if isinstance(ev, dict) and len(fr_events) < 32:
                    fr_events.append(ev)
    if fr_events:
        out["flight_recorder"] = fr_events[-16:]
    if gl_version:
        out["gl_version"] = gl_version
    if surf_w > 0 and surf_h > 0:
        out["surface_size"] = f"{surf_w}x{surf_h}"
    if vp_w > 0 and vp_h > 0:
        out["fbo0_viewport"] = f"{vp_x},{vp_y},{vp_w}x{vp_h}"
    if bool(primary.get("vk_active")) or int(primary.get("vk_frames") or 0) > 0 or vk_pso_tot > 0:
        out["vk_active"] = True
        out["vk_frames"] = int(primary.get("vk_frames") or 0)
        out["vk_pipelines_total"] = vk_pso_tot
        out["vk_late_pipelines"] = vk_pso_late
        out["vk_vram_mb"] = round(float(primary.get("vk_vram_mb") or 0.0), 1)
        out["vk_vram_peak_mb"] = round(float(primary.get("vk_vram_peak_mb") or 0.0), 1)
        if primary.get("vk_vram_mapped_mb") is not None:
            out["vk_vram_mapped_mb"] = round(float(primary.get("vk_vram_mapped_mb") or 0.0), 1)
        if primary.get("vk_vram_total_mb") is not None:
            out["vk_vram_total_mb"] = round(float(primary.get("vk_vram_total_mb") or 0.0), 1)
        if int(primary.get("vk_fps_samples") or 0) > 0:
            for k in (
                "vk_fps_samples",
                "vk_fps_avg",
                "vk_fps_min",
                "vk_fps_p1_low",
                "vk_fps_max",
                "vk_fps_last",
                "vk_frametime_avg_ms",
                "vk_frametime_p99_ms",
            ):
                if primary.get(k) is not None:
                    out[k] = primary[k]

    if mem_avail_mb is not None and mem_avail_mb >= 0.0:
        est_hw_avail = round(float(mem_avail_mb) + float(uma_vram_tax_mb) - vram_peak, 1)
        oom_risk = (est_hw_avail < 96.0) or (device_ram_mb > 0.0 and vram_peak > device_ram_mb * 0.55)
        out["estimated_hw_mem_avail_mb"] = est_hw_avail
        out["uma_oom_risk"] = bool(oom_risk)
        if oom_risk:
            w = (
                f"UMA_OOM_RISK: peak VRAM {vram_peak:.1f} MB leaves ~{est_hw_avail:.0f} MB on physical device "
                f"(guest MemAvailable={mem_avail_mb:.0f} MB + static_tax={uma_vram_tax_mb:.0f} MB)"
            )
            out["uma_oom_warning"] = w
            warnings.append(w)
    elif device_ram_mb > 0.0 and vram_peak > device_ram_mb * 0.55:
        out["uma_oom_risk"] = True
        w = f"UMA_OOM_RISK: peak VRAM {vram_peak:.1f} MB exceeds 55% of {device_ram_mb:.0f} MB device RAM"
        out["uma_oom_warning"] = w
        warnings.append(w)

    if warnings:
        out["warnings"] = warnings
    return out


def analyze_io_streaming(
    read_bytes_delta: int,
    read_ios_delta: int,
    dt_sec: float,
    sd_bps_read: int = 35_000_000,
    sd_iops: int = 1500,
) -> dict | None:
    """Evaluate steady-state block-layer disk streaming (/sys/block/*/stat) vs microSD card budget."""
    if dt_sec < 1.0 or read_bytes_delta < 0 or read_ios_delta < 0:
        return None
    read_mb_s = round(read_bytes_delta / (1048576.0 * dt_sec), 2)
    read_iops = round(read_ios_delta / dt_sec, 1)
    budget_mb_s = round(max(12.0, min(35.0, (max(1, sd_bps_read) * 0.75) / 1e6)), 1)
    budget_iops = round(max(600.0, min(2000.0, max(1, sd_iops) * 0.75)), 0)
    risk = (read_mb_s > budget_mb_s) or (read_iops > budget_iops)
    out: dict = {
        "window_sec": round(dt_sec, 1),
        "read_mb_s": read_mb_s,
        "read_iops": read_iops,
        "sd_read_budget_mb_s": budget_mb_s,
        "sd_iops_budget": budget_iops,
        "sdcard_streaming_risk": risk,
    }
    if risk:
        out["warning"] = (
            f"SDCARD_STREAMING_RISK: sustained {read_mb_s:.1f} MB/s & {read_iops:.0f} block read IOPS "
            f"(budget {budget_mb_s:.1f} MB/s, {budget_iops:.0f} IOPS) — may stutter on A1 microSD"
        )
    return out


def analyze_zram_thrashing(
    pswpin_delta: int,
    pswpout_delta: int,
    dt_sec: float,
    psi_mem_some_avg10: float = 0.0,
    zram_used_mb: float = 0.0,
) -> dict | None:
    """Evaluate sustained ZRAM swap activity (/proc/vmstat pswpin/pswpout + memory PSI) on 1 GB handhelds."""
    if dt_sec < 1.0 or pswpin_delta < 0 or pswpout_delta < 0:
        return None
    pin_s = round(pswpin_delta / dt_sec, 1)
    pout_s = round(pswpout_delta / dt_sec, 1)
    tot_s = round((pswpin_delta + pswpout_delta) / dt_sec, 1)
    swap_mb_s = round(((pswpin_delta + pswpout_delta) * 4096.0) / (1048576.0 * dt_sec), 2)
    psi10 = round(max(0.0, float(psi_mem_some_avg10)), 2)
    zmb = round(max(0.0, float(zram_used_mb)), 1)
    risk = bool(
        tot_s >= 250.0
        or (pin_s >= 80.0 and psi10 >= 5.0)
        or psi10 >= 15.0
    )
    out: dict = {
        "window_sec": round(dt_sec, 1),
        "swap_in_pages_s": pin_s,
        "swap_out_pages_s": pout_s,
        "swap_total_pages_s": tot_s,
        "swap_mb_s": swap_mb_s,
        "psi_mem_some_avg10": psi10,
        "zram_used_mb": zmb,
        "zram_thrash_risk": risk,
    }
    if risk:
        out["warning"] = (
            f"ZRAM_THRASH_RISK: sustained ZRAM paging ({tot_s:.0f} pages/s, {swap_mb_s:.2f} MB/s; "
            f"PSI mem some avg10={psi10:.1f}%, zram={zmb:.0f} MB) — causes 100-250ms hitches on 1 GB handhelds"
        )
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


_PROC_MAPS_RE = re.compile(
    r"^([0-9a-fA-F]+)-([0-9a-fA-F]+)\s+(\S+)\s+([0-9a-fA-F]+)\s+\S+\s+\d+\s*(.*)$"
)


def parse_crash_report(crash_json_path: str) -> dict | None:
    """Resolve raw PC/LR/backtrace hex addresses in pm-glstats .crash.json via paired .crash.maps."""
    p = Path(crash_json_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    maps_path = Path(str(p).replace(".crash.json", ".crash.maps"))
    segments: list[tuple[int, int, int, str]] = []
    base_by_path: dict[str, int] = {}
    if maps_path.is_file():
        for line in maps_path.read_text(encoding="utf-8", errors="replace").splitlines():
            m = _PROC_MAPS_RE.match(line)
            if not m:
                continue
            start, end = int(m.group(1), 16), int(m.group(2), 16)
            perms, pgoff, pathname = m.group(3), int(m.group(4), 16), m.group(5).strip()
            if pathname and not pathname.startswith("["):
                base_by_path.setdefault(pathname, start - pgoff)
            if "x" in perms:
                segments.append((start, end, pgoff, pathname or "[jit/anon]"))

    def _resolve_hex(hex_str: str) -> str:
        if not isinstance(hex_str, str) or not hex_str:
            return "0x0"
        try:
            addr = int(hex_str, 16)
        except ValueError:
            return hex_str
        if addr == 0:
            return "0x0"
        for start, end, pgoff, pathname in segments:
            if start <= addr < end:
                mod_base = base_by_path.get(pathname, start - pgoff)
                rva = addr - mod_base
                mod_name = os.path.basename(pathname) if "/" in pathname else pathname
                return f"{mod_name}+0x{rva:x}"
        return hex_str

    sig_names = {4: "SIGILL", 6: "SIGABRT", 7: "SIGBUS", 8: "SIGFPE", 11: "SIGSEGV"}
    sig_num = int(data.get("signal") or 0)
    data["signal_name"] = sig_names.get(sig_num, f"SIG{sig_num}")
    data["pc_rva"] = _resolve_hex(str(data.get("pc") or "0x0"))
    data["lr_rva"] = _resolve_hex(str(data.get("lr") or "0x0"))
    data["backtrace_rva"] = [_resolve_hex(str(x)) for x in (data.get("backtrace_pcs") or [])]
    return data


def parse_crash_dir(crash_dir: str) -> dict | None:
    d = Path(crash_dir)
    if not d.is_dir():
        return None
    files = sorted(d.glob("*.crash.json"), key=lambda x: x.stat().st_mtime, reverse=True)
    for f in files:
        rep = parse_crash_report(str(f))
        if rep:
            return rep
    return None


def parse_qmp_jit_info(
    raw_text: str,
    baseline: dict | None = None,
    gameplay_baseline: dict | None = None,
    now_epoch: float | None = None,
) -> dict:
    """Parse QEMU HMP `info jit` output into structured TCG JIT / TB-pressure / gameplay SMC telemetry."""
    def _m_int(pat: str) -> int | None:
        m = re.search(pat, raw_text)
        return int(m.group(1)) if m else None

    m_gen = re.search(r"gen code size\s+(\d+)\s*/\s*(\d+)", raw_text)
    used_mb = round(int(m_gen.group(1)) / 1048576.0, 1) if m_gen else None
    max_mb = round(int(m_gen.group(2)) / 1048576.0, 1) if m_gen else None
    pct = round((used_mb / max_mb) * 100.0, 1) if (used_mb is not None and max_mb and max_mb > 0) else None
    now_ts = float(now_epoch) if now_epoch is not None else round(time.time(), 3)

    out: dict = {
        "ts_epoch": now_ts,
        "code_gen_used_mb": used_mb,
        "code_gen_max_mb": max_mb,
        "code_gen_pct": pct,
        "tb_count": _m_int(r"TB count\s+(\d+)"),
        "tb_flush_count": _m_int(r"TB flush count\s+(\d+)"),
        "tb_invalidate_count": _m_int(r"TB invalidate count\s+(\d+)"),
        "tlb_full_flushes": _m_int(r"TLB full flushes\s+(\d+)"),
        "tlb_partial_flushes": _m_int(r"TLB partial flushes\s+(\d+)"),
        "tlb_elided_flushes": _m_int(r"TLB elided flushes\s+(\d+)"),
    }
    if isinstance(baseline, dict):
        for k in ("tb_count", "tb_flush_count", "tb_invalidate_count", "tlb_full_flushes"):
            if out.get(k) is not None and baseline.get(k) is not None:
                out[f"{k}_delta"] = max(0, int(out[k]) - int(baseline[k]))
    if isinstance(gameplay_baseline, dict):
        g_ts = gameplay_baseline.get("ts_epoch")
        g_inv = gameplay_baseline.get("tb_invalidate_count")
        if g_ts is not None and g_inv is not None and out.get("tb_invalidate_count") is not None:
            dt = now_ts - float(g_ts)
            if dt >= 3.0:
                g_delta = max(0, int(out["tb_invalidate_count"]) - int(g_inv))
                out["tb_invalidate_gameplay_window_sec"] = round(dt, 1)
                out["tb_invalidate_gameplay_delta"] = g_delta
                out["tb_invalidate_per_sec_gameplay"] = round(g_delta / dt, 1)

    tb_flush_d = int(out.get("tb_flush_count_delta") or 0)
    pressure = bool((pct is not None and pct >= 85.0) or tb_flush_d > 0)
    out["tb_pressure_risk"] = pressure
    if pressure:
        out["warning"] = (
            f"TCG_TB_PRESSURE: translation buffer {used_mb}/{max_mb} MB ({pct}% full, {tb_flush_d} flushes) — "
            f"increase QEMU_TB_SIZE_MB in profile.env to avoid mid-gameplay TB flush freezes"
        )
    return out


def build_remediation_hints(
    gl_stats: dict | None = None,
    io_streaming: dict | None = None,
    tcg_jit: dict | None = None,
    audio: dict | None = None,
    shaders: dict | None = None,
    video: dict | None = None,
    zram_thrash: dict | None = None,
) -> list[dict]:
    """Map active QA risk flags to concrete, actionable PortMaster remediation steps for AI agents."""
    hints: list[dict] = []
    gs = gl_stats if isinstance(gl_stats, dict) else {}
    io_s = io_streaming if isinstance(io_streaming, dict) else {}
    jit = tcg_jit if isinstance(tcg_jit, dict) else {}
    aud = audio if isinstance(audio, dict) else {}
    sh = shaders if isinstance(shaders, dict) else {}
    vid = video if isinstance(video, dict) else {}
    zt = zram_thrash if isinstance(zram_thrash, dict) else {}

    if gs.get("desktop_gl_context_risk"):
        hints.append({
            "code": "DESKTOP_GL_CONTEXT_RISK",
            "action": "Force OpenGL ES (SDL_VIDEO_GL_DRIVER / LIBGL_ES=2 / SDL_GL_CONTEXT_PROFILE_ES) or wrap Desktop GL through gl4es; native libmali handhelds reject Desktop OpenGL contexts.",
        })
    if gs.get("desktop_tex_compression_risk"):
        hints.append({
            "code": "MALI_DESKTOP_TEX_RISK",
            "action": "Transcode desktop S3TC/BPTC/RGTC textures to ASTC/ETC2 (or verify software fallback with PM_MALI_STRICT=1); native Mali GLES lacks BC/DXT hardware support.",
        })
    if gs.get("tex_size_limit_risk"):
        hints.append({
            "code": "MALI_TEX_SIZE_RISK",
            "action": f"Downscale oversized texture atlases ({gs.get('max_tex_dim')}px) to <= 8192px (Bifrost Mali-G31/G52/G57) or <= 4096px (Utgard).",
        })
    if gs.get("viewport_clip_risk"):
        hints.append({
            "code": "VIEWPORT_CLIP_RISK",
            "action": f"Fix hardcoded FBO 0 glViewport ({gs.get('fbo0_viewport')}) exceeding EGL surface ({gs.get('surface_size')}): query DISPLAY_WIDTH/DISPLAY_HEIGHT or scale backbuffer to window size.",
        })
    if gs.get("viewport_unscaled_risk"):
        hints.append({
            "code": "VIEWPORT_UNSCALED_RISK",
            "action": f"Scale FBO 0 glViewport ({gs.get('fbo0_viewport')}) to fill EGL surface ({gs.get('surface_size')}) preserving aspect ratio instead of rendering unscaled into a corner.",
        })
    if gs.get("uma_oom_risk"):
        hints.append({
            "code": "UMA_OOM_RISK",
            "action": "Reduce texture resolution/mipmaps (e.g. half-res sprites/atlases or Unity masterTextureLimit=1) and cap render targets so CPU+VRAM stays inside physical UMA RAM.",
        })
    if float(gs.get("fbo_switches_avg") or 0.0) > MALI_FBO_SWITCH_BUDGET or gs.get("pipeline_stall_risk"):
        hints.append({
            "code": "MALI_TBDR_FBO_OR_STALL",
            "action": "Disable extra fullscreen post-processing passes (bloom/CRT/MSAA/heavy shadows) and eliminate mid-frame glReadPixels/glFinish stalls to prevent Mali TBDR tile flushes.",
        })
    if gs.get("late_shader_stutter_risk"):
        hints.append({
            "code": "LATE_SHADER_STUTTER_RISK",
            "action": "Pre-warm shaders/PSOs during load screen or ship a persistent GLES/Vulkan pipeline cache (e.g. ua_progcache / MESA_SHADER_CACHE_DIR) to avoid mid-gameplay hitches.",
        })
    if gs.get("exfat_compat_risk"):
        sample_note = f" (e.g. '{gs.get('exfat_sample')}')" if gs.get("exfat_sample") else ""
        hints.append({
            "code": "EXFAT_COMPAT_RISK",
            "action": f"Eliminate runtime symlink()/symlinkat() calls or exFAT-illegal write paths (:*?\"<>|\\ or trailing dot/space){sample_note} inside the ports directory; use bind_directories/bind_files or sanitize save filenames.",
        })
    if gs.get("enoent_case_mismatches"):
        hints.append({
            "code": "CASE_MISMATCH_ENOENT",
            "action": "Rename mismatched asset files/directories to match exact requested case from gl_stats.enoent_case_mismatches (do not use symlinks — they break on exFAT).",
        })
    if gs.get("enoent_spam"):
        hints.append({
            "code": "ENOENT_POLL_SPAM",
            "action": "Inspect repeated ENOENT paths in gl_stats.enoent_spam and provide missing assets or disable per-frame file polling if it hurts frame pacing.",
        })
    if io_s.get("sdcard_streaming_risk"):
        hints.append({
            "code": "SDCARD_STREAMING_RISK",
            "action": "Repackage large streaming audio/asset bundles into smaller compressed chunks or preload hot banks into RAM to avoid A1 microSD stutter.",
        })
    if zt.get("zram_thrash_risk"):
        hints.append({
            "code": "ZRAM_THRASH_RISK",
            "action": "Reduce active RAM/VRAM working set (half-res textures, smaller audio/stream caches, disable unused preload banks) so 1 GB handhelds stop thrashing ZRAM.",
        })
    if jit.get("tb_pressure_risk"):
        hints.append({
            "code": "TCG_TB_PRESSURE",
            "action": "Increase QEMU_TB_SIZE_MB (e.g. 1024 or 2048) in profile.env (host-only RAM, zero impact on guest RAM budget).",
        })
    if aud.get("audio_underrun_warning"):
        hints.append({
            "code": "AUDIO_XRUN_DROPOUTS",
            "action": "Increase audio buffer/period size (SDL_AUDIO_SAMPLES / FMOD DSP buffer / PipeWire quantum) or reduce main-thread frame spikes.",
        })
    if aud.get("audio_static_noise_warning"):
        hints.append({
            "code": "AUDIO_STATIC_NOISE_RISK",
            "action": "Check PCM sample format/endianness/decoder (e.g. F32LE fed to S16LE ALSA sink or broken ARM Vorbis/ADPCM decode causing full-scale clipping/white noise).",
        })
    if vid.get("magenta_shader_fallback_risk"):
        hints.append({
            "code": "MAGENTA_SHADER_FALLBACK_RISK",
            "action": f"Pure #FF00FF magenta area detected ({round(float(vid.get('magenta_pixel_ratio') or 0.0) * 100.0, 2)}% of frame — typical Unity Hidden/InternalErrorShader); inspect/patch missing GLES3/Vulkan shader variants.",
        })
    if sh.get("fillrate_bottleneck_1080p_risk") or sh.get("stack_spilling_shaders"):
        hints.append({
            "code": "FILLRATE_BOTTLENECK_1080P",
            "action": "Render gameplay at 720p/540p with GPU upscale or simplify heavy fragment shaders flagged in shader_validation.heavy_fragment_shaders.",
        })
    return hints


def _extract_report_risks(rep: dict) -> set[str]:
    risks: set[str] = set()
    if not isinstance(rep, dict):
        return risks
    for h in rep.get("remediation_hints") or []:
        if isinstance(h, dict) and h.get("code"):
            risks.add(str(h["code"]))
    gs = rep.get("gl_stats") if isinstance(rep.get("gl_stats"), dict) else {}
    flag_map = (
        ("desktop_gl_context_risk", "DESKTOP_GL_CONTEXT_RISK"),
        ("desktop_tex_compression_risk", "MALI_DESKTOP_TEX_RISK"),
        ("tex_size_limit_risk", "MALI_TEX_SIZE_RISK"),
        ("viewport_clip_risk", "VIEWPORT_CLIP_RISK"),
        ("viewport_unscaled_risk", "VIEWPORT_UNSCALED_RISK"),
        ("uma_oom_risk", "UMA_OOM_RISK"),
        ("pipeline_stall_risk", "MALI_TBDR_FBO_OR_STALL"),
        ("late_shader_stutter_risk", "LATE_SHADER_STUTTER_RISK"),
        ("exfat_compat_risk", "EXFAT_COMPAT_RISK"),
    )
    for k, code in flag_map:
        if gs.get(k):
            risks.add(code)
    if gs.get("enoent_case_mismatches"):
        risks.add("CASE_MISMATCH_ENOENT")
    if gs.get("enoent_spam"):
        risks.add("ENOENT_POLL_SPAM")
    jit = rep.get("tcg_jit_summary") if isinstance(rep.get("tcg_jit_summary"), dict) else {}
    if jit.get("tb_pressure_risk"):
        risks.add("TCG_TB_PRESSURE")
    aud = rep.get("audio_summary") if isinstance(rep.get("audio_summary"), dict) else {}
    if aud.get("audio_underrun_warning"):
        risks.add("AUDIO_XRUN_DROPOUTS")
    if aud.get("audio_static_noise_warning"):
        risks.add("AUDIO_STATIC_NOISE_RISK")
    vid = rep.get("video_analysis") if isinstance(rep.get("video_analysis"), dict) else {}
    if vid.get("magenta_shader_fallback_risk"):
        risks.add("MAGENTA_SHADER_FALLBACK_RISK")
    zt = rep.get("zram_thrashing") if isinstance(rep.get("zram_thrashing"), dict) else {}
    if zt.get("zram_thrash_risk"):
        risks.add("ZRAM_THRASH_RISK")
    if int(rep.get("shader_errors") or 0) > 0:
        risks.add("SHADER_COMPILE_ERRORS")
    return risks


def diff_session_reports(base_report: dict, cur_report: dict) -> dict:
    """Compute compact A/B regression_diff between a baseline pm_session_close report and current run."""
    b = base_report if isinstance(base_report, dict) else {}
    c = cur_report if isinstance(cur_report, dict) else {}

    def _f(d: dict, *keys: str) -> float | None:
        v = d
        for k in keys:
            if not isinstance(v, dict):
                return None
            v = v.get(k)
        return float(v) if isinstance(v, (int, float)) else None

    b_fps = _f(b, "fps_summary", "avg")
    c_fps = _f(c, "fps_summary", "avg")
    b_p1 = _f(b, "fps_summary", "p1_low")
    c_p1 = _f(c, "fps_summary", "p1_low")
    b_p99 = _f(b, "fps_summary", "frametime_p99_ms")
    c_p99 = _f(c, "fps_summary", "frametime_p99_ms")
    b_dc = _f(b, "gl_stats", "draw_calls_avg")
    c_dc = _f(c, "gl_stats", "draw_calls_avg")
    b_fbo = _f(b, "gl_stats", "fbo_switches_avg")
    c_fbo = _f(c, "gl_stats", "fbo_switches_avg")
    b_vram = _f(b, "gl_stats", "estimated_uma_vram_peak_mb")
    c_vram = _f(c, "gl_stats", "estimated_uma_vram_peak_mb")
    b_sh_err = int(b.get("shader_errors") or 0)
    c_sh_err = int(c.get("shader_errors") or 0)
    b_xrun = int((b.get("audio_summary") or {}).get("dropout_events") or 0)
    c_xrun = int((c.get("audio_summary") or {}).get("dropout_events") or 0)

    b_risks = _extract_report_risks(b)
    c_risks = _extract_report_risks(c)
    resolved = sorted(b_risks - c_risks)
    added = sorted(c_risks - b_risks)
    remaining = sorted(c_risks)

    out: dict = {
        "baseline_session_id": b.get("session_id"),
        "current_session_id": c.get("session_id"),
        "profile": c.get("profile") or b.get("profile"),
        "resolved_risks": resolved,
        "new_risks": added,
        "remaining_risks": remaining,
    }

    wins = 0
    losses = 0
    if b_fps is not None and c_fps is not None and b_fps > 0.0:
        d_fps = round(c_fps - b_fps, 1)
        d_pct = round(((c_fps - b_fps) / b_fps) * 100.0, 1)
        out["fps_avg_base"] = round(b_fps, 1)
        out["fps_avg_cur"] = round(c_fps, 1)
        out["fps_delta"] = d_fps
        out["fps_delta_pct"] = d_pct
        if d_pct >= 5.0:
            wins += 1
        elif d_pct <= -5.0:
            losses += 1
    if b_p1 is not None and c_p1 is not None:
        out["fps_p1_low_delta"] = round(c_p1 - b_p1, 1)
    if b_p99 is not None and c_p99 is not None:
        d_p99 = round(c_p99 - b_p99, 2)
        out["p99_delta_ms"] = d_p99
        if d_p99 <= -2.0:
            wins += 1
        elif d_p99 >= 2.0:
            losses += 1
    if b_dc is not None and c_dc is not None:
        out["draw_calls_delta"] = round(c_dc - b_dc, 1)
    if b_fbo is not None and c_fbo is not None:
        out["fbo_switches_delta"] = round(c_fbo - b_fbo, 1)
    if b_vram is not None and c_vram is not None:
        d_vram = round(c_vram - b_vram, 1)
        out["uma_vram_delta_mb"] = d_vram
        if d_vram <= -15.0:
            wins += 1
        elif d_vram >= 20.0:
            losses += 1
    if b_sh_err != c_sh_err:
        out["shader_errors_delta"] = c_sh_err - b_sh_err
        if c_sh_err < b_sh_err:
            wins += 1
        else:
            losses += 1
    if b_xrun != c_xrun:
        out["audio_dropouts_delta"] = c_xrun - b_xrun
    if resolved:
        wins += len(resolved)
    if added:
        losses += len(added)

    if wins > 0 and losses == 0:
        out["verdict"] = "improved"
    elif losses > 0 and wins == 0:
        out["verdict"] = "regressed"
    elif wins > 0 and losses > 0:
        out["verdict"] = "mixed"
    else:
        out["verdict"] = "unchanged"
    return out


def estimate_hw_fps(
    fps_hud: dict | None,
    cal: dict | None,
    display_refresh: int = 60,
    mali_core: str = "",
    shader_validation: dict | None = None,
    gl_stats: dict | None = None,
) -> dict | None:
    """Project real handheld CPU-bound FPS range from VM fps_hud + Amdahl calibration fidelity."""
    if not isinstance(fps_hud, dict) or not isinstance(cal, dict):
        return None
    avg = float(fps_hud.get("avg") or 0.0)
    last = float(fps_hud.get("last") or avg)
    if avg <= 0.0:
        return None
    fid = max(0.15, min(1.0, float(cal.get("fidelity_ratio") or 1.0)))
    cap = max(30, int(display_refresh or 60))
    scale_aot = float(cal.get("hw_fps_scale_aot") or (1.0 if fid >= 0.96 else round(1.0 / fid, 2)))
    scale_jit = float(cal.get("hw_fps_scale_jit") or round(1.0 / max(0.12, fid * 0.78), 2))

    est_aot = round(min(float(cap), avg * scale_aot), 1)
    est_jit = round(min(float(cap), avg * scale_jit), 1)
    sv = shader_validation if isinstance(shader_validation, dict) else {}
    gs = gl_stats if isinstance(gl_stats, dict) else {}
    gpu_label = mali_core or sv.get("target_core") or "handheld GPU"
    dc_avg = float(fps_hud.get("draw_calls_avg") or gs.get("draw_calls_avg") or 0.0)
    fbo_avg = float(gs.get("fbo_switches_avg") or 0.0)
    dc_budget = MALI_DRAW_CALL_BUDGET.get(gpu_label, 800.0)
    high_draws = dc_avg > dc_budget
    high_fbos = fbo_avg > MALI_FBO_SWITCH_BUDGET
    uma_oom = bool(gs.get("uma_oom_risk"))
    pipe_stall = bool(gs.get("pipeline_stall_risk"))
    desk_tex = bool(gs.get("desktop_tex_compression_risk"))
    tex_size = bool(gs.get("tex_size_limit_risk"))
    gpu_caution = bool(
        sv.get("fillrate_bottleneck_1080p_risk")
        or sv.get("heavy_fragment_shaders")
        or sv.get("stack_spilling_shaders")
        or high_draws
        or high_fbos
        or pipe_stall
        or desk_tex
        or tex_size
    )
    note = (
        f"CPU-bound projection (AOT {scale_aot:.2f}x / JIT {scale_jit:.2f}x, capped at {cap} Hz); "
        f"VirGL host GPU is faster than {gpu_label} on fillrate-heavy scenes."
    )
    if high_draws:
        note += f" High draw-call load ({dc_avg:.0f}/frame > {dc_budget:.0f} budget for {gpu_label})."
    if high_fbos:
        note += f" High FBO switches ({fbo_avg:.1f}/frame > {MALI_FBO_SWITCH_BUDGET:.0f}, Mali TBDR tile-flush risk)."
    if pipe_stall:
        note += f" Synchronous mid-frame stalls ({float(gs.get('pipeline_stalls_avg') or 0.0):.2f}/frame glReadPixels/glFinish)."
    if desk_tex:
        note += " Desktop-compressed textures (S3TC/BPTC/RGTC) detected — unsupported on native Mali GLES."
    if tex_size:
        note += f" Texture size {gs.get('max_tex_dim')}px exceeds {gpu_label} hardware limit."
    if uma_oom:
        note += f" {gs.get('uma_oom_warning', 'UMA_OOM_RISK detected')}."
    out = {
        "vm_avg_fps": round(avg, 1),
        "vm_last_fps": round(last, 1),
        "fidelity_ratio": round(fid, 3),
        "est_hw_fps_aot": est_aot,
        "est_hw_fps_jit": est_jit,
        "display_cap_hz": cap,
        "gpu_fillrate_caution": gpu_caution,
        "note": note,
    }
    if dc_avg > 0.0:
        out["draw_calls_avg"] = round(dc_avg, 1)
    if fbo_avg > 0.0:
        out["fbo_switches_avg"] = round(fbo_avg, 1)
    if uma_oom:
        out["uma_oom_risk"] = True
    return out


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


def parse_malioc_json(raw_json: str, label: str, max_frag_cycles: float = 0.0) -> dict:
    """Parse `malioc --format json` output for cycle budget, 1080p fillrate bottleneck & stack spilling."""
    info = {
        "label": label,
        "longest_path_cycles": None,
        "shortest_path_cycles": None,
        "total_cycles": None,
        "has_stack_spilling": False,
        "fillrate_risk": False,
    }
    try:
        doc = json.loads(raw_json)
    except Exception:
        return info

    # Walk Mali Offline Compiler schema (supports both v7.x and v8.x JSON layouts)
    shaders = doc.get("shaders") or []
    for sh in shaders:
        variants = sh.get("variants") or [sh]
        for var in variants:
            perf = var.get("performance") or {}
            for key in ("longest_path_cycles", "shortest_path_cycles", "total_cycles"):
                val = perf.get(key)
                if isinstance(val, dict):
                    nums = [float(v) for v in val.get("cycle_count", []) if isinstance(v, (int, float))]
                    if nums:
                        val = max(nums)
                    else:
                        bound = val.get("total")
                        val = float(bound) if isinstance(bound, (int, float)) else None
                if isinstance(val, (int, float)):
                    cur = info[key]
                    info[key] = max(cur, float(val)) if cur is not None else float(val)

            props = var.get("properties") or []
            for prop in props:
                if prop.get("name") == "has_stack_spilling" and prop.get("value") is True:
                    info["has_stack_spilling"] = True
            if var.get("has_stack_spilling") is True:
                info["has_stack_spilling"] = True

    is_frag = label.endswith(".frag") or label.endswith(":frag")
    peak_cycles = max(
        [c for c in (info["longest_path_cycles"], info["total_cycles"]) if c is not None],
        default=0.0,
    )
    if is_frag and max_frag_cycles > 0 and peak_cycles > max_frag_cycles:
        info["fillrate_risk"] = True
    return info


def analyze_shaders(
    shader_dir_str: str,
    validator_spec: str = "malioc:Mali-G31",
    max_frag_cycles: float = 0.0,
) -> dict:
    """Validate captured guest GLES shaders according to profile SHADER_VALIDATOR spec:
    - 'malioc:Mali-G31' / 'malioc:Mali-G52' (uses malioc --format json when installed, else glslangValidator)
    - 'glslang:es' (strict OpenGL ES check — ideal for PowerVR GE8300 / A133P)
    - 'glslang' (standard glslangValidator — e.g. Adreno / generic)
    - 'none' (skip shader validation)
    Also flags 1080p Mali fillrate bottlenecks (`fillrate_bottleneck_1080p_risk`) when
    fragment shader longest/total cycles exceed `max_frag_cycles` (e.g. 18 for Mali-G52 1080p60).
    """
    spec = (validator_spec or "none").strip()
    if spec.lower() == "none":
        return {
            "validator": "none",
            "validator_spec": spec,
            "target_core": "",
            "shaders_checked": 0,
            "shader_errors": 0,
            "fillrate_bottleneck_1080p_risk": False,
            "heavy_fragment_shaders": [],
            "stack_spilling_shaders": [],
            "diagnostics": "",
        }

    if ":" in spec:
        kind, target = spec.split(":", 1)
    elif spec.lower().startswith("mali"):
        kind, target = "malioc", spec
    else:
        kind, target = spec.lower(), ""

    shader_dir = Path(shader_dir_str)
    malioc = shutil.which("malioc")
    glslang = shutil.which("glslangValidator")

    if kind == "malioc" and malioc:
        validator = "malioc"
    elif kind in ("malioc", "glslang") and glslang:
        validator = "glslangValidator"
    else:
        return {
            "validator": "none",
            "validator_spec": spec,
            "target_core": target,
            "shaders_checked": 0,
            "shader_errors": 0,
            "fillrate_bottleneck_1080p_risk": False,
            "heavy_fragment_shaders": [],
            "stack_spilling_shaders": [],
            "diagnostics": "",
        }

    errors = 0
    checked = 0
    diag_lines: list[str] = []
    heavy_frags: list[dict] = []
    spilling: list[str] = []
    with tempfile.TemporaryDirectory(prefix="pm-shdr-") as tmp:
        stages = _extract_shader_stages(shader_dir, Path(tmp))
        for label, spath in stages:
            checked += 1
            if kind == "glslang" and target == "es":
                src_txt = spath.read_text(errors="replace")
                vm = re.search(r"^\s*#version\s+(\d+)(\s+\w+)?", src_txt, re.MULTILINE)
                if vm:
                    ver_num = int(vm.group(1))
                    profile_kw = (vm.group(2) or "").strip().lower()
                    if ver_num != 100 and profile_kw != "es":
                        errors += 1
                        diag_lines.append(f"[{label}] Non-ES #version {ver_num} {profile_kw} rejected in strict glslang:es mode")
                        continue
            if validator == "malioc":
                cmd = [malioc, "--core", target or "Mali-G31", "--format", "json", str(spath)]
            else:
                cmd = [glslang, str(spath)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                errors += 1
                msg = (res.stdout + "\n" + res.stderr).strip().splitlines()[:6]
                diag_lines.append(f"[{label}] " + " | ".join(msg))
            elif validator == "malioc":
                m_info = parse_malioc_json(res.stdout, label, max_frag_cycles=max_frag_cycles)
                if m_info["has_stack_spilling"]:
                    spilling.append(label)
                if m_info["fillrate_risk"]:
                    heavy_frags.append({
                        "shader": label,
                        "longest_path_cycles": m_info["longest_path_cycles"],
                        "total_cycles": m_info["total_cycles"],
                        "budget_cycles": max_frag_cycles,
                    })

    return {
        "validator": validator,
        "validator_spec": spec,
        "target_core": target,
        "shaders_checked": checked,
        "shader_errors": errors,
        "fillrate_bottleneck_1080p_risk": len(heavy_frags) > 0,
        "heavy_fragment_shaders": heavy_frags[:15],
        "stack_spilling_shaders": spilling[:15],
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


def vnc_screendump(vnc_sock: str, out_png: str, timeout: float = 5.0) -> dict:
    """Grab native framebuffer directly from QEMU local Unix VNC socket (~6-20ms, zero SSH, works on VirGL egl-headless & paused VMs!)."""
    t0 = time.monotonic()
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        s.connect(vnc_sock)

        def recv_exact(n: int) -> bytes:
            buf = bytearray()
            while len(buf) < n:
                chunk = s.recv(n - len(buf))
                if not chunk:
                    raise RuntimeError("VNC socket closed unexpectedly")
                buf.extend(chunk)
            return bytes(buf)

        _ver = recv_exact(12)
        s.sendall(b"RFB 003.008\n")
        n_sec = recv_exact(1)[0]
        if n_sec == 0:
            raise RuntimeError("VNC server offered no security types")
        secs = recv_exact(n_sec)
        if 1 not in secs:
            raise RuntimeError(f"VNC None auth unavailable: {list(secs)}")
        s.sendall(b"\x01")
        if struct.unpack("!I", recv_exact(4))[0] != 0:
            raise RuntimeError("VNC auth failed")
        s.sendall(b"\x01")  # shared flag

        init = recv_exact(24)
        w, h = struct.unpack("!HH", init[:4])
        bpp, _depth, big_endian, _true_color, _rmax, _gmax, _bmax, rshift, gshift, bshift = struct.unpack(
            "!BBBBHHHBBB", init[4:17]
        )
        name_len = struct.unpack("!I", init[20:24])[0]
        if name_len:
            recv_exact(name_len)

        # Force standard 32-bit little-endian BGRX pixel format + Raw encoding
        s.sendall(struct.pack("!BBBBBBBBHHHBBB3x", 0, 0, 0, 0, 32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
        s.sendall(struct.pack("!BBHi", 2, 0, 1, 0))  # SetEncodings: Raw (0)
        s.sendall(struct.pack("!BBHHHH", 3, 0, 0, 0, w, h))  # FramebufferUpdateRequest (full)

        canvas = Image.new("RGB", (w, h))
        while True:
            mtype = recv_exact(1)[0]
            if mtype == 0:  # FramebufferUpdate
                _pad, nrects = struct.unpack("!BH", recv_exact(3))
                got_pixels = False
                for _ in range(nrects):
                    rx, ry, rw, rh, enc = struct.unpack("!HHHHi", recv_exact(12))
                    if enc == 0:  # Raw
                        raw = recv_exact(rw * rh * 4)
                        tile = Image.frombytes("RGB", (rw, rh), raw, "raw", "BGRX")
                        canvas.paste(tile, (rx, ry))
                        got_pixels = True
                    elif enc == -223:  # DesktopSize pseudo-encoding
                        w, h = rw, rh
                        canvas = Image.new("RGB", (w, h))
                    else:
                        raise RuntimeError(f"Unsupported VNC encoding: {enc}")
                if got_pixels:
                    break
            elif mtype == 1:  # SetColourMapEntries
                _pad, _first, ncolors = struct.unpack("!BHH", recv_exact(5))
                recv_exact(ncolors * 6)
            elif mtype == 2:  # Bell
                continue
            elif mtype == 3:  # ServerCutText
                _pad, clen = struct.unpack("!3sI", recv_exact(7))
                recv_exact(clen)
            else:
                raise RuntimeError(f"Unexpected VNC message type: {mtype}")

        canvas.save(out_png, "PNG", compress_level=1)
        return {
            "ok": True,
            "transport": "vnc-unix",
            "width": w,
            "height": h,
            "ms": round((time.monotonic() - t0) * 1000.0, 1),
            "bytes": os.path.getsize(out_png),
        }
    finally:
        s.close()


def qmp_screendump(qmp_sock: str, out_png: str, timeout: float = 8.0) -> dict:
    # Prefer zero-SSH VNC Unix socket when present in the same slot dir (handles VirGL egl-headless in ~15ms!)
    vnc_sock = os.path.join(os.path.dirname(qmp_sock), "vnc.sock")
    if os.path.exists(vnc_sock):
        try:
            return vnc_screendump(vnc_sock, out_png, timeout=5.0)
        except Exception:
            pass
    last_err = None
    for attempt in range(4):
        try:
            _qmp_exec(qmp_sock, [{
                "execute": "screendump",
                "arguments": {"filename": out_png, "format": "png"},
            }], timeout=timeout)
            return {"ok": True, "transport": "qmp", "path": out_png, "bytes": os.path.getsize(out_png) if os.path.exists(out_png) else 0}
        except RuntimeError as exc:
            last_err = exc
            if "no surface" in str(exc) and attempt < 3:
                time.sleep(0.035)
                continue
            raise
    raise last_err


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


def qmp_status(qmp_sock: str) -> dict:
    rep = _qmp_exec(qmp_sock, [{"execute": "query-status"}], timeout=5.0)[0]["return"]
    return {"running": bool(rep.get("running", False)), "status": rep.get("status", "unknown")}


def qmp_stop(qmp_sock: str) -> dict:
    t0 = time.monotonic()
    _qmp_exec(qmp_sock, [{"execute": "stop"}], timeout=5.0)
    return {"ok": True, "paused": True, "ms": round((time.monotonic() - t0) * 1000.0, 2)}


def qmp_cont(qmp_sock: str) -> dict:
    t0 = time.monotonic()
    _qmp_exec(qmp_sock, [{"execute": "cont"}], timeout=5.0)
    return {"ok": True, "paused": False, "ms": round((time.monotonic() - t0) * 1000.0, 2)}


def qmp_savevm(qmp_sock: str, name: str) -> dict:
    t0 = time.monotonic()
    rep = _qmp_exec(
        qmp_sock,
        [{"execute": "human-monitor-command", "arguments": {"command-line": f"savevm {name}"}}],
        timeout=30.0,
    )[0]["return"].strip()
    if "Error" in rep or "error" in rep.lower():
        return {"ok": False, "kind": "vm_ram", "error": rep, "ms": round((time.monotonic() - t0) * 1000.0, 1)}
    return {"ok": True, "kind": "vm_ram", "name": name, "ms": round((time.monotonic() - t0) * 1000.0, 1)}


def qmp_loadvm(qmp_sock: str, name: str) -> dict:
    t0 = time.monotonic()
    rep = _qmp_exec(
        qmp_sock,
        [{"execute": "human-monitor-command", "arguments": {"command-line": f"loadvm {name}"}}],
        timeout=30.0,
    )[0]["return"].strip()
    if "Error" in rep or "not found" in rep.lower() or "does not exist" in rep.lower():
        return {"ok": False, "kind": "vm_ram", "error": rep, "ms": round((time.monotonic() - t0) * 1000.0, 1)}
    return {"ok": True, "kind": "vm_ram", "name": name, "ms": round((time.monotonic() - t0) * 1000.0, 1)}


def qmp_delvm(qmp_sock: str, name: str) -> dict:
    rep = _qmp_exec(
        qmp_sock,
        [{"execute": "human-monitor-command", "arguments": {"command-line": f"delvm {name}"}}],
        timeout=15.0,
    )[0]["return"].strip()
    return {"ok": "Error" not in rep, "output": rep}


def qmp_listvm(qmp_sock: str) -> list[str]:
    rep = _qmp_exec(
        qmp_sock,
        [{"execute": "human-monitor-command", "arguments": {"command-line": "info snapshots"}}],
        timeout=10.0,
    )[0]["return"]
    names = []
    for line in rep.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0].isdigit():
            names.append(parts[1])
    return names


def qmp_jit_stats(qmp_sock: str, baseline_path: str = "", gameplay_baseline_path: str = "") -> dict:
    rep = _qmp_exec(
        qmp_sock,
        [{"execute": "human-monitor-command", "arguments": {"command-line": "info jit"}}],
        timeout=8.0,
    )[0]["return"]
    base = None
    gbase = None
    if baseline_path and os.path.isfile(baseline_path):
        try:
            base = json.loads(Path(baseline_path).read_text(encoding="utf-8", errors="replace"))
        except Exception:
            base = None
    if gameplay_baseline_path and os.path.isfile(gameplay_baseline_path):
        try:
            gbase = json.loads(Path(gameplay_baseline_path).read_text(encoding="utf-8", errors="replace"))
        except Exception:
            gbase = None
    return parse_qmp_jit_info(rep, base, gbase)


def vpad_run(vpad_sock: str, qmp_sock: str, workdir: str, actions_b64: str) -> dict:
    """Execute gamepad/mouse/keyboard actions & capture checkpoints directly over virtio-serial (<1ms, zero SSH)."""
    if not os.path.exists(vpad_sock):
        return {"ok": False, "fallback": "ssh", "reason": "vpad.sock missing"}

    actions_raw = base64.b64decode(actions_b64).decode("utf-8", errors="replace").splitlines()
    actions = [a.strip() for a in actions_raw if a.strip()]

    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(1.5)
    try:
        s.connect(vpad_sock)
        t_ping = time.monotonic()
        s.sendall(b"ping\n")
        buf = b""
        while b"\n" not in buf:
            chunk = s.recv(64)
            if not chunk:
                return {"ok": False, "fallback": "ssh", "reason": "vpad closed during ping"}
            buf += chunk
        if b"PONG" not in buf:
            return {"ok": False, "fallback": "ssh", "reason": f"unexpected ping reply: {buf!r}"}
        ping_ms = round((time.monotonic() - t_ping) * 1000.0, 2)
    except Exception as exc:
        s.close()
        return {"ok": False, "fallback": "ssh", "reason": str(exc)}

    t_start = time.monotonic()
    strip_idx = 0
    actions_sent = 0

    def send_cmd(cmd: str) -> None:
        nonlocal actions_sent
        s.sendall((cmd + "\n").encode("utf-8"))
        actions_sent += 1

    def take_capture() -> None:
        nonlocal strip_idx
        if strip_idx < 4:
            strip_idx += 1
            qmp_screendump(qmp_sock, os.path.join(workdir, f"strip_{strip_idx}.png"))

    def run_timeline(entries: list[tuple[int, str]]) -> None:
        # Expand tap/chord inside a timeline block into non-blocking down/up pairs so multi-finger combos overlap!
        expanded: list[tuple[float, int, str]] = []
        seq = 0
        for ms, cmd in entries:
            m_tap = re.match(r"^tap\s+([A-Z0-9]+)(?:\s+(\d+))?$", cmd)
            m_chord = re.match(r"^chord\s+([A-Z0-9]+)\s+([A-Z0-9]+)(?:\s+(\d+))?$", cmd)
            m_key = re.match(r"^key\s+([A-Za-z0-9]+)(?:\s+(\d+))?$", cmd)
            if m_tap:
                btn, dur = m_tap.group(1), int(m_tap.group(2) or 120)
                expanded.append((ms / 1000.0, seq, f"down {btn}")); seq += 1
                expanded.append(((ms + dur) / 1000.0, seq, f"up {btn}")); seq += 1
            elif m_chord:
                b1, b2, dur = m_chord.group(1), m_chord.group(2), int(m_chord.group(3) or 150)
                expanded.append((ms / 1000.0, seq, f"down {b1}")); seq += 1
                expanded.append((ms / 1000.0, seq, f"down {b2}")); seq += 1
                expanded.append(((ms + dur) / 1000.0, seq, f"up {b1}")); seq += 1
                expanded.append(((ms + dur) / 1000.0, seq, f"up {b2}")); seq += 1
            elif m_key:
                k, dur = m_key.group(1), int(m_key.group(2) or 120)
                expanded.append((ms / 1000.0, seq, f"kdown {k}")); seq += 1
                expanded.append(((ms + dur) / 1000.0, seq, f"kup {k}")); seq += 1
            else:
                expanded.append((ms / 1000.0, seq, cmd)); seq += 1

        expanded.sort(key=lambda item: (item[0], item[1]))
        t0 = time.monotonic()
        for offset_s, _, cmd in expanded:
            rem = offset_s - (time.monotonic() - t0)
            if rem > 0.001:
                time.sleep(rem)
            if cmd == "capture":
                take_capture()
            else:
                send_cmd(cmd)

    try:
        s.settimeout(30.0)
        tl_buf: list[tuple[int, str]] = []
        for act in actions:
            m_at = re.match(r"^@(\d+)\s+(.+)$", act)
            if m_at:
                tl_buf.append((int(m_at.group(1)), m_at.group(2).strip()))
                continue
            if tl_buf:
                run_timeline(tl_buf)
                tl_buf = []
            if act == "capture":
                s.sendall(b"sync\n")
                b = b""
                while b"\n" not in b:
                    ch = s.recv(64)
                    if not ch:
                        break
                    b += ch
                take_capture()
            elif act.startswith("sleep "):
                time.sleep(float(act.split()[1]))
            else:
                send_cmd(act)
        if tl_buf:
            run_timeline(tl_buf)

        # Final sync ensures every command has been applied to uinput before returning
        s.sendall(b"sync\n")
        b = b""
        while b"\n" not in b:
            ch = s.recv(64)
            if not ch:
                break
            b += ch
    finally:
        s.close()

    return {
        "ok": True,
        "transport": "virtio-serial",
        "ping_ms": ping_ms,
        "actions_sent": actions_sent,
        "captures": strip_idx,
        "elapsed_ms": round((time.monotonic() - t_start) * 1000.0, 1),
    }


def wait_visual_anchor(
    qmp_sock: str,
    workdir: str,
    target_dhash: str,
    timeout_sec: float = 12.0,
    max_hamming: int = 12,
    poll_sec: float = 0.35,
) -> dict:
    """Poll live framebuffer dHash (zero SSH via local VNC/QMP) until it matches target_dhash or times out."""
    t0 = time.monotonic()
    deadline = t0 + max(0.5, float(timeout_sec))
    tmp_png = os.path.join(workdir, "_anchor_probe.png")
    polls = 0
    best_dist = 64
    last_hash = None
    matched = False
    while True:
        polls += 1
        try:
            qmp_screendump(qmp_sock, tmp_png)
            cur = compute_frame_dhash(tmp_png)
        except Exception:
            cur = None
        if cur:
            last_hash = cur
            dist = dhash_hamming(target_dhash, cur)
            if dist < best_dist:
                best_dist = dist
            if dist <= max_hamming:
                matched = True
                break
        if time.monotonic() >= deadline:
            break
        time.sleep(min(poll_sec, max(0.05, deadline - time.monotonic())))
    try:
        if os.path.exists(tmp_png):
            os.unlink(tmp_png)
    except OSError:
        pass
    return {
        "matched": matched,
        "target_dhash": target_dhash,
        "current_dhash": last_hash,
        "best_hamming": best_dist,
        "max_hamming": int(max_hamming),
        "waited_ms": round((time.monotonic() - t0) * 1000.0, 1),
        "polls": polls,
    }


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
        core = sys.argv[3] if len(sys.argv) > 3 else "malioc:Mali-G31"
        max_cyc = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
        print(json.dumps(analyze_shaders(sys.argv[2], core, max_cyc)))
    elif mode == "qmp_shot":
        print(json.dumps(qmp_screendump(sys.argv[2], sys.argv[3])))
    elif mode == "vnc_shot":
        print(json.dumps(vnc_screendump(sys.argv[2], sys.argv[3])))
    elif mode == "qmp_hotplug_scsi":
        tg = sys.argv[4] if len(sys.argv) > 4 else "sdcard_io"
        print(json.dumps(qmp_hotplug_scsi(sys.argv[2], sys.argv[3], tg)))
    elif mode == "qmp_status":
        print(json.dumps(qmp_status(sys.argv[2])))
    elif mode == "qmp_stop":
        print(json.dumps(qmp_stop(sys.argv[2])))
    elif mode == "qmp_cont":
        print(json.dumps(qmp_cont(sys.argv[2])))
    elif mode == "qmp_savevm":
        print(json.dumps(qmp_savevm(sys.argv[2], sys.argv[3])))
    elif mode == "qmp_loadvm":
        print(json.dumps(qmp_loadvm(sys.argv[2], sys.argv[3])))
    elif mode == "qmp_delvm":
        print(json.dumps(qmp_delvm(sys.argv[2], sys.argv[3])))
    elif mode == "qmp_listvm":
        print(json.dumps(qmp_listvm(sys.argv[2])))
    elif mode == "qmp_jit":
        base_p = sys.argv[3] if len(sys.argv) > 3 else ""
        gbase_p = sys.argv[4] if len(sys.argv) > 4 else ""
        print(json.dumps(qmp_jit_stats(sys.argv[2], base_p, gbase_p)))
    elif mode == "remediation":
        def _jarg(idx: int):
            return json.loads(sys.argv[idx]) if len(sys.argv) > idx and sys.argv[idx] not in ("", "null") else None
        print(json.dumps(build_remediation_hints(_jarg(2), _jarg(3), _jarg(4), _jarg(5), _jarg(6), _jarg(7), _jarg(8))))
    elif mode == "io_stream":
        rb = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        ri = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        dt = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
        sd = int(sys.argv[5]) if len(sys.argv) > 5 else 35_000_000
        si = int(sys.argv[6]) if len(sys.argv) > 6 else 1500
        print(json.dumps(analyze_io_streaming(rb, ri, dt, sd, si)))
    elif mode == "zram_thrash":
        pin_d = int(sys.argv[2]) if len(sys.argv) > 2 else 0
        pout_d = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        dt = float(sys.argv[4]) if len(sys.argv) > 4 else 0.0
        psi10 = float(sys.argv[5]) if len(sys.argv) > 5 else 0.0
        zmb = float(sys.argv[6]) if len(sys.argv) > 6 else 0.0
        print(json.dumps(analyze_zram_thrashing(pin_d, pout_d, dt, psi10, zmb)))
    elif mode == "dhash":
        print(json.dumps({"dhash": compute_frame_dhash(sys.argv[2]) if len(sys.argv) > 2 else None}))
    elif mode == "wait_dhash":
        tmo = float(sys.argv[5]) if len(sys.argv) > 5 else 12.0
        mham = int(sys.argv[6]) if len(sys.argv) > 6 else 12
        print(json.dumps(wait_visual_anchor(sys.argv[2], sys.argv[3], sys.argv[4], tmo, mham)))
    elif mode == "parse_crash":
        print(json.dumps(parse_crash_report(sys.argv[2]) if len(sys.argv) > 2 else None))
    elif mode == "parse_crash_dir":
        print(json.dumps(parse_crash_dir(sys.argv[2]) if len(sys.argv) > 2 else None))
    elif mode == "vpad_run":
        print(json.dumps(vpad_run(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5])))
    elif mode == "encode_frame":
        mw = int(sys.argv[4]) if len(sys.argv) > 4 else 960
        q = int(sys.argv[5]) if len(sys.argv) > 5 else 82
        print(json.dumps(encode_frame(sys.argv[2], sys.argv[3], mw, q)))
    elif mode == "make_strip":
        print(json.dumps(make_strip(sys.argv[2], sys.argv[3:])))
    elif mode == "hud_fps":
        src = sys.argv[2] if len(sys.argv) > 2 else "-"
        tail_n = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        raw = sys.stdin.read() if src == "-" else (Path(src).read_text(encoding="utf-8", errors="replace") if os.path.exists(src) else "")
        raw_dc = ""
        if len(sys.argv) > 4 and sys.argv[4]:
            dc_arg = sys.argv[4]
            if os.path.exists(dc_arg):
                raw_dc = Path(dc_arg).read_text(encoding="utf-8", errors="replace")
            else:
                try:
                    raw_dc = base64.b64decode(dc_arg).decode("utf-8", errors="replace")
                except Exception:
                    raw_dc = ""
        raw_ft = ""
        if len(sys.argv) > 5 and sys.argv[5]:
            ft_arg = sys.argv[5]
            if os.path.exists(ft_arg):
                raw_ft = Path(ft_arg).read_text(encoding="utf-8", errors="replace")
            else:
                try:
                    raw_ft = base64.b64decode(ft_arg).decode("utf-8", errors="replace")
                except Exception:
                    raw_ft = ""
        print(json.dumps(parse_gallium_hud_fps(raw, tail_n, raw_dc, raw_ft)))
    elif mode == "vk_overlay_fps":
        src = sys.argv[2] if len(sys.argv) > 2 else "-"
        tail_n = int(sys.argv[3]) if len(sys.argv) > 3 else 0
        raw = sys.stdin.read() if src == "-" else (Path(src).read_text(encoding="utf-8", errors="replace") if os.path.exists(src) else "")
        print(json.dumps(parse_vk_overlay_csv(raw, tail_n)))
    elif mode == "vk_glstats_fps":
        gs_obj = json.loads(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] not in ("", "null") else None
        print(json.dumps(fps_from_glstats_vk(gs_obj)))
    elif mode in ("diff_reports", "--diff-baseline"):
        base_p = Path(sys.argv[2])
        cur_arg = sys.argv[3] if len(sys.argv) > 3 else "-"
        if not base_p.exists():
            print("null")
            sys.exit(0)
        base_obj = json.loads(base_p.read_text(encoding="utf-8"))
        if cur_arg == "-":
            cur_obj = json.loads(sys.stdin.read())
        else:
            cur_p = Path(cur_arg)
            if not cur_p.exists():
                print("null")
                sys.exit(0)
            cur_obj = json.loads(cur_p.read_text(encoding="utf-8"))
        print(json.dumps(diff_session_reports(base_obj, cur_obj)))
    elif mode == "glstats":
        src = sys.argv[2] if len(sys.argv) > 2 else "-"
        if src == "-":
            raw = sys.stdin.read()
        elif os.path.exists(src):
            raw = Path(src).read_text(encoding="utf-8", errors="replace")
        else:
            try:
                raw = base64.b64decode(src).decode("utf-8", errors="replace")
            except Exception:
                raw = ""
        mem_avail = float(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] not in ("", "null", "-1") else None
        uma_tax = float(sys.argv[4]) if len(sys.argv) > 4 and sys.argv[4] not in ("", "null") else 0.0
        dev_ram = float(sys.argv[5]) if len(sys.argv) > 5 and sys.argv[5] not in ("", "null") else 0.0
        recent = (sys.argv[6] != "0") if len(sys.argv) > 6 else True
        mali = sys.argv[7] if len(sys.argv) > 7 else ""
        print(json.dumps(parse_glstats(raw, mem_avail, uma_tax, dev_ram, recent, mali)))
    elif mode == "hw_fps_est":
        fps_obj = json.loads(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] not in ("", "null") else None
        cal_obj = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] not in ("", "null") else None
        hz = int(sys.argv[4]) if len(sys.argv) > 4 else 60
        mali = sys.argv[5] if len(sys.argv) > 5 else ""
        sv_obj = json.loads(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] not in ("", "null") else None
        gs_obj = json.loads(sys.argv[7]) if len(sys.argv) > 7 and sys.argv[7] not in ("", "null") else None
        print(json.dumps(estimate_hw_fps(fps_obj, cal_obj, hz, mali, sv_obj, gs_obj)))
