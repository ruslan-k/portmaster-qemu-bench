"""Cross-profile QA matrix runner, presets, and PortMaster attr.reqs recommender."""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import uuid
from pathlib import Path

from lint_port import lint_port_dir
from .transport import (
    BENCH_DIR,
    DISK_RE,
    SSH_OPTS,
    encode_env_overrides,
    run_remote_bench,
    stream_port_to_host,
    validate_profile,
    validate_steps,
)


def recommend_attr_reqs(rows: list[dict]) -> list[str]:
    """Derive suggested PortMaster port.json attr.reqs flags from cross-profile matrix results."""
    recs: list[str] = []
    low_ram_profiles = {"h700-muos", "r36s-archr", "rg40xxh-rocknix"}
    low_res_profiles = {"h700-muos", "r36s-archr", "rg40xxh-rocknix"}
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        prof = str(r.get("profile") or "")
        risks = set(r.get("risks") or [])
        if prof in low_ram_profiles and (
            r.get("guest_oom_killed")
            or "GUEST_OOM_KILLED" in risks
            or "UMA_OOM_RISK" in risks
        ):
            if "power" not in recs:
                recs.append("power")
        if prof in low_res_profiles and (
            "VIEWPORT_CLIP_RISK" in risks or "VIEWPORT_UNSCALED_RISK" in risks
        ):
            if "!lowres" not in recs:
                recs.append("!lowres")
    return recs


def summarize_matrix_row(
    profile: str,
    start_data: dict,
    step_data: dict | None,
    close_data: dict,
    relaunch_data: dict | None = None,
) -> dict:
    """Build a compact cross-profile QA matrix row from start/step/relaunch/close payloads."""
    fps = close_data.get("fps_summary") or (step_data or {}).get("fps_hud") or {}
    gs = close_data.get("gl_stats") or (step_data or {}).get("gl_stats") or {}
    est = close_data.get("estimated_hw_fps") or {}
    zram = close_data.get("zram_thrashing") or (step_data or {}).get("zram_thrashing") or {}
    aud = close_data.get("audio_summary") or {}
    hints = close_data.get("remediation_hints") or []
    risks = sorted({str(h["code"]) for h in hints if isinstance(h, dict) and h.get("code")})
    if int(close_data.get("shader_errors") or 0) > 0 and "SHADER_COMPILE_ERRORS" not in risks:
        risks.append("SHADER_COMPILE_ERRORS")

    relaunch_ok = None
    if isinstance(relaunch_data, dict):
        relaunch_ok = bool(relaunch_data.get("port_running"))

    row = {
        "profile": profile,
        "session_id": close_data.get("session_id") or start_data.get("session_id"),
        "warm_hit": bool(start_data.get("warm_hit")),
        "port_running": bool(start_data.get("port_running")),
        "hotkey_exit_ok": bool(close_data.get("hotkey_exit_ok")),
        "fps_avg": fps.get("avg"),
        "fps_p1_low": fps.get("p1_low"),
        "frametime_p99_ms": fps.get("frametime_p99_ms"),
        "est_hw_fps_aot": est.get("est_hw_fps_aot"),
        "est_hw_fps_jit": est.get("est_hw_fps_jit"),
        "draw_calls_avg": gs.get("draw_calls_avg"),
        "fbo_switches_avg": gs.get("fbo_switches_avg"),
        "uma_vram_peak_mb": gs.get("estimated_uma_vram_peak_mb"),
        "zram_thrash_risk": bool(zram.get("zram_thrash_risk")),
        "audio_audible": bool(aud.get("has_audible_signal")),
        "audio_underrun": bool(aud.get("audio_underrun_warning")),
        "shader_errors": int(close_data.get("shader_errors") or 0),
        "risks": risks,
        "report_path": close_data.get("report_path"),
        "trace_path": close_data.get("trace_path"),
    }
    if relaunch_ok is not None:
        row["relaunch_ok"] = relaunch_ok
    if isinstance(step_data, dict) and step_data.get("visual_sync") is not None:
        row["visual_sync"] = step_data["visual_sync"]
    if close_data.get("regression_diff") is not None:
        row["regression_diff"] = close_data["regression_diff"]
    row["ok"] = bool(
        row["port_running"]
        and row["hotkey_exit_ok"]
        and row["shader_errors"] == 0
        and (relaunch_ok is None or relaunch_ok)
        and close_data.get("guest_oom_killed") is None
        and not any(r in risks for r in ("UMA_OOM_RISK", "GUEST_OOM_KILLED", "DESKTOP_GL_CONTEXT_RISK", "EXFAT_COMPAT_RISK"))
    )
    if close_data.get("guest_oom_killed") is not None:
        row["guest_oom_killed"] = True
    return row


