"""Tool call handlers and JSON-RPC dispatcher for PortMaster QEMU Bench MCP."""
from __future__ import annotations

import base64
import json
import re
import shlex
import subprocess
import uuid

from decompile_target import decompile_target
from lint_port import autofix_port_dir, lint_port_dir
from .matrix import call_bench_matrix
from .transport import (
    BENCH_DIR,
    DISK_RE,
    SID_RE,
    SSH_OPTS,
    encode_env_overrides,
    format_frame_response,
    run_remote_bench,
    send_msg,
    stream_port_to_host,
    validate_frame_mode,
    validate_override_res,
    validate_profile,
    validate_steps,
)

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
    repeat = int(args.get("repeat", 1))
    if not (1 <= repeat <= 10):
        raise ValueError("repeat must be between 1 and 10")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh replay {shlex.quote(sid)} {shlex.quote(trace)} "
        f"{shlex.quote(frame_mode)} {shlex.quote(freeze_after)} {shlex.quote(telemetry)} "
        f"{sync_visual} {shlex.quote(str(visual_timeout))} {shlex.quote(str(visual_max_hamming))} {repeat}",
        timeout=max(300, 120 * repeat),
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
    override_res = validate_override_res(args.get("override_res"))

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

        if override_res:
            steps = args.get("input_sequence") or ["sleep 3", "tap START 150", "sleep 2"]
            input_script = validate_steps(steps)
            boot_wait = float(args.get("boot_wait_sec", 5))
            data = run_remote_bench(
                f"{BENCH_DIR}/session-ctl.sh test-res {shlex.quote(profile)} "
                f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
                f"{shlex.quote(override_res)} {shlex.quote(input_script)} {shlex.quote(str(boot_wait))}",
                timeout=240,
            )
            frames = data.pop("frames_b64", [])
            content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]
            for b64_img in frames:
                if b64_img:
                    content.append({"type": "image", "data": b64_img, "mimeType": "image/png"})
            return {"content": content, "isError": False}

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


