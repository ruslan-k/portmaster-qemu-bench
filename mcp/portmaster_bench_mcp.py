#!/usr/bin/env python3
"""Multi-profile, multi-threaded stdio MCP server for PortMaster QEMU + VirGL Handheld Test Bench (v4.15.0).

Device-agnostic `pm_*` tool suite optimized for both small indie ports and multi-GB Unity/Godot/GameMaker ports:
- Instant 0.1s CoW QMP SCSI hot-plug for cached multi-GB exFAT port disks (`port_disk`)
- Direct <4ms virtio-serial input + ~6ms local Unix VNC capture + Bullet-Time `freeze_on_think` (QMP stop/cont)
- Fast incremental hot-patching (`pm_session_patch`) without re-uploading gigabytes
- Hybrid QMP RAM / persistent `disk_state` checkpoints (`pm_session_checkpoint`)
- Profile-driven shader validation (`malioc:Mali-G31`, `malioc:Mali-G52`, `glslang:es`, `glslang`) & exit hotkeys
- Zero third-party Python dependencies.
"""
import base64
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from decompile_target import decompile_target
from lint_port import autofix_port_dir, lint_port_dir

SSH_TARGET = os.environ.get("PM_SSH_TARGET", "aoostar")
DISTROBOX = os.environ.get("PM_DISTROBOX", "pm-lab")
DEFAULT_PROFILE = os.environ.get("PM_DEFAULT_PROFILE", "rgvitapro-rocknix")
BENCH_DIR = os.environ.get("PM_BENCH_DIR", "~/pm-bench")

SSH_OPTS = [
    "ssh", "-T",
    "-o", "ConnectTimeout=8",
    "-o", "ControlMaster=auto",
    "-o", "ControlPath=/tmp/pm-bench-mcp-%C",
    "-o", "ControlPersist=600",
    "-o", "BatchMode=yes",
    SSH_TARGET,
]

