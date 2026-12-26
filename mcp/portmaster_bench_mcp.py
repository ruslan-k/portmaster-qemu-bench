#!/usr/bin/env python3
"""Multi-profile, multi-threaded stdio MCP server for PortMaster QEMU + VirGL Handheld Test Bench.

Supports multiple handheld/CFW profiles simultaneously (e.g. r36s-archr, rgvitapro-rocknix,
or any custom profiles/<id>/profile.env on the worker host). Zero third-party Python dependencies.
"""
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
from lint_port import lint_port_dir

SSH_TARGET = os.environ.get("PM_SSH_TARGET", os.environ.get("R36S_SSH_TARGET", "aoostar"))
DISTROBOX = os.environ.get("PM_DISTROBOX", os.environ.get("R36S_DISTROBOX", "r36s-lab"))
DEFAULT_PROFILE = os.environ.get("PM_DEFAULT_PROFILE", "r36s-archr")
BENCH_DIR = os.environ.get("PM_BENCH_DIR", "~/r36s-bench")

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
    r"^(sleep \d+(?:\.\d+)?"
    r"|tap [A-Z0-9]+(?: \d+)?"
    r"|down [A-Z0-9]+"
    r"|up [A-Z0-9]+"
    r"|chord [A-Z0-9]+ [A-Z0-9]+(?: \d+)?"
    r"|stick [LR] -?\d+ -?\d+(?: \d+)?"
    r"|dpad -?[01] -?[01](?: \d+)?"
    r"|mouse_move \d+ \d+"
    r"|mouse_click \d+ \d+"
    r"|mouse_rclick(?: \d+ \d+)?"
    r"|mouse_wheel -?\d+"
    r"|reset)$"
)
PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
SID_RE = re.compile(r"^(?:[a-z0-9][a-z0-9_-]{1,31}:)?s\d+-[a-f0-9]+$")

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


def validate_steps(steps: list[str]) -> str:
    cleaned = []
    for st in steps:
        s = st.strip()
        if not STEP_RE.match(s):
            raise ValueError(f"Unsupported action syntax: {st}")
        cleaned.append(s)
    return "; ".join(cleaned)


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
    content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]
    if frame_b64:
        content.append({"type": "image", "data": frame_b64, "mimeType": "image/png"})
    return {"content": content, "isError": False}


def run_remote_bench(script_args: str, timeout: int = 180) -> dict:
    if DISTROBOX:
        cmd = f"distrobox enter {shlex.quote(DISTROBOX)} -- {script_args}"
    else:
        cmd = script_args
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


def call_lint_port(args: dict) -> dict:
    report = lint_port_dir(args["source_path"])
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
    source_path = args["source_path"]
    launch_script = args["launch_script"]
    profile = validate_profile(args.get("profile"))
    mode = args.get("mode", "accurate")
    if mode not in ("accurate", "smoke"):
        raise ValueError("mode must be 'accurate' or 'smoke'")
    boot_wait = float(args.get("boot_wait_sec", 5))
    lease_ttl = int(args.get("lease_ttl_sec", 600))
    path_on_bazzite = bool(args.get("path_on_bazzite", False))

    staging_tgz = f"/dev/shm/mcp-upload-{uuid.uuid4().hex}.tar.gz"
    try:
        if path_on_bazzite:
            remote_archive = source_path
        else:
            stream_port_to_host(source_path, staging_tgz)
            remote_archive = staging_tgz

        data = run_remote_bench(
            f"{BENCH_DIR}/session-ctl.sh start {shlex.quote(mode)} "
            f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
            f"{shlex.quote(str(boot_wait))} {shlex.quote(str(lease_ttl))} "
            f"{shlex.quote(profile)}",
            timeout=240,
        )
        return format_frame_response(data)
    finally:
        if not path_on_bazzite:
            subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(staging_tgz)}"], capture_output=True)


def call_session_step(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    action_str = validate_steps(args["actions"])
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh step {shlex.quote(sid)} {shlex.quote(action_str)}",
        timeout=120,
    )
    return format_frame_response(data)


