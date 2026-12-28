"""SSH ControlMaster transport, payload validation, and JSON-RPC framing for PortMaster MCP."""
from __future__ import annotations

import base64
import concurrent.futures
import json
import os
import re
import shlex
import subprocess
import sys
import threading
from pathlib import Path

MCP_SERVER_VERSION = "4.21.0"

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
RES_RE = re.compile(r"^[0-9]{3,4}x[0-9]{3,4}$")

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


def validate_override_res(res: str | None) -> str:
    r = (res or "").strip().lower()
    if not r:
        return ""
    if not RES_RE.match(r):
        raise ValueError(f"Invalid override_res (expected WxH, e.g. 720x720): {res}")
    w, h = (int(x) for x in r.split("x"))
    if not (240 <= w <= 2560 and 240 <= h <= 2560):
        raise ValueError(f"override_res out of bounds [240..2560]: {res}")
    return f"{w}x{h}"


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


