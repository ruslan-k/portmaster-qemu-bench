#!/usr/bin/env bash
# Multi-profile interactive session controller v4.13 (runs inside distrobox pm-lab or Linux host)
# Usage:
#   session-ctl.sh start <mode> <archive_or_port_disk> <launch_sh> [boot_wait=5] [lease_ttl=600] [profile=rgvitapro-rocknix] [frame_mode=compact] [env_b64=""] [checkpoint=""] [freeze=0]
#   session-ctl.sh step <session_id> <actions> [frame_mode=compact] [freeze_after=0] [telemetry=full]
#   session-ctl.sh replay <session_id> [trace_ref="latest"] [frame_mode=compact] [freeze_after=0] [telemetry=full] [sync_visual=0] [visual_timeout_sec=12] [visual_max_hamming=12]
#   session-ctl.sh checkpoint <session_id> <save|load|list|delete> [name=""] [relaunch=1] [boot_wait=5] [frame_mode=compact]
#   session-ctl.sh inspect <session_id> <kind>
#   session-ctl.sh inspect-passes <session_id>
#   session-ctl.sh debug-hang <session_id>
#   session-ctl.sh patch <session_id> <tar_gz_path>
#   session-ctl.sh exec <session_id> <command_b64>
#   session-ctl.sh relaunch <session_id> [boot_wait=5] [frame_mode=compact]
#   session-ctl.sh close <session_id> [test_exit=1] [baseline_report=""]
#   session-ctl.sh status [profile]
#   session-ctl.sh profiles
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
CMD="${1:?command required}"
shift
SSH_BASE=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5)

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
      local fid ver preset scoring aot jit ratios
      fid=$(awk -F'"' '/^PM_CPU_FIDELITY=/{print $2}' "$cf" 2>/dev/null || true)
      ver=$(awk -F'"' '/^PM_CAL_VERIFIED=/{print $2}' "$cf" 2>/dev/null || echo "0")
      preset=$(awk -F'"' '/^PM_CAL_PRESET=/{print $2}' "$cf" 2>/dev/null || echo "game_engine")
      scoring=$(awk -F'"' '/^PM_CAL_SCORING=/{print $2}' "$cf" 2>/dev/null || echo "legacy")
      aot=$(awk -F'"' '/^PM_HW_FPS_SCALE_AOT=/{print $2}' "$cf" 2>/dev/null || true)
      jit=$(awk -F'"' '/^PM_HW_FPS_SCALE_JIT=/{print $2}' "$cf" 2>/dev/null || true)
      ratios=$(awk -F'"' '/^PM_CPU_SUBSYSTEM_RATIOS=/{print $2}' "$cf" 2>/dev/null || true)
      uma_tax=$(awk -F'"' '/^PM_CAL_UMA_TAX_MB=/{print $2}' "$cf" 2>/dev/null || true)
      if [[ -n "$fid" ]]; then
        jq -n \
          --argjson fid "$fid" \
          --argjson ver "$([[ "$ver" == "1" ]] && echo true || echo false)" \
          --arg preset "$preset" \
          --arg scoring "$scoring" \
          --arg aot "$aot" \
          --arg jit "$jit" \
          --arg ratios "$ratios" \
          --arg uma "$uma_tax" \
          '{
            fidelity_ratio: $fid,
            verified: $ver,
            preset: $preset,
            scoring: $scoring,
            recommend_hardware_ssh: ($fid < 0.75)
          }
          + (if $aot != "" then {hw_fps_scale_aot: ($aot|tonumber)} else {} end)
          + (if $jit != "" then {hw_fps_scale_jit: ($jit|tonumber)} else {} end)
          + (if $ratios != "" then {subsystem_ratios: $ratios} else {} end)
          + (if $uma != "" then {uma_vram_tax_mb: ($uma|tonumber)} else {} end)'
        return 0
      fi
    fi
  fi
  echo "null"
}

qmp_shot() {
  local workdir="$1" out_png="$2"
  rm -f "$out_png"
  if "$BENCH_DIR/analyze-media.py" qmp_shot "${workdir}/qmp.sock" "$out_png" >/dev/null 2>&1 && [[ -s "$out_png" ]]; then
    return 0
  fi
  "${SSH_CMD[@]}" "XDG_RUNTIME_DIR=${GUEST_XDG_RUNTIME_DIR} WAYLAND_DISPLAY=${GUEST_WAYLAND_DISPLAY} grim -" > "$out_png" 2>/dev/null || true
}

is_vm_paused() {
  local st
  st=$("$BENCH_DIR/analyze-media.py" qmp_status "$WORKDIR/qmp.sock" 2>/dev/null | jq -r 'if .running == false then "false" else "true" end' || echo "true")
  [[ "$st" == "false" ]]
}

vm_resume() {
  if is_vm_paused; then
    "$BENCH_DIR/analyze-media.py" qmp_cont "$WORKDIR/qmp.sock" >/dev/null 2>&1 || true
  fi
}

vm_pause() {
  "$BENCH_DIR/analyze-media.py" qmp_stop "$WORKDIR/qmp.sock" >/dev/null 2>&1 || true
}

vpad_send_quick() {
  local line="$1"
  local b64
  b64=$(printf '%s\n' "$line" | base64 -w0)
  if [[ -S "$WORKDIR/vpad.sock" ]]; then
    local res
    res=$("$BENCH_DIR/analyze-media.py" vpad_run "$WORKDIR/vpad.sock" "$WORKDIR/qmp.sock" "$WORKDIR" "$b64" 2>/dev/null || echo '{}')
    if [[ "$(echo "$res" | jq -r '.ok // false')" == "true" ]]; then
      return 0
    fi
  fi
  "${SSH_CMD[@]}" "VPAD_FIFO=/run/pm-vpad.fifo; [[ -p /run/pm-vpad.fifo ]] || VPAD_FIFO=/run/r36s-vpad.fifo; [[ -p \"\$VPAD_FIFO\" ]] && echo $(printf '%q' "$line") > \"\$VPAD_FIFO\"" || true
}

record_trace_step() {
  local actions_str="$1" tel="${2:-full}" frz="${3:-0}" anchor="${4:-}"
  [[ -n "$actions_str" && -d "${WORKDIR:-}" ]] || return 0
  jq -cn \
    --arg actions "$actions_str" \
    --arg telemetry "$tel" \
    --arg anchor "$anchor" \
    --argjson freeze "$([[ "$frz" == "1" ]] && echo true || echo false)" \
    '{
      actions: ($actions | split(";") | map(gsub("^\\s+|\\s+$"; "")) | map(select(length > 0))),
      telemetry: $telemetry,
      freeze: $freeze
    } + (if $anchor != "" then {visual_anchor_dhash: $anchor} else {} end)' >> "$WORKDIR/input.trace.jsonl" 2>/dev/null || true
}

capture_pre_step_dhash() {
  local png="$WORKDIR/frame.png"
  if [[ ! -s "$png" ]]; then
    png="$WORKDIR/_pre_step.png"
    qmp_shot "$WORKDIR" "$png" >/dev/null 2>&1 || true
  fi
  if [[ -s "$png" ]]; then
    "$BENCH_DIR/analyze-media.py" dhash "$png" 2>/dev/null | jq -r '.dhash // ""' || true
  fi
  rm -f "$WORKDIR/_pre_step.png"
}

