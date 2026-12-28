#!/usr/bin/env bash
# Core profile, locking, cgroup, GPU DPM, and calibration helpers for session-ctl.sh

load_profile() {
  local prof="$1"
  local pfile="$BENCH_DIR/profiles/${prof}/profile.env"
  if [[ ! -f "$pfile" ]]; then
    echo "Unknown profile: $prof (missing $pfile)" >&2
    exit 1
  fi
  PROFILE="$prof"
  # shellcheck disable=SC1090
  source "$pfile"
  LOCKDIR="/dev/shm/pm-${PROFILE}-locks"
  mkdir -p "$LOCKDIR" /dev/shm/pm-core-locks
}

sanitize_json() {
  local raw="${1:-}" fallback="${2:-null}"
  if [[ -n "$raw" ]] && printf '%s\n' "$raw" | jq -e . >/dev/null 2>&1; then
    printf '%s' "$raw"
  else
    printf '%s' "$fallback"
  fi
}

profile_phys_cores() {
  local mode="${1:-accurate}" slot="${2:-1}"
  local raw=""
  if [[ -n "${BIGLITTLE_BIG_CORES:-}" || -n "${BIGLITTLE_LITTLE_CORES:-}" ]]; then
    raw="${BIGLITTLE_LITTLE_CORES:-},${BIGLITTLE_BIG_CORES:-}"
  elif [[ -x "$BENCH_DIR/get-slot-cpus.sh" ]]; then
    raw=$("$BENCH_DIR/get-slot-cpus.sh" "$mode" "$slot" "${HOST_CORES_PER_SLOT:-2}" "${HOST_CORE_OFFSET:-0}" 2>/dev/null || true)
  fi
  printf '%s\n' "$raw" | tr ',' '\n' | awk '/^[0-9]+$/ {seen[$1]=1} END {for (c in seen) print c}' | sort -n | paste -sd ' ' -
}

cores_touch_high_cluster() {
  local cores_str="$1" c
  for c in $cores_str; do
    if [[ "$c" =~ ^[0-9]+$ ]] && (( c >= 2 )); then
      return 0
    fi
  done
  return 1
}

acquire_core_group_lock() {
  local mode="${1:-accurate}" cores_str="${2:-}"
  [[ "$mode" == "accurate" ]] || return 0
  cores_touch_high_cluster "$cores_str" || return 0
  mkdir -p /dev/shm/pm-core-locks
  exec 8>"/dev/shm/pm-core-locks/high-cores.lock"
  flock -w "${PM_CORE_LOCK_WAIT_SEC:-60}" 8 || true
}

release_core_group_lock() {
  exec 8>&- 2>/dev/null || true
}