def call_session_inspect(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    kind = args.get("kind", "ps")
    if kind not in ("ps", "maps", "psi", "log", "audio", "video", "saves", "input"):
        raise ValueError("Unsupported inspect kind")
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh inspect {shlex.quote(sid)} {shlex.quote(kind)}",
        timeout=45,
    )
    return format_frame_response(data)


def call_session_relaunch(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    boot_wait = float(args.get("boot_wait_sec", 5))
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh relaunch {shlex.quote(sid)} {shlex.quote(str(boot_wait))}",
        timeout=120,
    )
    return format_frame_response(data)


def call_session_close(args: dict) -> dict:
    sid = args["session_id"]
    if not SID_RE.match(sid):
        raise ValueError("Invalid session_id")
    test_exit = "1" if args.get("test_hotkey_exit", True) else "0"
    data = run_remote_bench(
        f"{BENCH_DIR}/session-ctl.sh close {shlex.quote(sid)} {test_exit}",
        timeout=60,
    )
    return format_frame_response(data)


def call_batch_test(args: dict) -> dict:
    source_path = args["source_path"]
    launch_script = args["launch_script"]
    profile = validate_profile(args.get("profile"))
    mode = args.get("mode", "accurate")
    if mode not in ("accurate", "smoke"):
        raise ValueError("mode must be 'accurate' or 'smoke'")
    path_on_bazzite = bool(args.get("path_on_bazzite", False))
    steps = args.get("input_sequence") or [
        "sleep 6", "tap START 150", "sleep 2", "tap A 150", "sleep 5"
    ]
    input_script = validate_steps(steps)
    staging_tgz = f"/dev/shm/mcp-upload-{uuid.uuid4().hex}.tar.gz"
    try:
        remote_archive = source_path if path_on_bazzite else staging_tgz
        if not path_on_bazzite:
            stream_port_to_host(source_path, staging_tgz)
        data = run_remote_bench(
            f"{BENCH_DIR}/pool-run-mcp.sh {shlex.quote(mode)} "
            f"{shlex.quote(remote_archive)} {shlex.quote(launch_script)} "
            f"{shlex.quote(input_script)} {shlex.quote(profile)}",
            timeout=240,
        )
        frames = data.pop("frames_b64", [])
        content = [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}]
        for b64_img in frames:
            if b64_img:
                content.append({"type": "image", "data": b64_img, "mimeType": "image/png"})
        return {"content": content, "isError": False}
    finally:
        if not path_on_bazzite:
            subprocess.run(SSH_OPTS + [f"rm -f {shlex.quote(staging_tgz)}"], capture_output=True)


PROFILE_PROP = {
    "type": "string",
    "description": (
        "Target handheld/CFW profile ID (e.g. 'r36s-archr' for R36S 640x480 Arch-R, "
        "'rgvitapro-rocknix' for Anbernic RG Vita PRO 1920x1080 ROCKNIX, or any custom profile). "
        f"Defaults to '{DEFAULT_PROFILE}'."
    ),
    "default": DEFAULT_PROFILE,
}