STEP_RE = re.compile(
    r"^(?:@\d+ )?(?:sleep \d+(?:\.\d+)?"
    r"|capture"
    r"|wait_log [^\s;]+(?: \d+)?"
    r"|tap [A-Z0-9]+(?: \d+)?"
    r"|down [A-Z0-9]+"
    r"|up [A-Z0-9]+"
    r"|chord [A-Z0-9]+ [A-Z0-9]+(?: \d+)?"
    r"|stick [LR] -?\d+ -?\d+(?: \d+)?"
    r"|trigger [LR] \d+(?: \d+)?"
    r"|dpad -?[01] -?[01](?: \d+)?"
    r"|key [A-Za-z0-9]+(?: \d+)?"
    r"|kdown [A-Za-z0-9]+"
    r"|kup [A-Za-z0-9]+"
    r"|mouse_move \d+ \d+"
    r"|mouse_click \d+ \d+"
    r"|mouse_rclick(?: \d+ \d+)?"
    r"|mouse_wheel -?\d+"
    r"|reset)$"
)
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
DISK_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
SID_RE = re.compile(r"^(?:[a-z0-9][a-z0-9_-]{1,31}:)?s\d+-[a-f0-9]+$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

write_lock = threading.Lock()
executor = concurrent.futures.ThreadPoolExecutor(max_workers=6)


def send_msg(payload: dict) -> None:
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    with write_lock:
        sys.stdout.write(line)
        sys.stdout.flush()


def validate_profile(profile: str | None) -> str:
    p = (profile or DEFAULT_PROFILE).strip()
    if not PROFILE_RE.match(p):
        raise ValueError(f"Invalid profile name: {p}")
    return p


def validate_frame_mode(mode: str | None) -> str:
    m = (mode or "compact").strip()
    if m not in ("compact", "full", "none", "strip"):
        raise ValueError("frame_mode must be 'compact', 'full', 'none', or 'strip'")
    return m


def validate_steps(steps: list[str]) -> str:
    cleaned = []
    for st in steps:
        s = st.strip()
        if not STEP_RE.match(s):
            raise ValueError(f"Unsupported action syntax: {st}")
        cleaned.append(s)
    return "; ".join(cleaned)


def encode_env_overrides(env_map: dict | None) -> str:
    if not env_map:
        return ""
    lines = []
    for k, v in env_map.items():
        if not ENV_KEY_RE.match(str(k)):
            raise ValueError(f"Invalid env var name: {k}")
        lines.append(f"export {k}={shlex.quote(str(v))}")
    return base64.b64encode(("\n".join(lines) + "\n").encode("utf-8")).decode("ascii")


def stream_port_to_host(source_path: str, remote_tgz: str) -> None:
    src = Path(source_path).expanduser().resolve()
    if not src.exists():
        raise FileNotFoundError(f"Path not found: {src}")

    if src.is_dir():
        tar_proc = subprocess.Popen(
            ["tar", "-C", str(src), "-czf", "-", "."],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        ssh_proc = subprocess.run(
            SSH_OPTS + [f"cat > {shlex.quote(remote_tgz)}"],
            stdin=tar_proc.stdout,
            capture_output=True,
            text=True,
        )
        tar_proc.stdout.close()
        tar_err = tar_proc.stderr.read().decode("utf-8", errors="replace")
        if tar_proc.wait() != 0 or ssh_proc.returncode != 0:
            raise RuntimeError(f"Upload failed: {tar_err} {ssh_proc.stderr}")
    else:
        with src.open("rb") as f:
            ssh_proc = subprocess.run(
                SSH_OPTS + [f"cat > {shlex.quote(remote_tgz)}"],
                stdin=f,
                capture_output=True,
                text=True,
            )
            if ssh_proc.returncode != 0:
                raise RuntimeError(f"Upload failed: {ssh_proc.stderr}")


def format_frame_response(data: dict) -> dict:
    frame_b64 = data.pop("frame_b64", "")
    frame_mime = data.pop("frame_mime", "image/png")
    content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]
    if frame_b64:
        content.append({"type": "image", "data": frame_b64, "mimeType": frame_mime})
    return {"content": content, "isError": False}


def run_remote_bench(script_args: str, timeout: int = 180) -> dict:
    cmd = f"distrobox enter {shlex.quote(DISTROBOX)} -- {script_args}" if DISTROBOX else script_args
    res = subprocess.run(SSH_OPTS + [cmd], capture_output=True, text=True, timeout=timeout)
    if res.returncode != 0:
        raise RuntimeError(f"Remote error (code {res.returncode}): {res.stderr.strip() or res.stdout.strip()}")
    out = res.stdout.strip()
    idx = out.find("{")
    if idx > 0:
        out = out[idx:]
    return json.loads(out)


def call_list_profiles() -> dict:
    data = run_remote_bench(f"{BENCH_DIR}/session-ctl.sh profiles", timeout=30)
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_calibrate_profile(args: dict) -> dict:
    profile = validate_profile(args["profile"])
    preset = str(args.get("preset") or "game_engine")
    if preset not in ("game_engine", "balanced", "vector_heavy", "logic_heavy"):
        raise ValueError(f"Invalid calibration preset: {preset}")
    verify = "1" if args.get("verify", True) else "0"
    fp_arg = str(args.get("fingerprint_path") or "")
    if fp_arg and not re.match(r"^[a-zA-Z0-9_./~-]+$", fp_arg):
        raise ValueError(f"Invalid fingerprint_path: {fp_arg}")
    cmd = (
        f"{BENCH_DIR}/session-ctl.sh calibrate "
        f"{shlex.quote(profile)} {shlex.quote(preset)} {verify} {shlex.quote(fp_arg)}"
    )
    data = run_remote_bench(cmd, timeout=300)
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_lint_port(args: dict) -> dict:
    profile = args.get("profile")
    if profile:
        profile = validate_profile(profile)
    max_glibc = args.get("max_glibc")
    autofix = bool(args.get("autofix", False))
    dry_run = bool(args.get("dry_run", True))
    case_mismatches = args.get("case_mismatches")
    if case_mismatches is not None and not isinstance(case_mismatches, list):
        raise ValueError("case_mismatches must be a list of {requested, actual} objects")
    af_res = None
    if autofix:
        af_res = autofix_port_dir(args["source_path"], dry_run=dry_run, case_mismatches=case_mismatches)
    report = lint_port_dir(args["source_path"], max_glibc=str(max_glibc) if max_glibc else None, profile=profile)
    if af_res is not None:
        report["autofix"] = af_res
    return {"content": [{"type": "text", "text": json.dumps(report, ensure_ascii=False, indent=2)}], "isError": False}


def call_pool_status(args: dict) -> dict:
    prof = args.get("profile")
    if prof:
        prof = validate_profile(prof)
        data = run_remote_bench(f"{BENCH_DIR}/session-ctl.sh status {shlex.quote(prof)}", timeout=20)
    else:
        data = run_remote_bench(f"{BENCH_DIR}/session-ctl.sh status", timeout=20)
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_session_start(args: dict) -> dict:
    launch_script = args["launch_script"]
    profile = validate_profile(args.get("profile"))
    mode = args.get("mode", "accurate")
    if mode not in ("accurate", "smoke"):
        raise ValueError("mode must be 'accurate' or 'smoke'")
    boot_wait = float(args.get("boot_wait_sec", 5))
    lease_ttl = int(args.get("lease_ttl_sec", 600))
    frame_mode = validate_frame_mode(args.get("frame_mode", "compact"))
    env_map = dict(args.get("env") or {})
    diag_trace = str(args.get("diag_trace") or "").strip()
    if diag_trace:
        if diag_trace not in ("ld", "syscalls"):
            raise ValueError("diag_trace must be 'ld' or 'syscalls'")
        env_map["PM_DIAG_TRACE"] = diag_trace
    env_b64 = encode_env_overrides(env_map)
    port_disk = args.get("port_disk")
    checkpoint = (args.get("checkpoint") or "").strip()
    if checkpoint and not DISK_RE.match(checkpoint):
        raise ValueError(f"Invalid checkpoint name: {checkpoint}")
    freeze_after = "1" if args.get("freeze_on_think", False) else "0"
    strict_raw = args.get("strict_input", False)
    if isinstance(strict_raw, bool):
        strict_arg = "1" if strict_raw else "0"
    else:
        strict_arg = str(strict_raw or "0").strip()
        if strict_arg and strict_arg not in ("0", "1", "true", "false", "retrogame", "muos", "h700", "rg40xxh", "r36s"):
            raise ValueError(f"Invalid strict_input persona: {strict_arg}")
    path_on_worker = bool(args.get("path_on_worker", False))

    staging_tgz = f"/dev/shm/mcp-upload-{uuid.uuid4().hex}.tar.gz"
    uploaded = False
    try:
        if port_disk:
            if not DISK_RE.match(port_disk):
                raise ValueError(f"Invalid port_disk name: {port_disk}")
            remote_archive = f"port_disk:{port_disk}"
        else:
            source_path = args.get("source_path")
            if not source_path:
                raise ValueError("Either 'source_path' or 'port_disk' must be provided")
            if path_on_worker:
                remote_archive = source_path
            else:
                stream_port_to_host(source_path, staging_tgz)
                remote_archive = staging_tgz
                uploaded = True

        data = run_remote_bench(
            f"{BENCH_DIR}/session-ctl.sh start {shlex.quote(mode)} "
            f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
            f"{shlex.quote(str(boot_wait))} {shlex.quote(str(lease_ttl))} "
            f"{shlex.quote(profile)} {shlex.quote(frame_mode)} {shlex.quote(env_b64)} "
            f"{shlex.quote(checkpoint)} {shlex.quote(freeze_after)} {shlex.quote(strict_arg)}",
            timeout=240,
        )
        return format_frame_response(data)
    finally:
        if uploaded:
            subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(staging_tgz)}"], capture_output=True)


