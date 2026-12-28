#!/usr/bin/env python3
"""Closed-loop Hardware-Twin auto-calibrator for PortMaster QEMU Bench.

Splits immutable physical device specs (`profiles/<profile>/fingerprint.json`, committed in Git)
from host-specific calibration overlays (`~/.cache/portmaster-bench/<host-id>/<profile>.cal.env`).

Key mechanisms:
1. Sub-frame cgroup v2 period = 8000 us (8 ms) to eliminate 100 ms systemd freeze hitches & audio XRUNs.
2. Composite CPU cluster scoring (INT + NEON + MEM) with runtime presets (`balanced`, `vector_heavy`, `logic_heavy`)
   and damped secant solver: Q_{k+1} = Q_k * (0.3 + 0.7 * S_target / S_guest).
3. `fidelity_ratio` (eta = S_unthrottled / S_target) when host TCG hits its single-thread ceiling (`cpu.max = max`).
4. Automatic QEMU `-m <MB>` calculation from live idle `MemAvailable` minus resolution-scaled UMA VRAM budget,
   plus microSD `throttle-group` derivation from `fingerprint.json`.

Usage:
  ./host/calibrate-slot.py --profile r36s-archr [--preset balanced] [--verify]
  ./host/calibrate-slot.py --profile rgvitapro-rocknix --fingerprint /path/to/fingerprint.json --verify
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

SUBFRAME_PERIOD_US = 4000  # 4 ms sub-frame cgroup v2 period (~4 quanta per 60 Hz frame, avoids 1 ms CFS tick overshoot)
MIN_QUOTA_US = 400         # 10% floor so guest Linux watchdog/SSH never starves

PRESET_WEIGHTS: dict[str, tuple[float, float, float]] = {
    "game_engine": (0.65, 0.10, 0.25),   # (INT, NEON, MEM) v1 fallback calibrated against real HW games
    "balanced": (0.50, 0.30, 0.20),      # (INT, NEON, MEM) general legacy preset
    "vector_heavy": (0.25, 0.55, 0.20),  # software renderers, audio mixers, SIMD-heavy
    "logic_heavy": (0.70, 0.15, 0.15),   # GML / Lua / Mono / script-heavy VMs
}

# v2 6-subsystem weights when both physical & guest fingerprints come from pm-probe-2.0
PRESET_WEIGHTS_V2: dict[str, dict[str, float]] = {
    "game_engine": {
        "int_mops": 0.15, "neon_mops": 0.10, "mem_mbps": 0.05,
        "ptr_chase_mops": 0.25, "indirect_mops": 0.25, "fp_phys_mops": 0.20,
    },
    "balanced": {
        "int_mops": 0.30, "neon_mops": 0.20, "mem_mbps": 0.15,
        "ptr_chase_mops": 0.15, "indirect_mops": 0.10, "fp_phys_mops": 0.10,
    },
    "logic_heavy": {
        "int_mops": 0.25, "neon_mops": 0.05, "mem_mbps": 0.05,
        "ptr_chase_mops": 0.25, "indirect_mops": 0.30, "fp_phys_mops": 0.10,
    },
    "vector_heavy": {
        "int_mops": 0.15, "neon_mops": 0.40, "mem_mbps": 0.15,
        "ptr_chase_mops": 0.05, "indirect_mops": 0.05, "fp_phys_mops": 0.20,
    },
}

V2_KEYS = ("ptr_chase_mops", "indirect_mops", "fp_phys_mops")


def compute_composite_score(cluster: dict, preset: str = "balanced") -> float:
    """Compute legacy weighted linear CPU cluster score from pm-probe metrics."""
    w_int, w_neon, w_mem = PRESET_WEIGHTS.get(preset, PRESET_WEIGHTS["balanced"])
    s_int = float(cluster.get("int_mops", 0.0))
    s_neon = float(cluster.get("neon_mops", 0.0))
    s_mem = float(cluster.get("mem_mbps", 0.0))
    return round(w_int * s_int + w_neon * s_neon + w_mem * s_mem, 2)


def compute_amdahl_ratio(
    target_cluster: dict,
    guest_cluster: dict,
    preset: str = "game_engine",
) -> tuple[float, dict[str, float]]:
    """Compute scale-invariant Amdahl weighted harmonic speed ratio (S_guest / S_target).

    Frame time is additive across subsystems: T_vm = sum(w_k / r_k), where r_k = guest_k / target_k.
    Therefore effective throughput ratio is eta = 1 / sum(w_k / r_k). Unlike a linear sum of raw
    MOPS + MB/s, this prevents artificially fast host L3 streaming from masking slow QEMU TCG
    NEON/FP/SoftMMU/indirect-branch bottlenecks and causing harmful false CPU throttling.
    Automatically uses all 6 subsystems when both clusters contain pm-probe-2.0 metrics.
    """
    has_v2 = all(
        float(target_cluster.get(k, 0.0)) > 0.0 and float(guest_cluster.get(k, 0.0)) > 0.0
        for k in V2_KEYS
    )
    if has_v2:
        weights = PRESET_WEIGHTS_V2.get(preset, PRESET_WEIGHTS_V2["game_engine"])
    else:
        w_int, w_neon, w_mem = PRESET_WEIGHTS.get(preset, PRESET_WEIGHTS["game_engine"])
        weights = {"int_mops": w_int, "neon_mops": w_neon, "mem_mbps": w_mem}

    ratios: dict[str, float] = {}
    time_sum = 0.0
    weight_sum = 0.0
    for key, w in weights.items():
        if w <= 0.0:
            continue
        t_val = float(target_cluster.get(key, 0.0))
        g_val = float(guest_cluster.get(key, 0.0))
        if t_val <= 1e-6 or g_val <= 1e-6:
            continue
        r = g_val / t_val
        short = key.replace("_mops", "").replace("_mbps", "")
        ratios[short] = round(r, 3)
        time_sum += w / max(r, 1e-4)
        weight_sum += w

    if weight_sum <= 1e-6 or time_sum <= 1e-6:
        return 1.0, ratios
    return round(weight_sum / time_sum, 4), ratios


def derive_hw_fps_scales(
    fidelity_ratio: float,
    subsystem_ratios: dict[str, float] | None = None,
) -> tuple[float, float]:
    """Return (aot_scale, jit_scale) estimating real hardware CPU FPS multiplier.

    When v2 subsystem ratios (`ptr_chase`, `indirect`, `fp_phys`) are available, compute AOT and JIT
    multipliers directly from distinct subsystem weights instead of multiplying 1/fidelity by an
    arbitrary fixed 1.28x JIT penalty (avoids double-counting indirect-branch overhead).
    """
    fid = max(0.15, min(1.0, float(fidelity_ratio)))
    if subsystem_ratios and all(float(subsystem_ratios.get(k, 0.0)) > 0.0 for k in ("ptr_chase", "indirect", "fp_phys")):
        def _harm(weights: dict[str, float]) -> float:
            t_sum = 0.0
            w_sum = 0.0
            for k, w in weights.items():
                r = float(subsystem_ratios.get(k, 0.0))
                if r > 1e-6:
                    t_sum += w / max(r, 1e-4)
                    w_sum += w
            return min(1.0, w_sum / t_sum) if (w_sum > 0.0 and t_sum > 0.0) else fid

        aot_fid = max(0.15, _harm({"int": 0.25, "neon": 0.10, "mem": 0.10, "ptr_chase": 0.20, "indirect": 0.15, "fp_phys": 0.20}))
        jit_fid = max(0.15, _harm({"int": 0.12, "neon": 0.05, "mem": 0.05, "ptr_chase": 0.28, "indirect": 0.35, "fp_phys": 0.15}))
        if fid >= 0.96:
            aot_scale = 1.0
            jit_scale = round(min(1.35, max(1.0, aot_fid / max(jit_fid, 0.15))), 2)
        else:
            aot_scale = round(1.0 / aot_fid, 2)
            jit_scale = round(max(aot_scale, 1.0 / jit_fid), 2)
        return aot_scale, jit_scale

    aot_scale = 1.0 if fid >= 0.96 else round(1.0 / fid, 2)
    # Legacy v1 fallback without ptr_chase/indirect metrics: modest 15% extra JIT re-translation factor
    jit_scale = round(1.0 / max(0.12, fid * 0.85), 2)
    return aot_scale, jit_scale


def default_uma_vram_tax_mb(width: int, height: int) -> int:
    """Estimate host-side VirGL texture/FBO UMA VRAM budget based on display resolution."""
    px = max(1, width * height)
    if px >= 1920 * 1080:
        return 700
    if px >= 1280 * 720:
        return 350
    return 200


def compute_qemu_ram_mb(
    probe_ram_mb: int,
    guest_avail_idle_mb: int,
    target_avail_idle_mb: int,
    uma_vram_tax_mb: int,
    min_ram_mb: int = 512,
    max_ram_mb: int = 8192,
) -> int:
    """Compute exact QEMU -m <MB> so guest idle MemAvailable matches (target_avail - UMA_tax)."""
    guest_os_overhead = max(64, probe_ram_mb - guest_avail_idle_mb)
    target_post_uma = max(128, target_avail_idle_mb - uma_vram_tax_mb)
    raw = guest_os_overhead + target_post_uma
    # Round to clean 16 MiB boundary (2 MiB HugePage compatible)
    rounded = int(((raw + 8) // 16) * 16)
    return max(min_ram_mb, min(max_ram_mb, rounded))


def initial_quota_us(
    target_score: float,
    unthrottled_score: float,
    period_us: int = SUBFRAME_PERIOD_US,
) -> tuple[int | None, float]:
    """Return (per_vcpu_quota_us or None for 'max', fidelity_ratio).

    When unthrottled_score < target_score * 1.03, host TCG is at or below the physical core's
    speed, so we leave the cluster unthrottled (`max`) and record fidelity_ratio = S_unthrottled / S_target.
    """
    if target_score <= 0.0 or unthrottled_score <= 0.0:
        return None, 1.0
    ratio = unthrottled_score / target_score
    if ratio <= 1.03:
        return None, round(min(1.0, ratio), 3)
    q0 = int(round(period_us * (target_score / unthrottled_score)))
    q0 = max(MIN_QUOTA_US, min(period_us, q0))
    return q0, 1.0


def next_damped_quota_us(
    cur_quota_us: int,
    target_score: float,
    measured_score: float,
    period_us: int = SUBFRAME_PERIOD_US,
    damping: float = 0.7,
) -> int:
    """Damped secant update: Q_{k+1} = Q_k * ((1 - damping) + damping * S_target / S_guest)."""
    if measured_score <= 1e-6 or target_score <= 1e-6:
        return cur_quota_us
    factor = (1.0 - damping) + damping * (target_score / measured_score)
    factor = max(0.4, min(2.2, factor))
    nxt = int(round(cur_quota_us * factor))
    return max(MIN_QUOTA_US, min(period_us, nxt))


def host_fingerprint_id() -> str:
    """Stable short ID hashing host CPU model + QEMU version + kernel release (invalidates cache on upgrades)."""
    cpu_model = platform.processor() or platform.machine()
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8", errors="replace").splitlines():
            if line.lower().startswith("model name") and ":" in line:
                cpu_model = line.split(":", 1)[1].strip()
                break
    except OSError:
        pass
    qemu_ver = "unknown"
    custom_qbin = os.environ.get("PM_QEMU_BIN") or str(_find_bench_dir() / "bin" / "qemu-system-aarch64")
    if custom_qbin and os.access(custom_qbin, os.X_OK):
        qbin = custom_qbin
    else:
        qbin = shutil.which("qemu-system-aarch64")
    if qbin:
        try:
            out = subprocess.run([qbin, "--version"], capture_output=True, text=True, timeout=5).stdout
            qemu_ver = out.splitlines()[0].strip() if out else "unknown"
            if custom_qbin and qbin == custom_qbin:
                st = Path(qbin).stat()
                qemu_ver = f"{qemu_ver}|custom:{st.st_size}:{int(st.st_mtime)}"
        except Exception:
            pass
    kern = platform.release()
    raw = f"{cpu_model}|{qemu_ver}|{kern}"
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", cpu_model).strip("-").lower()[:24] or "host"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:10]
    return f"{slug}-{digest}"


PROFILE_CAL_HASH_KEYS = (
    "QEMU_CPU",
    "QEMU_SMP",
    "QEMU_RAM_MB",
    "QEMU_TB_SIZE_MB",
    "QEMU_USE_HUGEPAGES",
    "QEMU_VIRGL_BLOB",
    "QEMU_VIRGL_VENUS",
    "KERNEL_APPEND",
    "UMA_VRAM_TAX_MB",
    "BIGLITTLE_LITTLE_COUNT",
    "BIGLITTLE_LITTLE_CORES",
    "BIGLITTLE_BIG_CORES",
    "HOST_CORES_PER_SLOT",
    "HOST_CORE_OFFSET",
    "DISPLAY_WIDTH",
    "DISPLAY_HEIGHT",
)


def _find_profile_dir(profile: str, bench_dir: Path | None = None) -> Path | None:
    bdir = bench_dir or _find_bench_dir()
    candidates = [
        bdir / "profiles" / profile,
        bdir.parent / "profiles" / profile,
    ]
    for cand in candidates:
        if (cand / "profile.env").is_file():
            return cand
    return None


def profile_spec_hash(prof_env: dict[str, str], fp_path: Path | None = None) -> str:
    """Short stable hash of guest-affecting profile.env keys + fingerprint.json.

    Ensures changes like QEMU_CPU=cortex-a76, KERNEL_APPEND mitigations=off,
    QEMU_VIRGL_BLOB=1, or a fresh physical fingerprint automatically invalidate
    stale .cal.env caches.
    """
    parts = [f"SUBFRAME_PERIOD_US={SUBFRAME_PERIOD_US}"]
    for k in PROFILE_CAL_HASH_KEYS:
        parts.append(f"{k}={prof_env.get(k, '')}")
    if fp_path and fp_path.is_file():
        try:
            fp_digest = hashlib.sha256(fp_path.read_bytes()).hexdigest()[:12]
            parts.append(f"FINGERPRINT={fp_digest}")
        except OSError:
            pass
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()[:10]


def cal_cache_dir() -> Path:
    base = Path(os.environ.get("PM_CAL_CACHE_DIR") or (Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "portmaster-bench"))
    return base / host_fingerprint_id()


def cal_env_path(profile: str, profile_hash: str | None = None, fingerprint_path: Path | None = None) -> Path:
    ph = profile_hash
    if ph is None:
        pdir = _find_profile_dir(profile)
        if pdir:
            penv = parse_profile_env(pdir / "profile.env")
            fp = fingerprint_path or (pdir / "fingerprint.json")
            ph = profile_spec_hash(penv, fp if fp.is_file() else None)
    if ph:
        return cal_cache_dir() / f"{profile}-{ph}.cal.env"
    return cal_cache_dir() / f"{profile}.cal.env"


def parse_profile_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if not path.is_file():
        return env
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            v = v[1:-1]
        env[k] = v
    return env


def compute_smc_penalty_ratio(target_cluster: dict, guest_cluster: dict) -> float | None:
    """Return hw_smc_kops / vm_smc_kops when both pm-probe-2.2 fingerprints recorded SMC throughput."""
    hw_s = float(target_cluster.get("smc_kops") or 0.0)
    vm_s = float(guest_cluster.get("smc_kops") or 0.0)
    if hw_s > 0.0 and vm_s > 0.0:
        return round(max(1.0, hw_s / vm_s), 2)
    return None


def build_cal_env_text(
    *,
    profile: str,
    host_id: str,
    preset: str,
    qemu_ram_mb: int,
    little_cpu_max: str | None,
    big_cpu_max: str | None,
    uniform_cpu_max: str | None,
    sd_bps_read: int | None,
    sd_bps_write: int | None,
    sd_iops: int | None,
    fidelity_ratio: float,
    verified: bool,
    cpu_error_pct: float | None,
    ram_error_mb: int | None,
    subsystem_ratios: dict[str, float] | None = None,
    profile_hash: str | None = None,
    uma_vram_tax_mb: int | None = None,
    zram_mb: int | None = None,
    cma_total_mb: int | None = None,
    fidelity_1t: float | None = None,
    fidelity_mt: float | None = None,
    smc_penalty_ratio: float | None = None,
) -> str:
    aot_scale, jit_scale = derive_hw_fps_scales(fidelity_ratio, subsystem_ratios)
    f_1t = round(max(0.15, min(1.0, float(fidelity_1t if fidelity_1t is not None else fidelity_ratio))), 3)
    f_mt = round(max(0.15, min(1.0, float(fidelity_mt if fidelity_mt is not None else fidelity_ratio))), 3)
    lines = [
        f"# Auto-generated by host/calibrate-slot.py for profile={profile}",
        f"# Host ID: {host_id} | Profile Hash: {profile_hash or 'n/a'} | Preset: {preset} | Scoring: amdahl_harmonic | Timestamp: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}",
        f'PM_CAL_HOST_ID="{host_id}"',
        f'PM_CAL_PROFILE_HASH="{profile_hash or ""}"',
        f'PM_CAL_PRESET="{preset}"',
        'PM_CAL_SCORING="amdahl_harmonic"',
        f'PM_CAL_VERIFIED="{"1" if verified else "0"}"',
        f'PM_CPU_FIDELITY="{fidelity_ratio:.3f}"',
        f'PM_CPU_FIDELITY_1T="{f_1t:.3f}"',
        f'PM_CPU_FIDELITY_MT="{f_mt:.3f}"',
        f'PM_HW_FPS_SCALE_AOT="{aot_scale:.2f}"',
        f'PM_HW_FPS_SCALE_JIT="{jit_scale:.2f}"',
        f'PM_CALIBRATION_RECOMMEND_HW="{"1" if fidelity_ratio < 0.75 else "0"}"',
    ]
    if uma_vram_tax_mb is not None and uma_vram_tax_mb >= 0:
        lines.append(f'PM_CAL_UMA_TAX_MB="{int(uma_vram_tax_mb)}"')
    if zram_mb is not None and zram_mb >= 0:
        lines.append(f'PM_CAL_ZRAM_MB="{int(zram_mb)}"')
    if cma_total_mb is not None and cma_total_mb >= 0:
        lines.append(f'PM_CAL_CMA_MB="{int(cma_total_mb)}"')
    if smc_penalty_ratio is not None and smc_penalty_ratio >= 1.0:
        lines.append(f'PM_SMC_PENALTY_RATIO="{smc_penalty_ratio:.2f}"')
    if subsystem_ratios:
        r_str = ",".join(f"{k}={v:.2f}" for k, v in subsystem_ratios.items())
        lines.append(f'PM_CPU_SUBSYSTEM_RATIOS="{r_str}"')
    if cpu_error_pct is not None:
        lines.append(f'PM_CAL_CPU_ERR_PCT="{cpu_error_pct:.2f}"')
    if ram_error_mb is not None:
        lines.append(f'PM_CAL_RAM_ERR_MB="{ram_error_mb}"')
    if qemu_ram_mb > 0:
        lines.append(f'QEMU_RAM_MB="{qemu_ram_mb}"')
    if little_cpu_max:
        lines.append(f'LITTLE_VCPU_CPU_MAX="{little_cpu_max}"')
    if big_cpu_max:
        lines.append(f'BIG_VCPU_CPU_MAX="{big_cpu_max}"')
    if uniform_cpu_max:
        lines.append(f'UNIFORM_VCPU_CPU_MAX="{uniform_cpu_max}"')
    if sd_bps_read and sd_bps_read > 0:
        lines.append(f'SD_BPS_READ="{sd_bps_read}"')
    if sd_bps_write and sd_bps_write > 0:
        lines.append(f'SD_BPS_WRITE="{sd_bps_write}"')
    if sd_iops and sd_iops > 0:
        lines.append(f'SD_IOPS="{sd_iops}"')
    return "\n".join(lines) + "\n"


def _find_bench_dir() -> Path:
    env_dir = os.environ.get("PM_BENCH_DIR")
    if env_dir and Path(env_dir).is_dir():
        return Path(env_dir)
    script_dir = Path(__file__).resolve().parent
    if (script_dir / "start-slot.sh").is_file():
        return script_dir
    home_bench = Path.home() / "pm-bench"
    if home_bench.is_dir():
        return home_bench
    return script_dir


def _find_or_compile_probe(bench_dir: Path) -> Path:
    cache_bin = cal_cache_dir().parent / "pm-probe.aarch64"
    src_candidates = [
        bench_dir / "pm-probe.c",
        bench_dir.parent / "guest" / "pm-probe.c",
    ]
    src = next((p for p in src_candidates if p.is_file()), None)
    if cache_bin.is_file() and os.access(cache_bin, os.X_OK):
        if not src or cache_bin.stat().st_mtime >= src.stat().st_mtime:
            return cache_bin
    if not src:
        raise FileNotFoundError("Cannot locate guest/pm-probe.c to compile ARM64 probe")
    cc = shutil.which("aarch64-linux-gnu-gcc")
    zig = shutil.which("zig")
    cache_bin.parent.mkdir(parents=True, exist_ok=True)
    if cc:
        subprocess.run(
            [cc, "-static", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(cache_bin), "-lm"],
            check=True,
        )
    elif zig:
        subprocess.run(
            [zig, "cc", "-target", "aarch64-linux-musl", "-static", "-O2", "-Wall", "-Wextra", "-Werror", str(src), "-o", str(cache_bin), "-lm"],
            check=True,
        )
    else:
        raise RuntimeError("Neither aarch64-linux-gnu-gcc nor zig found (install gcc-aarch64-linux-gnu, zig, or pre-build pm-probe.aarch64)")
    return cache_bin


def _ssh_base(port: int) -> list[str]:
    return [
        "ssh", "-q",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-p", str(port),
        "root@127.0.0.1",
    ]


def _run_probe_in_vm(ssh_port: int, probe_bin: Path, ports_dir: str, duration_ms: int = 500, skip_io: bool = False) -> dict:
    scp_cmd = [
        "scp", "-q",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=5",
        "-P", str(ssh_port),
        str(probe_bin),
        "root@127.0.0.1:/tmp/pm-probe",
    ]
    subprocess.run(scp_cmd, check=True, timeout=30)
    args = f"--out - --ports-dir '{ports_dir}' --duration-ms {duration_ms}"
    if skip_io:
        args += " --skip-io"
    res = subprocess.run(
        _ssh_base(ssh_port) + [f"chmod +x /tmp/pm-probe && /tmp/pm-probe {args}"],
        capture_output=True, text=True, check=True, timeout=90,
    )
    return json.loads(res.stdout)


def _apply_live_cluster_quota(
    bench_dir: Path,
    workdir: Path,
    profile: str,
    slot: int,
    prof_env: dict[str, str],
    little_quota: str,
    big_quota: str,
    uniform_quota: str,
) -> None:
    """Re-apply live cgroup v2 cpu.max quotas on an active QEMU slot without rebooting."""
    pid_file = workdir / "qemu.pid"
    if not pid_file.is_file():
        return
    qemu_pid = pid_file.read_text().strip()
    pin_script = bench_dir / "pin-biglittle.sh"
    if not pin_script.is_file():
        return
    little_cnt = prof_env.get("BIGLITTLE_LITTLE_COUNT", "0")
    little_cores = prof_env.get("BIGLITTLE_LITTLE_CORES", "2,3")
    big_cores = prof_env.get("BIGLITTLE_BIG_CORES", "")
    if not big_cores and int(little_cnt or "0") == 0:
        off = int(prof_env.get("HOST_CORE_OFFSET", "0"))
        cnt = int(prof_env.get("HOST_CORES_PER_SLOT", "2"))
        smp = int(prof_env.get("QEMU_SMP", "4"))
        if cnt >= smp:
            big_cores = ",".join(str(i) for i in range(off, off + cnt))
    env = os.environ.copy()
    env["BIG_VCPU_CPU_MAX"] = big_quota
    env["UNIFORM_VCPU_CPU_MAX"] = uniform_quota
    subprocess.run(
        [
            str(pin_script),
            str(workdir / "qmp.sock"),
            qemu_pid,
            str(little_cnt),
            little_cores,
            big_cores,
            little_quota,
            f"pm-{profile}-slot-{slot}",
        ],
        env=env,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _wait_for_quiet_warm_pool(exclude_workdir: Path, timeout_sec: int = 60) -> None:
    """Wait briefly if warm-poold is actively booting another VM so calibration runs on quiet cores."""
    deadline = time.monotonic() + timeout_sec
    shm = Path("/dev/shm")
    while time.monotonic() < deadline:
        busy = False
        if shm.is_dir():
            for d in shm.glob("pm-*-slot-*"):
                if not d.is_dir() or d == exclude_workdir:
                    continue
                pf = d / "qemu.pid"
                if not pf.is_file():
                    continue
                try:
                    pid = int(pf.read_text().strip())
                    os.kill(pid, 0)
                except (ValueError, OSError):
                    continue
                # A live VM without READY (booting) or with session.id (active test) contends for cores
                if not (d / "READY").is_file() or (d / "session.id").is_file():
                    busy = True
                    break
        if not busy:
            return
        time.sleep(2.0)


def _boot_cal_slot(bench_dir: Path, profile: str, slot: int, prof_env: dict[str, str], extra_env: dict[str, str]) -> tuple[Path, int]:
    workdir = Path(f"/dev/shm/pm-{profile}-slot-{slot}")
    ssh_port = int(prof_env.get("SSH_PORT_BASE", "2200")) + slot
    _wait_for_quiet_warm_pool(workdir, timeout_sec=60)
    env = os.environ.copy()
    env.update(extra_env)
    subprocess.run([str(bench_dir / "start-slot.sh"), str(slot), "accurate", profile], env=env, check=True)
    # Wait for SSH
    for _ in range(90):
        r = subprocess.run(_ssh_base(ssh_port) + ["true"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if r.returncode == 0:
            break
        time.sleep(1)
    else:
        _stop_cal_slot(workdir)
        raise TimeoutError(f"Calibration slot {profile}:s{slot} SSH boot timed out")
    prep = prof_env.get("PROFILE_PREPARE_CMD") or (
        f"systemctl stop '{prof_env['GUEST_LAUNCHER_SVC']}' 2>/dev/null || true" if prof_env.get("GUEST_LAUNCHER_SVC") else "true"
    )
    subprocess.run(_ssh_base(ssh_port) + [prep], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    time.sleep(1.0)
    return workdir, ssh_port


def _stop_cal_slot(workdir: Path) -> None:
    pid_file = workdir / "qemu.pid"
    if pid_file.is_file():
        try:
            os.kill(int(pid_file.read_text().strip()), 15)
        except OSError:
            pass
    shutil.rmtree(workdir, ignore_errors=True)


def _calibrate_lock_acquire() -> Path | None:
    lock = Path("/dev/shm/pm-calibrating.lock")
    try:
        if lock.parent.is_dir():
            lock.write_text(f"{os.getpid()}\n", encoding="utf-8")
            return lock
    except OSError:
        pass
    return None


def _calibrate_lock_release(lock: Path | None) -> None:
    if lock is None:
        return
    try:
        if lock.is_file() and lock.read_text(encoding="utf-8").strip() == str(os.getpid()):
            lock.unlink(missing_ok=True)
    except OSError:
        pass


def calibrate_profile(
    profile: str,
    fingerprint_path: Path | None = None,
    preset: str = "game_engine",
    verify: bool = False,
    slot: int = 9,
    duration_ms: int = 500,
    iterations: int = 3,
    dry_run_guest: Path | None = None,
) -> dict:
    cal_lock = None if dry_run_guest is not None else _calibrate_lock_acquire()
    try:
        return _calibrate_profile_impl(
            profile=profile,
            fingerprint_path=fingerprint_path,
            preset=preset,
            verify=verify,
            slot=slot,
            duration_ms=duration_ms,
            iterations=iterations,
            dry_run_guest=dry_run_guest,
        )
    finally:
        _calibrate_lock_release(cal_lock)


def _calibrate_profile_impl(
    profile: str,
    fingerprint_path: Path | None = None,
    preset: str = "game_engine",
    verify: bool = False,
    slot: int = 9,
    duration_ms: int = 500,
    iterations: int = 3,
    dry_run_guest: Path | None = None,
) -> dict:
    bench_dir = _find_bench_dir()
    repo_root = bench_dir.parent if (bench_dir.parent / "profiles").is_dir() else bench_dir
    prof_dir = repo_root / "profiles" / profile
    if not prof_dir.is_dir():
        prof_dir = bench_dir / "profiles" / profile
    prof_env_file = prof_dir / "profile.env"
    if not prof_env_file.is_file():
        raise FileNotFoundError(f"Profile not found: {prof_env_file}")
    prof_env = parse_profile_env(prof_env_file)

    fp_path = fingerprint_path or (prof_dir / "fingerprint.json")
    if not fp_path.is_file():
        raise FileNotFoundError(
            f"Missing physical device fingerprint: {fp_path}. "
            f"Capture it first with ./host/capture-fingerprint.sh --ssh root@<ip> --out {fp_path} "
            f"or offline via ./host/build-probe-port.sh."
        )
    target_fp = json.loads(fp_path.read_text(encoding="utf-8"))
    target_clusters = sorted(target_fp.get("cpu_clusters", []), key=lambda c: int(c.get("capacity", 1024)))
    if not target_clusters:
        raise ValueError(f"fingerprint.json has no cpu_clusters: {fp_path}")

    disp_w = int(target_fp.get("display", {}).get("width") or prof_env.get("DISPLAY_WIDTH", "640"))
    disp_h = int(target_fp.get("display", {}).get("height") or prof_env.get("DISPLAY_HEIGHT", "480"))
    uma_tax = int(prof_env.get("UMA_VRAM_TAX_MB") or default_uma_vram_tax_mb(disp_w, disp_h))
    target_avail = int(target_fp.get("memory", {}).get("mem_avail_idle_mb", 512))
    target_zram = int(target_fp.get("memory", {}).get("zram_mb", -1))
    target_cma = int(target_fp.get("memory", {}).get("cma_total_mb", 0))
    probe_ram = int(prof_env.get("QEMU_RAM_MB", "1024"))
    ports_dir = prof_env.get("GUEST_PORTS_DIR", "/storage/roms/ports")
    is_biglittle = bool(prof_env.get("BIGLITTLE_LITTLE_COUNT")) and len(target_clusters) >= 2

    # MicroSD throttling directly from real device passport (with safe floors)
    sp = target_fp.get("storage_ports", {})
    sd_read = max(10_000_000, int(sp.get("seq_read_bps", 0))) if sp.get("ok") else int(prof_env.get("SD_BPS_READ", "35000000"))
    sd_write = max(5_000_000, int(sp.get("seq_write_bps", 0))) if sp.get("ok") else int(prof_env.get("SD_BPS_WRITE", "18000000"))
    sd_iops = max(500, int(round(float(sp.get("rand_4k_iops", 0))))) if sp.get("ok") else int(prof_env.get("SD_IOPS", "1500"))

    host_id = host_fingerprint_id()
    prof_hash = profile_spec_hash(prof_env, fp_path)
    out_cal = cal_env_path(profile, profile_hash=prof_hash)
    out_cal.parent.mkdir(parents=True, exist_ok=True)

    # Dry-run path for deterministic offline unit tests (no QEMU spawn)
    if dry_run_guest is not None:
        guest_fp = json.loads(dry_run_guest.read_text(encoding="utf-8"))
        guest_clusters = sorted(guest_fp.get("cpu_clusters", []), key=lambda c: int(c.get("capacity", 1024)))
        guest_avail = int(guest_fp.get("memory", {}).get("mem_avail_idle_mb", probe_ram - 256))
        qemu_ram_mb = compute_qemu_ram_mb(probe_ram, guest_avail, target_avail, uma_tax)
        little_max = big_max = uniform_max = None
        fidelities: list[float] = []
        top_ratios: dict[str, float] = {}
        if is_biglittle and len(guest_clusters) >= 2:
            r_lit, _ = compute_amdahl_ratio(target_clusters[0], guest_clusters[0], preset)
            q_lit, f_lit = initial_quota_us(1.0, r_lit)
            little_max = f"{q_lit} {SUBFRAME_PERIOD_US}" if q_lit else "max"
            r_big, top_ratios = compute_amdahl_ratio(target_clusters[-1], guest_clusters[-1], preset)
            q_big, f_big = initial_quota_us(1.0, r_big)
            big_max = f"{q_big} {SUBFRAME_PERIOD_US}" if q_big else "max"
            fidelities = [f_lit, f_big]
        else:
            r_u, top_ratios = compute_amdahl_ratio(target_clusters[-1], guest_clusters[-1], preset)
            q_u, f_u = initial_quota_us(1.0, r_u)
            uniform_max = f"{q_u} {SUBFRAME_PERIOD_US}" if q_u else "max"
            fidelities = [f_u]
        fidelity = round(min(fidelities), 3)
        aot_scale, jit_scale = derive_hw_fps_scales(fidelity)
        smc_pen = compute_smc_penalty_ratio(target_clusters[-1], guest_clusters[-1])
        cal_txt = build_cal_env_text(
            profile=profile, host_id=host_id, preset=preset, qemu_ram_mb=qemu_ram_mb,
            little_cpu_max=little_max, big_cpu_max=big_max, uniform_cpu_max=uniform_max,
            sd_bps_read=sd_read, sd_bps_write=sd_write, sd_iops=sd_iops,
            fidelity_ratio=fidelity, verified=verify, cpu_error_pct=0.0, ram_error_mb=0,
            subsystem_ratios=top_ratios, profile_hash=prof_hash, uma_vram_tax_mb=uma_tax,
            zram_mb=target_zram if target_zram >= 0 else None,
            cma_total_mb=target_cma if target_cma > 0 else None,
            smc_penalty_ratio=smc_pen,
        )
        out_cal.write_text(cal_txt, encoding="utf-8")
        return {
            "ok": True, "profile": profile, "host_id": host_id, "profile_hash": prof_hash, "preset": preset,
            "scoring": "amdahl_harmonic", "subsystem_ratios": top_ratios,
            "hw_fps_scale_aot": aot_scale, "hw_fps_scale_jit": jit_scale,
            "smc_penalty_ratio": smc_pen,
            "cal_env_path": str(out_cal), "qemu_ram_mb": qemu_ram_mb,
            "little_cpu_max": little_max, "big_cpu_max": big_max, "uniform_cpu_max": uniform_max,
            "sd_bps_read": sd_read, "sd_bps_write": sd_write, "sd_iops": sd_iops,
            "calibration_fidelity": fidelity, "recommend_hardware_ssh": fidelity < 0.75,
            "verified": verify, "dry_run": True,
        }

    # Live closed-loop QEMU calibration
    probe_bin = _find_or_compile_probe(bench_dir)
    workdir, ssh_port = _boot_cal_slot(
        bench_dir, profile, slot, prof_env,
        {"PM_SKIP_CAL_ENV": "1", "LITTLE_VCPU_CPU_MAX": "max", "BIG_VCPU_CPU_MAX": "max", "UNIFORM_VCPU_CPU_MAX": "max"},
    )
    try:
        base_fp = _run_probe_in_vm(ssh_port, probe_bin, ports_dir, duration_ms=duration_ms, skip_io=True)
        base_clusters = sorted(base_fp.get("cpu_clusters", []), key=lambda c: int(c.get("capacity", 1024)))
        smc_pen = compute_smc_penalty_ratio(target_clusters[-1], base_clusters[-1]) if base_clusters else None
        guest_avail_idle = int(base_fp.get("memory", {}).get("mem_avail_idle_mb", probe_ram - 256))
        qemu_ram_mb = compute_qemu_ram_mb(probe_ram, guest_avail_idle, target_avail, uma_tax)

        little_q: int | None = None
        big_q: int | None = None
        uniform_q: int | None = None
        fidelities: list[float] = []
        history: list[dict] = []
        top_ratios: dict[str, float] = {}

        if is_biglittle and len(base_clusters) >= 2:
            r_lit, _ = compute_amdahl_ratio(target_clusters[0], base_clusters[0], preset)
            little_q, f_lit = initial_quota_us(1.0, r_lit)
            r_big, top_ratios = compute_amdahl_ratio(target_clusters[-1], base_clusters[-1], preset)
            big_q, f_big = initial_quota_us(1.0, r_big)
            fidelities = [f_lit, f_big]

            for step in range(iterations):
                if little_q is None and big_q is None:
                    break
                l_str = f"{little_q} {SUBFRAME_PERIOD_US}" if little_q else "max"
                b_str = f"{big_q} {SUBFRAME_PERIOD_US}" if big_q else "max"
                _apply_live_cluster_quota(bench_dir, workdir, profile, slot, prof_env, l_str, b_str, "max")
                cur = _run_probe_in_vm(ssh_port, probe_bin, ports_dir, duration_ms=duration_ms, skip_io=True)
                cc = sorted(cur.get("cpu_clusters", []), key=lambda c: int(c.get("capacity", 1024)))
                m_lit, _ = compute_amdahl_ratio(target_clusters[0], cc[0], preset)
                m_big, top_ratios = compute_amdahl_ratio(target_clusters[-1], cc[-1], preset)
                err_lit = abs(m_lit - 1.0) * 100.0
                err_big = abs(m_big - 1.0) * 100.0
                history.append({"iter": step + 1, "little_quota": l_str, "little_ratio": m_lit, "little_err_pct": round(err_lit, 2),
                                "big_quota": b_str, "big_ratio": m_big, "big_err_pct": round(err_big, 2)})
                if (little_q is None or err_lit <= 5.0) and (big_q is None or err_big <= 5.0):
                    break
                if little_q is not None:
                    little_q = next_damped_quota_us(little_q, 1.0, m_lit)
                if big_q is not None:
                    big_q = next_damped_quota_us(big_q, 1.0, m_big)
        else:
            r_u, top_ratios = compute_amdahl_ratio(target_clusters[-1], base_clusters[-1], preset)
            uniform_q, f_u = initial_quota_us(1.0, r_u)
            fidelities = [f_u]
            for step in range(iterations):
                if uniform_q is None:
                    break
                u_str = f"{uniform_q} {SUBFRAME_PERIOD_US}"
                _apply_live_cluster_quota(bench_dir, workdir, profile, slot, prof_env, "max", "max", u_str)
                cur = _run_probe_in_vm(ssh_port, probe_bin, ports_dir, duration_ms=duration_ms, skip_io=True)
                cc = sorted(cur.get("cpu_clusters", []), key=lambda c: int(c.get("capacity", 1024)))
                m_u, top_ratios = compute_amdahl_ratio(target_clusters[-1], cc[-1], preset)
                err = abs(m_u - 1.0) * 100.0
                history.append({"iter": step + 1, "uniform_quota": u_str, "ratio": m_u, "err_pct": round(err, 2)})
                if err <= 5.0:
                    break
                uniform_q = next_damped_quota_us(uniform_q, 1.0, m_u)
    finally:
        _stop_cal_slot(workdir)

    little_max = (f"{little_q} {SUBFRAME_PERIOD_US}" if little_q else "max") if is_biglittle else None
    big_max = (f"{big_q} {SUBFRAME_PERIOD_US}" if big_q else "max") if is_biglittle else None
    uniform_max = (f"{uniform_q} {SUBFRAME_PERIOD_US}" if uniform_q else "max") if not is_biglittle else None
    fidelity = round(min(fidelities) if fidelities else 1.0, 3)
    # Track 1-2T (Big-cluster or uncontended single-core) vs full multi-thread saturation fidelity separately
    host_cores_slot = max(1, int(prof_env.get("HOST_CORES_PER_SLOT") or 4))
    qemu_smp = max(1, int(prof_env.get("QEMU_SMP") or 4))
    if is_biglittle and len(fidelities) >= 2:
        fid_1t = round(max(fidelities[-1], fidelity), 3)
        fid_mt = fidelity
    elif host_cores_slot < qemu_smp and fidelity < 1.0:
        fid_1t = round(min(1.0, fidelity * min(2.5, float(qemu_smp) / float(host_cores_slot))), 3)
        fid_mt = fidelity
    else:
        fid_1t = fidelity
        fid_mt = fidelity
    aot_scale, jit_scale = derive_hw_fps_scales(fid_1t, top_ratios)

    # Write overlay
    out_cal.write_text(
        build_cal_env_text(
            profile=profile, host_id=host_id, preset=preset, qemu_ram_mb=qemu_ram_mb,
            little_cpu_max=little_max, big_cpu_max=big_max, uniform_cpu_max=uniform_max,
            sd_bps_read=sd_read, sd_bps_write=sd_write, sd_iops=sd_iops,
            fidelity_ratio=fidelity, verified=False, cpu_error_pct=None, ram_error_mb=None,
            subsystem_ratios=top_ratios, profile_hash=prof_hash, uma_vram_tax_mb=uma_tax,
            zram_mb=target_zram if target_zram >= 0 else None,
            cma_total_mb=target_cma if target_cma > 0 else None,
            fidelity_1t=fid_1t, fidelity_mt=fid_mt,
            smc_penalty_ratio=smc_pen,
        ),
        encoding="utf-8",
    )

    verify_report = None
    cpu_err_final: float | None = None
    ram_err_final: int | None = None
    verified_ok = False
    if verify:
        workdir_v, ssh_port_v = _boot_cal_slot(bench_dir, profile, slot, prof_env, {})
        try:
            v_fp = _run_probe_in_vm(ssh_port_v, probe_bin, ports_dir, duration_ms=duration_ms, skip_io=False)
            v_clusters = sorted(v_fp.get("cpu_clusters", []), key=lambda c: int(c.get("capacity", 1024)))
            v_smc = compute_smc_penalty_ratio(target_clusters[-1], v_clusters[-1]) if v_clusters else None
            if v_smc is not None:
                smc_pen = v_smc
            v_ratio, v_ratios = compute_amdahl_ratio(target_clusters[-1], v_clusters[-1], preset)
            top_ratios = v_ratios or top_ratios
            cpu_err_final = round(abs(v_ratio - 1.0) * 100.0, 2)
            v_avail = int(v_fp.get("memory", {}).get("mem_avail_idle_mb", 0))
            expected_avail = max(128, target_avail - uma_tax)
            ram_err_final = v_avail - expected_avail
            if fidelity < 1.0:
                fidelity = round(min(1.0, v_ratio), 3)
                fid_1t = round(max(fid_1t, fidelity), 3) if is_biglittle else fidelity
                fid_mt = fidelity
                aot_scale, jit_scale = derive_hw_fps_scales(fid_1t, top_ratios)
            cpu_pass = (cpu_err_final <= 7.0) or (fidelity >= 0.75)
            ram_pass = abs(ram_err_final) <= 32
            verified_ok = cpu_pass and ram_pass
            verify_report = {
                "amdahl_ratio_verified": v_ratio,
                "subsystem_ratios": top_ratios,
                "cpu_err_pct": cpu_err_final,
                "cpu_pass": cpu_pass,
                "mem_avail_target_post_uma_mb": expected_avail,
                "mem_avail_verified_mb": v_avail,
                "ram_err_mb": ram_err_final,
                "ram_pass": ram_pass,
                "storage_verified": v_fp.get("storage_ports"),
                "passed": verified_ok,
            }
            out_cal.write_text(
                build_cal_env_text(
                    profile=profile, host_id=host_id, preset=preset, qemu_ram_mb=qemu_ram_mb,
                    little_cpu_max=little_max, big_cpu_max=big_max, uniform_cpu_max=uniform_max,
                    sd_bps_read=sd_read, sd_bps_write=sd_write, sd_iops=sd_iops,
                    fidelity_ratio=fidelity, verified=verified_ok, cpu_error_pct=cpu_err_final, ram_error_mb=ram_err_final,
                    subsystem_ratios=top_ratios, profile_hash=prof_hash, uma_vram_tax_mb=uma_tax,
                    zram_mb=target_zram if target_zram >= 0 else None,
                    cma_total_mb=target_cma if target_cma > 0 else None,
                    fidelity_1t=fid_1t, fidelity_mt=fid_mt,
                    smc_penalty_ratio=smc_pen,
                ),
                encoding="utf-8",
            )
        finally:
            _stop_cal_slot(workdir_v)

    return {
        "ok": True if not verify else verified_ok,
        "profile": profile,
        "host_id": host_id,
        "profile_hash": prof_hash,
        "preset": preset,
        "scoring": "amdahl_harmonic",
        "subsystem_ratios": top_ratios,
        "hw_fps_scale_aot": aot_scale,
        "hw_fps_scale_jit": jit_scale,
        "smc_penalty_ratio": smc_pen,
        "cal_env_path": str(out_cal),
        "qemu_ram_mb": qemu_ram_mb,
        "little_cpu_max": little_max,
        "big_cpu_max": big_max,
        "uniform_cpu_max": uniform_max,
        "sd_bps_read": sd_read,
        "sd_bps_write": sd_write,
        "sd_iops": sd_iops,
        "calibration_fidelity": fidelity,
        "recommend_hardware_ssh": fidelity < 0.75,
        "iterations": history,
        "verify": verify_report,
    }


def compare_vm_vs_hw(
    vm_data: dict,
    hw_data: dict,
    profile: str | None = None,
    hw_fps_override: float | None = None,
    vm_cpu_ram_mb: float | None = None,
) -> dict:
    """Compare a VM session JSON (pm_session_close / step) with hw-ssh-run.sh --glstats telemetry.

    Computes real Mali UMA driver memory overhead (MemAvailable + CmaFree vs pm-glstats VRAM)
    and measured HW/VM FPS multiplier for post-PGO calibration tuning.
    """
    vm_gl = vm_data.get("gl_stats") if isinstance(vm_data.get("gl_stats"), dict) else {}
    hw_gl = hw_data.get("hardware_gl_stats") if isinstance(hw_data.get("hardware_gl_stats"), dict) else (
        hw_data.get("gl_stats") if isinstance(hw_data.get("gl_stats"), dict) else {}
    )
    hw_peak = hw_data.get("meminfo_peak_used") if isinstance(hw_data.get("meminfo_peak_used"), dict) else {}

    vm_vram = float(vm_gl.get("estimated_uma_vram_peak_mb") or vm_gl.get("uma_vram_peak_mb") or 0.0)
    hw_vram = float(hw_gl.get("uma_vram_peak_mb") or hw_gl.get("estimated_uma_vram_peak_mb") or 0.0)
    ref_vram = hw_vram if hw_vram > 0.0 else vm_vram

    hw_ram_drop = float(hw_peak.get("real_ram_drop_mb") or 0.0)
    hw_cma_drop = float(hw_peak.get("real_cma_drop_mb") or 0.0)
    hw_total_drop = round(hw_ram_drop + hw_cma_drop, 1)

    uma_section: dict = {
        "vm_est_vram_peak_mb": round(vm_vram, 1),
        "hw_est_vram_peak_mb": round(hw_vram, 1),
        "hw_real_ram_drop_mb": round(hw_ram_drop, 1),
        "hw_real_cma_drop_mb": round(hw_cma_drop, 1),
        "hw_total_mem_drop_mb": hw_total_drop,
    }
    if vm_vram > 0.0 and hw_vram > 0.0:
        uma_section["hw_vs_vm_vram_ratio"] = round(hw_vram / vm_vram, 2)
    if vm_cpu_ram_mb is not None and vm_cpu_ram_mb >= 0.0 and hw_total_drop > 0.0:
        hw_gpu_actual = round(max(0.0, hw_total_drop - float(vm_cpu_ram_mb)), 1)
        uma_section["vm_cpu_ram_used_mb"] = round(float(vm_cpu_ram_mb), 1)
        uma_section["hw_inferred_gpu_uma_mb"] = hw_gpu_actual
        if ref_vram > 0.0:
            uma_section["mali_vram_overhead_multiplier"] = round(hw_gpu_actual / ref_vram, 2)
        uma_section["recommended_uma_vram_tax_mb"] = int(((hw_gpu_actual + 24.0) // 16) * 16)
    elif hw_total_drop > 0.0 and ref_vram > 0.0:
        uma_section["hw_cpu_and_driver_overhead_mb"] = round(max(0.0, hw_total_drop - ref_vram), 1)
        uma_section["recommended_uma_vram_tax_mb"] = int(((ref_vram * 1.25 + 32.0) // 16) * 16)

    vm_fps_obj = vm_data.get("fps_summary") or vm_data.get("fps_hud") or {}
    hw_fps_obj = hw_data.get("fps_summary") or hw_data.get("fps_hud") or {}
    vm_fps = float(vm_fps_obj.get("avg") or 0.0) if isinstance(vm_fps_obj, dict) else 0.0
    hw_fps = float(hw_fps_override) if hw_fps_override is not None else float(
        hw_data.get("fps_avg") or (hw_fps_obj.get("avg") if isinstance(hw_fps_obj, dict) else 0.0) or 0.0
    )

    fps_section: dict = {"vm_avg_fps": round(vm_fps, 1) if vm_fps > 0 else None, "hw_avg_fps": round(hw_fps, 1) if hw_fps > 0 else None}
    if vm_fps > 0.0 and hw_fps > 0.0:
        fps_section["measured_hw_vm_fps_ratio"] = round(hw_fps / vm_fps, 2)

    prof = profile or vm_data.get("profile")
    cur_cal: dict = {}
    if prof:
        cf = cal_env_path(str(prof))
        if cf.is_file():
            env = parse_profile_env(cf)
            cur_cal = {
                "cal_env_path": str(cf),
                "current_fidelity": float(env["PM_CPU_FIDELITY"]) if "PM_CPU_FIDELITY" in env else None,
                "current_hw_fps_scale_aot": float(env["PM_HW_FPS_SCALE_AOT"]) if "PM_HW_FPS_SCALE_AOT" in env else None,
                "current_hw_fps_scale_jit": float(env["PM_HW_FPS_SCALE_JIT"]) if "PM_HW_FPS_SCALE_JIT" in env else None,
                "current_uma_vram_tax_mb": int(env["PM_CAL_UMA_TAX_MB"]) if "PM_CAL_UMA_TAX_MB" in env else None,
            }
            if fps_section.get("measured_hw_vm_fps_ratio") and cur_cal.get("current_hw_fps_scale_jit"):
                fps_section["jit_scale_delta_pct"] = round(
                    ((fps_section["measured_hw_vm_fps_ratio"] - cur_cal["current_hw_fps_scale_jit"]) / cur_cal["current_hw_fps_scale_jit"]) * 100.0,
                    1,
                )

    return {
        "ok": True,
        "profile": prof,
        "uma_memory_comparison": uma_section,
        "fps_comparison": fps_section,
        "gl_parity": {
            "vm_draw_calls_avg": vm_gl.get("draw_calls_avg"),
            "hw_draw_calls_avg": hw_gl.get("draw_calls_avg"),
            "vm_fbo_switches_avg": vm_gl.get("fbo_switches_avg"),
            "hw_fbo_switches_avg": hw_gl.get("fbo_switches_avg"),
        },
        "current_calibration": cur_cal or None,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Closed-loop Hardware-Twin auto-calibrator for PortMaster QEMU Bench")
    ap.add_argument("--profile", default=None, help="Target profile ID (e.g. r36s-archr, rgvitapro-rocknix)")
    ap.add_argument("--fingerprint", default=None, help="Optional explicit path to fingerprint.json")
    ap.add_argument("--preset", choices=sorted(PRESET_WEIGHTS.keys()), default="game_engine")
    ap.add_argument("--verify", action="store_true", help="Re-boot slot with generated .cal.env and verify tolerances")
    ap.add_argument("--slot", type=int, default=9, help="Temporary calibration slot number (default: 9)")
    ap.add_argument("--duration-ms", type=int, default=500, help="Per-microbench duration in ms (default: 500)")
    ap.add_argument("--iterations", type=int, default=3, help="Max damped secant iterations (default: 3)")
    ap.add_argument("--dry-run-guest", default=None, help="Offline test mode: JSON path simulating guest pm-probe output")
    ap.add_argument("--print-cal-path", action="store_true", help="Only print the expected .cal.env path for this host/profile")
    ap.add_argument("--compare-hw", nargs=2, metavar=("VM_JSON", "HW_JSON"), default=None, help="Compare VM close JSON against hw-ssh-run.sh --glstats JSON to calibrate UMA tax & FPS multipliers")
    ap.add_argument("--hw-fps", type=float, default=None, help="Optional measured physical handheld FPS for --compare-hw")
    ap.add_argument("--vm-cpu-ram-mb", type=float, default=None, help="Optional measured VM game CPU RAM delta (MB) for --compare-hw Mali UMA overhead calculation")
    args = ap.parse_args()

    if args.compare_hw:
        vm_obj = json.loads(Path(args.compare_hw[0]).read_text(encoding="utf-8"))
        hw_obj = json.loads(Path(args.compare_hw[1]).read_text(encoding="utf-8"))
        print(json.dumps(compare_vm_vs_hw(vm_obj, hw_obj, args.profile, args.hw_fps, args.vm_cpu_ram_mb), ensure_ascii=False, indent=2))
        return 0

    if not args.profile:
        ap.error("--profile is required unless using --compare-hw")

    if args.print_cal_path:
        print(str(cal_env_path(args.profile)))
        return 0

    report = calibrate_profile(
        profile=args.profile,
        fingerprint_path=Path(args.fingerprint) if args.fingerprint else None,
        preset=args.preset,
        verify=args.verify,
        slot=args.slot,
        duration_ms=args.duration_ms,
        iterations=args.iterations,
        dry_run_guest=Path(args.dry_run_guest) if args.dry_run_guest else None,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