TOOLS = [
    {
        "name": "r36s_list_profiles",
        "description": (
            "List all configured handheld/CFW QEMU profiles on the worker host (CPU, RAM, display resolution, "
            "Mali core, whether golden images are built, and current warm READY slot count)."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "r36s_lint_port",
        "description": (
            "Fast local pre-flight PortMaster packaging check before VM boot: CRLF line endings, symlinks, "
            "shellcheck -S error, control.txt/get_controls/pm_finish, ELF architecture & SONAMEs, port.json, "
            "gameinfo.xml, screenshot, and 90MB file size limit."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Local directory of the unpacked port."},
            },
            "required": ["source_path"],
        },
    },
    {
        "name": "r36s_pool_status",
        "description": "Show warm ready QEMU slots across all device profiles (or a single profile), active session IDs, and free /dev/shm.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Optional profile filter (omit to show all profiles)."},
            },
        },
    },
    {
        "name": "r36s_session_start",
        "description": (
            "Claim a pre-warmed handheld QEMU + VirGL slot in interactive mode (supports 'r36s-archr' 640x480, "
            "'rgvitapro-rocknix' 1920x1080, or custom profiles), deploy and launch a PortMaster build on throttled "
            "exFAT storage, and return session_id + telemetry + initial PNG frame."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Local directory or .tar.gz path of the port."},
                "launch_script": {"type": "string", "description": "Launcher script filename, e.g. 'Higurashi Ch.1 - Onikakushi.sh'."},
                "profile": PROFILE_PROP,
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "boot_wait_sec": {"type": "number", "default": 5},
                "lease_ttl_sec": {"type": "integer", "default": 600},
                "path_on_bazzite": {"type": "boolean", "default": False},
            },
            "required": ["source_path", "launch_script"],
        },
    },
    {
        "name": "r36s_session_step",
        "description": (
            "Send gamepad/stick/mouse actions to an active interactive handheld QEMU session and return the fresh PNG, "
            "process status, RAM/ZRAM, live audio RMS dBFS, and delta log lines. "
            "Supported actions: 'tap BTN [ms]', 'down BTN', 'up BTN', 'chord B1 B2 [ms]', "
            "'stick L|R x y [ms]', 'dpad x y [ms]', 'mouse_move x y', 'mouse_click x y', "
            "'mouse_rclick [x y]', 'mouse_wheel delta', 'reset', 'sleep sec'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "actions": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["session_id", "actions"],
        },
    },
    {
        "name": "r36s_session_inspect",
        "description": (
            "Inspect a running handheld QEMU session without sending input: "
            "'ps' (RSS/CPU), 'maps' (.so/gl4es), 'psi' (memory pressure), 'log' (last 100 lines), "
            "'audio' (ALSA status + live WAV RMS dBFS), 'video' (viewport bbox + 300ms motion vs target resolution), "
            "'saves' (bind mounts + exFAT writes + $HOME leaks), 'input' (gptokeyb + evdev/uinput holders)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["ps", "maps", "psi", "log", "audio", "video", "saves", "input"],
                    "default": "ps",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "r36s_session_relaunch",
        "description": (
            "Exit the running port via SELECT+START, audit teardown (orphans/squashfs/$HOME leaks), and relaunch "
            "inside the SAME session and exFAT disk to verify save/settings persistence and .installed idempotency."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "boot_wait_sec": {"type": "number", "default": 5},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "r36s_session_close",
        "description": (
            "Close an interactive handheld QEMU session: measure final live audio, test SELECT+START exit, "
            "run teardown audit, validate captured guest GLES shaders (malioc / glslangValidator), and destroy the VM "
            "so warm-poold automatically replenishes the slot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "test_hotkey_exit": {"type": "boolean", "default": True},
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "r36s_test_port",
        "description": (
            "One-shot batch test on a warm handheld QEMU slot: deploy port, execute input_sequence, capture 3 PNGs "
            "(boot, ingame, after SELECT+START exit), audio RMS, memory/OOM stats, and GLES shader diagnostics."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string"},
                "launch_script": {"type": "string"},
                "profile": PROFILE_PROP,
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "input_sequence": {"type": "array", "items": {"type": "string"}},
                "path_on_bazzite": {"type": "boolean", "default": False},
            },
            "required": ["source_path", "launch_script"],
        },
    },
]


def handle_tool_call(req_id, params: dict) -> None:
    name = params.get("name")
    args = params.get("arguments") or {}
    dispatch = {
        "r36s_list_profiles": lambda: call_list_profiles(),
        "r36s_lint_port": lambda: call_lint_port(args),
        "r36s_pool_status": lambda: call_pool_status(args),
        "r36s_session_start": lambda: call_session_start(args),
        "r36s_session_step": lambda: call_session_step(args),
        "r36s_session_inspect": lambda: call_session_inspect(args),
        "r36s_session_relaunch": lambda: call_session_relaunch(args),
        "r36s_session_close": lambda: call_session_close(args),
        "r36s_test_port": lambda: call_batch_test(args),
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
                    "serverInfo": {"name": "portmaster-qemu-bench", "version": "3.0.0"},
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