def call_session_step(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    action_str = validate_steps(args["actions"])
    frame_mode = validate_frame_mode(args.get("frame_mode", "compact"))
    freeze_after = "1" if args.get("freeze_on_think", False) else "0"
    telemetry = (args.get("telemetry") or "full").strip()
    if telemetry not in ("full", "fast"):
        raise ValueError("telemetry must be 'full' or 'fast'")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh step {shlex.quote(sid)} {shlex.quote(action_str)} "
        f"{shlex.quote(frame_mode)} {shlex.quote(freeze_after)} {shlex.quote(telemetry)}",
        timeout=120,
    )
    return format_frame_response(data)


def call_session_replay(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    trace = str(args.get("trace") or "latest").strip()
    if not trace or not re.match(r"^[a-zA-Z0-9_.:/~-]+$", trace):
        raise ValueError(f"Invalid trace reference: {trace}")
    frame_mode = validate_frame_mode(args.get("frame_mode", "compact"))
    freeze_after = "1" if args.get("freeze_on_think", False) else "0"
    telemetry = (args.get("telemetry") or "full").strip()
    if telemetry not in ("full", "fast"):
        raise ValueError("telemetry must be 'full' or 'fast'")
    sync_visual = "1" if args.get("sync_visual", False) else "0"
    visual_timeout = float(args.get("visual_timeout_sec", 12))
    visual_max_hamming = int(args.get("visual_max_hamming", 12))
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh replay {shlex.quote(sid)} {shlex.quote(trace)} "
        f"{shlex.quote(frame_mode)} {shlex.quote(freeze_after)} {shlex.quote(telemetry)} "
        f"{sync_visual} {shlex.quote(str(visual_timeout))} {shlex.quote(str(visual_max_hamming))}",
        timeout=300,
    )
    return format_frame_response(data)


def call_session_checkpoint(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    action = (args.get("action") or "list").strip()
    if action not in ("save", "load", "list", "delete"):
        raise ValueError("action must be 'save', 'load', 'list', or 'delete'")
    name = (args.get("name") or "").strip()
    if action in ("save", "load", "delete"):
        if not name or not DISK_RE.match(name):
            raise ValueError(f"Invalid checkpoint name: {name}")
    relaunch = "1" if args.get("relaunch", True) else "0"
    boot_wait = float(args.get("boot_wait_sec", 5))
    frame_mode = validate_frame_mode(args.get("frame_mode", "compact"))
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh checkpoint {shlex.quote(sid)} {shlex.quote(action)} "
        f"{shlex.quote(name)} {shlex.quote(relaunch)} {shlex.quote(str(boot_wait))} {shlex.quote(frame_mode)}",
        timeout=120,
    )
    return format_frame_response(data) if "frame_b64" in data else {
        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}],
        "isError": False,
    }


def call_session_patch(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    source_path = args["source_path"]
    staging_tgz = f"/dev/shm/mcp-patch-{uuid.uuid4().hex}.tar.gz"
    try:
        stream_port_to_host(source_path, staging_tgz)
        data = run_remote_bench(
            f"{BENCH_DIR}/session-ctl.sh patch {shlex.quote(sid)} {shlex.quote(staging_tgz)}",
            timeout=90,
        )
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}
    finally:
        subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(staging_tgz)}"], capture_output=True)


def call_session_exec(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    cmd_b64 = base64.b64encode(args["command"].encode("utf-8")).decode("ascii")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh exec {shlex.quote(sid)} {shlex.quote(cmd_b64)}",
        timeout=60,
    )
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_session_inspect(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    kind = args.get("kind", "ps")
    if kind == "passes":
        return call_inspect_frame_passes(args)
    if kind == "hang":
        return call_debug_hang(args)
    if kind not in ("ps", "maps", "psi", "log", "audio", "video", "saves", "input"):
        raise ValueError("Unsupported inspect kind")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh inspect {shlex.quote(sid)} {shlex.quote(kind)}",
        timeout=45,
    )
    return format_frame_response(data)


def call_inspect_frame_passes(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh inspect-passes {shlex.quote(sid)}",
        timeout=30,
    )
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_debug_hang(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh debug-hang {shlex.quote(sid)}",
        timeout=45,
    )
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_decompile_target(args: dict) -> dict:
    port_dir = args["port_dir"]
    target = args["target"]
    max_lines = int(args.get("max_lines", 90))
    data = decompile_target(port_dir, target, max_lines)
    return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}


