#!/usr/bin/env python3
"""Multi-profile, multi-threaded stdio MCP server for PortMaster QEMU + VirGL Handheld Test Bench."""
import json
import sys
from pathlib import Path

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from server.handlers import (  # noqa: E402,F401
    call_batch_test,
    call_calibrate_profile,
    call_debug_hang,
    call_decompile_target,
    call_inspect_frame_passes,
    call_lint_port,
    call_list_profiles,
    call_pool_status,
    call_session_checkpoint,
    call_session_close,
    call_session_exec,
    call_session_inspect,
    call_session_patch,
    call_session_relaunch,
    call_session_replay,
    call_session_start,
    call_session_step,
    handle_tool_call,
)
from server.matrix import (  # noqa: E402,F401
    MATRIX_PRESETS,
    call_bench_matrix,
    recommend_attr_reqs,
    summarize_matrix_row,
)
from server.schemas import FRAME_MODE_PROP, PROFILE_PROP, TOOLS  # noqa: E402,F401
from server.transport import (  # noqa: E402,F401
    BENCH_DIR,
    DEFAULT_PROFILE,
    DISK_RE,
    DISTROBOX,
    ENV_KEY_RE,
    MCP_SERVER_VERSION,
    PROFILE_RE,
    RES_RE,
    SID_RE,
    SSH_OPTS,
    SSH_TARGET,
    STEP_RE,
    encode_env_overrides,
    executor,
    format_frame_response,
    run_remote_bench,
    send_msg,
    stream_port_to_host,
    validate_frame_mode,
    validate_override_res,
    validate_profile,
    validate_steps,
    write_lock,
)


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
                    "serverInfo": {"name": "portmaster-qemu-bench", "version": MCP_SERVER_VERSION},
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