MATRIX_PRESETS: dict[str, list[str]] = {
    "all": ["r36s-archr", "h700-muos", "tsps-spruce", "rgvitapro-rocknix"],
    "1gb-strict": ["h700-muos", "r36s-archr"],
    "mid-high": ["tsps-spruce", "rgvitapro-rocknix"],
}


def call_bench_matrix(args: dict) -> dict:
    launch_script = args["launch_script"]
    preset_name = str(args.get("preset") or "").strip().lower()
    if preset_name:
        if preset_name not in MATRIX_PRESETS:
            raise ValueError(f"Unknown matrix preset '{preset_name}' (use: {', '.join(sorted(MATRIX_PRESETS))})")
        raw_profiles = list(MATRIX_PRESETS[preset_name])
    else:
        raw_profiles = args.get("profiles") or ["r36s-archr", "h700-muos", "tsps-spruce", "rgvitapro-rocknix"]
    if not isinstance(raw_profiles, list) or not raw_profiles or len(raw_profiles) > 6:
        raise ValueError("profiles must be a non-empty list of 1..6 profile IDs")
    profiles = [validate_profile(p) for p in raw_profiles]

    mode = args.get("mode", "accurate")
    if mode not in ("accurate", "smoke"):
        raise ValueError("mode must be 'accurate' or 'smoke'")
    boot_wait = float(args.get("boot_wait_sec", 6))
    env_b64 = encode_env_overrides(args.get("env"))
    source_path = args.get("source_path")
    path_on_worker = bool(args.get("path_on_worker", False))
    port_disk_single = args.get("port_disk")
    port_disks_map = args.get("port_disks") or {}
    if not isinstance(port_disks_map, dict):
        raise ValueError("port_disks must be an object mapping profile -> port_disk name")

    trace = str(args.get("trace") or "").strip()
    if trace and not re.match(r"^[a-zA-Z0-9_.:/~-]+$", trace):
        raise ValueError(f"Invalid trace reference: {trace}")
    actions = args.get("actions")
    action_str = validate_steps(actions) if actions else ""
    sync_visual = "1" if args.get("sync_visual", bool(trace)) else "0"
    visual_timeout = float(args.get("visual_timeout_sec", 12))
    visual_max_hamming = int(args.get("visual_max_hamming", 12))
    verify_relaunch = bool(args.get("verify_relaunch", False))
    baseline = str(args.get("baseline_report") or "").strip()
    if baseline and not re.match(r"^[a-zA-Z0-9_.:/~-]+$", baseline):
        raise ValueError(f"Invalid baseline_report: {baseline}")
    hw_ssh_target = str(args.get("hw_ssh_target") or "").strip()
    if hw_ssh_target and not re.match(r"^[a-zA-Z0-9._@-]+(?::\d+)?$", hw_ssh_target):
        raise ValueError(f"Invalid hw_ssh_target: {hw_ssh_target}")
    hw_cmd = str(args.get("hw_cmd") or "").strip()
    hw_compare_profile = str(args.get("hw_compare_profile") or "").strip()
    if hw_compare_profile:
        hw_compare_profile = validate_profile(hw_compare_profile)
    hw_duration = int(args.get("hw_duration_sec", 25))
    if not (5 <= hw_duration <= 180):
        raise ValueError("hw_duration_sec must be between 5 and 180")

    lint_results: dict[str, dict] = {}
    if args.get("run_lint", True) and source_path and not path_on_worker and Path(source_path).expanduser().is_dir():
        for prof in profiles:
            lr = lint_port_dir(source_path, profile=prof)
            lint_results[prof] = {
                "ok": lr["ok"],
                "max_glibc_limit": lr.get("max_glibc_limit"),
                "max_glibc_required": lr.get("max_glibc_required"),
                "errors": lr.get("errors", []),
                "warnings": lr.get("warnings", []),
            }

    need_upload = False
    for prof in profiles:
        if prof not in port_disks_map and not port_disk_single:
            if not source_path:
                raise ValueError(f"Profile '{prof}' needs source_path, port_disk, or port_disks['{prof}']")
            if not path_on_worker:
                need_upload = True

    staging_tgz = f"/dev/shm/mcp-matrix-{uuid.uuid4().hex}.tar.gz"
    uploaded = False
    rows: list[dict] = []
    try:
        if need_upload and source_path:
            stream_port_to_host(source_path, staging_tgz)
            uploaded = True

        for prof in profiles:
            pdisk = port_disks_map.get(prof) or port_disk_single
            if pdisk:
                if not DISK_RE.match(str(pdisk)):
                    raise ValueError(f"Invalid port_disk name for {prof}: {pdisk}")
                remote_archive = f"port_disk:{pdisk}"
            else:
                remote_archive = source_path if path_on_worker else staging_tgz

            sid = None
            try:
                start_data = run_remote_bench(
                    f"{BENCH_DIR}/session-ctl.sh start {shlex.quote(mode)} "
                    f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
                    f"{shlex.quote(str(boot_wait))} 300 {shlex.quote(prof)} none {shlex.quote(env_b64)} '' 0",
                    timeout=240,
                )
                sid = start_data.get("session_id")
                step_data = None
                if sid:
                    if trace:
                        step_data = run_remote_bench(
                            f"{BENCH_DIR}/session-ctl.sh replay {shlex.quote(sid)} {shlex.quote(trace)} "
                            f"none 0 full {sync_visual} {shlex.quote(str(visual_timeout))} {shlex.quote(str(visual_max_hamming))}",
                            timeout=300,
                        )
                    elif action_str:
                        step_data = run_remote_bench(
                            f"{BENCH_DIR}/session-ctl.sh step {shlex.quote(sid)} {shlex.quote(action_str)} none 0 full",
                            timeout=180,
                        )
                relaunch_data = None
                if sid and verify_relaunch:
                    relaunch_data = run_remote_bench(
                        f"{BENCH_DIR}/session-ctl.sh relaunch {shlex.quote(sid)} {shlex.quote(str(boot_wait))} none",
                        timeout=180,
                    )
                close_data = run_remote_bench(
                    f"{BENCH_DIR}/session-ctl.sh close {shlex.quote(sid)} 1 {shlex.quote(baseline)}",
                    timeout=90,
                ) if sid else {}
                sid = None
                rows.append(summarize_matrix_row(prof, start_data, step_data, close_data, relaunch_data))
            except Exception as exc:
                if sid:
                    try:
                        run_remote_bench(f"{BENCH_DIR}/session-ctl.sh close {shlex.quote(sid)} 0", timeout=60)
                    except Exception:
                        pass
                rows.append({"profile": prof, "ok": False, "error": str(exc)})
    finally:
        if uploaded:
            subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(staging_tgz)}"], capture_output=True)

    hardware_comparison = None
    if hw_ssh_target:
        hw_out = f"/dev/shm/pm-hw-matrix-{uuid.uuid4().hex}.json"
        hw_run_cmd = hw_cmd or f"cd /storage/roms/ports && ./{shlex.quote(launch_script)}"
        try:
            hw_shell = (
                f"{BENCH_DIR}/hw-ssh-run.sh --ssh {shlex.quote(hw_ssh_target)} "
                f"--duration {hw_duration} --glstats --telemetry-out {shlex.quote(hw_out)} "
                f"-- {shlex.quote(hw_run_cmd)} >/dev/null 2>&1; "
                f"cat {shlex.quote(hw_out)} 2>/dev/null || echo '{{\"ok\":false,\"error\":\"hw-ssh-run produced no telemetry\"}}'"
            )
            hw_data = run_remote_bench(f"bash -c {shlex.quote(hw_shell)}", timeout=hw_duration + 60)
            hw_gs = hw_data.get("gl_stats") if isinstance(hw_data.get("gl_stats"), dict) else {}
            hw_fps = hw_data.get("fps_summary") if isinstance(hw_data.get("fps_summary"), dict) else {}
            rows.append({
                "profile": f"hardware:{hw_ssh_target}",
                "ok": bool(hw_data.get("ok", True)) and bool(hw_gs or hw_fps),
                "hardware_ssh": True,
                "fps_avg": hw_fps.get("avg"),
                "draw_calls_avg": hw_gs.get("draw_calls_avg"),
                "fbo_switches_avg": hw_gs.get("fbo_switches_avg"),
                "uma_vram_peak_mb": hw_gs.get("estimated_uma_vram_peak_mb"),
                "risks": [],
            })
            cmp_prof = hw_compare_profile or (profiles[-1] if profiles else "")
            cmp_row = next((r for r in rows if r.get("profile") == cmp_prof and r.get("report_path")), None)
            if cmp_row:
                cmp_cmd = (
                    f"{BENCH_DIR}/calibrate-slot.py --compare-hw "
                    f"{shlex.quote(str(cmp_row['report_path']))} {shlex.quote(hw_out)}"
                )
                hardware_comparison = run_remote_bench(cmp_cmd, timeout=30)
        except Exception as exc:
            rows.append({"profile": f"hardware:{hw_ssh_target}", "ok": False, "hardware_ssh": True, "error": str(exc)})
        finally:
            subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(hw_out)}"], capture_output=True)

    summary = {
        "launch_script": launch_script,
        "profiles_tested": len(rows),
        "all_passed": all(r.get("ok") for r in rows) and all(v.get("ok", True) for v in lint_results.values()),
        "recommended_attr_reqs": recommend_attr_reqs(rows),
        "lint": lint_results if lint_results else None,
        "matrix": rows,
    }
    if hardware_comparison is not None:
        summary["hardware_comparison"] = hardware_comparison
    return {"content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False, indent=2)}], "isError": False}