def call_session_relaunch(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    boot_wait = float(args.get("boot_wait_sec", 5))
    frame_mode = validate_frame_mode(args.get("frame_mode", "compact"))
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh relaunch {shlex.quote(sid)} {shlex.quote(str(boot_wait))} {shlex.quote(frame_mode)}",
        timeout=120,
    )
    return format_frame_response(data)


def call_session_close(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    test_exit = "1" if args.get("test_hotkey_exit", True) else "0"
    baseline = str(args.get("baseline_report") or "").strip()
    if baseline and not re.match(r"^[a-zA-Z0-9_.:/~-]+$", baseline):
        raise ValueError(f"Invalid baseline_report: {baseline}")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh close {shlex.quote(sid)} {test_exit} {shlex.quote(baseline)}",
        timeout=60,
    )
    return format_frame_response(data)


def call_batch_test(args: dict) -> dict:
    source_path = args.get("source_path")
    port_disk = args.get("port_disk")
    launch_script = args["launch_script"]
    profile = validate_profile(args.get("profile"))
    mode = args.get("mode", "accurate")
    if mode not in ("accurate", "smoke"):
        raise ValueError("mode must be 'accurate' or 'smoke'")
    path_on_worker = bool(args.get("path_on_worker", False))
    verify_relaunch = "1" if args.get("verify_relaunch", False) else "0"
    tcg_profile = str(args.get("tcg_profile") or "").strip()
    if tcg_profile and tcg_profile not in ("rk3326-cache", "hotblocks"):
        raise ValueError("tcg_profile must be 'rk3326-cache' or 'hotblocks'")

    staging_tgz = f"/dev/shm/mcp-upload-{uuid.uuid4().hex}.tar.gz"
    uploaded = False
    try:
        if port_disk:
            if not DISK_RE.match(str(port_disk)):
                raise ValueError(f"Invalid port_disk name: {port_disk}")
            remote_archive = f"port_disk:{port_disk}"
        else:
            if not source_path:
                raise ValueError("Either 'source_path' or 'port_disk' must be provided")
            if path_on_worker:
                remote_archive = source_path
            else:
                stream_port_to_host(source_path, staging_tgz)
                remote_archive = staging_tgz
                uploaded = True

        if tcg_profile:
            trace = str(args.get("trace") or "").strip()
            if trace and not re.match(r"^[a-zA-Z0-9_.:/~-]+$", trace):
                raise ValueError(f"Invalid trace reference: {trace}")
            boot_wait = float(args.get("boot_wait_sec", 5))
            run_sec = float(args.get("run_sec", 4))
            data = run_remote_bench(
                f"{BENCH_DIR}/session-ctl.sh profile-tcg {shlex.quote(profile)} "
                f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
                f"{shlex.quote(tcg_profile)} {shlex.quote(trace)} "
                f"{shlex.quote(str(boot_wait))} {shlex.quote(str(run_sec))}",
                timeout=240,
            )
            return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}

        steps = args.get("input_sequence") or [
            "sleep 6", "tap START 150", "sleep 2", "tap A 150", "sleep 5"
        ]
        input_script = validate_steps(steps)
        data = run_remote_bench(
            f"{BENCH_DIR}/pool-run-mcp.sh {shlex.quote(mode)} "
            f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
            f"{shlex.quote(input_script)} {shlex.quote(profile)} {verify_relaunch}",
            timeout=300 if verify_relaunch == "1" else 240,
        )
        frames = data.pop("frames_b64", [])
        content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]
        for b64_img in frames:
            if b64_img:
                content.append({"type": "image", "data": b64_img, "mimeType": "image/png"})
        return {"content": content, "isError": False}
    finally:
        if uploaded:
            subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(staging_tgz)}"], capture_output=True)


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

    summary = {
        "launch_script": launch_script,
        "profiles_tested": len(rows),
        "all_passed": all(r.get("ok") for r in rows) and all(v.get("ok", True) for v in lint_results.values()),
        "lint": lint_results if lint_results else None,
        "matrix": rows,
    }
    return {"content": [{"type": "text", "text": json.dumps(summary, ensure_ascii=False, indent=2)}], "isError": False}


PROFILE_PROP = {
    "type": "string",
    "description": (
        "Target handheld/CFW profile ID (e.g. 'r36s-archr' for R36S 640x480 Arch-R, "
        "'rgvitapro-rocknix' for Anbernic RG Vita PRO 1920x1080 ROCKNIX, or any custom profile). "
        f"Defaults to '{DEFAULT_PROFILE}'."
    ),
    "default": DEFAULT_PROFILE,
}

FRAME_MODE_PROP = {
    "type": "string",
    "enum": ["compact", "full", "none", "strip"],
    "default": "compact",
    "description": "'compact' (960px JPEG ~50KB), 'full' (native lossless PNG), 'strip' (2x2 labeled storyboard contact sheet for compound action macros), or 'none' (skip frame capture).",
}

