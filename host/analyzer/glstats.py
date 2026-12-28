"""GL/Vulkan telemetry parser, UMA/ZRAM/I/O heuristics, remediation hints, A/B diff, and HW FPS estimator."""
import json
import math
import re
import time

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
_COMPOSITOR_COMMS = {"sway", "weston", "wp_weston", "xwayland", "cage", "wayfire", "labwc"}


def parse_glstats(
    raw_jsonl: str,
    mem_avail_mb: float | None = None,
    uma_vram_tax_mb: float = 0.0,
    device_ram_mb: float = 0.0,
    prefer_recent: bool = True,
    mali_core: str = "",
    zram_mb: int = -1,
    cma_mb: int = 0,
    input_fds_open: int | None = None,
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
                or int(obj.get("net_call_attempts") or 0) > 0
                or int(obj.get("vk_spv_dumped") or 0) > 0
                or int(obj.get("alsa_hardcoded_hw") or 0) > 0
                or (0 < int(obj.get("alsa_min_period_frames") or 0) < 256)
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
    net_calls = int(primary.get("net_call_attempts") or 0)
    vk_spv_dumped = int(primary.get("vk_spv_dumped") or 0)
    alsa_hw_cnt = int(primary.get("alsa_hardcoded_hw") or 0)
    alsa_min_per = int(primary.get("alsa_min_period_frames") or 0)
    alsa_open_name = str(primary.get("alsa_open_name") or "")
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
            net_calls += int(entry.get("net_call_attempts") or 0)
            vk_spv_dumped += int(entry.get("vk_spv_dumped") or 0)
            alsa_hw_cnt += int(entry.get("alsa_hardcoded_hw") or 0)
            ep = int(entry.get("alsa_min_period_frames") or 0)
            if ep > 0 and (alsa_min_per == 0 or ep < alsa_min_per):
                alsa_min_per = ep
            if not alsa_open_name and entry.get("alsa_open_name"):
                alsa_open_name = str(entry.get("alsa_open_name"))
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
    net_call_risk = net_calls > 0
    alsa_hw_risk = alsa_hw_cnt > 0
    alsa_per_thresh = 256 if (mali_core in ("Mali-G31", "Mali-400", "Mali-450") or not mali_core) else 128
    alsa_small_period_risk = 0 < alsa_min_per < alsa_per_thresh
    input_unopened_risk = (input_fds_open is not None and input_fds_open == 0 and frames >= 30)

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
    if net_call_risk:
        warnings.append(
            f"NET_CALL_OFFLINE_RISK: runtime attempted {net_calls} non-local DNS/TCP call(s) (see flight_recorder NET_CALL_ATTEMPT; may stall 30-60s on offline handhelds)"
        )
    if alsa_hw_risk:
        dev_note = f" ('{alsa_open_name}')" if alsa_open_name else ""
        warnings.append(
            f"ALSA_HARDCODED_HW_RISK: runtime called snd_pcm_open{dev_note} {alsa_hw_cnt}x bypassing 'default'/dmix (breaks sound on pure-ALSA I2S handhelds like R36S/H700)"
        )
    if alsa_small_period_risk:
        warnings.append(
            f"ALSA_SMALL_PERIOD_RISK: ALSA period_size={alsa_min_per} frames (< {alsa_per_thresh}; causes constant I2S crackle/XRUNs on budget Cortex-A35/A53 handhelds)"
        )
    if input_unopened_risk:
        warnings.append(
            "INPUT_DEVICE_UNOPENED_RISK: running game rendered >=30 frames with zero open /dev/input/event* or /dev/tty* descriptors (gamepad/controls may be completely deaf)"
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
        "shader_compile_errors": int(primary.get("shader_compile_errors") or 0),
        "shader_link_errors": int(primary.get("shader_link_errors") or 0),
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
        "net_call_attempts": net_calls,
        "net_call_offline_risk": net_call_risk,
        "alsa_hardcoded_hw": alsa_hw_cnt,
        "alsa_hardcoded_hw_risk": alsa_hw_risk,
        "alsa_min_period_frames": alsa_min_per,
        "alsa_small_period_risk": alsa_small_period_risk,
        "input_device_unopened_risk": input_unopened_risk,
        "vk_spv_dumped": vk_spv_dumped,
        "enoent_ports_total": int(primary.get("enoent_ports_total") or 0),
        "enoent_case_mismatches": case_mm,
        "enoent_spam": enoent_spam,
    }
    if exfat_sample:
        out["exfat_sample"] = exfat_sample
    if alsa_open_name:
        out["alsa_open_name"] = alsa_open_name
    if input_fds_open is not None:
        out["input_fds_open"] = int(input_fds_open)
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
    if (
        bool(primary.get("vk_active"))
        or int(primary.get("vk_frames") or 0) > 0
        or vk_pso_tot > 0
        or vk_spv_dumped > 0
    ):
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
        # No-ZRAM handhelds (e.g. h700-muos with zram_mb=0) hit hard SIGKILL OOM with less headroom
        oom_floor_mb = 128.0 if zram_mb == 0 else 96.0
        if cma_mb > 32:
            oom_floor_mb += min(32.0, float(cma_mb - 32) * 0.5)
        oom_risk = (est_hw_avail < oom_floor_mb) or (device_ram_mb > 0.0 and vram_peak > device_ram_mb * (0.50 if zram_mb == 0 else 0.55))
        out["estimated_hw_mem_avail_mb"] = est_hw_avail
        out["uma_oom_risk"] = bool(oom_risk)
        if oom_risk:
            zram_note = ", zram=0 hard-OOM ceiling" if zram_mb == 0 else ""
            w = (
                f"UMA_OOM_RISK: peak VRAM {vram_peak:.1f} MB leaves ~{est_hw_avail:.0f} MB on physical device "
                f"(guest MemAvailable={mem_avail_mb:.0f} MB + static_tax={uma_vram_tax_mb:.0f} MB{zram_note})"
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


def analyze_memory_leak_slope(samples: list[dict] | None) -> dict | None:
    """Detect sustained monotonic RAM/VRAM leaks via OLS linear regression over repeated replay passes."""
    clean: list[tuple[float, float, float]] = []
    for s in samples or []:
        if not isinstance(s, dict):
            continue
        fr = float(s.get("frames") if s.get("frames") is not None else s.get("frame", 0) or 0)
        rss = float(s.get("rss_mb") or 0.0)
        vram = float(s.get("vram_mb") or 0.0)
        clean.append((fr, rss, vram))
    if len(clean) < 3:
        return None
    win = clean[1:] if len(clean) >= 4 else clean
    xs = [p[0] for p in win]
    frames_span = xs[-1] - xs[0]
    unit = "mb_per_1k_frames"
    if frames_span < 30.0:
        xs = [float(i * 250) for i in range(len(win))]
        frames_span = xs[-1] - xs[0]
        unit = "mb_per_4_passes"

    def _ols(ys: list[float]) -> tuple[float, float]:
        n = len(xs)
        mx = sum(xs) / n
        my = sum(ys) / n
        sxx = sum((x - mx) ** 2 for x in xs)
        if sxx <= 1e-9:
            return 0.0, 0.0
        sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
        slope = sxy / sxx
        syy = sum((y - my) ** 2 for y in ys)
        if syy <= 1e-9:
            return slope, 0.0
        r2 = (sxy * sxy) / (sxx * syy)
        return slope, max(0.0, min(1.0, r2))

    rss_ys = [p[1] for p in win]
    vram_ys = [p[2] for p in win]
    tot_ys = [p[1] + p[2] for p in win]
    rss_slope, _ = _ols(rss_ys)
    vram_slope, _ = _ols(vram_ys)
    tot_slope, r2 = _ols(tot_ys)

    rss_per_1k = round(rss_slope * 1000.0, 2)
    vram_per_1k = round(vram_slope * 1000.0, 2)
    tot_per_1k = round(tot_slope * 1000.0, 2)
    tot_delta = round(tot_ys[-1] - tot_ys[0], 2)
    leak_risk = bool(tot_per_1k >= 4.0 and tot_delta >= 4.0 and r2 >= 0.70)

    out = {
        "samples_used": len(win),
        "frames_span": int(round(frames_span)),
        "unit": unit,
        "rss_slope_mb_per_1k": rss_per_1k,
        "vram_slope_mb_per_1k": vram_per_1k,
        "total_slope_mb_per_1k": tot_per_1k,
        "total_delta_mb": tot_delta,
        "r_squared": round(r2, 3),
        "memory_leak_slope_risk": leak_risk,
    }
    if leak_risk:
        out["warning"] = (
            f"MEMORY_LEAK_SLOPE_RISK: sustained +{tot_per_1k:.1f} MB/1k frames "
            f"(RSS {rss_per_1k:+.1f}, VRAM {vram_per_1k:+.1f}, Δ{tot_delta:+.1f} MB, R²={r2:.2f})"
        )
    return out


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
    inv_rate = float(out.get("tb_invalidate_per_sec_gameplay") or 0.0)
    smc_bias = bool(inv_rate >= 40.0)
    out["tcg_smc_jit_bias"] = smc_bias
    if smc_bias:
        out["smc_bias_warning"] = (
            f"TCG_SMC_JIT_BIAS: {inv_rate:.1f} TB invalidations/s during gameplay (>= 40/s) — "
            f"QEMU SoftMMU 4KB PAGE_WRITE_INV penalty causes VM FPS to underestimate real ARM64 silicon "
            f"(pre-AOT standalone Mono via host/aot-mono-port.sh or verify FPS via hardware-ssh)"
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
    leak_slope: dict | None = None,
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
    lk = leak_slope if isinstance(leak_slope, dict) else {}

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
    if gs.get("net_call_offline_risk"):
        hints.append({
            "code": "NET_CALL_OFFLINE_RISK",
            "action": f"Runtime made {int(gs.get('net_call_attempts') or 0)} external DNS/socket call(s) (check flight_recorder NET_CALL_ATTEMPT caller RVA); stub Steamworks/analytics/telemetry or set short connect timeouts so offline handhelds never stall.",
        })
    if gs.get("alsa_hardcoded_hw_risk"):
        hints.append({
            "code": "ALSA_HARDCODED_HW_RISK",
            "action": f"Runtime opened direct ALSA device '{gs.get('alsa_open_name') or 'hw:*'}' bypassing 'default'/dmix; patch audio config or use 'default' ALSA PCM so pure-ALSA handhelds (muOS/Arch-R/spruceOS) have sound.",
        })
    if gs.get("alsa_small_period_risk"):
        hints.append({
            "code": "ALSA_SMALL_PERIOD_RISK",
            "action": f"ALSA period size ({gs.get('alsa_min_period_frames')} frames) is too small for Cortex-A35/A53 I2S codecs; raise audio buffer/period_size to >= 512-1024 frames (e.g. SDL_AUDIO_SAMPLES / OpenAL periods).",
        })
    if gs.get("input_device_unopened_risk"):
        hints.append({
            "code": "INPUT_DEVICE_UNOPENED_RISK",
            "action": "Game rendered >=30 frames with zero open /dev/input/event* descriptors (and no gptokeyb/weston input holder); verify SDL_GAMECONTROLLERCONFIG=\"$sdl_controllerconfig\" export, udev/evdev permissions, or gptokeyb launch.",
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
    if jit.get("tcg_smc_jit_bias"):
        hints.append({
            "code": "TCG_SMC_JIT_BIAS",
            "action": (
                f"Heavy gameplay self-modifying code / JIT patching ({jit.get('tb_invalidate_per_sec_gameplay')} TB inv/s): "
                "QEMU 4KB PAGE_WRITE_INV underestimates physical ARM64 FPS. For standalone Mono/FNA ports run "
                "host/aot-mono-port.sh (mono --aot -O=all); for Unity Mono verify final FPS via host/hw-ssh-run.sh."
            ),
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
    if int(gs.get("shader_compile_errors") or 0) + int(gs.get("shader_link_errors") or 0) > 0 or int(sh.get("shader_errors") or 0) > 0:
        hints.append({
            "code": "SHADER_COMPILE_ERRORS",
            "action": "Inspect shader_validation.runtime_failed_shaders / diagnostics (source + InfoLog + caller RVA) and patch desktop GLSL (#version, precision qualifiers, unsupported extensions).",
        })
    if sh.get("fillrate_bottleneck_1080p_risk") or sh.get("stack_spilling_shaders"):
        hints.append({
            "code": "FILLRATE_BOTTLENECK_1080P",
            "action": "Render gameplay at 720p/540p with GPU upscale or simplify heavy fragment shaders flagged in shader_validation.heavy_fragment_shaders.",
        })
    if sh.get("mali_heavy_shader_risk"):
        hints.append({
            "code": "MALI_HEAVY_SHADER_RISK",
            "action": "Inspect shader_validation.spirv_heavy_shaders (high OpImageSample/loop/transcendental/discard count or missing mediump fp16) and simplify fullscreen fragment shaders for Mali TBDR.",
        })
    if lk.get("memory_leak_slope_risk"):
        hints.append({
            "code": "MEMORY_LEAK_SLOPE_RISK",
            "action": (
                f"Sustained memory/VRAM growth detected (+{lk.get('total_slope_mb_per_1k', 0)} MB/1k frames, R²={lk.get('r_squared', 0)}): "
                "enable LIBGL_SHRINK for gl4es, audit missing glDeleteTextures/UnloadUnusedAssets across scene transitions, and re-verify with pm_session_replay(repeat=4)."
            ),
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
        ("net_call_offline_risk", "NET_CALL_OFFLINE_RISK"),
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
    lk = rep.get("memory_leak_analysis") if isinstance(rep.get("memory_leak_analysis"), dict) else {}
    if lk.get("memory_leak_slope_risk"):
        risks.add("MEMORY_LEAK_SLOPE_RISK")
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
    proc_cpu_pct: float | None = None,
    tcg_jit: dict | None = None,
) -> dict | None:
    """Project real handheld CPU-bound FPS range from VM fps_hud + thread-aware Amdahl calibration."""
    if not isinstance(fps_hud, dict) or not isinstance(cal, dict):
        return None
    avg = float(fps_hud.get("avg") or 0.0)
    last = float(fps_hud.get("last") or avg)
    if avg <= 0.0:
        return None
    fid_base = max(0.15, min(1.0, float(cal.get("fidelity_ratio") or 1.0)))
    fid_1t = float(cal.get("fidelity_1t") or fid_base)
    fid_mt = float(cal.get("fidelity_mt") or fid_base)
    fid = fid_base
    eff_threads: float | None = None
    if proc_cpu_pct is not None and proc_cpu_pct > 0.0 and abs(fid_1t - fid_mt) > 0.01:
        eff_threads = round(max(1.0, float(proc_cpu_pct) / 100.0), 2)
        t_blend = max(0.0, min(1.0, (eff_threads - 1.5) / 2.5))
        fid = round(max(0.15, min(1.0, fid_1t * (1.0 - t_blend) + fid_mt * t_blend)), 3)
    cap = max(30, int(display_refresh or 60))
    if eff_threads is not None and fid_base > 0.0:
        # Rescale stored AOT/JIT multipliers proportionally to thread-interpolated effective fidelity
        ratio_adj = fid_base / max(fid, 0.15)
        base_aot = float(cal.get("hw_fps_scale_aot") or (1.0 if fid_base >= 0.96 else round(1.0 / fid_base, 2)))
        base_jit = float(cal.get("hw_fps_scale_jit") or round(1.0 / max(0.12, fid_base * 0.85), 2))
        scale_aot = 1.0 if fid >= 0.96 else round(max(1.0, base_aot * ratio_adj), 2)
        scale_jit = round(max(scale_aot, base_jit * ratio_adj), 2)
    else:
        scale_aot = float(cal.get("hw_fps_scale_aot") or (1.0 if fid >= 0.96 else round(1.0 / fid, 2)))
        scale_jit = float(cal.get("hw_fps_scale_jit") or round(1.0 / max(0.12, fid * 0.85), 2))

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
    jit = tcg_jit if isinstance(tcg_jit, dict) else {}
    smc_bias = bool(jit.get("tcg_smc_jit_bias")) or (float(jit.get("tb_invalidate_per_sec_gameplay") or 0.0) >= 40.0)
    smc_adj: dict | None = None
    if smc_bias:
        inv_r = float(jit.get("tb_invalidate_per_sec_gameplay") or 0.0)
        smc_pen = float(cal.get("smc_penalty_ratio") or 0.0)
        intensity = min(2.0, max(0.5, inv_r / 50.0))
        if smc_pen > 1.0:
            # Quantified SoftMMU SMC overhead band from pm-probe-2.2 hw_smc_kops / vm_smc_kops
            boost_lo = min(2.0, 1.0 + 0.14 * math.log1p(smc_pen) * intensity)
            boost_hi = min(2.6, 1.0 + 0.24 * math.log1p(smc_pen) * intensity)
            basis = f"pm-probe-2.2 PM_SMC_PENALTY_RATIO={smc_pen:.2f}x"
        else:
            boost_lo = min(1.8, 1.0 + 0.18 * intensity)
            boost_hi = min(2.3, 1.0 + 0.32 * intensity)
            basis = "heuristic (re-capture fingerprint with pm-probe-2.2 for measured ratio)"
        smc_lo = round(min(float(cap), est_jit * boost_lo), 1)
        smc_hi = round(min(float(cap), est_jit * boost_hi), 1)
        smc_adj = {
            "low": smc_lo,
            "high": smc_hi,
            "estimated": True,
            "smc_penalty_ratio": round(smc_pen, 2) if smc_pen > 1.0 else None,
            "basis": basis,
        }
        note += (
            f" TCG_SMC_JIT_BIAS ({inv_r:.1f} TB inv/s): QEMU 4KB PAGE_WRITE_INV penalizes dynamic JIT/Mono code "
            f"more than real ARM64 silicon — SMC-adjusted estimate: ~{smc_lo:.1f}-{smc_hi:.1f} FPS ({basis})."
        )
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
    if smc_bias:
        out["tcg_smc_jit_bias"] = True
        out["tb_invalidate_per_sec_gameplay"] = round(float(jit.get("tb_invalidate_per_sec_gameplay") or 0.0), 1)
        if smc_adj is not None:
            out["est_hw_fps_smc_adjusted"] = smc_adj
    if eff_threads is not None:
        out["effective_threads"] = eff_threads
    if dc_avg > 0.0:
        out["draw_calls_avg"] = round(dc_avg, 1)
    if fbo_avg > 0.0:
        out["fbo_switches_avg"] = round(fbo_avg, 1)
    if uma_oom:
        out["uma_oom_risk"] = True
    return out


