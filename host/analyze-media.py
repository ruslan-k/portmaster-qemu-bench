#!/usr/bin/env python3
"""Live WAV PCM signal analyzer, multi-resolution viewport/motion analyzer, GLES shader validator & sync QMP helper."""
import base64
import json
import os
import socket
import struct
import sys
import tempfile
import time
from pathlib import Path
from PIL import Image

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from analyzer.crash_tcg import (  # noqa: E402,F401
    _is_app_frame,
    _load_maps_segments,
    _resolve_addr_from_maps,
    parse_box64_crash_log,
    parse_crash_dir,
    parse_crash_report,
    parse_oom_dmesg,
    parse_tcg_plugin_log,
)
from analyzer.glstats import (  # noqa: E402,F401
    MALI_DRAW_CALL_BUDGET,
    MALI_FBO_SWITCH_BUDGET,
    MALI_MAX_TEX_DIM,
    _COMPOSITOR_COMMS,
    _extract_report_risks,
    analyze_io_streaming,
    analyze_memory_leak_slope,
    analyze_zram_thrashing,
    build_remediation_hints,
    diff_session_reports,
    estimate_hw_fps,
    parse_glstats,
    parse_qmp_jit_info,
)
from analyzer.media_av import (  # noqa: E402,F401
    _parse_hud_series,
    analyze_frames,
    analyze_wav_live,
    compute_frame_dhash,
    dhash_hamming,
    encode_frame,
    fps_from_glstats_vk,
    make_strip,
    parse_gallium_hud_fps,
    parse_vk_overlay_csv,
)
from analyzer.shaders import (  # noqa: E402,F401
    _collect_runtime_failed_shaders,
    _extract_shader_stages,
    _find_shader_tool,
    analyze_shaders,
    analyze_spirv_bytes,
    parse_malioc_json,
)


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
        print(json.dumps(build_remediation_hints(_jarg(2), _jarg(3), _jarg(4), _jarg(5), _jarg(6), _jarg(7), _jarg(8), _jarg(9))))
    elif mode == "leak_slope":
        src = sys.argv[2] if len(sys.argv) > 2 else "-"
        raw_s = sys.stdin.read() if src == "-" else (Path(src).read_text(encoding="utf-8") if os.path.isfile(src) else src)
        print(json.dumps(analyze_memory_leak_slope(json.loads(raw_s) if raw_s.strip() else [])))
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
        lp = sys.argv[3] if len(sys.argv) > 3 else ""
        print(json.dumps(parse_crash_report(sys.argv[2], lp) if len(sys.argv) > 2 else None))
    elif mode == "parse_crash_dir":
        lp = sys.argv[3] if len(sys.argv) > 3 else ""
        print(json.dumps(parse_crash_dir(sys.argv[2], lp) if len(sys.argv) > 2 else None))
    elif mode == "parse_tcg_plugin":
        mi = int(sys.argv[4]) if len(sys.argv) > 4 else 15
        print(json.dumps(parse_tcg_plugin_log(sys.argv[2], sys.argv[3], mi)))
    elif mode == "parse_oom":
        raw_dmesg = Path(sys.argv[2]).read_text(encoding="utf-8", errors="replace") if len(sys.argv) > 2 and os.path.isfile(sys.argv[2]) else ""
        print(json.dumps(parse_oom_dmesg(raw_dmesg)))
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
        zram_mb = int(sys.argv[8]) if len(sys.argv) > 8 and sys.argv[8] not in ("", "null") else -1
        cma_mb = int(sys.argv[9]) if len(sys.argv) > 9 and sys.argv[9] not in ("", "null") else 0
        inp_fds = int(sys.argv[10]) if len(sys.argv) > 10 and sys.argv[10] not in ("", "null", "-1") else None
        print(json.dumps(parse_glstats(raw, mem_avail, uma_tax, dev_ram, recent, mali, zram_mb, cma_mb, inp_fds)))
    elif mode == "hw_fps_est":
        fps_obj = json.loads(sys.argv[2]) if len(sys.argv) > 2 and sys.argv[2] not in ("", "null") else None
        cal_obj = json.loads(sys.argv[3]) if len(sys.argv) > 3 and sys.argv[3] not in ("", "null") else None
        hz = int(sys.argv[4]) if len(sys.argv) > 4 else 60
        mali = sys.argv[5] if len(sys.argv) > 5 else ""
        sv_obj = json.loads(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[6] not in ("", "null") else None
        gs_obj = json.loads(sys.argv[7]) if len(sys.argv) > 7 and sys.argv[7] not in ("", "null") else None
        pcpu = float(sys.argv[8]) if len(sys.argv) > 8 and sys.argv[8] not in ("", "null", "-1") else None
        jit_obj = json.loads(sys.argv[9]) if len(sys.argv) > 9 and sys.argv[9] not in ("", "null") else None
        print(json.dumps(estimate_hw_fps(fps_obj, cal_obj, hz, mali, sv_obj, gs_obj, pcpu, jit_obj)))