TOOLS = [
    {
        "name": "pm_list_profiles",
        "description": (
            "List all configured handheld/CFW QEMU profiles on the worker host (CPU, RAM, display resolution, "
            "shader validator, exit hotkey, calibration fidelity, golden image readiness, warm READY slots), "
            "cached instant-mount multi-GB port disks, and saved checkpoints."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pm_calibrate_profile",
        "description": (
            "Run closed-loop Hardware-Twin auto-calibration (host/calibrate-slot.py) against a physical device's "
            "profiles/<profile>/fingerprint.json: solves sub-frame 4ms cgroup v2 cpu.max quotas per cluster via "
            "Amdahl harmonic scoring + damped secant iterations, computes exact QEMU -m RAM minus UMA VRAM tax, "
            "tunes microSD throttling, writes host-local ~/.cache/portmaster-bench/<host-id>/<profile>-<hash>.cal.env, "
            "and reports calibration_fidelity."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {
                    "type": "string",
                    "description": "Target handheld profile ID (e.g. 'r36s-archr', 'rgvitapro-rocknix').",
                },
                "preset": {
                    "type": "string",
                    "enum": ["game_engine", "balanced", "vector_heavy", "logic_heavy"],
                    "default": "game_engine",
                    "description": "CPU Amdahl harmonic weighting preset: game_engine (default; avoids L3/NEON false throttling and uses pm-probe-2.0 ptr_chase/indirect/fp_phys when present), balanced, vector_heavy, logic_heavy.",
                },
                "verify": {
                    "type": "boolean",
                    "default": True,
                    "description": "Re-boot calibration slot with the generated .cal.env and verify CPU/RAM/SD tolerances.",
                },
                "fingerprint_path": {
                    "type": "string",
                    "description": "Optional explicit path to fingerprint.json on the worker host (defaults to profiles/<profile>/fingerprint.json).",
                },
            },
            "required": ["profile"],
        },
    },
    {
        "name": "pm_lint_port",
        "description": (
            "Fast local pre-flight PortMaster packaging check before VM boot: CRLF/BOM line endings, symlinks, "
            "exFAT/FAT32 illegal filename chars and case collisions, shellcheck -S error, control.txt/get_controls/"
            "SDL_GAMECONTROLLERCONFIG/pm_finish, muOS/non-systemd/pure-ALSA portability audit, gptokeyb/gptokeyb2 "
            "background '&' / -c .gptk path / 15-byte comm audit, hardcoded dual-SD paths, ELF architecture/SONAMEs/"
            "unresolved DT_NEEDED/RPATH/forbidden GPU libs/bundled libSDL2 rotation risk/GLIBC ceiling, port.json "
            "attr.runtime/arch cross-check, gameinfo.xml, screenshot, and 90MB limit. "
            "Pass autofix=True (default dry_run=True; set dry_run=False to apply) to deterministically strip BOM/CRLF, "
            "remove hardcoded build-host RPATH via patchelf, and apply two-step case renames from case_mismatches."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Local directory of the unpacked port."},
                "profile": {
                    "type": "string",
                    "description": "Optional target handheld profile ID (e.g. 'r36s-archr', 'h700-muos', 'tsps-spruce', 'rgvitapro-rocknix') to auto-select MAX_GLIBC_VER from profile.env.",
                },
                "max_glibc": {
                    "type": "string",
                    "description": "Optional explicit GLIBC version ceiling overriding profile MAX_GLIBC_VER (default '2.36' when neither profile nor max_glibc is set).",
                },
                "autofix": {
                    "type": "boolean",
                    "default": False,
                    "description": "Run deterministic safe autofix (BOM/CRLF strip, host RPATH removal via patchelf, two-step case_mismatches rename).",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": True,
                    "description": "When autofix=True, preview planned fixes without modifying files (set dry_run=False to apply).",
                },
                "case_mismatches": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "requested": {"type": "string"},
                            "actual": {"type": "string"},
                        },
                        "required": ["requested", "actual"],
                    },
                    "description": "Optional list of {requested, actual} case mismatches (e.g. from gl_stats.exfat_case_mismatches) for safe two-step case rename.",
                },
            },
            "required": ["source_path"],
        },
    },
    {
        "name": "pm_pool_status",
        "description": "Show warm ready QEMU slots across all device profiles (or a single profile), active session IDs, and free /dev/shm.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Optional profile filter (omit to show all profiles)."},
            },
        },
    },
    {
        "name": "pm_session_start",
        "description": (
            "Claim a pre-warmed handheld QEMU + VirGL slot in interactive mode (e.g. 'rgvitapro-rocknix' 1920x1080, "
            "'r36s-archr' 640x480, or any custom profile), deploy via tar archive OR instant 0.1s CoW hot-plug "
            "`port_disk` (for multi-GB games), optionally inject `env` overrides (e.g. UA_FPS=1) or a saved `checkpoint`, "
            "launch the port, and return session_id + telemetry + preview frame."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Local directory or .tar.gz path (omit when using port_disk)."},
                "port_disk": {"type": "string", "description": "Name of cached read-only exFAT port disk on worker host (e.g. 'ninesols-rgvitapro') for 0.1s CoW hot-plug."},
                "launch_script": {"type": "string", "description": "Launcher script filename, e.g. 'Nine Sols.sh'."},
                "profile": PROFILE_PROP,
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "boot_wait_sec": {"type": "number", "default": 5},
                "lease_ttl_sec": {"type": "integer", "default": 600},
                "frame_mode": FRAME_MODE_PROP,
                "env": {"type": "object", "description": "Optional runtime env overrides (e.g. {\"UA_FPS\":\"1\"})."},
                "checkpoint": {"type": "string", "description": "Optional saved disk_state checkpoint name to pre-inject (saves + shader cache + configs) before launch."},
                "freeze_on_think": {"type": "boolean", "default": False, "description": "If true, pause VM virtual clock (QMP stop) immediately after boot_wait so agent thinking consumes 0ms game time."},
                "diag_trace": {"type": "string", "enum": ["ld", "syscalls"], "description": "Optional early-crash diagnostic mode: 'ld' (glibc LD_DEBUG=libs,bindings) or 'syscalls' (strace -f on file/process/ioctl/mmap), surfaced in pm_session_inspect(kind='log')."},
                "strict_input": {"description": "Strict non-Xbox BUS_HOST controller test: pass true (uses profile non-Xbox persona) or explicit persona ('retrogame', 'muos', 'h700', 'rg40xxh'). Injects SDL mapping ONLY into PortMaster control.txt and unsets global SDL_GAMECONTROLLERCONFIG so launchers missing $sdl_controllerconfig fail immediately."},
                "path_on_worker": {"type": "boolean", "default": False, "description": "If true, `source_path` refers to an archive path already residing on the worker host."},
            },
            "required": ["launch_script"],
        },
    },
    {
        "name": "pm_session_step",
        "description": (
            "Send gamepad/trigger/stick/keyboard/mouse actions via direct <1ms QEMU virtio-serial (zero SSH!) "
            "with optional Bullet-Time VM pause (`freeze_on_think: true` via QMP stop/cont) and zero-SSH `telemetry: 'fast'` mode. "
            "Supports sequential actions AND millisecond simultaneous multi-finger timeline macros (`@<ms> <action>`, e.g. "
            "'@0 stick L 32000 0', '@150 tap A 220', '@280 tap R2 120', '@400 capture'). "
            "Standard actions: 'tap BTN [ms]', 'down BTN', 'up BTN', 'chord B1 B2 [ms]', "
            "'stick L|R x y [ms]', 'trigger L|R 0..255 [ms]', 'dpad x y [ms]', "
            "'key NAME [ms]', 'kdown NAME', 'kup NAME', 'mouse_move x y', 'mouse_click x y', "
            "'mouse_rclick [x y]', 'mouse_wheel delta', 'capture' (2x2 storyboard), 'wait_log REGEX [timeout_sec]', 'reset', 'sleep sec'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "actions": {"type": "array", "items": {"type": "string"}},
                "frame_mode": FRAME_MODE_PROP,
                "freeze_on_think": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bullet-Time mode: resume VM (QMP cont) for actions, capture frame, then immediately freeze VM (QMP stop) so game clock stands still while agent thinks.",
                },
                "telemetry": {
                    "type": "string",
                    "enum": ["full", "fast"],
                    "default": "full",
                    "description": "'fast' = 100% zero-SSH (~35ms host overhead: virtio-serial + VNC frame + host WAV RMS); 'full' = includes guest RAM/process/log_delta.",
                },
            },
            "required": ["session_id", "actions"],
        },
    },
    {
        "name": "pm_session_replay",
        "description": (
            "Deterministically replay a previously recorded session input trace (*.trace.json automatically saved on "
            "pm_session_close) over direct <1ms virtio-serial for repeatable A/B optimization diffs (pair with "
            "pm_session_close(baseline_report='latest')) or cross-profile QA (e.g. trace='rgvitapro-rocknix:latest'). "
            "Set sync_visual=True for cross-profile replays so each step waits for its recorded 64-bit frame dHash anchor "
            "before injecting buttons (prevents early inputs on slower CPUs like r36s-archr)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "trace": {
                    "type": "string",
                    "default": "latest",
                    "description": "Trace to replay: 'latest' (previous run of same launcher/profile), '<other_profile>:latest' (cross-profile replay), a prior session_id, or an explicit .trace.json path on the worker host.",
                },
                "frame_mode": FRAME_MODE_PROP,
                "freeze_on_think": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, freeze VM (QMP stop) immediately after replay finishes.",
                },
                "telemetry": {
                    "type": "string",
                    "enum": ["full", "fast"],
                    "default": "full",
                },
                "sync_visual": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, wait before each replayed step until the live frame's 64-bit dHash matches visual_anchor_dhash (ideal for cross-profile replay across different CPU speeds).",
                },
                "visual_timeout_sec": {
                    "type": "number",
                    "default": 12,
                    "description": "Maximum seconds to wait per visual dHash anchor when sync_visual=True.",
                },
                "visual_max_hamming": {
                    "type": "integer",
                    "default": 12,
                    "description": "Maximum 64-bit dHash Hamming distance (0..64, default 12) counted as a visual match.",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_session_checkpoint",
        "description": (
            "Save, load, list, or delete gameplay checkpoints. Tries instant QMP VM RAM+device snapshot (`savevm`/`loadvm`) first, "
            "and automatically falls back on VirGL sessions to persistent `disk_state` checkpoints (all exFAT saves, shader caches "
            "like `ua_progcache`, `shared_prefs`, and patched configs — reusable across future sessions via `pm_session_start(checkpoint=...)`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "action": {"type": "string", "enum": ["save", "load", "list", "delete"], "default": "list"},
                "name": {"type": "string", "description": "Checkpoint name (required for save/load/delete), e.g. 'ninesols_village'."},
                "relaunch": {"type": "boolean", "default": True, "description": "On disk_state load, cleanly relaunch port into restored saves/cache."},
                "boot_wait_sec": {"type": "number", "default": 5},
                "frame_mode": FRAME_MODE_PROP,
            },
            "required": ["session_id", "action"],
        },
    },
    {
        "name": "pm_session_patch",
        "description": (
            "Hot-patch changed files (directory or .tar.gz overlay relative to the profile's ports directory) into an active "
            "session in <0.5s without re-uploading multi-GB assets. Follow with pm_session_relaunch to test immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "source_path": {"type": "string", "description": "Local patch directory or .tar.gz overlay."},
            },
            "required": ["session_id", "source_path"],
        },
    },
    {
        "name": "pm_session_exec",
        "description": "Run a fast diagnostic shell command inside a live session guest VM without capturing a video frame.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "command": {"type": "string"},
            },
            "required": ["session_id", "command"],
        },
    },
    {
        "name": "pm_session_inspect",
        "description": (
            "Inspect a running handheld QEMU session without sending input: "
            "'ps' (RSS/CPU), 'maps' (.so/gl4es/unity), 'psi' (memory pressure), 'log' (/tmp/port.log + port log.txt + LD_DEBUG/strace), "
            "'audio' (ALSA status + live WAV RMS dBFS), 'video' (native resolution bbox + 300ms motion), "
            "'saves' (bind mounts + exFAT writes + $HOME leaks), 'input' (gptokeyb + evdev/uinput holders), "
            "'passes' (one-shot SIGUSR1 GLES FBO / Vulkan VkRenderPass breakdown with caller module+0xRVA), "
            "'hang' (per-thread wchan, guest gdb -batch bt, gdb.sock, and resolved .crash.json / box64 crash report)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["ps", "maps", "psi", "log", "audio", "video", "saves", "input", "passes", "hang"],
                    "default": "ps",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_decompile_target",
        "description": (
            "Local headless targeted decompilation & search router for closed-source ports: takes a local `port_dir` and "
            "either an address/symbol ('libgame.so+0x42f10', 'libil2cpp.so+0x8b4210', 'Assembly-CSharp.dll::Player.Update') "
            "OR a search selector ('[file::]str:<pattern>' for string + xref lookup, '[file::]xref:<symbol_or_hex>' for "
            "callers of glReadPixels / function RVAs). Native ELF targets also return exact PT_LOAD `file_offset_hex` and "
            "16-byte `orig_bytes_hex` for verified binary patching. Routes to r2/rizin + ghidra (`pdg`), `ilspycmd`, "
            "`Il2CppDumper`, or `objdump`."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port_dir": {"type": "string", "description": "Local path to unpacked port directory (or directly to the binary/DLL)."},
                "target": {"type": "string", "description": "Target 'module+0xRVA', 'Assembly.dll::Type.Method', '[file::]str:<pattern>', or '[file::]xref:<symbol_or_hex>'."},
                "max_lines": {"type": "integer", "default": 90, "description": "Maximum output lines (10..400, default 90)."},
            },
            "required": ["port_dir", "target"],
        },
    },
    {
        "name": "pm_session_relaunch",
        "description": (
            "Exit the running port via the profile's EXIT_HOTKEY (e.g. SELECT+START or GUIDE+START), audit teardown "
            "(orphans/squashfs/$HOME leaks), and relaunch inside the SAME session and exFAT disk (preserving hot-patches, "
            "env overrides, and saves)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "boot_wait_sec": {"type": "number", "default": 5},
                "frame_mode": FRAME_MODE_PROP,
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_session_close",
        "description": (
            "Close an interactive handheld QEMU session: measure final live audio, test EXIT_HOTKEY exit, "
            "run teardown audit, validate captured guest GLES shaders via the profile's SHADER_VALIDATOR "
            "(malioc / glslangValidator), save a compact report JSON, optionally compute A/B regression_diff "
            "against baseline_report ('latest', previous session_id, or worker .json path), and destroy the VM "
            "so warm-poold automatically replenishes the slot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "test_hotkey_exit": {"type": "boolean", "default": True},
                "baseline_report": {
                    "type": "string",
                    "description": "Optional baseline report for A/B regression_diff: 'latest' (previous run of same launcher/profile), a prior session_id, or an explicit .json path on the worker host.",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_test_port",
        "description": (
            "One-shot batch test on a warm handheld QEMU slot: deploy port, execute input_sequence, capture 3 PNGs "
            "(boot, ingame, after EXIT_HOTKEY exit), audio RMS, memory/OOM stats, GLES shader diagnostics, and "
            "optional verify_relaunch idempotency + save-leak check. Set `tcg_profile` ('rk3326-cache' or 'hotblocks') "
            "to run an ephemeral cold-slot QEMU TCG plugin profiling pass returning ASLR-resolved `module+0xRVA` hotspots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string"},
                "port_disk": {"type": "string", "description": "Optional cached read-only exFAT port_disk name (supported when tcg_profile is set)."},
                "launch_script": {"type": "string"},
                "profile": PROFILE_PROP,
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "input_sequence": {"type": "array", "items": {"type": "string"}},
                "path_on_worker": {"type": "boolean", "default": False},
                "verify_relaunch": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, audit exFAT saves / $HOME leaks after first exit and perform a second launch + exit check to catch non-idempotent launch scripts.",
                },
                "tcg_profile": {
                    "type": "string",
                    "enum": ["rk3326-cache", "hotblocks"],
                    "description": "Run an ephemeral cold slot with QEMU libcache.so (256 KB L2 RK3326 model) or libhotblocks.so and resolve hotspots against /proc/<pid>/maps into module+0xRVA.",
                },
                "trace": {"type": "string", "description": "Optional recorded trace reference replayed during tcg_profile runs (e.g. 'latest')."},
                "boot_wait_sec": {"type": "number", "default": 5},
                "run_sec": {"type": "number", "default": 4},
            },
            "required": ["launch_script"],
        },
    },
    {
        "name": "pm_bench_matrix",
        "description": (
            "High-level cross-profile compatibility matrix runner: runs static pm_lint_port once (for local directories), "
            "then sequentially executes start -> replay/actions -> optional relaunch -> close across a list of handheld "
            "profiles (e.g. ['r36s-archr', 'tsps-spruce', 'rgvitapro-rocknix']) respecting high-cores.lock, returning a "
            "compact per-profile compatibility table (FPS, p99, est HW FPS, peak UMA VRAM, ZRAM thrashing, risks)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "launch_script": {"type": "string", "description": "Launcher script filename, e.g. 'Corpse Party.sh'."},
                "preset": {
                    "type": "string",
                    "enum": ["all", "1gb-strict", "mid-high"],
                    "description": "Optional profile preset shorthand: 'all' (r36s-archr, h700-muos, tsps-spruce, rgvitapro-rocknix), '1gb-strict' (h700-muos zram=0 + r36s-archr), or 'mid-high' (tsps-spruce + rgvitapro-rocknix).",
                },
                "profiles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["r36s-archr", "h700-muos", "tsps-spruce", "rgvitapro-rocknix"],
                    "description": "Ordered list of 1..6 target profile IDs to test sequentially (overridden when preset is set).",
                },
                "source_path": {"type": "string", "description": "Local port directory or .tar.gz (uploaded once and reused across profiles)."},
                "port_disk": {"type": "string", "description": "Single cached port_disk name shared across profiles."},
                "port_disks": {
                    "type": "object",
                    "description": "Optional per-profile port_disk mapping, e.g. {\"r36s-archr\":\"elderfield-r36s\",\"tsps-spruce\":\"elderfield-tsps\"}.",
                },
                "trace": {
                    "type": "string",
                    "description": "Optional recorded trace reference to replay on every profile (e.g. 'latest' or 'rgvitapro-rocknix:latest').",
                },
                "actions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional fallback action list executed if trace is omitted.",
                },
                "sync_visual": {
                    "type": "boolean",
                    "description": "Enable visual dHash anchor sync during trace replay (defaults to True when trace is set).",
                },
                "visual_timeout_sec": {"type": "number", "default": 12},
                "visual_max_hamming": {"type": "integer", "default": 12},
                "boot_wait_sec": {"type": "number", "default": 6},
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "env": {"type": "object", "description": "Optional runtime env overrides applied on all profiles."},
                "verify_relaunch": {"type": "boolean", "default": False, "description": "Run pm_session_relaunch before close on each profile."},
                "run_lint": {"type": "boolean", "default": True},
                "baseline_report": {"type": "string", "description": "Optional baseline_report passed to close on each profile (e.g. 'latest')."},
                "path_on_worker": {"type": "boolean", "default": False},
            },
            "required": ["launch_script"],
        },
    },
]


