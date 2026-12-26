#!/usr/bin/env bash
# Optional host tuning script for heavy ARM64 profiles (RK3576 / SM8250) on x86_64 Linux (e.g. Ryzen Zen 4)
# Allocates 2 MiB HugePages for QEMU softmmu TLB acceleration and unlocks full single-thread CPU boost.
# Safe for immutable distros (Bazzite/Silverblue): writes only runtime /proc and /sys knobs (no ostree changes).
#
# Usage: sudo ./host/tune-host-zen4.sh [hugepages_2m=2048] [epp=performance]
set -euo pipefail

HUGEPAGES="${1:-2048}"
EPP="${2:-performance}"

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

echo "[tune-host] Granting group 'video' write access (0664) to GPU DPM control for rootless PM_GPU_DPM..."
for p in /sys/class/drm/card*/device/power_dpm_force_performance_level; do
  [[ -e "$p" ]] || continue
  chgrp video "$p" 2>/dev/null || true
  chmod 0664 "$p" 2>/dev/null || true
done

echo "[tune-host] Done. Current cpu0 EPP: $(cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference 2>/dev/null || echo n/a)"