run_step_actions() {
  local actions_str="$1" allow_strip="${2:-1}"
  local use_vserial=0 all_lines="" all_b64="" vpad_res="" raw="" st=""
  local -a pre_steps=() batch_cmds=() all_steps=()
  INPUT_TRANSPORT="ssh-fifo"
  INPUT_PING_MS="null"
  INPUT_ELAPSED_MS="null"

  # Prefer direct <1ms virtio-serial channel (zero SSH!) whenever no wait_log is requested
  if [[ -S "$WORKDIR/vpad.sock" ]] && [[ "$actions_str" != *"wait_log "* ]]; then
    IFS=';' read -ra pre_steps <<< "$actions_str"
    for raw in "${pre_steps[@]}"; do
      st="${raw#"${raw%%[![:space:]]*}"}"
      st="${st%"${st##*[![:space:]]}"}"
      [[ -z "$st" ]] && continue
      if [[ "$st" == "capture" || "$st" =~ ^@[0-9]+[[:space:]]+capture$ ]]; then
        if (( allow_strip == 1 )); then
          HAS_CAPTURE=1
          all_lines+="${st}"$'\n'
        fi
        continue
      fi
      all_lines+="${st}"$'\n'
    done
    if [[ -z "$all_lines" ]]; then
      use_vserial=1
      INPUT_TRANSPORT="virtio-serial"
      INPUT_ELAPSED_MS="0"
    else
      all_b64=$(printf '%s' "$all_lines" | base64 -w0)
      vpad_res=$("$BENCH_DIR/analyze-media.py" vpad_run "$WORKDIR/vpad.sock" "$WORKDIR/qmp.sock" "$WORKDIR" "$all_b64" 2>/dev/null || echo '{"ok":false}')
      if [[ "$(echo "$vpad_res" | jq -r '.ok // false')" == "true" ]]; then
        use_vserial=1
        INPUT_TRANSPORT="virtio-serial"
        INPUT_PING_MS=$(echo "$vpad_res" | jq -r '.ping_ms // null')
        INPUT_ELAPSED_MS=$(echo "$vpad_res" | jq -r '.elapsed_ms // null')
        if (( allow_strip == 1 )); then
          STRIP_IDX=$(echo "$vpad_res" | jq -r '.captures // 0')
        fi
      fi
    fi
  fi

  if (( use_vserial == 0 )); then
    flush_guest_batch() {
      (( ${#batch_cmds[@]} == 0 )) && return 0
      local joined actions_b64 ports_q
      joined=$(printf '%s\n' "${batch_cmds[@]}")
      batch_cmds=()
      actions_b64=$(printf '%s' "$joined" | base64 -w0)
      ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
      "${SSH_CMD[@]}" "ACTIONS_B64=${actions_b64} PORTS_DIR=${ports_q} bash -s" <<'EOF'
while IFS= read -r raw || [[ -n "$raw" ]]; do
  st="${raw#"${raw%%[![:space:]]*}"}"
  st="${st%"${st##*[![:space:]]}"}"
  [[ -z "$st" ]] && continue
  if [[ "$st" =~ ^sleep[[:space:]]+([0-9.]+)$ ]]; then
    sleep "${BASH_REMATCH[1]}"
  elif [[ "$st" =~ ^wait_log[[:space:]]+([^[:space:]]+)([[:space:]]+([0-9]+))?$ ]]; then
    pat="${BASH_REMATCH[1]}"
    max_s="${BASH_REMATCH[3]:-60}"
    for ((i=0; i<max_s; i++)); do
      ext_log=$(find "$PORTS_DIR" -maxdepth 3 -newer /tmp/port.start_marker -type f \( -name 'log.txt' -o -name '*.log' \) ! -path '*/PortMaster/*' 2>/dev/null | head -n 1 || true)
      if grep -qE "$pat" /tmp/port.log ${ext_log:+"$ext_log"} 2>/dev/null; then
        break
      fi
      pid=$(cat /tmp/port.pid 2>/dev/null || echo 0)
      if [[ "$pid" -gt 0 ]] && ! kill -0 "$pid" 2>/dev/null; then
        break
      fi
      sleep 1
    done
  elif [[ "$st" =~ ^(tap|down|up|chord|stick|dpad|trigger|key|kdown|kup|mouse_move|mouse_click|mouse_rclick|mouse_wheel|reset)([[:space:]][-A-Za-z0-9.]+)*$ ]]; then
    if [[ -p /run/pm-vpad.fifo ]]; then
      echo "$st" > /run/pm-vpad.fifo
    elif [[ -p /run/r36s-vpad.fifo ]]; then
      echo "$st" > /run/r36s-vpad.fifo
    fi
  fi
done < <(printf '%s' "$ACTIONS_B64" | base64 -d)
EOF
    }

    IFS=';' read -ra all_steps <<< "$actions_str"
    for raw in "${all_steps[@]}"; do
      st="${raw#"${raw%%[![:space:]]*}"}"
      st="${st%"${st##*[![:space:]]}"}"
      [[ -z "$st" ]] && continue
      if [[ "$st" == "capture" ]]; then
        if (( allow_strip == 1 )); then
          HAS_CAPTURE=1
          flush_guest_batch
          if (( STRIP_IDX < 4 )); then
            STRIP_IDX=$((STRIP_IDX + 1))
            qmp_shot "$WORKDIR" "$WORKDIR/strip_${STRIP_IDX}.png"
          fi
        fi
      else
        batch_cmds+=("$st")
      fi
    done
    flush_guest_batch
  fi
}

encode_frame_b64() {
  local workdir="$1" src_png="$2" mode="${3:-compact}"
  FRAME_MIME="image/png"
  : > "$workdir/frame.b64"
  if [[ "$mode" == "none" ]] || [[ ! -s "$src_png" ]]; then
    return 0
  fi
  if [[ "$mode" == "strip" ]] && [[ -s "$workdir/frame_strip.jpg" ]]; then
    base64 -w0 "$workdir/frame_strip.jpg" > "$workdir/frame.b64"
    FRAME_MIME="image/jpeg"
    return 0
  fi
  if [[ "$mode" == "compact" ]] && (( DISPLAY_WIDTH > 800 )); then
    if "$BENCH_DIR/analyze-media.py" encode_frame "$src_png" "$workdir/frame_preview.jpg" 960 82 >/dev/null 2>&1 && [[ -s "$workdir/frame_preview.jpg" ]]; then
      base64 -w0 "$workdir/frame_preview.jpg" > "$workdir/frame.b64"
      FRAME_MIME="image/jpeg"
      return 0
    fi
  fi
  base64 -w0 "$src_png" > "$workdir/frame.b64" 2>/dev/null || : > "$workdir/frame.b64"
}

verify_session() {
  local sid="$1"
  if [[ "$sid" =~ ^([a-z0-9_-]+):s([0-9]+)-[a-f0-9]+$ ]]; then
    load_profile "${BASH_REMATCH[1]}"
    SLOT="${BASH_REMATCH[2]}"
  elif [[ "$sid" =~ ^s([0-9]+)-[a-f0-9]+$ ]]; then
    load_profile "${PM_PROFILE:-r36s-archr}"
    SLOT="${BASH_REMATCH[1]}"
  else
    echo "Invalid session_id format: $sid" >&2
    exit 1
  fi
  WORKDIR="/dev/shm/pm-${PROFILE}-slot-${SLOT}"
  if [[ ! -f "$WORKDIR/session.id" ]] || [[ "$(cat "$WORKDIR/session.id")" != "$sid" ]]; then
    echo "Session $sid expired or does not exist" >&2
    exit 1
  fi
  touch "$WORKDIR/lease.heartbeat"
  SSH_PORT=$((SSH_PORT_BASE + SLOT))
  SSH_CMD=(ssh "${SSH_BASE[@]}" -p "${SSH_PORT}" root@127.0.0.1)
}

find_or_build_glstats_so() {
  local arch="${1:-aarch64}"
  local cache_so="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/pm-glstats.${arch}.so"
  local prebuilt="$BENCH_DIR/pm-glstats.${arch}.so"
  local src=""
  for cand in "$BENCH_DIR/pm-glstats.c" "$BENCH_DIR/../guest/pm-glstats.c"; do
    [[ -f "$cand" ]] && { src="$cand"; break; }
  done
  if [[ -f "$prebuilt" && ( -z "$src" || ! "$src" -nt "$prebuilt" ) ]]; then
    echo "$prebuilt"; return 0
  fi
  if [[ -f "$cache_so" && ( -z "$src" || ! "$src" -nt "$cache_so" ) ]]; then
    echo "$cache_so"; return 0
  fi
  if [[ -n "$src" ]]; then
    mkdir -p "$(dirname "$cache_so")"
    if command -v zig >/dev/null 2>&1; then
      local ztarget="aarch64-linux-gnu.2.28"
      [[ "$arch" == "armhf" ]] && ztarget="arm-linux-gnueabihf.2.28"
      if zig cc -target "$ztarget" -shared -fPIC -O2 -s "$src" -o "$cache_so" -ldl -lpthread 2>/dev/null; then
        echo "$cache_so"; return 0
      fi
    elif [[ "$arch" == "aarch64" ]] && command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
      if aarch64-linux-gnu-gcc -shared -fPIC -O2 -s "$src" -o "$cache_so" -ldl -lpthread 2>/dev/null; then
        echo "$cache_so"; return 0
      fi
    elif [[ "$arch" == "armhf" ]] && command -v arm-linux-gnueabihf-gcc >/dev/null 2>&1; then
      if arm-linux-gnueabihf-gcc -shared -fPIC -O2 -s "$src" -o "$cache_so" -ldl -lpthread 2>/dev/null; then
        echo "$cache_so"; return 0
      fi
    fi
  fi
  [[ -f "$prebuilt" ]] && { echo "$prebuilt"; return 0; }
  [[ -f "$cache_so" ]] && { echo "$cache_so"; return 0; }
  return 1
}

launch_guest_port() {
  local launch_sh="$1"
  local env_b64="${2:-}"
  local glstats_64="" glstats_32=""
  glstats_64=$(find_or_build_glstats_so aarch64 2>/dev/null || true)
  glstats_32=$(find_or_build_glstats_so armhf 2>/dev/null || true)
  if [[ -n "$glstats_64" && -f "$glstats_64" ]]; then
    cat "$glstats_64" | "${SSH_CMD[@]}" "mkdir -p /tmp/pm-glstats/aarch64 && cat > /tmp/pm-glstats/aarch64/pm-glstats.so && chmod 755 /tmp/pm-glstats/aarch64/pm-glstats.so && cp -f /tmp/pm-glstats/aarch64/pm-glstats.so /tmp/pm-glstats.so" 2>/dev/null || true
  fi
  if [[ -n "$glstats_32" && -f "$glstats_32" ]]; then
    cat "$glstats_32" | "${SSH_CMD[@]}" "mkdir -p /tmp/pm-glstats/v8l /tmp/pm-glstats/v7l /tmp/pm-glstats/armv7l && cat > /tmp/pm-glstats/v8l/pm-glstats.so && chmod 755 /tmp/pm-glstats/v8l/pm-glstats.so && cp -f /tmp/pm-glstats/v8l/pm-glstats.so /tmp/pm-glstats/v7l/pm-glstats.so && cp -f /tmp/pm-glstats/v8l/pm-glstats.so /tmp/pm-glstats/armv7l/pm-glstats.so" 2>/dev/null || true
  fi
  local mali_max_dim="8192" mali_strict_default="0"
  case "${MALI_CORE:-}" in
    Mali-400|Mali-450) mali_max_dim="4096"; mali_strict_default="1" ;;
    Mali*) mali_strict_default="1" ;;
  esac
  if [[ -n "${PM_MALI_STRICT:-}" ]]; then
    mali_strict_default="$PM_MALI_STRICT"
  fi
  local launch_q ports_q user_q uid_q home_q xdg_q wl_q env_q penv_q mdim_q mstrict_q
  mdim_q=$(printf '%q' "$mali_max_dim")
  mstrict_q=$(printf '%q' "$mali_strict_default")
  launch_q=$(printf '%q' "$launch_sh")
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  user_q=$(printf '%q' "$GUEST_USER")
  uid_q=$(printf '%q' "$GUEST_UID")
  home_q=$(printf '%q' "$GUEST_HOME")
  xdg_q=$(printf '%q' "$GUEST_XDG_RUNTIME_DIR")
  wl_q=$(printf '%q' "${GUEST_WAYLAND_DISPLAY:-}")
  env_q=$(printf '%q' "$env_b64")
  penv_q=$(printf '%q' "${PROFILE_ENV_VARS:-}")

  "${SSH_CMD[@]}" "LAUNCH_SH=${launch_q} PORTS_DIR=${ports_q} GUEST_USER=${user_q} GUEST_UID=${uid_q} GUEST_HOME=${home_q} XDG_RUNTIME_DIR=${xdg_q} WAYLAND_SOCK=${wl_q} ENV_B64=${env_q} PROFILE_ENV_VARS=${penv_q} MALI_MAX_DIM=${mdim_q} MALI_STRICT_DEFAULT=${mstrict_q} bash -s" <<'EOF'
set -euo pipefail
rm -f /tmp/port.log /tmp/port.log.offset /tmp/port.extlog.offset /tmp/port.pid /tmp/port.env_override /tmp/port.io.prev /tmp/port.vmstat.prev
touch /tmp/port.start_marker
if [[ -p /run/pm-vpad.fifo ]]; then
  echo 'reset' > /run/pm-vpad.fifo || true
elif [[ -p /run/r36s-vpad.fifo ]]; then
  echo 'reset' > /run/r36s-vpad.fifo || true
fi

if [[ -n "${ENV_B64:-}" ]]; then
  echo "$ENV_B64" | base64 -d > /tmp/port.env_override 2>/dev/null || true
fi

if [[ -f /etc/pm-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/pm-bench.env
elif [[ -f /etc/r36s-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/r36s-bench.env
fi
if [[ -n "${PROFILE_ENV_VARS:-}" ]]; then
  for kv in $PROFILE_ENV_VARS; do
    [[ "$kv" == *=* ]] && export "${kv?}"
  done
fi
if [[ -z "${WAYLAND_SOCK:-}" && "${SDL_VIDEODRIVER:-}" != "kmsdrm" ]]; then
  for s in "${XDG_RUNTIME_DIR}"/wayland-* "/run/user/${GUEST_UID}"/wayland-*; do
    [[ -S "$s" ]] && { XDG_RUNTIME_DIR="$(dirname "$s")"; WAYLAND_SOCK="$(basename "$s")"; break; }
  done
fi

chmod +x "${PORTS_DIR}/${LAUNCH_SH}" 2>/dev/null || true

if [[ "$GUEST_USER" == "root" ]]; then
  export HOME="$GUEST_HOME"
  export XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR"
  [[ -n "${WAYLAND_SOCK:-}" ]] && export WAYLAND_DISPLAY="$WAYLAND_SOCK"
  command -v pw-metadata >/dev/null 2>&1 && pw-metadata -n settings 0 clock.force-quantum 2048 >/dev/null 2>&1 || true
  export MESA_GLES_VERSION_OVERRIDE=3.1
  if [[ -d /usr/lib/dri ]]; then
    export LIBGL_DRIVERS_PATH=/usr/lib/dri
  elif [[ -d /usr/lib/aarch64-linux-gnu/dri ]]; then
    export LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/dri
  fi
  if [[ -d /usr/lib/gbm ]]; then
    export GBM_BACKENDS_PATH=/usr/lib/gbm
  elif [[ -d /usr/lib/aarch64-linux-gnu/gbm ]]; then
    export GBM_BACKENDS_PATH=/usr/lib/aarch64-linux-gnu/gbm
  fi
  rm -rf /tmp/port-shaders /tmp/port-hud /tmp/port-glstats && mkdir -p /tmp/port-shaders /tmp/port-hud /tmp/port-glstats
  export MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders
  export GALLIUM_HUD_VISIBLE=false
  export GALLIUM_HUD_DUMP_DIR=/tmp/port-hud
  export GALLIUM_HUD_PERIOD=0.5
  export GALLIUM_HUD="fps,frametime"
  if [[ -f /usr/share/vulkan/explicit_layer.d/VkLayer_MESA_overlay.json ]]; then
    export VK_INSTANCE_LAYERS="${VK_INSTANCE_LAYERS:+${VK_INSTANCE_LAYERS}:}VK_LAYER_MESA_overlay"
    export VK_LAYER_MESA_OVERLAY_CONFIG="output_file=/tmp/port-hud/vk-overlay.csv,fps,frame_timing,submit,draw"
  fi
  if [[ -s /tmp/port.env_override ]]; then
    # shellcheck disable=SC1091
    source /tmp/port.env_override
  fi
  if [[ "${PM_DISABLE_GLSTATS:-0}" != "1" && ( -f /tmp/pm-glstats/aarch64/pm-glstats.so || -f /tmp/pm-glstats.so ) ]]; then
    export PM_GLSTATS_DIR=/tmp/port-glstats
    export PM_GLSTATS_PORTS_DIR="$PORTS_DIR"
    export PM_MALI_STRICT="${PM_MALI_STRICT:-${MALI_STRICT_DEFAULT:-0}}"
    export PM_MALI_MAX_TEX_DIM="${PM_MALI_MAX_TEX_DIM:-${MALI_MAX_DIM:-8192}}"
    if [[ -f /tmp/pm-glstats/aarch64/pm-glstats.so ]]; then
      export LD_PRELOAD="/tmp/pm-glstats/\$PLATFORM/pm-glstats.so${LD_PRELOAD:+:$LD_PRELOAD}"
    else
      export LD_PRELOAD="/tmp/pm-glstats.so${LD_PRELOAD:+:$LD_PRELOAD}"
    fi
  fi
  cd "$PORTS_DIR"
  rm -f /tmp/port-ld.log* /tmp/port-strace.log
  if [[ "${PM_DIAG_TRACE:-}" == "ld" ]]; then
    export LD_DEBUG=libs,bindings
    export LD_DEBUG_OUTPUT=/tmp/port-ld.log
    nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  elif [[ "${PM_DIAG_TRACE:-}" == "syscalls" ]] && command -v strace >/dev/null 2>&1; then
    nohup strace -f -e trace=file,process,ioctl,mmap -o /tmp/port-strace.log "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  else
    nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  fi
  echo $! > /tmp/port.pid
else
  WL_PART=""
  [[ -n "${WAYLAND_SOCK:-}" ]] && WL_PART="WAYLAND_DISPLAY=${WAYLAND_SOCK}"
  su - "$GUEST_USER" -c "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} ${WL_PART} ${PROFILE_ENV_VARS:-} MESA_GLES_VERSION_OVERRIDE=3.1 MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders GALLIUM_HUD_VISIBLE=false GALLIUM_HUD_DUMP_DIR=/tmp/port-hud GALLIUM_HUD_PERIOD=0.5 GALLIUM_HUD=fps,frametime; if [ -f /usr/share/vulkan/explicit_layer.d/VkLayer_MESA_overlay.json ]; then export VK_INSTANCE_LAYERS=VK_LAYER_MESA_overlay VK_LAYER_MESA_OVERLAY_CONFIG=output_file=/tmp/port-hud/vk-overlay.csv,fps,frame_timing,submit,draw; fi; rm -rf /tmp/port-shaders /tmp/port-hud /tmp/port-glstats /tmp/port-ld.log* /tmp/port-strace.log && mkdir -p /tmp/port-shaders /tmp/port-hud /tmp/port-glstats; [ -s /tmp/port.env_override ] && source /tmp/port.env_override; if [ \"\${PM_DISABLE_GLSTATS:-0}\" != \"1\" ] && [ -f /tmp/pm-glstats/aarch64/pm-glstats.so ]; then export PM_GLSTATS_DIR=/tmp/port-glstats PM_GLSTATS_PORTS_DIR='${PORTS_DIR}' PM_MALI_STRICT=\"\${PM_MALI_STRICT:-${MALI_STRICT_DEFAULT:-0}}\" PM_MALI_MAX_TEX_DIM=\"\${PM_MALI_MAX_TEX_DIM:-${MALI_MAX_DIM:-8192}}\" LD_PRELOAD=\"/tmp/pm-glstats/\\\$PLATFORM/pm-glstats.so\${LD_PRELOAD:+:\$LD_PRELOAD}\"; elif [ \"\${PM_DISABLE_GLSTATS:-0}\" != \"1\" ] && [ -f /tmp/pm-glstats.so ]; then export PM_GLSTATS_DIR=/tmp/port-glstats PM_GLSTATS_PORTS_DIR='${PORTS_DIR}' PM_MALI_STRICT=\"\${PM_MALI_STRICT:-${MALI_STRICT_DEFAULT:-0}}\" LD_PRELOAD=\"/tmp/pm-glstats.so\${LD_PRELOAD:+:\$LD_PRELOAD}\"; fi; cd '${PORTS_DIR}'; if [ \"\${PM_DIAG_TRACE:-}\" = \"ld\" ]; then export LD_DEBUG=libs,bindings LD_DEBUG_OUTPUT=/tmp/port-ld.log; nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & elif [ \"\${PM_DIAG_TRACE:-}\" = \"syscalls\" ] && command -v strace >/dev/null 2>&1; then nohup strace -f -e trace=file,process,ioctl,mmap -o /tmp/port-strace.log ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & else nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & fi; echo \$! > /tmp/port.pid"
fi
EOF
}

audit_teardown_json() {
  local ports_q home_q
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  home_q=$(printf '%q' "$GUEST_HOME")
  "${SSH_CMD[@]}" "PORTS_DIR=${ports_q} GUEST_HOME=${home_q} bash -s" <<'EOF'
if [[ -f /etc/pm-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/pm-bench.env
elif [[ -f /etc/r36s-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/r36s-bench.env
fi
join_csv() { tr '\n' ',' | sed 's/,,*/,/g; s/^,//; s/,$//'; }
orphans=$(cat /proc/[0-9]*/comm 2>/dev/null | grep -E '^(gptokeyb|gptokeyb2|box64|box86|gmloader|gmloadernext|love|godot|frt|higu-native|ua_host)$' | sort -u | join_csv || true)
ports_procs=$(ls -l /proc/[0-9]*/exe 2>/dev/null | awk -v pd="$PORTS_DIR/" 'index($0, "-> " pd) { split($0, a, "/"); p=a[3]; cmd=""; getline cmd < ("/proc/" p "/comm"); close("/proc/" p "/comm"); if (cmd != "") print cmd }' | sort -u | join_csv || true)
if [[ -n "$ports_procs" ]]; then
  if [[ -n "$orphans" ]]; then orphans="${orphans},${ports_procs}"; else orphans="$ports_procs"; fi
fi
squash_mounts=$(awk '$3 == "squashfs" && $2 !~ /^\/(usr|lib|var|sysroot|flash)/ {print $2}' /proc/mounts 2>/dev/null | join_csv || true)
snd_holders=$(ls -l /proc/[0-9]*/fd/ 2>/dev/null | awk '/^\/proc\/[0-9]+\/fd\/:/ { split($0,a,"/"); p=a[3]; next } /-> \/dev\/snd\// { print p }' | sort -u | join_csv || true)
home_leaks=""
if [[ -d "$GUEST_HOME" && -f /tmp/port.start_marker ]]; then
  home_leaks=$(find "$GUEST_HOME" -xdev -mindepth 1 -newer /tmp/port.start_marker -type f \
    ! -path '*/.cache/*' ! -name '.bash_history' ! -path '*/.local/share/sway*' \
    ! -path '*/.local/state/wireplumber/*' ! -path '*/.config/PortMaster/*' ! -name 'pm_dialog.txt' \
    ! -name 'device_info_*.txt' ! -name '.boot_last_step' ! -path '*/.config/profile.d/*' \
    2>/dev/null | head -n 20 | join_csv || true)
fi
printf '{"orphan_processes":"%s","leftover_squashfs":"%s","audio_dev_holders":"%s","unbound_home_files":"%s"}' \
  "$orphans" "$squash_mounts" "$snd_holders" "$home_leaks"
EOF
}

collect_state_json() {
  local sid="$1" frame_mode="${2:-compact}"
  if [[ "$frame_mode" != "none" && "$frame_mode" != "strip" ]]; then
    qmp_shot "$WORKDIR" "$WORKDIR/frame.png"
  fi

  local ports_q guest_raw
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  guest_raw=$("${SSH_CMD[@]}" "PORTS_DIR=${ports_q} bash -s" <<'EOF'
pid=$(cat /tmp/port.pid 2>/dev/null || echo 0)
alive=false
if [[ "$pid" -gt 0 ]] && kill -0 "$pid" 2>/dev/null; then
  alive=true
else
  for exe in /proc/[0-9]*/exe; do
    t=$(readlink "$exe" 2>/dev/null || true)
    if [[ "$t" == "${PORTS_DIR}/"* ]]; then alive=true; break; fi
  done
fi
oom=$(dmesg | grep -c 'Out of memory' || true)
mem_avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
zram_mb=$(awk '{print int($1/1048576)}' /sys/block/zram0/mm_stat 2>/dev/null || echo 0)
gl4es_proc=$(grep -sl 'gl4es' /proc/[0-9]*/maps 2>/dev/null | wc -l || echo 0)
alsa_running=$(grep -l 'state: RUNNING' /proc/asound/card*/pcm*p/sub*/status 2>/dev/null | wc -l || echo 0)

# Collect delta from /tmp/port.log AND auto-discovered port log.txt (for ports doing `exec > $GAMEDIR/log.txt`)
delta_raw=""
last=$(cat /tmp/port.log.offset 2>/dev/null || echo 0)
cur=$(stat -c %s /tmp/port.log 2>/dev/null || echo 0)
if (( cur > last )); then
  delta_raw+=$(tail -c +$((last + 1)) /tmp/port.log | tail -n 60)
  echo "$cur" > /tmp/port.log.offset
fi

ext_log=""
if [[ -f /tmp/port.start_marker ]]; then
  ext_log=$(find "$PORTS_DIR" -maxdepth 3 -newer /tmp/port.start_marker -type f \( -name 'log.txt' -o -name '*.log' \) ! -path '*/PortMaster/*' 2>/dev/null | head -n 1 || true)
fi
if [[ -n "$ext_log" && -f "$ext_log" ]]; then
  el_last=$(cat /tmp/port.extlog.offset 2>/dev/null || echo 0)
  el_cur=$(stat -c %s "$ext_log" 2>/dev/null || echo 0)
  if (( el_cur > el_last )); then
    el_chunk=$(tail -c +$((el_last + 1)) "$ext_log")
    hitch_cnt=$(printf '%s\n' "$el_chunk" | grep -c '^\[hitch\]' || true)
    el_clean=$(printf '%s\n' "$el_chunk" | grep -v '^\[hitch\]' | awk '
      { if ($0 == prev) { cnt++ } else { if (NR > 1) print (cnt > 1 ? prev "  [x" cnt "]" : prev); prev = $0; cnt = 1 } }
      END { if (NR > 0) print (cnt > 1 ? prev "  [x" cnt "]" : prev) }
    ' | tail -n 55 || true)
    [[ -n "$delta_raw" ]] && delta_raw+=$'\n'
    delta_raw+="[${ext_log}]"
    (( hitch_cnt > 0 )) && delta_raw+=" (${hitch_cnt} [hitch] lines omitted)"
    [[ -n "$el_clean" ]] && delta_raw+=$'\n'"$el_clean"
    echo "$el_cur" > /tmp/port.extlog.offset
  fi
fi

hud_raw=""
for hf in $(ls -1t /tmp/port-hud/fps* 2>/dev/null || true); do
  if [[ -s "$hf" ]]; then
    hud_raw=$(tail -n 20 "$hf" 2>/dev/null || true)
    break
  fi
done
dc_raw=""
for df in $(ls -1t /tmp/port-hud/draw-calls* 2>/dev/null || true); do
  if [[ -s "$df" ]]; then
    dc_raw=$(tail -n 20 "$df" 2>/dev/null || true)
    break
  fi
done
ft_raw=""
for ff in $(ls -1t /tmp/port-hud/frametime* 2>/dev/null || true); do
  if [[ -s "$ff" ]]; then
    ft_raw=$(tail -n 200 "$ff" 2>/dev/null || true)
    break
  fi
done
glstats_raw=""
for gf in /tmp/port-glstats/stats.*.json; do
  case "$gf" in *.passes.json|*.crash.json) continue ;; esac
  [[ -s "$gf" ]] && glstats_raw+="$(cat "$gf" 2>/dev/null)"$'\n'
done
vk_csv_raw=""
if [[ -s /tmp/port-hud/vk-overlay.csv ]]; then
  vk_csv_raw=$(head -n 1 /tmp/port-hud/vk-overlay.csv; tail -n 60 /tmp/port-hud/vk-overlay.csv)
fi

# Snapshot genuine block-layer read stats (/sys/block/sda|vdb/stat) for microSD streaming risk (zero pipe/socket noise)
io_rb_cur=0; io_ri_cur=0
io_ts_ms=$(date +%s%3N 2>/dev/null || echo $(( $(date +%s) * 1000 )))
blk_stat=""
if [[ -r /sys/block/sda/stat ]]; then
  blk_stat="/sys/block/sda/stat"
elif [[ -r /sys/block/vdb/stat ]]; then
  blk_stat="/sys/block/vdb/stat"
fi
if [[ -n "$blk_stat" ]]; then
  read -r _rios _rmrg _rsec _rest < "$blk_stat" 2>/dev/null || true
  io_ri_cur="${_rios:-0}"
  io_rb_cur=$(( ${_rsec:-0} * 512 ))
fi
io_rb_delta=-1; io_ri_delta=-1; io_dt_ms=0
if [[ -f /tmp/port.io.prev ]]; then
  read -r prev_ts prev_rb prev_ri < /tmp/port.io.prev 2>/dev/null || true
  if [[ -n "${prev_ts:-}" && "$io_ts_ms" -gt "$prev_ts" && "$io_rb_cur" -ge "${prev_rb:-0}" && "$io_ri_cur" -ge "${prev_ri:-0}" ]]; then
    io_dt_ms=$((io_ts_ms - prev_ts))
    io_rb_delta=$((io_rb_cur - prev_rb))
    io_ri_delta=$((io_ri_cur - prev_ri))
  fi
fi
printf '%s %s %s\n' "$io_ts_ms" "$io_rb_cur" "$io_ri_cur" > /tmp/port.io.prev

# Snapshot ZRAM swap paging (/proc/vmstat pswpin/pswpout) + memory PSI (some avg10) for ZRAM_THRASH_RISK
read -r sw_in_cur sw_out_cur <<< "$(awk '/^pswpin /{i=$2} /^pswpout /{o=$2} END{printf "%d %d", i+0, o+0}' /proc/vmstat 2>/dev/null || echo '0 0')"
psi_mem_some10=$(awk '/^some /{for(i=1;i<=NF;i++) if($i ~ /^avg10=/){sub(/^avg10=/,"",$i); print $i; exit}}' /proc/pressure/memory 2>/dev/null || echo 0)
[[ "$psi_mem_some10" =~ ^[0-9]+(\.[0-9]+)?$ ]] || psi_mem_some10="0"
sw_in_delta=-1; sw_out_delta=-1; sw_dt_ms=0
if [[ -f /tmp/port.vmstat.prev ]]; then
  read -r prev_sw_ts prev_sw_in prev_sw_out < /tmp/port.vmstat.prev 2>/dev/null || true
  if [[ -n "${prev_sw_ts:-}" && "$io_ts_ms" -gt "$prev_sw_ts" && "$sw_in_cur" -ge "${prev_sw_in:-0}" && "$sw_out_cur" -ge "${prev_sw_out:-0}" ]]; then
    sw_dt_ms=$((io_ts_ms - prev_sw_ts))
    sw_in_delta=$((sw_in_cur - prev_sw_in))
    sw_out_delta=$((sw_out_cur - prev_sw_out))
  fi
fi
printf '%s %s %s\n' "$io_ts_ms" "$sw_in_cur" "$sw_out_cur" > /tmp/port.vmstat.prev

hud_b64=$(printf '%s' "$hud_raw" | base64 -w0)
dc_b64=$(printf '%s' "$dc_raw" | base64 -w0)
ft_b64=$(printf '%s' "$ft_raw" | base64 -w0)
gls_b64=$(printf '%s' "$glstats_raw" | base64 -w0)
vkcsv_b64=$(printf '%s' "$vk_csv_raw" | base64 -w0)
delta=$(printf '%s' "$delta_raw" | base64 -w0)
printf '{"port_running":%s,"oom_kills":%d,"mem_avail_mb":%d,"zram_used_mb":%d,"gl4es_mapped_procs":%d,"alsa_pcm_running":%d,"ext_log":"%s","io_rb_d":%d,"io_ri_d":%d,"io_dt_ms":%d,"sw_in_d":%d,"sw_out_d":%d,"sw_dt_ms":%d,"psi_mem_some10":%s,"delta_b64":"%s","hud_b64":"%s","dc_b64":"%s","ft_b64":"%s","gls_b64":"%s","vkcsv_b64":"%s"}' \
  "$alive" "$oom" "$mem_avail" "$zram_mb" "$gl4es_proc" "$alsa_running" "$ext_log" "$io_rb_delta" "$io_ri_delta" "$io_dt_ms" "$sw_in_delta" "$sw_out_delta" "$sw_dt_ms" "$psi_mem_some10" "$delta" "$hud_b64" "$dc_b64" "$ft_b64" "$gls_b64" "$vkcsv_b64"
EOF
)

  local delta_txt audio_json fps_json cal_json est_hw_json dc_b64 ft_b64 gls_b64 vkcsv_b64 glstats_json mem_avail_cur uma_tax_cur dev_ram_cur io_rb_d io_ri_d io_dt_ms io_json sw_in_d sw_out_d sw_dt_ms psi_m10 zram_cur zram_json cont_peers
  delta_txt=$(echo "$guest_raw" | jq -r '.delta_b64' | base64 -d 2>/dev/null || true)
  dc_b64=$(echo "$guest_raw" | jq -r '.dc_b64 // ""')
  ft_b64=$(echo "$guest_raw" | jq -r '.ft_b64 // ""')
  gls_b64=$(echo "$guest_raw" | jq -r '.gls_b64 // ""')
  vkcsv_b64=$(echo "$guest_raw" | jq -r '.vkcsv_b64 // ""')
  mem_avail_cur=$(echo "$guest_raw" | jq -r '.mem_avail_mb // -1')
  zram_cur=$(echo "$guest_raw" | jq -r '.zram_used_mb // 0')
  io_rb_d=$(echo "$guest_raw" | jq -r '.io_rb_d // -1')
  io_ri_d=$(echo "$guest_raw" | jq -r '.io_ri_d // -1')
  io_dt_ms=$(echo "$guest_raw" | jq -r '.io_dt_ms // 0')
  io_json="null"
  if (( io_dt_ms >= 1000 && io_rb_d >= 0 && io_ri_d >= 0 )); then
    local io_dt_s
    io_dt_s=$(awk -v ms="$io_dt_ms" 'BEGIN {printf "%.3f", ms / 1000.0}')
    io_json=$("$BENCH_DIR/analyze-media.py" io_stream "$io_rb_d" "$io_ri_d" "$io_dt_s" "${SD_BPS_READ:-35000000}" "${SD_IOPS:-1500}" 2>/dev/null || echo 'null')
    [[ -n "$io_json" ]] || io_json="null"
  fi
  sw_in_d=$(echo "$guest_raw" | jq -r '.sw_in_d // -1')
  sw_out_d=$(echo "$guest_raw" | jq -r '.sw_out_d // -1')
  sw_dt_ms=$(echo "$guest_raw" | jq -r '.sw_dt_ms // 0')
  psi_m10=$(echo "$guest_raw" | jq -r '.psi_mem_some10 // 0')
  zram_json="null"
  if (( sw_dt_ms >= 1000 && sw_in_d >= 0 && sw_out_d >= 0 )); then
    local sw_dt_s
    sw_dt_s=$(awk -v ms="$sw_dt_ms" 'BEGIN {printf "%.3f", ms / 1000.0}')
    zram_json=$("$BENCH_DIR/analyze-media.py" zram_thrash "$sw_in_d" "$sw_out_d" "$sw_dt_s" "$psi_m10" "$zram_cur" 2>/dev/null || echo 'null')
    zram_json=$(sanitize_json "$zram_json" "null")
    if [[ "$zram_json" != "null" ]]; then
      printf '%s\n' "$zram_json" > "$WORKDIR/zram_last.json" 2>/dev/null || true
      if [[ "$(echo "$zram_json" | jq -r '.zram_thrash_risk // false')" == "true" ]]; then
        printf '%s\n' "$zram_json" > "$WORKDIR/zram_worst.json" 2>/dev/null || true
      fi
    fi
  fi
  local hud_decoded
  hud_decoded=$(echo "$guest_raw" | jq -r '.hud_b64 // ""' | base64 -d 2>/dev/null || true)
  fps_json="null"
  if [[ -n "$hud_decoded" ]]; then
    fps_json=$(printf '%s' "$hud_decoded" | "$BENCH_DIR/analyze-media.py" hud_fps - 20 "$dc_b64" "$ft_b64" 2>/dev/null || true)
  fi
  fps_json=$(sanitize_json "$fps_json" "null")
  cal_json=$(read_cal_fidelity_json "$PROFILE" 2>/dev/null || echo "null")
  uma_tax_cur=$(echo "$cal_json" | jq -r '.uma_vram_tax_mb // empty' 2>/dev/null || true)
  [[ -n "$uma_tax_cur" ]] || uma_tax_cur="${UMA_VRAM_TAX_MB:-0}"
  dev_ram_cur=$(( ${QEMU_RAM_MB:-0} + ${uma_tax_cur%.*} ))
  glstats_json="null"
  if [[ -n "$gls_b64" ]]; then
    glstats_json=$("$BENCH_DIR/analyze-media.py" glstats "$gls_b64" "$mem_avail_cur" "$uma_tax_cur" "$dev_ram_cur" 1 "${MALI_CORE:-}" 2>/dev/null || echo 'null')
    [[ -n "$glstats_json" ]] || glstats_json="null"
  fi
  if [[ "$fps_json" == "null" && -n "$vkcsv_b64" ]]; then
    fps_json=$(printf '%s' "$vkcsv_b64" | base64 -d 2>/dev/null | "$BENCH_DIR/analyze-media.py" vk_overlay_fps - 20 2>/dev/null || echo 'null')
    [[ -n "$fps_json" ]] || fps_json="null"
  fi
  if [[ "$fps_json" == "null" && "$glstats_json" != "null" ]]; then
    fps_json=$("$BENCH_DIR/analyze-media.py" vk_glstats_fps "$glstats_json" 2>/dev/null || echo 'null')
    [[ -n "$fps_json" ]] || fps_json="null"
  fi
  # Capture post-warmup QMP info jit checkpoint once frames >= 120 to separate startup Mono JIT from gameplay SMC
  if [[ ! -f "$WORKDIR/jit_gameplay.json" && "$glstats_json" != "null" ]]; then
    local _gframes
    _gframes=$(echo "$glstats_json" | jq -r '.frames // 0' 2>/dev/null || echo 0)
    if (( _gframes >= 120 )); then
      "$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" > "$WORKDIR/jit_gameplay.json" 2>/dev/null || rm -f "$WORKDIR/jit_gameplay.json"
    fi
  fi
  est_hw_json=$("$BENCH_DIR/analyze-media.py" hw_fps_est "$fps_json" "$cal_json" "${DISPLAY_REFRESH:-60}" "${MALI_CORE:-}" "null" "$glstats_json" 2>/dev/null || echo 'null')
  [[ -n "$est_hw_json" ]] || est_hw_json="null"
  encode_frame_b64 "$WORKDIR" "$WORKDIR/frame.png" "$frame_mode"
  audio_json=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 2.5 2>/dev/null || echo '{}')
  local vid_quick="null"
  if [[ -s "$WORKDIR/frame.png" ]]; then
    vid_quick=$("$BENCH_DIR/analyze-media.py" video "$WORKDIR/frame.png" "-" "$DISPLAY_WIDTH" "$DISPLAY_HEIGHT" 2>/dev/null || echo 'null')
    vid_quick=$(sanitize_json "$vid_quick" "null")
  fi
  cont_peers=$(detect_core_contention_json 2>/dev/null || echo '[]')
  local hints_json
  hints_json=$("$BENCH_DIR/analyze-media.py" remediation "$glstats_json" "$io_json" "null" "$audio_json" "null" "$vid_quick" "$zram_json" 2>/dev/null || echo '[]')
  [[ -n "$hints_json" ]] || hints_json="[]"
  if [[ "$(echo "$cont_peers" | jq 'length')" -gt 0 ]]; then
    hints_json=$(echo "$hints_json" | jq '. + [{code:"CPU_CORE_CONTENTION", action:"Another active unpaused accurate session overlaps physical host cores (e.g. rgvitapro-rocknix + tsps-spruce on cores 4..7); pass freeze_on_think=true or close the peer session for repeatable FPS/p99."}]')
  fi

  echo "$guest_raw" | jq \
    --arg sid "$sid" \
    --arg prof "$PROFILE" \
    --arg dev "$DEVICE_NAME" \
    --arg cfw "$CFW_NAME" \
    --arg slot "$SLOT" \
    --arg log_delta "$delta_txt" \
    --arg fmime "$FRAME_MIME" \
    --rawfile frame "$WORKDIR/frame.b64" \
    --argjson audio "$audio_json" \
    --argjson fps "$fps_json" \
    --argjson gls "$glstats_json" \
    --argjson iost "$io_json" \
    --argjson zram "$zram_json" \
    --argjson est_hw "$est_hw_json" \
    --argjson hints "$hints_json" \
    --argjson peers "$cont_peers" \
    'del(.delta_b64, .hud_b64, .dc_b64, .ft_b64, .gls_b64, .vkcsv_b64, .io_rb_d, .io_ri_d, .io_dt_ms, .sw_in_d, .sw_out_d, .sw_dt_ms, .psi_mem_some10) + {session_id: $sid, profile: $prof, device: $dev, cfw: $cfw, slot: ($slot|tonumber), fps_hud: $fps, gl_stats: $gls, io_streaming: $iost, zram_thrashing: $zram, estimated_hw_fps: $est_hw, audio_live: $audio, log_delta: $log_delta, frame_mime: $fmime, frame_b64: $frame} + (if ($hints|length) > 0 then {remediation_hints: $hints} else {} end) + (if ($peers|length) > 0 then {cpu_contention_warning: true, cpu_contention_peers: $peers} else {} end)'
}

case "$CMD" in
  profiles)
    items=()
    for pfile in "$BENCH_DIR"/profiles/*/profile.env; do
      [[ -f "$pfile" ]] || continue
      # shellcheck disable=SC1090
      source "$pfile"
      base="$BENCH_DIR/base/${PROFILE_ID}"
      [[ ! -d "$base" && "$PROFILE_ID" == "r36s-archr" && -f "$BENCH_DIR/base/sys-golden.qcow2" ]] && base="$BENCH_DIR/base"
      has_img=false
      [[ -f "$base/sys-golden.qcow2" && -f "$base/ports-golden.qcow2" ]] && has_img=true
      ready=$(ls /dev/shm/pm-"${PROFILE_ID}"-slot-*/READY 2>/dev/null | wc -l || true)
      cal_json=$(read_cal_fidelity_json "$PROFILE_ID" 2>/dev/null || echo "null")
      items+=("$(jq -n \
        --arg id "$PROFILE_ID" --arg dev "$DEVICE_NAME" --arg cfw "$CFW_NAME" \
        --arg cpu "$QEMU_CPU" --argjson smp "$QEMU_SMP" --argjson ram "$QEMU_RAM_MB" \
        --arg res "${DISPLAY_WIDTH}x${DISPLAY_HEIGHT}" \
        --arg sval "${SHADER_VALIDATOR:-${MALI_CORE:-none}}" \
        --arg ehk "${EXIT_HOTKEY:-SELECT START}" \
        --arg mglibc "${MAX_GLIBC_VER:-2.36}" \
        --argjson cal "$cal_json" \
        --argjson img "$has_img" --argjson ready "$ready" \
        '{profile:$id,device:$dev,cfw:$cfw,cpu:$cpu,smp:$smp,ram_mb:$ram,resolution:$res,max_glibc:$mglibc,shader_validator:$sval,exit_hotkey:$ehk,calibration:$cal,golden_images_ready:$img,warm_ready_slots:$ready}')")
    done
    disks=$(ls "$BENCH_DIR"/port-disks/*.qcow2 2>/dev/null | xargs -r -n1 basename | sed 's/\.qcow2$//' | jq -R . | jq -s . || echo '[]')
    ckpts=$(find "$BENCH_DIR/checkpoints" -maxdepth 2 -name '*.tar.gz' 2>/dev/null | sed "s|^$BENCH_DIR/checkpoints/||; s|\.tar\.gz$||" | sort | jq -R . | jq -s . || echo '[]')
    printf '%s\n' "${items[@]}" | jq -s --argjson disks "$disks" --argjson ckpts "$ckpts" '{profiles: ., cached_port_disks: $disks, cached_checkpoints: $ckpts}'
    ;;

  status)
    PROF="${1:-}"
    SHM_FREE=$(df -BM /dev/shm | awk 'NR==2 {print $4}')
    if [[ -n "$PROF" ]]; then
      ready=$(ls /dev/shm/pm-"${PROF}"-slot-*/READY 2>/dev/null | wc -l || true)
      total=$(ls -d /dev/shm/pm-"${PROF}"-slot-* 2>/dev/null | wc -l || true)
      sessions=$(cat /dev/shm/pm-"${PROF}"-slot-*/session.id 2>/dev/null | paste -sd ',' - || true)
      jq -n --arg prof "$PROF" --argjson ready "$ready" --argjson total "$total" --arg sessions "$sessions" --arg shm "$SHM_FREE" \
        '{profile:$prof,warm_ready_slots:$ready,active_or_warming_slots:$total,active_sessions:$sessions,shm_free:$shm}'
    else
      ready=$(ls /dev/shm/pm-*-slot-*/READY 2>/dev/null | wc -l || true)
      total=$(ls -d /dev/shm/pm-*-slot-* 2>/dev/null | wc -l || true)
      sessions=$(cat /dev/shm/pm-*-slot-*/session.id 2>/dev/null | paste -sd ',' - || true)
      by_prof=$(for pfile in "$BENCH_DIR"/profiles/*/profile.env; do
        [[ -f "$pfile" ]] || continue
        pid=$(awk -F'"' '/^PROFILE_ID=/{print $2}' "$pfile")
        pr=$(ls /dev/shm/pm-"${pid}"-slot-*/READY 2>/dev/null | wc -l || true)
        pt=$(ls -d /dev/shm/pm-"${pid}"-slot-* 2>/dev/null | wc -l || true)
        jq -n --arg k "$pid" --argjson r "$pr" --argjson t "$pt" '{($k): {warm_ready:$r, total:$t}}'
      done | jq -s 'add // {}')
      jq -n --argjson ready "$ready" --argjson total "$total" --arg sessions "$sessions" --arg shm "$SHM_FREE" --argjson by_prof "$by_prof" \
        '{warm_ready_slots:$ready,active_or_warming_slots:$total,active_sessions:$sessions,shm_free:$shm,by_profile:$by_prof}'
    fi
    ;;

  start)
    MODE="${1:-accurate}"
    ARCHIVE="$2"
    LAUNCH_SH="$3"
    BOOT_WAIT="${4:-5}"
    LEASE_TTL="${5:-600}"
    PROFILE_ARG="${6:-${PM_PROFILE:-rgvitapro-rocknix}}"
    FRAME_MODE="${7:-compact}"
    ENV_B64="${8:-}"
    CHECKPOINT_ARG="${9:-}"
    FREEZE_ARG="${10:-0}"
    load_profile "$PROFILE_ARG"

    MAX_SLOTS=$([[ "$MODE" == "accurate" ]] && echo "$MAX_SLOTS_ACCURATE" || echo "$MAX_SLOTS_SMOKE")

    SLOT=0; WARM_HIT=0
    while (( SLOT == 0 )); do
      for s in $(seq 1 "$MAX_SLOTS"); do
        [[ -f "/dev/shm/pm-${PROFILE}-slot-${s}/READY" ]] || continue
        exec 9>"$LOCKDIR/slot-${s}.lock"
        if flock -n 9; then
          if [[ -f "/dev/shm/pm-${PROFILE}-slot-${s}/READY" ]] && kill -0 "$(cat "/dev/shm/pm-${PROFILE}-slot-${s}/qemu.pid" 2>/dev/null)" 2>/dev/null; then
            SLOT="$s"; WARM_HIT=1; break
          fi
        fi
        exec 9>&-
      done
      if (( SLOT == 0 )); then
        for s in $(seq 1 "$MAX_SLOTS"); do
          exec 9>"$LOCKDIR/slot-${s}.lock"
          if flock -n 9; then SLOT="$s"; break; fi
          exec 9>&-
        done
      fi
      (( SLOT == 0 )) && sleep 1
    done

    WORKDIR="/dev/shm/pm-${PROFILE}-slot-${SLOT}"
    rm -f "$WORKDIR/READY"
    SSH_PORT=$((SSH_PORT_BASE + SLOT))
    SSH_CMD=(ssh "${SSH_BASE[@]}" -p "${SSH_PORT}" root@127.0.0.1)

    if (( WARM_HIT == 1 )); then
      vm_resume
    fi

    if (( WARM_HIT == 0 )); then
      for _cold_try in 1 2; do
        "$BENCH_DIR/start-slot.sh" "$SLOT" "$MODE" "$PROFILE" 9>&-
        COLD_OK=0
        for _ in $(seq 1 65); do
          if "${SSH_CMD[@]}" "true" 2>/dev/null; then
            COLD_OK=1; break
          fi
          if grep -q "Freezing execution\." "$WORKDIR/console.log" 2>/dev/null; then
            break
          fi
          sleep 1
        done
        (( COLD_OK == 1 )) && break
        [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
        sleep 0.3
      done
      if [[ -n "${GUEST_WAYLAND_DISPLAY:-}" ]]; then
        for _ in $(seq 1 25); do
          "${SSH_CMD[@]}" "test -S '${GUEST_XDG_RUNTIME_DIR}/${GUEST_WAYLAND_DISPLAY}'" 2>/dev/null && break
          sleep 1
        done
      fi
      PREP_CMD="${PROFILE_PREPARE_CMD:-}"
      if [[ -z "$PREP_CMD" && -n "${GUEST_LAUNCHER_SVC:-}" ]]; then
        PREP_CMD="systemctl stop '${GUEST_LAUNCHER_SVC}' 2>/dev/null || true"
      fi
      "${SSH_CMD[@]}" "${PREP_CMD:-true}; mkdir -p '${GUEST_PORTS_DIR}'"
    fi

    SID="${PROFILE}:s${SLOT}-$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    echo "$SID" > "$WORKDIR/session.id"
    echo "$MODE" > "$WORKDIR/mode"
    PHYS_CORES=$(profile_phys_cores "$MODE" "$SLOT")
    echo "$PHYS_CORES" > "$WORKDIR/phys_cores"
    echo "$LAUNCH_SH" > "$WORKDIR/launch_sh.name"
    echo "$BOOT_WAIT" > "$WORKDIR/boot_wait.sec"
    printf '%s' "$ENV_B64" > "$WORKDIR/env.b64"
    rm -f "$WORKDIR/input.trace.jsonl" "$WORKDIR/zram_last.json" "$WORKDIR/zram_worst.json" "$WORKDIR/frame.png"
    touch "$WORKDIR/lease.heartbeat"
    rm -f "$WORKDIR"/shaders/*

    (
      exec </dev/null >/dev/null 2>&1
      exec 8>&- 2>/dev/null || true
      while [[ -f "$WORKDIR/lease.heartbeat" ]]; do
        now=$(date +%s)
        last=$(stat -c %Y "$WORKDIR/lease.heartbeat" 2>/dev/null || echo "$now")
        (( now - last > LEASE_TTL )) && break
        sleep 5
      done
      restore_host_gpu_dpm_if_unused "$WORKDIR"
      [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
      cleanup_slot_cgroup
      rm -rf "$WORKDIR"
    ) &
    echo $! > "$WORKDIR/lease.pid"
    exec 9>&-
    acquire_core_group_lock "$MODE" "$PHYS_CORES"

    # Instant 0.1s CoW hot-plug for cached multi-GB port disks (`port_disk:<name>`), or tar stream for small ports
    if [[ "$ARCHIVE" == port_disk:* ]]; then
      DISK_NAME="${ARCHIVE#port_disk:}"
      BACKING="$BENCH_DIR/port-disks/${DISK_NAME}.qcow2"
      if [[ ! -f "$BACKING" ]]; then
        echo "Cached port disk not found: $BACKING" >&2
        exit 1
      fi
      qemu-img create -q -f qcow2 -b "$BACKING" -F qcow2 "$WORKDIR/game.qcow2"
      "$BENCH_DIR/analyze-media.py" qmp_hotplug_scsi "$WORKDIR/qmp.sock" "$WORKDIR/game.qcow2" sdcard_io >/dev/null
      ROMS_ROOT="$(dirname "$GUEST_PORTS_DIR")"
      ROMS_ROOT_Q="$(printf '%q' "$ROMS_ROOT")"
      "${SSH_CMD[@]}" "
        for _ in \$(seq 1 40); do
          st=\$(systemctl show -p ActiveState --value rocknix-autostart.service 2>/dev/null || echo inactive)
          [[ \"\$st\" == \"activating\" ]] || break
          sleep 0.5
        done
        for _ in \$(seq 1 30); do [ -b /dev/sda ] && break; sleep 0.1; done
        udevadm settle --timeout=3 2>/dev/null || sleep 0.3
        modprobe exfat 2>/dev/null || true
        systemctl stop storage-roms.mount 2>/dev/null || true
        umount -l /storage/games-external 2>/dev/null || true
        for _ in 1 2 3; do umount -l ${ROMS_ROOT_Q} 2>/dev/null || break; done
        mkdir -p ${ROMS_ROOT_Q}
        mount -t exfat -o umask=000 /dev/sda ${ROMS_ROOT_Q}
      "
    else
      cat "$ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/') && sync && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true"
    fi

    # Optional persistent disk_state checkpoint pre-load (saves + ua_progcache + configs)
    CHECKPOINT_LOADED=""
    if [[ -n "${CHECKPOINT_ARG:-}" ]]; then
      CKPT_TAR="$BENCH_DIR/checkpoints/${PROFILE}/${CHECKPOINT_ARG}.tar.gz"
      if [[ ! -f "$CKPT_TAR" ]]; then
        echo "Checkpoint not found: $CKPT_TAR" >&2
        exit 1
      fi
      cat "$CKPT_TAR" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/') && sync && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true"
      CHECKPOINT_LOADED="$CHECKPOINT_ARG"
    fi

    # Optional GPU DPM level throttling (e.g. HOST_GPU_DPM="low" or PM_GPU_DPM="low" to match Mali-G52 fillrate)
    DPM_REQ="${PM_GPU_DPM:-${HOST_GPU_DPM:-}}"
    if [[ "${MODE:-}" == "accurate" && -n "$DPM_REQ" && "$DPM_REQ" != "auto" ]]; then
      set_host_gpu_dpm "$DPM_REQ"
      echo "$DPM_REQ" > "$WORKDIR/gpu_dpm.level"
    fi

    rm -f "$WORKDIR/jit_gameplay.json"
    "$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" > "$WORKDIR/jit_start.json" 2>/dev/null || rm -f "$WORKDIR/jit_start.json"
    launch_guest_port "$LAUNCH_SH" "$ENV_B64"
    sleep "$BOOT_WAIT"
    STATE_OUT=$(collect_state_json "$SID" "$FRAME_MODE")
    CAL_JSON=$(read_cal_fidelity_json "$PROFILE" 2>/dev/null || echo "null")
    VM_PAUSED=false
    if [[ "$FREEZE_ARG" == "1" ]]; then
      vm_pause
      VM_PAUSED=true
    fi
    release_core_group_lock
    echo "$STATE_OUT" | jq \
      --argjson warm "$WARM_HIT" --arg mode "$MODE" --arg ckpt "$CHECKPOINT_LOADED" --argjson paused "$VM_PAUSED" --argjson cal "$CAL_JSON" \
      '. + {warm_hit: ($warm == 1), mode: $mode, checkpoint_loaded: (if $ckpt == "" then null else $ckpt end), vm_paused: $paused, calibration_fidelity: $cal}'
    ;;

  calibrate)
    PROF_ARG="${1:?profile required}"
    PRESET_ARG="${2:-game_engine}"
    VERIFY_ARG="${3:-1}"
    FP_ARG="${4:-}"
    CAL_ARGS=(--profile "$PROF_ARG" --preset "$PRESET_ARG")
    [[ "$VERIFY_ARG" == "1" || "$VERIFY_ARG" == "true" ]] && CAL_ARGS+=(--verify)
    [[ -n "$FP_ARG" ]] && CAL_ARGS+=(--fingerprint "$FP_ARG")
    "$BENCH_DIR/calibrate-slot.py" "${CAL_ARGS[@]}"
    ;;

  step)
    SID="$1"
    ACTIONS="$2"
    FRAME_MODE="${3:-compact}"
    FREEZE_AFTER="${4:-0}"
    TELEMETRY="${5:-full}"
    verify_session "$SID"
    acquire_core_group_lock "$(cat "$WORKDIR/mode" 2>/dev/null || echo accurate)" "$(cat "$WORKDIR/phys_cores" 2>/dev/null || true)"

    # Bullet-Time resume: always wake VM before executing actions
    vm_resume

    rm -f "$WORKDIR"/strip_*.png "$WORKDIR/frame_strip.jpg"
    STRIP_IDX=0
    HAS_CAPTURE=0
    PRE_DHASH=$(capture_pre_step_dhash 2>/dev/null || true)
    run_step_actions "$ACTIONS" 1
    record_trace_step "$ACTIONS" "$TELEMETRY" "$FREEZE_AFTER" "$PRE_DHASH"

    OUT_FMODE="$FRAME_MODE"
    if (( HAS_CAPTURE == 1 )) || [[ "$FRAME_MODE" == "strip" ]]; then
      if (( STRIP_IDX < 4 )); then
        STRIP_IDX=$((STRIP_IDX + 1))
        qmp_shot "$WORKDIR" "$WORKDIR/strip_${STRIP_IDX}.png"
      fi
      cp -f "$WORKDIR/strip_${STRIP_IDX}.png" "$WORKDIR/frame.png" 2>/dev/null || true
      "$BENCH_DIR/analyze-media.py" make_strip "$WORKDIR/frame_strip.jpg" "$WORKDIR"/strip_*.png >/dev/null 2>&1 || true
      OUT_FMODE="strip"
    fi

    if [[ "$TELEMETRY" == "fast" ]]; then
      # 100% ZERO-SSH fast path (host-local QMP shot + audio.wav + optional immediate QMP stop!)
      if [[ "$OUT_FMODE" != "none" && "$OUT_FMODE" != "strip" ]]; then
        qmp_shot "$WORKDIR" "$WORKDIR/frame.png"
      fi
      VM_PAUSED=false
      if [[ "$FREEZE_AFTER" == "1" ]]; then
        vm_pause
        VM_PAUSED=true
      fi
      release_core_group_lock
      encode_frame_b64 "$WORKDIR" "$WORKDIR/frame.png" "$OUT_FMODE"
      AUDIO_JSON=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 2.5 2>/dev/null || echo '{}')
      jq -n \
        --arg sid "$SID" --arg prof "$PROFILE" --arg dev "$DEVICE_NAME" --arg cfw "$CFW_NAME" --arg slot "$SLOT" \
        --arg transport "$INPUT_TRANSPORT" --argjson ping "$INPUT_PING_MS" --argjson elapsed "$INPUT_ELAPSED_MS" \
        --argjson paused "$VM_PAUSED" --argjson audio "$AUDIO_JSON" \
        --arg fmime "$FRAME_MIME" --rawfile frame "$WORKDIR/frame.b64" \
        '{
          session_id: $sid, profile: $prof, device: $dev, cfw: $cfw, slot: ($slot|tonumber),
          telemetry: "fast", input_transport: $transport, input_ping_ms: $ping, input_elapsed_ms: $elapsed,
          vm_paused: $paused, audio_live: $audio, frame_mime: $fmime, frame_b64: $frame
        }'
    else
      STATE_OUT=$(collect_state_json "$SID" "$OUT_FMODE")
      VM_PAUSED=false
      if [[ "$FREEZE_AFTER" == "1" ]]; then
        vm_pause
        VM_PAUSED=true
      fi
      release_core_group_lock
      echo "$STATE_OUT" | jq \
        --arg transport "$INPUT_TRANSPORT" --argjson ping "$INPUT_PING_MS" --argjson elapsed "$INPUT_ELAPSED_MS" \
        --argjson paused "$VM_PAUSED" \
        '. + {telemetry: "full", input_transport: $transport, input_ping_ms: $ping, input_elapsed_ms: $elapsed, vm_paused: $paused}'
    fi
    ;;

  replay)
    SID="$1"
    TRACE_REF="${2:-latest}"
    FRAME_MODE="${3:-compact}"
    FREEZE_AFTER="${4:-0}"
    TELEMETRY="${5:-full}"
    SYNC_VISUAL="${6:-0}"
    VISUAL_TIMEOUT_SEC="${7:-12}"
    VISUAL_MAX_HAMMING="${8:-12}"
    verify_session "$SID"

    REPORT_BASE="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/reports"
    LAUNCH_SLUG=$(cat "$WORKDIR/launch_sh.name" 2>/dev/null | tr -cs 'A-Za-z0-9._-' '_' | sed 's/^_//; s/_$//')
    [[ -n "$LAUNCH_SLUG" ]] || LAUNCH_SLUG="session"
    TRACE_PATH=""
    if [[ "$TRACE_REF" == "latest" ]]; then
      TRACE_PATH="${REPORT_BASE}/${PROFILE}/${LAUNCH_SLUG}.latest.trace.json"
    elif [[ "$TRACE_REF" == *:latest ]]; then
      OTHER_PROF="${TRACE_REF%:latest}"
      TRACE_PATH="${REPORT_BASE}/${OTHER_PROF}/${LAUNCH_SLUG}.latest.trace.json"
    elif [[ -f "$TRACE_REF" ]]; then
      TRACE_PATH="$TRACE_REF"
    elif [[ -f "${REPORT_BASE}/${PROFILE}/${TRACE_REF//:/_}.trace.json" ]]; then
      TRACE_PATH="${REPORT_BASE}/${PROFILE}/${TRACE_REF//:/_}.trace.json"
    elif [[ "$TRACE_REF" == *:* ]]; then
      OTHER_PROF="${TRACE_REF%%:*}"
      TRACE_PATH="${REPORT_BASE}/${OTHER_PROF}/${TRACE_REF//:/_}.trace.json"
    fi
    if [[ -z "$TRACE_PATH" || ! -f "$TRACE_PATH" ]]; then
      echo "Trace not found for '$TRACE_REF' (checked ${TRACE_PATH:-none})" >&2
      exit 1
    fi

    mapfile -t REPLAY_STEP_JSONS < <(jq -c '
      if type == "array" then
        [{actions: (map(tostring) | join("; ")), anchor: ""}]
      elif (.steps | type) == "array" and (.steps | length) > 0 then
        [.steps[] | {
          actions: ((.actions // []) | map(tostring) | select(length > 0) | join("; ")),
          anchor: (.visual_anchor_dhash // "")
        } | select(.actions != "")]
      elif (.flat_actions | type) == "array" and (.flat_actions | length) > 0 then
        [{actions: (.flat_actions | map(tostring) | join("; ")), anchor: ""}]
      else
        []
      end | .[]
    ' "$TRACE_PATH" 2>/dev/null)
    if (( ${#REPLAY_STEP_JSONS[@]} == 0 )); then
      echo "Trace contains no executable actions: $TRACE_PATH" >&2
      exit 1
    fi
    TRACE_SRC_PROF=$(jq -r 'if type == "object" then (.profile // "") else "" end' "$TRACE_PATH" 2>/dev/null || true)

    acquire_core_group_lock "$(cat "$WORKDIR/mode" 2>/dev/null || echo accurate)" "$(cat "$WORKDIR/phys_cores" 2>/dev/null || true)"
    vm_resume
    rm -f "$WORKDIR"/strip_*.png "$WORKDIR/frame_strip.jpg"
    STRIP_IDX=0
    HAS_CAPTURE=0
    INPUT_TRANSPORT="virtio-serial"
    INPUT_PING_MS="null"
    INPUT_ELAPSED_MS="null"
    TOTAL_ELAPSED_MS="0"
    STEPS_REPLAYED=0
    ACTIONS_REPLAYED=0
    VISUAL_MATCHED=0
    VISUAL_TIMEOUTS=0
    VISUAL_WAITED_MS="0"
    ALLOW_STRIP=0
    [[ "$FRAME_MODE" == "strip" ]] && ALLOW_STRIP=1

    for STEP_OBJ in "${REPLAY_STEP_JSONS[@]}"; do
      STEP_LINE=$(echo "$STEP_OBJ" | jq -r '.actions // ""')
      STEP_ANCHOR=$(echo "$STEP_OBJ" | jq -r '.anchor // ""')
      [[ -n "$STEP_LINE" ]] || continue
      if [[ "$SYNC_VISUAL" == "1" && "$STEP_ANCHOR" =~ ^[0-9a-fA-F]{16}$ ]]; then
        ANCHOR_RES=$("$BENCH_DIR/analyze-media.py" wait_dhash "$WORKDIR/qmp.sock" "$WORKDIR" "$STEP_ANCHOR" "$VISUAL_TIMEOUT_SEC" "$VISUAL_MAX_HAMMING" 2>/dev/null || echo '{"matched":false,"waited_ms":0}')
        if [[ "$(echo "$ANCHOR_RES" | jq -r '.matched // false')" == "true" ]]; then
          VISUAL_MATCHED=$((VISUAL_MATCHED + 1))
        else
          VISUAL_TIMEOUTS=$((VISUAL_TIMEOUTS + 1))
        fi
        _aw=$(echo "$ANCHOR_RES" | jq -r '.waited_ms // 0')
        if [[ "$_aw" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
          VISUAL_WAITED_MS=$(awk -v a="$VISUAL_WAITED_MS" -v b="$_aw" 'BEGIN {printf "%.1f", a + b}')
        fi
      fi
      run_step_actions "$STEP_LINE" "$ALLOW_STRIP"
      record_trace_step "$STEP_LINE" "$TELEMETRY" "$FREEZE_AFTER" "$STEP_ANCHOR"
      STEPS_REPLAYED=$((STEPS_REPLAYED + 1))
      STEP_ACT_CNT=$(printf '%s' "$STEP_LINE" | awk -F';' '{c=0; for(i=1;i<=NF;i++){gsub(/^[ \t]+|[ \t]+$/,"",$i); if(length($i)>0) c++} print c}')
      ACTIONS_REPLAYED=$((ACTIONS_REPLAYED + STEP_ACT_CNT))
      if [[ "$INPUT_ELAPSED_MS" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
        TOTAL_ELAPSED_MS=$(awk -v a="$TOTAL_ELAPSED_MS" -v b="$INPUT_ELAPSED_MS" 'BEGIN {printf "%.1f", a + b}')
      fi
    done

    VISUAL_SYNC_JSON=$(jq -n \
      --argjson en "$([[ "$SYNC_VISUAL" == "1" ]] && echo true || echo false)" \
      --argjson m "$VISUAL_MATCHED" \
      --argjson to "$VISUAL_TIMEOUTS" \
      --argjson w "$VISUAL_WAITED_MS" \
      '{enabled: $en, matched: $m, timeouts: $to, waited_ms: $w}')

    OUT_FMODE="$FRAME_MODE"
    if [[ "$FRAME_MODE" == "strip" ]]; then
      if (( STRIP_IDX < 4 )); then
        STRIP_IDX=$((STRIP_IDX + 1))
        qmp_shot "$WORKDIR" "$WORKDIR/strip_${STRIP_IDX}.png"
      fi
      cp -f "$WORKDIR/strip_${STRIP_IDX}.png" "$WORKDIR/frame.png" 2>/dev/null || true
      "$BENCH_DIR/analyze-media.py" make_strip "$WORKDIR/frame_strip.jpg" "$WORKDIR"/strip_*.png >/dev/null 2>&1 || true
      OUT_FMODE="strip"
    fi

    if [[ "$TELEMETRY" == "fast" ]]; then
      if [[ "$OUT_FMODE" != "none" && "$OUT_FMODE" != "strip" ]]; then
        qmp_shot "$WORKDIR" "$WORKDIR/frame.png"
      fi
      VM_PAUSED=false
      if [[ "$FREEZE_AFTER" == "1" ]]; then
        vm_pause
        VM_PAUSED=true
      fi
      release_core_group_lock
      encode_frame_b64 "$WORKDIR" "$WORKDIR/frame.png" "$OUT_FMODE"
      AUDIO_JSON=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 2.5 2>/dev/null || echo '{}')
      jq -n \
        --arg sid "$SID" --arg prof "$PROFILE" --arg dev "$DEVICE_NAME" --arg cfw "$CFW_NAME" --arg slot "$SLOT" \
        --arg transport "$INPUT_TRANSPORT" --argjson ping "$INPUT_PING_MS" --argjson elapsed "$TOTAL_ELAPSED_MS" \
        --argjson paused "$VM_PAUSED" --argjson audio "$AUDIO_JSON" \
        --arg tpath "$TRACE_PATH" --arg tprof "$TRACE_SRC_PROF" \
        --argjson srep "$STEPS_REPLAYED" --argjson arep "$ACTIONS_REPLAYED" \
        --argjson vsync "$VISUAL_SYNC_JSON" \
        --arg fmime "$FRAME_MIME" --rawfile frame "$WORKDIR/frame.b64" \
        '{
          session_id: $sid, profile: $prof, device: $dev, cfw: $cfw, slot: ($slot|tonumber),
          replayed: true, trace_path: $tpath,
          trace_source_profile: (if $tprof == "" then null else $tprof end),
          steps_replayed: $srep, actions_replayed: $arep, visual_sync: $vsync,
          telemetry: "fast", input_transport: $transport, input_ping_ms: $ping, input_elapsed_ms: $elapsed,
          vm_paused: $paused, audio_live: $audio, frame_mime: $fmime, frame_b64: $frame
        }'
    else
      STATE_OUT=$(collect_state_json "$SID" "$OUT_FMODE")
      VM_PAUSED=false
      if [[ "$FREEZE_AFTER" == "1" ]]; then
        vm_pause
        VM_PAUSED=true
      fi
      release_core_group_lock
      echo "$STATE_OUT" | jq \
        --arg transport "$INPUT_TRANSPORT" --argjson ping "$INPUT_PING_MS" --argjson elapsed "$TOTAL_ELAPSED_MS" \
        --argjson paused "$VM_PAUSED" \
        --arg tpath "$TRACE_PATH" --arg tprof "$TRACE_SRC_PROF" \
        --argjson srep "$STEPS_REPLAYED" --argjson arep "$ACTIONS_REPLAYED" \
        --argjson vsync "$VISUAL_SYNC_JSON" \
        '. + {
          replayed: true, trace_path: $tpath,
          trace_source_profile: (if $tprof == "" then null else $tprof end),
          steps_replayed: $srep, actions_replayed: $arep, visual_sync: $vsync,
          telemetry: "full", input_transport: $transport, input_ping_ms: $ping, input_elapsed_ms: $elapsed,
          vm_paused: $paused
        }'
    fi
    ;;

  checkpoint)
    SID="$1"
    CK_ACTION="${2:-list}"
    CK_NAME="${3:-}"
    CK_RELAUNCH="${4:-1}"
    CK_BOOT_WAIT="${5:-5}"
    CK_FMODE="${6:-compact}"
    verify_session "$SID"

    CKPT_DIR="$BENCH_DIR/checkpoints/${PROFILE}"
    mkdir -p "$CKPT_DIR"

    case "$CK_ACTION" in
      list)
        VM_SNAPS=$("$BENCH_DIR/analyze-media.py" qmp_listvm "$WORKDIR/qmp.sock" 2>/dev/null || echo '[]')
        DISK_SNAPS=$(ls "$CKPT_DIR"/*.tar.gz 2>/dev/null | xargs -r -n1 basename | sed 's/\.tar\.gz$//' | jq -R . | jq -s . || echo '[]')
        jq -n --arg sid "$SID" --arg prof "$PROFILE" --argjson vm "$VM_SNAPS" --argjson disk "$DISK_SNAPS" \
          '{session_id:$sid,profile:$prof,vm_ram_snapshots:$vm,disk_state_checkpoints:$disk}'
        ;;

      save)
        [[ -n "$CK_NAME" ]] || { echo "Checkpoint name required" >&2; exit 1; }
        WAS_PAUSED=0; is_vm_paused && WAS_PAUSED=1
        VM_RES=$("$BENCH_DIR/analyze-media.py" qmp_savevm "$WORKDIR/qmp.sock" "$CK_NAME" 2>/dev/null || echo '{"ok":false,"error":"qmp_savevm failed"}')
        if [[ "$(echo "$VM_RES" | jq -r '.ok // false')" == "true" ]]; then
          echo "$VM_RES" | jq --arg sid "$SID" --arg prof "$PROFILE" '. + {session_id:$sid,profile:$prof,saved:true,persistent:false}'
        else
          # VirGL does not support live RAM savevm yet -> seamlessly save persistent exFAT save+shader-cache checkpoint!
          VM_ERR=$(echo "$VM_RES" | jq -r '.error // "vm_ram unavailable"')
          (( WAS_PAUSED == 1 )) && vm_resume
          CKPT_TAR="$CKPT_DIR/${CK_NAME}.tar.gz"
          PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
          FILE_LIST=$("${SSH_CMD[@]}" "cd ${PORTS_Q} && find . -newer /tmp/port.start_marker -type f ! -name 'log.txt' ! -name 'log.prev.txt' ! -path './PortMaster/*' 2>/dev/null | sed 's|^\./||'")
          FILE_CNT=$(printf '%s\n' "$FILE_LIST" | grep -c . || true)
          if (( FILE_CNT > 0 )); then
            printf '%s\n' "$FILE_LIST" | "${SSH_CMD[@]}" "PORTS_DIR=${PORTS_Q} python3 -c 'import os,sys,tarfile; os.chdir(os.environ[\"PORTS_DIR\"]); tf=tarfile.open(fileobj=sys.stdout.buffer, mode=\"w|gz\"); [tf.add(p, recursive=False) for p in (l.strip() for l in sys.stdin) if p and os.path.isfile(p)]; tf.close()'" > "$CKPT_TAR"
          else
            tar -czf "$CKPT_TAR" -T /dev/null
          fi
          SIZE_KB=$(( ($(stat -c %s "$CKPT_TAR" 2>/dev/null || echo 0) + 1023) / 1024 ))
          (( WAS_PAUSED == 1 )) && vm_pause
          jq -n \
            --arg sid "$SID" --arg prof "$PROFILE" --arg name "$CK_NAME" --arg err "$VM_ERR" \
            --argjson cnt "$FILE_CNT" --argjson kb "$SIZE_KB" --arg tar "$CKPT_TAR" \
            '{
              session_id:$sid, profile:$prof, name:$name, saved:true,
              checkpoint_kind:"disk_state", persistent:true,
              files_captured:$cnt, size_kb:$kb, archive:$tar,
              vm_ram_fallback_reason:$err
            }'
        fi
        ;;

      load)
        [[ -n "$CK_NAME" ]] || { echo "Checkpoint name required" >&2; exit 1; }
        VM_RES=$("$BENCH_DIR/analyze-media.py" qmp_loadvm "$WORKDIR/qmp.sock" "$CK_NAME" 2>/dev/null || echo '{"ok":false}')
        if [[ "$(echo "$VM_RES" | jq -r '.ok // false')" == "true" ]]; then
          STATE_OUT=$(collect_state_json "$SID" "$CK_FMODE")
          echo "$STATE_OUT" | jq --arg name "$CK_NAME" --argjson ms "$(echo "$VM_RES" | jq -r '.ms // 0')" \
            '. + {loaded:true, name:$name, checkpoint_kind:"vm_ram", load_ms:$ms}'
        else
          CKPT_TAR="$CKPT_DIR/${CK_NAME}.tar.gz"
          if [[ ! -f "$CKPT_TAR" ]]; then
            echo "Checkpoint '$CK_NAME' not found (neither VM snapshot nor $CKPT_TAR)" >&2
            exit 1
          fi
          vm_resume
          if [[ "$CK_RELAUNCH" == "1" ]]; then
            vpad_send_quick "chord ${EXIT_HOTKEY:-SELECT START} 250"
            sleep 2.0
            "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -TERM \$pid 2>/dev/null || true"
            sleep 0.5
          fi
          cat "$CKPT_TAR" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/')"
          if [[ "$CK_RELAUNCH" == "1" ]]; then
            LAUNCH_SH="$(cat "$WORKDIR/launch_sh.name")"
            ENV_B64="$(cat "$WORKDIR/env.b64" 2>/dev/null || true)"
            # Optional GPU DPM level throttling (e.g. HOST_GPU_DPM="low" or PM_GPU_DPM="low" to match Mali-G52 fillrate)
    DPM_REQ="${PM_GPU_DPM:-${HOST_GPU_DPM:-}}"
    if [[ "${MODE:-}" == "accurate" && -n "$DPM_REQ" && "$DPM_REQ" != "auto" ]]; then
      set_host_gpu_dpm "$DPM_REQ"
      echo "$DPM_REQ" > "$WORKDIR/gpu_dpm.level"
    fi

    rm -f "$WORKDIR/jit_gameplay.json"
    "$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" > "$WORKDIR/jit_start.json" 2>/dev/null || rm -f "$WORKDIR/jit_start.json"
    launch_guest_port "$LAUNCH_SH" "$ENV_B64"
            sleep "$CK_BOOT_WAIT"
          fi
          STATE_OUT=$(collect_state_json "$SID" "$CK_FMODE")
          echo "$STATE_OUT" | jq --arg name "$CK_NAME" --argjson rel "$CK_RELAUNCH" \
            '. + {loaded:true, name:$name, checkpoint_kind:"disk_state", relaunched:($rel == 1)}'
        fi
        ;;

      delete)
        [[ -n "$CK_NAME" ]] || { echo "Checkpoint name required" >&2; exit 1; }
        "$BENCH_DIR/analyze-media.py" qmp_delvm "$WORKDIR/qmp.sock" "$CK_NAME" >/dev/null 2>&1 || true
        rm -f "$CKPT_DIR/${CK_NAME}.tar.gz"
        jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg name "$CK_NAME" '{session_id:$sid,profile:$prof,name:$name,deleted:true}'
        ;;

      *)
        echo "Unsupported checkpoint action: $CK_ACTION" >&2
        exit 1
        ;;
    esac
    ;;

  patch)
    SID="$1"
    PATCH_ARCHIVE="$2"
    verify_session "$SID"
    WAS_PAUSED=0; is_vm_paused && { WAS_PAUSED=1; vm_resume; }
    cat "$PATCH_ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/')"
    (( WAS_PAUSED == 1 )) && vm_pause
    jq -n --arg sid "$SID" --arg prof "$PROFILE" '{session_id:$sid,profile:$prof,patched:true}'
    ;;

  exec)
    SID="$1"
    CMD_B64="$2"
    verify_session "$SID"
    WAS_PAUSED=0; is_vm_paused && { WAS_PAUSED=1; vm_resume; }
    REMOTE_CMD=$(printf '%s' "$CMD_B64" | base64 -d)
    OUT=$("${SSH_CMD[@]}" bash -s <<< "$REMOTE_CMD" 2>&1 || true)
    (( WAS_PAUSED == 1 )) && vm_pause
    jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg out "$OUT" '{session_id:$sid,profile:$prof,output:$out}'
    ;;

  relaunch)
    SID="$1"
    BOOT_WAIT="${2:-5}"
    FRAME_MODE="${3:-compact}"
    verify_session "$SID"
    acquire_core_group_lock "$(cat "$WORKDIR/mode" 2>/dev/null || echo accurate)" "$(cat "$WORKDIR/phys_cores" 2>/dev/null || true)"
    vm_resume
    LAUNCH_SH="$(cat "$WORKDIR/launch_sh.name")"
    ENV_B64="$(cat "$WORKDIR/env.b64" 2>/dev/null || true)"

    vpad_send_quick "chord ${EXIT_HOTKEY:-SELECT START} 250"
    sleep 2.5
    FIRST_EXIT_CLEAN=false
    if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
      FIRST_EXIT_CLEAN=true
    else
      "${SSH_CMD[@]}" "kill -TERM \$(cat /tmp/port.pid 2>/dev/null) 2>/dev/null || true"
      sleep 1
    fi
    TEARDOWN_MID=$(audit_teardown_json 2>/dev/null || echo '{}')
    echo "$TEARDOWN_MID" | jq empty 2>/dev/null || TEARDOWN_MID='{}'

    # Optional GPU DPM level throttling (e.g. HOST_GPU_DPM="low" or PM_GPU_DPM="low" to match Mali-G52 fillrate)
    DPM_REQ="${PM_GPU_DPM:-${HOST_GPU_DPM:-}}"
    if [[ "${MODE:-}" == "accurate" && -n "$DPM_REQ" && "$DPM_REQ" != "auto" ]]; then
      set_host_gpu_dpm "$DPM_REQ"
      echo "$DPM_REQ" > "$WORKDIR/gpu_dpm.level"
    fi

    rm -f "$WORKDIR/jit_gameplay.json" "$WORKDIR/input.trace.jsonl" "$WORKDIR/zram_last.json" "$WORKDIR/zram_worst.json" "$WORKDIR/frame.png"
    "$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" > "$WORKDIR/jit_start.json" 2>/dev/null || rm -f "$WORKDIR/jit_start.json"
    launch_guest_port "$LAUNCH_SH" "$ENV_B64"
    sleep "$BOOT_WAIT"
    STATE_JSON=$(collect_state_json "$SID" "$FRAME_MODE")
    release_core_group_lock
    echo "$STATE_JSON" | jq \
      --argjson clean "$FIRST_EXIT_CLEAN" \
      --argjson td "$TEARDOWN_MID" \
      '. + {relaunched: true, pre_relaunch_hotkey_exit_ok: $clean, pre_relaunch_teardown: $td}'
    ;;

  inspect)
    SID="$1"
    KIND="${2:-ps}"
    verify_session "$SID"
    WAS_PAUSED=0; is_vm_paused && { WAS_PAUSED=1; vm_resume; }

    if [[ "$KIND" == "video" ]]; then
      qmp_shot "$WORKDIR" "$WORKDIR/frame_a.png"
      sleep 0.3
      qmp_shot "$WORKDIR" "$WORKDIR/frame_b.png"
      DC_VID_B64=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/draw-calls* 2>/dev/null || true); do [ -s "$f" ] && { tail -n 30 "$f"; break; }; done' 2>/dev/null | base64 -w0 || true)
      FT_VID_B64=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/frametime* 2>/dev/null || true); do [ -s "$f" ] && { tail -n 300 "$f"; break; }; done' 2>/dev/null | base64 -w0 || true)
      GLS_VID_B64=$("${SSH_CMD[@]}" 'for f in /tmp/port-glstats/stats.*.json; do case "$f" in *.passes.json|*.crash.json) continue;; esac; [ -s "$f" ] && cat "$f" && printf "\n"; done 2>/dev/null || true' 2>/dev/null | base64 -w0 || true)
      MEM_VID_MB=$("${SSH_CMD[@]}" "awk '/MemAvailable/ {print int(\$2/1024)}' /proc/meminfo 2>/dev/null || echo -1" 2>/dev/null || echo -1)
      FPS_VID_RAW=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/fps* 2>/dev/null || true); do [ -s "$f" ] && { tail -n 30 "$f"; break; }; done' 2>/dev/null || true)
      FPS_HUD_JSON="null"
      if [[ -n "$FPS_VID_RAW" ]]; then
        FPS_HUD_JSON=$(printf '%s' "$FPS_VID_RAW" | "$BENCH_DIR/analyze-media.py" hud_fps - 30 "$DC_VID_B64" "$FT_VID_B64" 2>/dev/null || true)
      fi
      FPS_HUD_JSON=$(sanitize_json "$FPS_HUD_JSON" "null")
      CAL_JSON=$(read_cal_fidelity_json "$PROFILE" 2>/dev/null || echo "null")
      UMA_TAX_CUR=$(echo "$CAL_JSON" | jq -r '.uma_vram_tax_mb // empty' 2>/dev/null || true)
      [[ -n "$UMA_TAX_CUR" ]] || UMA_TAX_CUR="${UMA_VRAM_TAX_MB:-0}"
      DEV_RAM_CUR=$(( ${QEMU_RAM_MB:-0} + ${UMA_TAX_CUR%.*} ))
      GLSTATS_VID="null"
      if [[ -n "$GLS_VID_B64" ]]; then
        GLSTATS_VID=$("$BENCH_DIR/analyze-media.py" glstats "$GLS_VID_B64" "$MEM_VID_MB" "$UMA_TAX_CUR" "$DEV_RAM_CUR" 1 "${MALI_CORE:-}" 2>/dev/null || echo 'null')
        [[ -n "$GLSTATS_VID" ]] || GLSTATS_VID="null"
      fi
      if [[ "$FPS_HUD_JSON" == "null" ]]; then
        VK_VID_CSV=$("${SSH_CMD[@]}" 'if [ -s /tmp/port-hud/vk-overlay.csv ]; then head -n 1 /tmp/port-hud/vk-overlay.csv; tail -n 60 /tmp/port-hud/vk-overlay.csv; fi' 2>/dev/null || true)
        if [[ -n "$VK_VID_CSV" ]]; then
          FPS_HUD_JSON=$(printf '%s' "$VK_VID_CSV" | "$BENCH_DIR/analyze-media.py" vk_overlay_fps - 30 2>/dev/null || echo 'null')
          [[ -n "$FPS_HUD_JSON" ]] || FPS_HUD_JSON="null"
        fi
      fi
      if [[ "$FPS_HUD_JSON" == "null" && "$GLSTATS_VID" != "null" ]]; then
        FPS_HUD_JSON=$("$BENCH_DIR/analyze-media.py" vk_glstats_fps "$GLSTATS_VID" 2>/dev/null || echo 'null')
        [[ -n "$FPS_HUD_JSON" ]] || FPS_HUD_JSON="null"
      fi
      EST_HW_JSON=$("$BENCH_DIR/analyze-media.py" hw_fps_est "$FPS_HUD_JSON" "$CAL_JSON" "${DISPLAY_REFRESH:-60}" "${MALI_CORE:-}" "null" "$GLSTATS_VID" 2>/dev/null || echo 'null')
      [[ -n "$EST_HW_JSON" ]] || EST_HW_JSON="null"
      (( WAS_PAUSED == 1 )) && vm_pause
      cp -f "$WORKDIR/frame_b.png" "$WORKDIR/frame.png"
      VID_JSON=$("$BENCH_DIR/analyze-media.py" video "$WORKDIR/frame_a.png" "$WORKDIR/frame_b.png" "$DISPLAY_WIDTH" "$DISPLAY_HEIGHT")
      encode_frame_b64 "$WORKDIR" "$WORKDIR/frame.png" "compact"
      jq -n --arg sid "$SID" --arg prof "$PROFILE" --argjson video "$VID_JSON" --argjson fps "$FPS_HUD_JSON" --argjson gls "$GLSTATS_VID" --argjson est_hw "$EST_HW_JSON" --arg fmime "$FRAME_MIME" --rawfile frame "$WORKDIR/frame.b64" \
        '{session_id: $sid, profile: $prof, inspect_kind: "video", video_analysis: $video, fps_hud: $fps, gl_stats: $gls, estimated_hw_fps: $est_hw, frame_mime: $fmime, frame_b64: $frame}'
      exit 0
    fi

    qmp_shot "$WORKDIR" "$WORKDIR/frame.png"
    encode_frame_b64 "$WORKDIR" "$WORKDIR/frame.png" "compact"

    if [[ "$KIND" == "audio" ]]; then
      ALSA_TXT=$("${SSH_CMD[@]}" "head -n 30 /proc/asound/card*/pcm*p/sub*/status /proc/asound/card*/pcm*p/sub*/hw_params 2>/dev/null || true")
      (( WAS_PAUSED == 1 )) && vm_pause
      WAV_JSON=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 3.0)
      jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg alsa "$ALSA_TXT" --argjson wav "$WAV_JSON" --arg fmime "$FRAME_MIME" --rawfile frame "$WORKDIR/frame.b64" \
        '{session_id: $sid, profile: $prof, inspect_kind: "audio", pcm_signal: $wav, guest_alsa_status: $alsa, frame_mime: $fmime, frame_b64: $frame}'
      exit 0
    fi

    PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
    HOME_Q=$(printf '%q' "$GUEST_HOME")
    KIND_Q=$(printf '%q' "$KIND")
    DIAG=$("${SSH_CMD[@]}" "KIND=${KIND_Q} PORTS_DIR=${PORTS_Q} GUEST_HOME=${HOME_Q} bash -s" <<'EOF'
if [[ -f /etc/pm-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/pm-bench.env
elif [[ -f /etc/r36s-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/r36s-bench.env
fi
case "$KIND" in
  saves)
    echo '=== BIND MOUNTS (bind_directories / bind_files) ==='
    grep "$PORTS_DIR" /proc/mounts 2>/dev/null || echo '(none)'
    echo '=== MODIFIED FILES ON EXFAT PORT DIR ==='
    find "$PORTS_DIR" -newer /tmp/port.start_marker -type f 2>/dev/null | head -n 40
    echo "=== UNBOUND FILES WRITTEN TO ${GUEST_HOME} (POTENTIAL SAVE LEAK) ==="
    if [[ -d "$GUEST_HOME" ]]; then
      find "$GUEST_HOME" -xdev -mindepth 1 -newer /tmp/port.start_marker -type f ! -path '*/.cache/*' ! -name '.bash_history' 2>/dev/null | head -n 40
    fi
    ;;
  input)
    echo '=== GPTOKEYB / GPTOKEYB2 PROCESSES ==='
    ps -eo pid,args | grep -E '[g]ptokeyb' || echo '(none)'
    echo '=== INPUT DEVICES (/proc/bus/input/devices) ==='
    grep -E '^(N: Name|H: Handlers)' /proc/bus/input/devices 2>/dev/null || true
    echo '=== PROCESSES HOLDING /dev/input/event* OR /dev/uinput ==='
    ls -l /proc/[0-9]*/fd/ 2>/dev/null | awk '
      /^\/proc\/[0-9]+\/fd\/:/ { split($0, a, "/"); pid=a[3]; next }
      /-> \/dev\/(input\/|uinput)/ {
        cmd=""; getline cmd < ("/proc/" pid "/comm"); close("/proc/" pid "/comm");
        print "PID " pid " (" cmd "): " $NF
      }
    ' | sort -u
    ;;
  maps) grep -E '\.so|gl4es|box64|gmloader|libunity|libmono' /proc/[0-9]*/maps 2>/dev/null | awk '{print $NF}' | sort -u | head -n 80 ;;
  psi)  head -n 20 /proc/pressure/memory /proc/pressure/cpu /proc/meminfo 2>/dev/null ;;
  log)
    echo '=== /tmp/port.log ==='
    tail -n 60 /tmp/port.log 2>/dev/null || echo '(empty)'
    ext_log=$(find "$PORTS_DIR" -maxdepth 3 -newer /tmp/port.start_marker -type f \( -name 'log.txt' -o -name '*.log' \) ! -path '*/PortMaster/*' 2>/dev/null | head -n 1 || true)
    if [[ -n "$ext_log" && -f "$ext_log" ]]; then
      echo "=== ${ext_log} ==="
      tail -n 80 "$ext_log"
    fi
    if ls /tmp/port-ld.log* >/dev/null 2>&1; then
      echo '=== /tmp/port-ld.log* (LD_DEBUG tail) ==='
      tail -n 60 /tmp/port-ld.log* 2>/dev/null | head -n 100
    fi
    if [[ -s /tmp/port-strace.log ]]; then
      echo '=== /tmp/port-strace.log (strace tail) ==='
      tail -n 60 /tmp/port-strace.log 2>/dev/null
    fi
    ;;
  *)    ps -eo pid,ppid,rss,pcpu,comm --sort=-rss | head -n 25 ;;
esac
EOF
)
    (( WAS_PAUSED == 1 )) && vm_pause
    JIT_INSP_JSON="null"
    if [[ "$KIND" == "psi" ]]; then
      JIT_INSP_JSON=$("$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" "$WORKDIR/jit_start.json" "$WORKDIR/jit_gameplay.json" 2>/dev/null || echo 'null')
      [[ -n "$JIT_INSP_JSON" ]] || JIT_INSP_JSON="null"
    fi
    jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg kind "$KIND" --arg out "$DIAG" --argjson jit "$JIT_INSP_JSON" --arg fmime "$FRAME_MIME" --rawfile frame "$WORKDIR/frame.b64" \
      '{session_id: $sid, profile: $prof, inspect_kind: $kind, output: $out, frame_mime: $fmime, frame_b64: $frame} + (if $jit != null then {tcg_jit: $jit} else {} end)'
    ;;

  inspect-passes)
    SID="$1"
    verify_session "$SID"
    WAS_PAUSED=0; is_vm_paused && { WAS_PAUSED=1; vm_resume; }
    PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
    PASS_RAW=$("${SSH_CMD[@]}" "PORTS_DIR=${PORTS_Q} bash -s" <<'EOF'
rm -f /tmp/port-glstats/stats.*.passes.json /tmp/port-glstats/stats.*.passes.tmp
pids=""
for gf in /tmp/port-glstats/stats.*.json; do
  [[ -s "$gf" ]] || continue
  base=$(basename "$gf")
  p="${base#stats.}"
  p="${p%.json}"
  [[ "$p" =~ ^[0-9]+$ ]] && kill -0 "$p" 2>/dev/null && pids="$pids $p"
done
if [[ -z "$pids" ]]; then
  for exe in /proc/[0-9]*/exe; do
    t=$(readlink "$exe" 2>/dev/null || true)
    if [[ "$t" == "${PORTS_DIR}/"* ]]; then
      p="${exe#/proc/}"; p="${p%/exe}"
      pids="$pids $p"
    fi
  done
fi
for p in $pids; do
  kill -USR1 "$p" 2>/dev/null || true
done
for _ in $(seq 1 30); do
  ls /tmp/port-glstats/stats.*.passes.json >/dev/null 2>&1 && break
  sleep 0.05
done
for pf in /tmp/port-glstats/stats.*.passes.json; do
  [[ -s "$pf" ]] && { cat "$pf"; break; }
done
EOF
)
    (( WAS_PAUSED == 1 )) && vm_pause
    PASS_JSON=$(sanitize_json "$PASS_RAW" '{"error":"no_frame_presented_within_1.5s"}')
    jq -n --arg sid "$SID" --arg prof "$PROFILE" --argjson p "$PASS_JSON" \
      '{session_id: $sid, profile: $prof} + $p'
    ;;

  debug-hang)
    SID="$1"
    verify_session "$SID"
    WAS_PAUSED=0; is_vm_paused && { WAS_PAUSED=1; vm_resume; }
    PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
    HANG_TXT=$("${SSH_CMD[@]}" "PORTS_DIR=${PORTS_Q} bash -s" <<'EOF'
declare -A seen=()
root_pid=$(cat /tmp/port.pid 2>/dev/null || echo 0)
if [[ "$root_pid" =~ ^[0-9]+$ && "$root_pid" -gt 0 ]] && kill -0 "$root_pid" 2>/dev/null; then
  seen[$root_pid]=1
fi
for exe in /proc/[0-9]*/exe; do
  t=$(readlink "$exe" 2>/dev/null || true)
  if [[ "$t" == "${PORTS_DIR}/"* ]]; then
    p="${exe#/proc/}"; p="${p%/exe}"
    seen[$p]=1
  fi
done
for gf in /tmp/port-glstats/stats.*.json; do
  [[ -s "$gf" ]] || continue
  base=$(basename "$gf"); p="${base#stats.}"; p="${p%.json}"
  [[ "$p" =~ ^[0-9]+$ ]] && kill -0 "$p" 2>/dev/null && seen[$p]=1
done
if (( ${#seen[@]} == 0 )); then
  echo "(no active port processes found)"
else
  for pid in "${!seen[@]}"; do
    echo "=== PID $pid ($(cat "/proc/$pid/comm" 2>/dev/null || echo unknown)) ==="
    for t in /proc/"$pid"/task/*; do
      [[ -d "$t" ]] || continue
      tid=$(basename "$t")
      st=$(awk '/^State:/ {print $2, $3}' "$t/status" 2>/dev/null || echo "?")
      wc=$(cat "$t/wchan" 2>/dev/null || echo "?")
      printf "  TID %s (%s): state=%s wchan=%s\n" "$tid" "$(cat "$t/comm" 2>/dev/null || echo '?')" "$st" "$wc"
    done
    if command -v gdb >/dev/null 2>&1; then
      gdb -nx -batch -ex "thread apply all bt 12" -p "$pid" 2>/dev/null | head -n 120 || true
    fi
  done
fi
EOF
)
    rm -rf "$WORKDIR/crashes" && mkdir -p "$WORKDIR/crashes"
    "${SSH_CMD[@]}" 'cd /tmp/port-glstats 2>/dev/null && files=$(ls *.crash.json *.crash.maps 2>/dev/null || true) && [ -n "$files" ] && tar -cf - $files' 2>/dev/null | tar -C "$WORKDIR/crashes" -xf - 2>/dev/null || true
    CRASH_JSON=$("$BENCH_DIR/analyze-media.py" parse_crash_dir "$WORKDIR/crashes" 2>/dev/null || echo 'null')
    CRASH_JSON=$(sanitize_json "$CRASH_JSON" "null")
    (( WAS_PAUSED == 1 )) && vm_pause
    GDB_SOCK=""
    [[ -S "$WORKDIR/gdb.sock" ]] && GDB_SOCK="$WORKDIR/gdb.sock"
    jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg out "$HANG_TXT" --arg gs "$GDB_SOCK" --argjson cr "$CRASH_JSON" \
      '{session_id: $sid, profile: $prof, threads: $out, gdb_sock: (if $gs == "" then null else $gs end)} + (if $cr != null then {crash_report: $cr} else {} end)'
    ;;

  close)
    SID="$1"
    TEST_EXIT="${2:-1}"
    BASELINE_ARG="${3:-}"
    verify_session "$SID"
    vm_resume

    AUDIO_FINAL=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 4.0 2>/dev/null || echo '{}')
    DC_FINAL_B64=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/draw-calls* 2>/dev/null || true); do [ -s "$f" ] && { cat "$f"; break; }; done' 2>/dev/null | base64 -w0 || true)
    FT_FINAL_B64=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/frametime* 2>/dev/null || true); do [ -s "$f" ] && { tail -n 2000 "$f"; break; }; done' 2>/dev/null | base64 -w0 || true)
    VK_FINAL_CSV=$("${SSH_CMD[@]}" 'if [ -s /tmp/port-hud/vk-overlay.csv ]; then cat /tmp/port-hud/vk-overlay.csv; fi' 2>/dev/null || true)
    MEM_FINAL_MB=$("${SSH_CMD[@]}" "awk '/MemAvailable/ {print int(\$2/1024)}' /proc/meminfo 2>/dev/null || echo -1" 2>/dev/null || echo -1)
    FPS_RAW=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/fps* 2>/dev/null || true); do [ -s "$f" ] && { cat "$f"; break; }; done' 2>/dev/null || true)
    FPS_FINAL="null"
    if [[ -n "$FPS_RAW" ]]; then
      FPS_FINAL=$(printf '%s' "$FPS_RAW" | "$BENCH_DIR/analyze-media.py" hud_fps - 0 "$DC_FINAL_B64" "$FT_FINAL_B64" 2>/dev/null || true)
    fi
    FPS_FINAL=$(sanitize_json "$FPS_FINAL" "null")

    vpad_send_quick "reset"
    HOTKEY_OK=false
    if [[ "$TEST_EXIT" == "1" ]]; then
      vpad_send_quick "chord ${EXIT_HOTKEY:-SELECT START} 250"
      sleep 2.5
      if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
        HOTKEY_OK=true
      fi
    fi

    GLS_FINAL_B64=$("${SSH_CMD[@]}" 'for f in /tmp/port-glstats/stats.*.json; do case "$f" in *.passes.json|*.crash.json) continue;; esac; [ -s "$f" ] && cat "$f" && printf "\n"; done 2>/dev/null || true' 2>/dev/null | base64 -w0 || true)
    rm -rf "$WORKDIR/crashes" && mkdir -p "$WORKDIR/crashes"
    "${SSH_CMD[@]}" 'cd /tmp/port-glstats 2>/dev/null && files=$(ls *.crash.json *.crash.maps 2>/dev/null || true) && [ -n "$files" ] && tar -cf - $files' 2>/dev/null | tar -C "$WORKDIR/crashes" -xf - 2>/dev/null || true
    CRASH_FINAL=$("$BENCH_DIR/analyze-media.py" parse_crash_dir "$WORKDIR/crashes" 2>/dev/null || echo 'null')
    CRASH_FINAL=$(sanitize_json "$CRASH_FINAL" "null")
    TEARDOWN_JSON=$(audit_teardown_json 2>/dev/null || echo '{}')
    echo "$TEARDOWN_JSON" | jq empty 2>/dev/null || TEARDOWN_JSON='{}'
    qmp_shot "$WORKDIR" "$WORKDIR/final.png" 2>/dev/null || true
    encode_frame_b64 "$WORKDIR" "$WORKDIR/final.png" "compact"

    rm -rf "$WORKDIR/guest-shaders" && mkdir -p "$WORKDIR/guest-shaders"
    "${SSH_CMD[@]}" "tar -C /tmp/port-shaders -cf - . 2>/dev/null" 2>/dev/null | tar -C "$WORKDIR/guest-shaders" -xf - 2>/dev/null || true
    SHADER_SPEC="${SHADER_VALIDATOR:-${MALI_CORE:-none}}"
    SHADER_JSON=$("$BENCH_DIR/analyze-media.py" shaders "$WORKDIR/guest-shaders" "$SHADER_SPEC" "${SHADER_MAX_FRAG_CYCLES:-0}" 2>/dev/null || echo '{"validator":"none","shaders_checked":0,"shader_errors":0,"diagnostics":""}')
    CAL_JSON=$(read_cal_fidelity_json "$PROFILE" 2>/dev/null || echo "null")
    UMA_TAX_FINAL=$(echo "$CAL_JSON" | jq -r '.uma_vram_tax_mb // empty' 2>/dev/null || true)
    [[ -n "$UMA_TAX_FINAL" ]] || UMA_TAX_FINAL="${UMA_VRAM_TAX_MB:-0}"
    DEV_RAM_FINAL=$(( ${QEMU_RAM_MB:-0} + ${UMA_TAX_FINAL%.*} ))
    GLSTATS_FINAL="null"
    if [[ -n "$GLS_FINAL_B64" ]]; then
      GLSTATS_FINAL=$("$BENCH_DIR/analyze-media.py" glstats "$GLS_FINAL_B64" "$MEM_FINAL_MB" "$UMA_TAX_FINAL" "$DEV_RAM_FINAL" 0 "${MALI_CORE:-}" 2>/dev/null || echo 'null')
      [[ -n "$GLSTATS_FINAL" ]] || GLSTATS_FINAL="null"
    fi
    if [[ "$FPS_FINAL" == "null" && -n "$VK_FINAL_CSV" ]]; then
      FPS_FINAL=$(printf '%s' "$VK_FINAL_CSV" | "$BENCH_DIR/analyze-media.py" vk_overlay_fps - 0 2>/dev/null || echo 'null')
      [[ -n "$FPS_FINAL" ]] || FPS_FINAL="null"
    fi
    if [[ "$FPS_FINAL" == "null" && "$GLSTATS_FINAL" != "null" ]]; then
      FPS_FINAL=$("$BENCH_DIR/analyze-media.py" vk_glstats_fps "$GLSTATS_FINAL" 2>/dev/null || echo 'null')
      [[ -n "$FPS_FINAL" ]] || FPS_FINAL="null"
    fi
    JIT_FINAL=$("$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" "$WORKDIR/jit_start.json" "$WORKDIR/jit_gameplay.json" 2>/dev/null || echo 'null')
    [[ -n "$JIT_FINAL" ]] || JIT_FINAL="null"
    EST_HW_FINAL=$("$BENCH_DIR/analyze-media.py" hw_fps_est "$FPS_FINAL" "$CAL_JSON" "${DISPLAY_REFRESH:-60}" "${MALI_CORE:-}" "$SHADER_JSON" "$GLSTATS_FINAL" 2>/dev/null || echo 'null')
    [[ -n "$EST_HW_FINAL" ]] || EST_HW_FINAL="null"
    ZRAM_FINAL="null"
    if [[ -s "$WORKDIR/zram_worst.json" ]]; then
      ZRAM_FINAL=$(cat "$WORKDIR/zram_worst.json" 2>/dev/null || echo 'null')
    elif [[ -s "$WORKDIR/zram_last.json" ]]; then
      ZRAM_FINAL=$(cat "$WORKDIR/zram_last.json" 2>/dev/null || echo 'null')
    fi
    ZRAM_FINAL=$(sanitize_json "$ZRAM_FINAL" "null")
    HINTS_FINAL=$("$BENCH_DIR/analyze-media.py" remediation "$GLSTATS_FINAL" "null" "$JIT_FINAL" "$AUDIO_FINAL" "$SHADER_JSON" "null" "$ZRAM_FINAL" 2>/dev/null || echo '[]')
    [[ -n "$HINTS_FINAL" ]] || HINTS_FINAL="[]"
    CONT_FINAL=$(detect_core_contention_json 2>/dev/null || echo '[]')
    if [[ "$(echo "$CONT_FINAL" | jq 'length')" -gt 0 ]]; then
      HINTS_FINAL=$(echo "$HINTS_FINAL" | jq '. + [{code:"CPU_CORE_CONTENTION", action:"Another active unpaused accurate session overlapped physical host cores; use freeze_on_think=true or close peer sessions for repeatable FPS/p99."}]')
    fi

    SHADER_JSON=$(sanitize_json "$SHADER_JSON" '{"validator":"none","shaders_checked":0,"shader_errors":0,"diagnostics":""}')
    AUDIO_FINAL=$(sanitize_json "$AUDIO_FINAL" '{}')
    GLSTATS_FINAL=$(sanitize_json "$GLSTATS_FINAL" "null")
    FPS_FINAL=$(sanitize_json "$FPS_FINAL" "null")
    JIT_FINAL=$(sanitize_json "$JIT_FINAL" "null")
    EST_HW_FINAL=$(sanitize_json "$EST_HW_FINAL" "null")
    HINTS_FINAL=$(sanitize_json "$HINTS_FINAL" "[]")
    CONT_FINAL=$(sanitize_json "$CONT_FINAL" "[]")

    REPORT_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/reports/${PROFILE}"
    mkdir -p "$REPORT_DIR"
    LAUNCH_SLUG=$(cat "$WORKDIR/launch_sh.name" 2>/dev/null | tr -cs 'A-Za-z0-9._-' '_' | sed 's/^_//; s/_$//')
    [[ -n "$LAUNCH_SLUG" ]] || LAUNCH_SLUG="session"
    CUR_REPORT_PATH="${REPORT_DIR}/${SID//:/_}.json"
    LATEST_REPORT_PATH="${REPORT_DIR}/${LAUNCH_SLUG}.latest.json"
    CUR_TRACE_PATH="${REPORT_DIR}/${SID//:/_}.trace.json"
    LATEST_TRACE_PATH="${REPORT_DIR}/${LAUNCH_SLUG}.latest.trace.json"
    TRACE_PATH_OUT=""
    if [[ -s "$WORKDIR/input.trace.jsonl" ]]; then
      jq -s \
        --arg sid "$SID" \
        --arg prof "$PROFILE" \
        --arg launch "$(cat "$WORKDIR/launch_sh.name" 2>/dev/null || echo '')" \
        --arg bw "$(cat "$WORKDIR/boot_wait.sec" 2>/dev/null || echo '5')" \
        '{
          schema_version: 1,
          session_id: $sid,
          profile: $prof,
          launch_script: $launch,
          boot_wait_sec: ($bw | tonumber? // 5),
          steps: .,
          flat_actions: ([.[].actions[]] | map(select(length > 0)))
        }' "$WORKDIR/input.trace.jsonl" > "$CUR_TRACE_PATH" 2>/dev/null || rm -f "$CUR_TRACE_PATH"
      if [[ -s "$CUR_TRACE_PATH" ]]; then
        cp -f "$CUR_TRACE_PATH" "$LATEST_TRACE_PATH" 2>/dev/null || true
        TRACE_PATH_OUT="$CUR_TRACE_PATH"
      fi
    fi

    COMPACT_JSON=$(jq -n \
      --arg sid "$SID" \
      --arg prof "$PROFILE" \
      --argjson exit_ok "$HOTKEY_OK" \
      --argjson shaders "$SHADER_JSON" \
      --argjson audio "$AUDIO_FINAL" \
      --argjson fps "$FPS_FINAL" \
      --argjson gls "$GLSTATS_FINAL" \
      --argjson zram "$ZRAM_FINAL" \
      --argjson jit "$JIT_FINAL" \
      --argjson est_hw "$EST_HW_FINAL" \
      --argjson hints "$HINTS_FINAL" \
      --argjson teardown "$TEARDOWN_JSON" \
      --argjson peers "$CONT_FINAL" \
      --argjson crash "$CRASH_FINAL" \
      '{
        session_id: $sid,
        profile: $prof,
        closed: true,
        hotkey_exit_ok: $exit_ok,
        teardown_audit: $teardown,
        fps_summary: $fps,
        gl_stats: $gls,
        zram_thrashing: $zram,
        tcg_jit_summary: $jit,
        estimated_hw_fps: $est_hw,
        remediation_hints: $hints,
        audio_summary: $audio,
        shader_validation: $shaders,
        shader_errors: ($shaders.shader_errors // 0)
      } + (if ($peers|length) > 0 then {cpu_contention_warning: true, cpu_contention_peers: $peers} else {} end) + (if $crash != null then {crash_report: $crash} else {} end)')
    printf '%s\n' "$COMPACT_JSON" > "$CUR_REPORT_PATH"

    DIFF_JSON="null"
    if [[ -n "$BASELINE_ARG" ]]; then
      BASE_PATH=""
      if [[ "$BASELINE_ARG" == "latest" ]]; then
        [[ -f "$LATEST_REPORT_PATH" ]] && BASE_PATH="$LATEST_REPORT_PATH"
      elif [[ -f "$BASELINE_ARG" ]]; then
        BASE_PATH="$BASELINE_ARG"
      elif [[ -f "${REPORT_DIR}/${BASELINE_ARG//:/_}.json" ]]; then
        BASE_PATH="${REPORT_DIR}/${BASELINE_ARG//:/_}.json"
      fi
      if [[ -n "$BASE_PATH" && -f "$BASE_PATH" ]]; then
        DIFF_JSON=$("$BENCH_DIR/analyze-media.py" diff_reports "$BASE_PATH" "$CUR_REPORT_PATH" 2>/dev/null || echo 'null')
        [[ -n "$DIFF_JSON" ]] || DIFF_JSON="null"
      fi
    fi
    cp -f "$CUR_REPORT_PATH" "$LATEST_REPORT_PATH" 2>/dev/null || true
    # Ring-buffer retention: keep latest N per-session reports (+ *.latest.json) and traces (+ *.latest.trace.json)
    REPORT_KEEP="${PM_REPORT_KEEP:-10}"
    if [[ "$REPORT_KEEP" =~ ^[0-9]+$ ]] && (( REPORT_KEEP > 0 )); then
      mapfile -t _old_reps < <(find "$REPORT_DIR" -maxdepth 1 -type f -name '*.json' ! -name '*.latest.json' ! -name '*.trace.json' -printf '%T@ %p\n' 2>/dev/null | sort -rn | awk -v k="$REPORT_KEEP" 'NR > k {print $2}')
      if (( ${#_old_reps[@]} > 0 )); then
        rm -f "${_old_reps[@]}" 2>/dev/null || true
      fi
      mapfile -t _old_traces < <(find "$REPORT_DIR" -maxdepth 1 -type f -name '*.trace.json' ! -name '*.latest.trace.json' -printf '%T@ %p\n' 2>/dev/null | sort -rn | awk -v k="$REPORT_KEEP" 'NR > k {print $2}')
      if (( ${#_old_traces[@]} > 0 )); then
        rm -f "${_old_traces[@]}" 2>/dev/null || true
      fi
    fi

    OUT_JSON=$(printf '%s\n' "$COMPACT_JSON" | jq \
      --arg rpath "$CUR_REPORT_PATH" \
      --arg tpath "$TRACE_PATH_OUT" \
      --argjson rdiff "$DIFF_JSON" \
      --arg fmime "$FRAME_MIME" \
      --rawfile frame "$WORKDIR/frame.b64" \
      '. + {report_path: $rpath, frame_mime: $fmime, frame_b64: $frame}
       + (if $tpath != "" then {trace_path: $tpath} else {} end)
       + (if $rdiff != null then {regression_diff: $rdiff} else {} end)')

    restore_host_gpu_dpm_if_unused "$WORKDIR"
    rm -f "$WORKDIR/lease.heartbeat"
    [[ -f "$WORKDIR/lease.pid" ]] && kill "$(cat "$WORKDIR/lease.pid")" 2>/dev/null || true
    [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
    sleep 0.2
    cleanup_slot_cgroup
    rm -rf "$WORKDIR"
    printf '%s\n' "$OUT_JSON"
    ;;

  *)
    echo "Unknown command: $CMD" >&2
    exit 1
    ;;
esac