def handle_tool_call(req_id, params: dict) -> None:
    name = params.get("name")
    args = params.get("arguments") or {}
    dispatch = {
        "pm_list_profiles": lambda: call_list_profiles(),
        "pm_calibrate_profile": lambda: call_calibrate_profile(args),
        "pm_lint_port": lambda: call_lint_port(args),
        "pm_pool_status": lambda: call_pool_status(args),
        "pm_session_start": lambda: call_session_start(args),
        "pm_session_step": lambda: call_session_step(args),
        "pm_session_replay": lambda: call_session_replay(args),
        "pm_session_checkpoint": lambda: call_session_checkpoint(args),
        "pm_session_patch": lambda: call_session_patch(args),
        "pm_session_exec": lambda: call_session_exec(args),
        "pm_session_inspect": lambda: call_session_inspect(args),
        "pm_inspect_frame_passes": lambda: call_inspect_frame_passes(args),
        "pm_debug_hang": lambda: call_debug_hang(args),
        "pm_decompile_target": lambda: call_decompile_target(args),
        "pm_session_relaunch": lambda: call_session_relaunch(args),
        "pm_session_close": lambda: call_session_close(args),
        "pm_test_port": lambda: call_batch_test(args),
        "pm_bench_matrix": lambda: call_bench_matrix(args),
    }
    try:
        if name not in dispatch:
            raise ValueError(f"Unknown tool: {name}")
        result = dispatch[name]()
        send_msg({"jsonrpc": "2.0", "id": req_id, "result": result})
    except Exception as exc:
        send_msg({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True},
        })


def main() -> None:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        req_id = req.get("id")
        method = req.get("method")

        if method == "initialize":
            send_msg({
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "portmaster-qemu-bench", "version": "4.15.0"},
                },
            })
        elif method == "notifications/initialized":
            continue
        elif method == "tools/list":
            send_msg({"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOLS}})
        elif method == "tools/call":
            executor.submit(handle_tool_call, req_id, req.get("params") or {})
        elif req_id is not None:
            send_msg({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "Method not found"}})


if __name__ == "__main__":
    main()