detect_core_contention_json() {
  local my_dir="$WORKDIR"
  local my_mode
  my_mode=$(cat "$my_dir/mode" 2>/dev/null || echo "${MODE:-accurate}")
  [[ "$my_mode" == "accurate" ]] || { echo '[]'; return 0; }
  local my_cores
  my_cores=$(cat "$my_dir/phys_cores" 2>/dev/null || true)
  [[ -n "$my_cores" ]] || { echo '[]'; return 0; }

  local peers=() dir psid ppid pcores pmode pst c mc overlap
  for dir in /dev/shm/pm-*-slot-*; do
    [[ -d "$dir" && "$dir" != "$my_dir" ]] || continue
    [[ -f "$dir/session.id" && -f "$dir/phys_cores" ]] || continue
    pmode=$(cat "$dir/mode" 2>/dev/null || echo "accurate")
    [[ "$pmode" == "accurate" ]] || continue
    ppid=$(cat "$dir/qemu.pid" 2>/dev/null || echo 0)
    [[ "$ppid" =~ ^[0-9]+$ ]] && kill -0 "$ppid" 2>/dev/null || continue
    # Paused VMs (QMP stop / freeze_on_think) consume 0 CPU -> no contention
    pst=$("$BENCH_DIR/analyze-media.py" qmp_status "$dir/qmp.sock" 2>/dev/null | jq -r 'if .running == false then "paused" else "running" end' || echo "running")
    [[ "$pst" == "running" ]] || continue
    pcores=$(cat "$dir/phys_cores" 2>/dev/null || true)
    overlap=0
    for c in $pcores; do
      for mc in $my_cores; do
        if [[ "$c" == "$mc" ]]; then overlap=1; break 2; fi
      done
    done
    if (( overlap == 1 )); then
      psid=$(cat "$dir/session.id" 2>/dev/null || basename "$dir")
      peers+=("$psid")
    fi
  done
  if (( ${#peers[@]} == 0 )); then
    echo '[]'
  else
    printf '%s\n' "${peers[@]}" | jq -R . | jq -s .
  fi
}

set_host_gpu_dpm() {
  local level="${1:-}"
  [[ -n "$level" ]] || return 0
  for p in /sys/class/drm/card*/device/power_dpm_force_performance_level; do
    if [[ -w "$p" ]]; then
      echo "$level" > "$p" 2>/dev/null || true
    fi
  done
}

restore_host_gpu_dpm_if_unused() {
  local cur_workdir="${1:-$WORKDIR}"
  [[ -f "$cur_workdir/gpu_dpm.level" ]] || return 0
  rm -f "$cur_workdir/gpu_dpm.level"
  local f dir pid
  for f in /dev/shm/pm-*-slot-*/gpu_dpm.level; do
    [[ -f "$f" ]] || continue
    dir=$(dirname "$f")
    pid=$(cat "$dir/qemu.pid" 2>/dev/null || echo 0)
    if [[ "$pid" =~ ^[0-9]+$ ]] && kill -0 "$pid" 2>/dev/null; then
      return 0
    fi
  done
  set_host_gpu_dpm "auto"
}

cleanup_slot_cgroup() {
  local cg_cmd=(bash -c)
  local user_cg="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service"
  if [[ ! -w "$user_cg" ]] && command -v distrobox-host-exec >/dev/null 2>&1; then
    cg_cmd=(distrobox-host-exec bash -c)
  fi
  "${cg_cmd[@]}" '
    cg="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service/pm-$1-slot-$2.slice"
    rmdir "$cg"/little-* "$cg"/big-* "$cg/little" "$cg" 2>/dev/null || true
  ' _ "$PROFILE" "$SLOT" 2>/dev/null || true
}

read_cal_fidelity_json() {
  local prof="${1:-$PROFILE}"
  if [[ -x "$BENCH_DIR/calibrate-slot.py" ]]; then
    local cf
    cf=$("$BENCH_DIR/calibrate-slot.py" --profile "$prof" --print-cal-path 2>/dev/null || true)
    if [[ -n "$cf" && -f "$cf" ]]; then
      local fid fid1t fidmt ver preset scoring aot jit ratios uma_tax zram_mb cma_mb smc_pen
      fid=$(awk -F'"' '/^PM_CPU_FIDELITY=/{print $2}' "$cf" 2>/dev/null || true)
      fid1t=$(awk -F'"' '/^PM_CPU_FIDELITY_1T=/{print $2}' "$cf" 2>/dev/null || true)
      fidmt=$(awk -F'"' '/^PM_CPU_FIDELITY_MT=/{print $2}' "$cf" 2>/dev/null || true)
      ver=$(awk -F'"' '/^PM_CAL_VERIFIED=/{print $2}' "$cf" 2>/dev/null || echo "0")
      preset=$(awk -F'"' '/^PM_CAL_PRESET=/{print $2}' "$cf" 2>/dev/null || echo "game_engine")
      scoring=$(awk -F'"' '/^PM_CAL_SCORING=/{print $2}' "$cf" 2>/dev/null || echo "legacy")
      aot=$(awk -F'"' '/^PM_HW_FPS_SCALE_AOT=/{print $2}' "$cf" 2>/dev/null || true)
      jit=$(awk -F'"' '/^PM_HW_FPS_SCALE_JIT=/{print $2}' "$cf" 2>/dev/null || true)
      ratios=$(awk -F'"' '/^PM_CPU_SUBSYSTEM_RATIOS=/{print $2}' "$cf" 2>/dev/null || true)
      uma_tax=$(awk -F'"' '/^PM_CAL_UMA_TAX_MB=/{print $2}' "$cf" 2>/dev/null || true)
      zram_mb=$(awk -F'"' '/^PM_CAL_ZRAM_MB=/{print $2}' "$cf" 2>/dev/null || true)
      cma_mb=$(awk -F'"' '/^PM_CAL_CMA_MB=/{print $2}' "$cf" 2>/dev/null || true)
      smc_pen=$(awk -F'"' '/^PM_SMC_PENALTY_RATIO=/{print $2}' "$cf" 2>/dev/null || true)
      if [[ -n "$fid" ]]; then
        jq -n \
          --argjson fid "$fid" \
          --arg fid1t "$fid1t" \
          --arg fidmt "$fidmt" \
          --argjson ver "$([[ "$ver" == "1" ]] && echo true || echo false)" \
          --arg preset "$preset" \
          --arg scoring "$scoring" \
          --arg aot "$aot" \
          --arg jit "$jit" \
          --arg ratios "$ratios" \
          --arg uma "$uma_tax" \
          --arg zram "$zram_mb" \
          --arg cma "$cma_mb" \
          --arg smc "$smc_pen" \
          '{
            fidelity_ratio: $fid,
            verified: $ver,
            preset: $preset,
            scoring: $scoring,
            recommend_hardware_ssh: ($fid < 0.75)
          }
          + (if $fid1t != "" then {fidelity_1t: ($fid1t|tonumber)} else {} end)
          + (if $fidmt != "" then {fidelity_mt: ($fidmt|tonumber)} else {} end)
          + (if $aot != "" then {hw_fps_scale_aot: ($aot|tonumber)} else {} end)
          + (if $jit != "" then {hw_fps_scale_jit: ($jit|tonumber)} else {} end)
          + (if $ratios != "" then {subsystem_ratios: $ratios} else {} end)
          + (if $uma != "" then {uma_vram_tax_mb: ($uma|tonumber)} else {} end)
          + (if $zram != "" then {zram_mb: ($zram|tonumber)} else {} end)
          + (if $cma != "" then {cma_total_mb: ($cma|tonumber)} else {} end)
          + (if $smc != "" then {smc_penalty_ratio: ($smc|tonumber)} else {} end)'
        return 0
      fi
    fi
  fi
  echo "null"
}

compute_slot_boot_sig() {
  local prof="${1:-$PROFILE}"
  local pfile="$BENCH_DIR/profiles/${prof}/profile.env"
  local basedir="$BENCH_DIR/base/${prof}"
  [[ ! -d "$basedir" && "$prof" == "r36s-archr" && -d "$BENCH_DIR/base" ]] && basedir="$BENCH_DIR/base"
  local dtb="$basedir/virt-device.dtb"
  [[ ! -f "$dtb" && -f "$basedir/virt-r36s.dtb" ]] && dtb="$basedir/virt-r36s.dtb"
  local cal_file=""
  if [[ -x "$BENCH_DIR/calibrate-slot.py" ]]; then
    cal_file=$("$BENCH_DIR/calibrate-slot.py" --profile "$prof" --print-cal-path 2>/dev/null || true)
  fi
  local qbin="${PM_QEMU_BIN:-}"
  if [[ -z "$qbin" && -x "$BENCH_DIR/bin/qemu-system-aarch64" ]]; then
    qbin="$BENCH_DIR/bin/qemu-system-aarch64"
  fi
  qbin="${qbin:-$(command -v qemu-system-aarch64 2>/dev/null || echo qemu-system-aarch64)}"
  local rt_disk="${PM_RUNTIMES_DISK:-$BENCH_DIR/port-disks/runtimes-cache.qcow2}"
  local sig_src="" f
  for f in \
    "$pfile" \
    "$cal_file" \
    "$rt_disk" \
    "$qbin" \
    "$basedir/sys-golden.qcow2" \
    "$basedir/ports-golden.qcow2" \
    "$dtb"; do
    if [[ -n "$f" && -e "$f" ]]; then
      sig_src+="${f}=$(stat -Lc '%Y:%s' "$f" 2>/dev/null || echo 0)"$'\n'
    else
      sig_src+="${f:-none}=missing"$'\n'
    fi
  done
  printf '%s' "$sig_src" | sha256sum | awk '{print substr($1, 1, 16)}'
}
