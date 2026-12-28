#!/usr/bin/env bash
# Optional host tuning script for heavy ARM64 profiles (RK3576 / SM8250) on x86_64 Linux (e.g. Ryzen Zen 4)
# Allocates 2 MiB HugePages for QEMU softmmu TLB acceleration, unlocks full single-thread CPU boost,
# and optionally stabilizes headless AMD iGPU DPM clocks (profile_standard) for low frametime jitter.
# Safe for immutable distros (Bazzite/Silverblue): writes only runtime /proc and /sys knobs (no ostree changes).
#
# Usage: sudo ./host/tune-host-zen4.sh [hugepages_2m=3072] [epp=performance] [gpu_dpm=profile_standard]
#   Default 3072 x 2 MiB (6 GiB) comfortably fits all 4 warm-pool profiles concurrently (rgvitapro + tsps + h700-muos + r36s).
#   Pass gpu_dpm="auto" to leave Radeon DPM in dynamic auto mode, or "profile_standard"/"high" to
#   prevent headless Radeon 780M deep-sleep clock dips that inflate frametime_p99_ms.
set -euo pipefail

HUGEPAGES="${1:-3072}"
EPP="${2:-performance}"
GPU_DPM="${3:-profile_standard}"

echo "[tune-host] Allocating ${HUGEPAGES} x 2 MiB HugePages ($((HUGEPAGES * 2)) MiB)..."
echo "$HUGEPAGES" > /proc/sys/vm/nr_hugepages
grep -E 'HugePages_Total|HugePages_Free|Hugepagesize' /proc/meminfo

echo "[tune-host] Unlocking max CPU frequency & setting EPP=${EPP}..."
for f in /sys/devices/system/cpu/cpu*/cpufreq/cpuinfo_max_freq; do
  [[ -r "$f" ]] || continue
  max_f=$(cat "$f")
  dst="${f/cpuinfo_max_freq/scaling_max_freq}"
  [[ -w "$dst" ]] && echo "$max_f" > "$dst" 2>/dev/null || true
done
for f in /sys/devices/system/cpu/cpu*/cpufreq/energy_performance_preference; do
  [[ -w "$f" ]] && echo "$EPP" > "$f" 2>/dev/null || true
done

echo "[tune-host] Tightening CFS bandwidth slice to 1000 us (matches 4 ms sub-frame cgroup quotas)..."
if [[ -w /proc/sys/kernel/sched_cfs_bandwidth_slice_us ]]; then
  echo 1000 > /proc/sys/kernel/sched_cfs_bandwidth_slice_us 2>/dev/null || true
fi

echo "[tune-host] Configuring GPU DPM permissions (0664 video) & headless stability level=${GPU_DPM}..."
for p in /sys/class/drm/card*/device/power_dpm_force_performance_level; do
  [[ -e "$p" ]] || continue
  chgrp video "$p" 2>/dev/null || true
  chmod 0664 "$p" 2>/dev/null || true
  if [[ -n "$GPU_DPM" && "$GPU_DPM" != "skip" ]]; then
    if ! echo "$GPU_DPM" > "$p" 2>/dev/null; then
      echo "[tune-host] Note: $p rejected '${GPU_DPM}', keeping $(cat "$p" 2>/dev/null || echo auto)"
    fi
  fi
done

echo "[tune-host] Done. cpu0 EPP=$(cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference 2>/dev/null || echo n/a) | cfs_slice=$(cat /proc/sys/kernel/sched_cfs_bandwidth_slice_us 2>/dev/null || echo n/a)us | card0 DPM=$(cat /sys/class/drm/card0/device/power_dpm_force_performance_level 2>/dev/null || echo n/a)"
