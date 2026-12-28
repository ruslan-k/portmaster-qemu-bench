"""Tool call handlers and JSON-RPC dispatcher for PortMaster QEMU Bench MCP."""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import re
import shlex
import shutil
import subprocess
import uuid
from pathlib import Path

from decompile_target import _adjust_elf_vma, _elf_vma_to_file_offset, _find_file, decompile_target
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


_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOST_MOD_CACHE: dict[str, object] = {}


def _load_host_module(mod_name: str, filename: str):
    if mod_name in _HOST_MOD_CACHE:
        return _HOST_MOD_CACHE[mod_name]
    path = _REPO_ROOT / "host" / filename
    spec = importlib.util.spec_from_file_location(mod_name, str(path))
    if not spec or not spec.loader:
        raise RuntimeError(f"Unable to load helper module: {path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    _HOST_MOD_CACHE[mod_name] = mod
    return mod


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

    opt_cfg = args.get("optimize")
    opt_res = None
    if isinstance(opt_cfg, dict) and opt_cfg:
        opt_mod = _load_host_module("pm_host_optimize_assets", "optimize-port-assets.py")
        if bool(opt_cfg.get("revert", False)):
            opt_res = opt_mod.revert_optimizations(args["source_path"], dry_run=bool(opt_cfg.get("dry_run", False)))
        else:
            mw, mh = 1280, 720
            max_win = str(opt_cfg.get("max_win") or "")
            if "x" in max_win.lower():
                p_w, p_h = max_win.lower().split("x", 1)
                mw, mh = int(p_w), int(p_h)
            opt_res = opt_mod.optimize_port_assets(
                args["source_path"],
                fix_love=bool(opt_cfg.get("fix_love", False)),
                max_win_w=mw,
                max_win_h=mh,
                downscale_tex=int(opt_cfg.get("downscale_tex") or 0),
                wav_to_adpcm=bool(opt_cfg.get("wav_to_adpcm", False)),
                wav_to_ogg=bool(opt_cfg.get("wav_to_ogg", False)),
                min_wav_mb=float(opt_cfg.get("min_wav_mb") if opt_cfg.get("min_wav_mb") is not None else 2.0),
                ogg_quality=int(opt_cfg.get("ogg_quality") if opt_cfg.get("ogg_quality") is not None else 4),
                dry_run=bool(opt_cfg.get("dry_run", False)),
            )

    report = lint_port_dir(args["source_path"], max_glibc=str(max_glibc) if max_glibc else None, profile=profile)
    if af_res is not None:
        report["autofix"] = af_res
    if opt_res is not None:
        report["optimize"] = opt_res

    package_zip = bool(args.get("package_zip", False)) or bool(args.get("output_zip")) or bool(args.get("build_patcher", False))
    if package_zip:
        pkg_mod = _load_host_module("pm_host_package_port", "package-port.py")
        allow_assets = args.get("allow_assets") or []
        if not isinstance(allow_assets, list):
            raise ValueError("allow_assets must be a list of glob strings")
        pkg_res = pkg_mod.package_port(
            args["source_path"],
            args.get("output_zip"),
            allow_assets=[str(a) for a in allow_assets],
            run_lint=False,  # already linted above; enforce report["ok"] below unless dry_run
            dry_run=bool(args.get("package_dry_run", False)),
            matrix_report=args.get("matrix_report"),
            update_readme=bool(args.get("update_readme", False)),
            build_patcher=bool(args.get("build_patcher", False)),
            exclude_commercial=bool(args.get("exclude_commercial", False)),
        )
        if not report.get("ok") and pkg_res.get("ok"):
            # Do not ship a broken zip if static lint had blocking errors
            out_z = Path(str(pkg_res.get("out_zip") or ""))
            if not bool(args.get("package_dry_run", False)) and out_z.is_file():
                out_z.unlink(missing_ok=True)
            pkg_res = {
                "ok": False,
                "error_code": "LINT_FAILED",
                "error": f"Blocked packaging because static lint reported {len(report.get('errors') or [])} error(s)",
            }
        report["package"] = pkg_res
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


def _run_mono_il_patcher(port_dir: Path, target: str, args: dict) -> dict:
    """Route managed .NET Assembly.dll::Type.Method patch/revert requests to port-shims/mono-il-patcher."""
    action = str(args.get("patch_action") or "apply").strip().lower()
    dry_run = bool(args.get("patch_dry_run", False))
    dll_part, _, sel = target.partition("::")
    dll_path = port_dir if port_dir.is_file() else _find_file(port_dir, dll_part.strip())
    if not dll_path or not dll_path.is_file():
        return {"ok": False, "backend": "mono-il-patcher", "error": f"DLL '{dll_part.strip()}' not found under {port_dir}"}

    if action == "status":
        orig = Path(str(dll_path) + ".orig")
        return {
            "ok": True,
            "backend": "mono-il-patcher",
            "dll": str(dll_path),
            "has_backup_orig": orig.is_file(),
            "backup_path": str(orig) if orig.is_file() else None,
        }

    # Locate prebuilt MonoIlPatcher binary or fall back to `dotnet run --project`
    csproj = _REPO_ROOT / "port-shims" / "mono-il-patcher" / "MonoIlPatcher.csproj"
    prebuilt_cands = [
        _REPO_ROOT / "port-shims" / "mono-il-patcher" / "bin" / "Release" / "net8.0" / "MonoIlPatcher",
        _REPO_ROOT / "port-shims" / "mono-il-patcher" / "bin" / "Debug" / "net8.0" / "MonoIlPatcher",
    ]
    base_cmd: list[str] | None = None
    for cand in prebuilt_cands:
        if cand.is_file() and os.access(cand, os.X_OK):
            base_cmd = [str(cand)]
            break
    if base_cmd is None:
        dotnet = shutil.which("dotnet")
        if not dotnet:
            return {
                "ok": False,
                "backend": "mono-il-patcher",
                "error": "Neither prebuilt MonoIlPatcher nor 'dotnet' SDK found in PATH",
            }
        base_cmd = [dotnet, "run", "--project", str(csproj), "--"]

    cmd = list(base_cmd) + ["--dll", str(dll_path)]
    if action == "revert":
        cmd.append("--revert")
    elif action == "apply":
        if "." not in sel:
            return {"ok": False, "backend": "mono-il-patcher", "error": "Managed target must be 'Assembly.dll::Namespace.Type.Method'"}
        type_name, _, method_name = sel.strip().rpartition(".")
        patch_op = str(args.get("patch_op") or "").strip()
        if not patch_op:
            return {"ok": False, "backend": "mono-il-patcher", "error": "patch_op is required (ret-void|ret-true|ret-false|ret-zero|ret-int:N|ret-float:F|nop-call:Substr)"}
        cmd += ["--type", type_name, "--method", method_name, "--action", patch_op]
        if args.get("patch_params") is not None:
            cmd += ["--params", str(int(args["patch_params"]))]
    else:
        return {"ok": False, "backend": "mono-il-patcher", "error": f"Unsupported patch_action: {action}"}
    if dry_run:
        cmd.append("--dry-run")

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
    out_s = (proc.stdout or "").strip()
    try:
        parsed = json.loads(out_s.splitlines()[-1]) if out_s else {}
    except Exception:
        parsed = {"ok": proc.returncode == 0, "stdout": out_s, "stderr": (proc.stderr or "").strip()}
    parsed.setdefault("backend", "mono-il-patcher")
    return parsed


def _run_elf_patcher(port_dir: Path, target: str, args: dict) -> dict:
    """Route native ELF module+0xRVA / module@0xOffset patch/revert/status requests to host/patch-elf.py."""
    patch_mod = _load_host_module("pm_host_patch_elf", "patch-elf.py")
    action = str(args.get("patch_action") or "apply").strip().lower()
    dry_run = bool(args.get("patch_dry_run", False))
    clean = target.split(" ", 1)[0].strip()

    mod_name = clean
    rva_val: int | None = None
    explicit_file_off: str | None = args.get("patch_file_offset")
    if "@" in clean:
        mod_name, _, explicit_file_off = clean.partition("@")
    elif "+" in clean:
        mod_name, _, rva_raw = clean.partition("+")
        rva_val = int(rva_raw, 16) if rva_raw.lower().startswith("0x") else int(rva_raw, 10)

    bin_path = port_dir if port_dir.is_file() else _find_file(port_dir, mod_name.strip())
    if not bin_path or not bin_path.is_file():
        return {"ok": False, "backend": "patch-elf", "error": f"ELF binary '{mod_name.strip()}' not found under {port_dir}"}

    man_path = str(bin_path.parent / "patches.manifest.json")
    if action == "status":
        return {"backend": "patch-elf", **patch_mod.status_elf_patches(str(bin_path), man_path)}
    if action == "revert":
        return {"backend": "patch-elf", **patch_mod.revert_elf_patches(man_path, patch_id=args.get("patch_id"), dry_run=dry_run)}
    if action != "apply":
        return {"ok": False, "backend": "patch-elf", "error": f"Unsupported patch_action: {action}"}

    file_off_str = explicit_file_off
    if not file_off_str:
        if rva_val is None:
            return {"ok": False, "backend": "patch-elf", "error": "Provide target 'module+0xRVA', 'module@0xFileOffset', or patch_file_offset"}
        vma = _adjust_elf_vma(bin_path, rva_val)
        foff, _ = _elf_vma_to_file_offset(bin_path, vma, 4)
        if foff is None:
            return {"ok": False, "backend": "patch-elf", "error": f"Could not resolve VMA {hex(vma)} to PT_LOAD file offset in {bin_path.name}"}
        file_off_str = hex(foff)

    orig_hex = str(args.get("patch_orig_hex") or "").strip()
    if not orig_hex:
        return {"ok": False, "backend": "patch-elf", "error": "patch_orig_hex is required for verified ELF patching"}
    patch_hex = str(args.get("patch_hex") or "").strip() or None
    patch_asm = str(args.get("patch_asm") or "").strip() or None
    if not patch_hex and not patch_asm:
        return {"ok": False, "backend": "patch-elf", "error": "Either patch_hex or patch_asm is required"}

    res = patch_mod.apply_elf_patch(
        elf_path=str(bin_path),
        offset_hex=file_off_str,
        expect_hex=orig_hex,
        patch_hex=patch_hex,
        asm=patch_asm,
        arch=str(args.get("patch_arch") or "arm64"),
        dry_run=dry_run,
        allow_unaligned=bool(args.get("patch_allow_unaligned", False)),
        manifest_path=man_path,
        note=str(args.get("patch_reason") or f"MCP patch {target}"),
    )
    return {"backend": "patch-elf", **res}


def call_decompile_target(args: dict) -> dict:
    port_dir = args["port_dir"]
    target = args["target"]
    patch_action = str(args.get("patch_action") or "inspect").strip().lower()
    if patch_action != "inspect":
        pdir_path = Path(port_dir).expanduser().resolve()
        if ".dll" in target.lower():
            data = _run_mono_il_patcher(pdir_path, target, args)
        else:
            data = _run_elf_patcher(pdir_path, target, args)
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False, indent=2)}], "isError": False}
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


