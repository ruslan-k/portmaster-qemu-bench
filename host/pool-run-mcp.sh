#!/usr/bin/env bash
# Multi-profile one-shot batch runner using warm-pool slots
# Usage: pool-run-mcp.sh <mode> <archive> <launch_sh> [input_script] [profile=rgvitapro-rocknix] [verify_relaunch=0]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
MODE="${1:-accurate}"
ARCHIVE="$2"
LAUNCH_SH="$3"
INPUT_SCRIPT="${4:-sleep 6; tap START 150; sleep 2; tap A 150; sleep 5}"
PROFILE="${5:-${PM_PROFILE:-rgvitapro-rocknix}}"
VERIFY_RELAUNCH="${6:-0}"

PROFILE_FILE="$BENCH_DIR/profiles/${PROFILE}/profile.env"
if [[ ! -f "$PROFILE_FILE" ]]; then
  echo "Unknown profile: $PROFILE (missing $PROFILE_FILE)" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$PROFILE_FILE"

MAX_SLOTS=$([[ "$MODE" == "accurate" ]] && echo "$MAX_SLOTS_ACCURATE" || echo "$MAX_SLOTS_SMOKE")
LOCKDIR="/dev/shm/pm-${PROFILE}-locks"
mkdir -p "$LOCKDIR" /dev/shm/pm-core-locks
SSH_BASE=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5)

# Prevent cross-profile physical core contention (e.g. rgvitapro-rocknix + tsps-spruce sharing cores 4..7)
if [[ "$MODE" == "accurate" ]] && { [[ -n "${BIGLITTLE_BIG_CORES:-}" ]] || (( ${HOST_CORE_OFFSET:-0} >= 2 )); }; then
  exec 8>"/dev/shm/pm-core-locks/high-cores.lock"
  flock -w "${PM_CORE_LOCK_WAIT_SEC:-180}" 8 || true
fi

SLOT=0
WARM_HIT=0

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
  "$BENCH_DIR/analyze-media.py" qmp_cont "$WORKDIR/qmp.sock" >/dev/null 2>&1 || true
fi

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
  [[ -f "$WORKDIR/gpu_dpm.level" ]] || return 0
  rm -f "$WORKDIR/gpu_dpm.level"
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

cleanup() {
  restore_host_gpu_dpm_if_unused
  [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
  sleep 0.15
  cleanup_slot_cgroup
  rm -rf "$WORKDIR"
  exec 8>&- 2>/dev/null || true
  exec 9>&- || true
}
trap cleanup EXIT INT TERM

qmp_shot() {
  local out_png="$1"
  rm -f "$out_png"
  if "$BENCH_DIR/analyze-media.py" qmp_shot "${WORKDIR}/qmp.sock" "$out_png" >/dev/null 2>&1 && [[ -s "$out_png" ]]; then
    return 0
  fi
  "${SSH_CMD[@]}" "XDG_RUNTIME_DIR=${GUEST_XDG_RUNTIME_DIR} WAYLAND_DISPLAY=${GUEST_WAYLAND_DISPLAY} grim -" > "$out_png" 2>/dev/null || true
}

if (( WARM_HIT == 0 )); then
  "$BENCH_DIR/start-slot.sh" "$SLOT" "$MODE" "$PROFILE" 9>&-
  for _ in $(seq 1 65); do "${SSH_CMD[@]}" "true" 2>/dev/null && break; sleep 1; done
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

rm -f "$WORKDIR"/shaders/*
cat "$ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/') && sync && echo 3 > /proc/sys/vm/drop_caches 2>/dev/null || true"

DPM_REQ="${PM_GPU_DPM:-${HOST_GPU_DPM:-}}"
if [[ "$MODE" == "accurate" && -n "$DPM_REQ" && "$DPM_REQ" != "auto" ]]; then
  set_host_gpu_dpm "$DPM_REQ"
  echo "$DPM_REQ" > "$WORKDIR/gpu_dpm.level"
fi

LAUNCH_Q=$(printf '%q' "$LAUNCH_SH")
PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
USER_Q=$(printf '%q' "$GUEST_USER")
HOME_Q=$(printf '%q' "$GUEST_HOME")
XDG_Q=$(printf '%q' "$GUEST_XDG_RUNTIME_DIR")
WL_Q=$(printf '%q' "${GUEST_WAYLAND_DISPLAY:-}")
PENV_Q=$(printf '%q' "${PROFILE_ENV_VARS:-}")

launch_batch_port() {
  local phase="${1:-init}"
  "${SSH_CMD[@]}" "PHASE=${phase} LAUNCH_SH=${LAUNCH_Q} PORTS_DIR=${PORTS_Q} GUEST_USER=${USER_Q} GUEST_HOME=${HOME_Q} XDG_RUNTIME_DIR=${XDG_Q} WAYLAND_SOCK=${WL_Q} PROFILE_ENV_VARS=${PENV_Q} bash -s" <<'EOF'
set -euo pipefail
rm -f /tmp/port.log /tmp/port.pid
[[ "${PHASE:-init}" == "init" ]] && touch /tmp/port.start_marker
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
chmod +x "${PORTS_DIR}/${LAUNCH_SH}" 2>/dev/null || true
if [[ "$GUEST_USER" == "root" ]]; then
  export HOME="$GUEST_HOME" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" MESA_GLES_VERSION_OVERRIDE=3.1 LIBGL_DRIVERS_PATH=/usr/lib/dri GBM_BACKENDS_PATH=/usr/lib/gbm
  [[ -n "${WAYLAND_SOCK:-}" ]] && export WAYLAND_DISPLAY="$WAYLAND_SOCK"
  command -v pw-metadata >/dev/null 2>&1 && pw-metadata -n settings 0 clock.force-quantum 2048 >/dev/null 2>&1 || true
  if [[ "${PHASE:-init}" == "init" ]]; then
    rm -rf /tmp/port-shaders /tmp/port-hud && mkdir -p /tmp/port-shaders /tmp/port-hud
  else
    mkdir -p /tmp/port-shaders /tmp/port-hud
  fi
  export MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders
  export GALLIUM_HUD_VISIBLE=false
  export GALLIUM_HUD_DUMP_DIR=/tmp/port-hud
  export GALLIUM_HUD_PERIOD=0.5
  export GALLIUM_HUD=fps
  cd "$PORTS_DIR"
  nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null & echo $! > /tmp/port.pid
else
  WL_PART=""
  [[ -n "${WAYLAND_SOCK:-}" ]] && WL_PART="WAYLAND_DISPLAY=${WAYLAND_SOCK}"
  PREP_DIRS="mkdir -p /tmp/port-shaders /tmp/port-hud"
  [[ "${PHASE:-init}" == "init" ]] && PREP_DIRS="rm -rf /tmp/port-shaders /tmp/port-hud && mkdir -p /tmp/port-shaders /tmp/port-hud"
  su - "$GUEST_USER" -c "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} ${WL_PART} ${PROFILE_ENV_VARS:-} MESA_GLES_VERSION_OVERRIDE=3.1 MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders GALLIUM_HUD_VISIBLE=false GALLIUM_HUD_DUMP_DIR=/tmp/port-hud GALLIUM_HUD_PERIOD=0.5 GALLIUM_HUD=fps; ${PREP_DIRS}; cd '${PORTS_DIR}' && nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & echo \$! > /tmp/port.pid"
fi
EOF
}

launch_batch_port init

FIRST_SHOT=0
IFS=';' read -ra STEPS <<< "$INPUT_SCRIPT"
for raw_step in "${STEPS[@]}"; do
  step="$(echo "$raw_step" | xargs)"
  [[ -z "$step" ]] && continue
  if [[ "$step" =~ ^sleep[[:space:]]+([0-9.]+)$ ]]; then
    sleep "${BASH_REMATCH[1]}"
    if (( FIRST_SHOT == 0 )); then
      qmp_shot "$WORKDIR/01_boot.png"
      FIRST_SHOT=1
    fi
  else
    "${SSH_CMD[@]}" "VPAD_FIFO=/run/pm-vpad.fifo; [[ -p /run/pm-vpad.fifo ]] || VPAD_FIFO=/run/r36s-vpad.fifo; echo $(printf '%q' "$step") > \"\$VPAD_FIFO\""
  fi
done
(( FIRST_SHOT == 0 )) && qmp_shot "$WORKDIR/01_boot.png"
qmp_shot "$WORKDIR/02_ingame.png"

AUDIO_JSON=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 3.5 2>/dev/null || echo '{}')
FPS_JSON=$("${SSH_CMD[@]}" 'for f in $(ls -1t /tmp/port-hud/fps* 2>/dev/null || true); do [ -s "$f" ] && { cat "$f"; break; }; done' 2>/dev/null | "$BENCH_DIR/analyze-media.py" hud_fps - 0 2>/dev/null || echo 'null')
[[ -n "$FPS_JSON" ]] || FPS_JSON="null"
GUEST_STATS=$("${SSH_CMD[@]}" "oom=\$(dmesg | grep -c 'Out of memory' || true); \
  mem_avail=\$(awk '/MemAvailable/ {print int(\$2/1024)}' /proc/meminfo); \
  zram_orig=\$(awk '{print int(\$1/1048576)}' /sys/block/zram0/mm_stat 2>/dev/null || echo 0); \
  gl4es_hit=\$(grep -sl 'gl4es' /proc/[0-9]*/maps 2>/dev/null | wc -l || echo 0); \
  printf '{\"oom_kills\":%d,\"mem_avail_mb\":%d,\"zram_used_mb\":%d,\"gl4es_mapped_procs\":%d}' \
    \"\$oom\" \"\$mem_avail\" \"\$zram_orig\" \"\$gl4es_hit\"")

LOG_TAIL=$("${SSH_CMD[@]}" "tail -n 60 /tmp/port.log 2>/dev/null || true")

"${SSH_CMD[@]}" "VPAD_FIFO=/run/pm-vpad.fifo; [[ -p /run/pm-vpad.fifo ]] || VPAD_FIFO=/run/r36s-vpad.fifo; echo 'chord ${EXIT_HOTKEY:-SELECT START} 250' > \"\$VPAD_FIFO\"" || true
sleep 2.5
HOTKEY_OK=false
if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
  HOTKEY_OK=true
fi
qmp_shot "$WORKDIR/03_after_exit.png"

RELAUNCH_JSON="null"
if [[ "$VERIFY_RELAUNCH" == "1" || "$VERIFY_RELAUNCH" == "true" ]]; then
  SAVE_AUDIT=$("${SSH_CMD[@]}" "PORTS_DIR=${PORTS_Q} GUEST_HOME=${HOME_Q} bash -s" <<'EOF'
exfat_cnt=$(find "$PORTS_DIR" -newer /tmp/port.start_marker -type f ! -path '*/PortMaster/*' 2>/dev/null | wc -l || echo 0)
leaks=""
if [[ -d "$GUEST_HOME" && -f /tmp/port.start_marker ]]; then
  leaks=$(find "$GUEST_HOME" -xdev -mindepth 1 -newer /tmp/port.start_marker -type f \
    ! -path '*/.cache/*' ! -name '.bash_history' ! -path '*/.local/share/sway*' \
    ! -path '*/.local/state/wireplumber/*' ! -path '*/.config/PortMaster/*' ! -name 'pm_dialog.txt' \
    ! -name 'device_info_*.txt' ! -name '.boot_last_step' ! -path '*/.config/profile.d/*' \
    2>/dev/null | head -n 10 | tr '\n' ',' | sed 's/,$//' || true)
fi
printf '{"exfat_files_written":%d,"home_save_leaks":"%s"}' "$exfat_cnt" "$leaks"
EOF
)
  if [[ "$HOTKEY_OK" != "true" ]]; then
    "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -TERM \$pid 2>/dev/null || true" || true
    sleep 1
  fi
  launch_batch_port relaunch
  sleep 5
  RELAUNCH_ALIVE=false
  if "${SSH_CMD[@]}" "PORTS_DIR=${PORTS_Q} bash -s" <<'EOF'
pid=$(cat /tmp/port.pid 2>/dev/null || echo 0)
if [[ "$pid" -gt 0 ]] && kill -0 "$pid" 2>/dev/null; then exit 0; fi
for exe in /proc/[0-9]*/exe; do
  t=$(readlink "$exe" 2>/dev/null || true)
  [[ "$t" == "${PORTS_DIR}/"* ]] && exit 0
done
exit 1
EOF
  then
    RELAUNCH_ALIVE=true
  fi
  "${SSH_CMD[@]}" "VPAD_FIFO=/run/pm-vpad.fifo; [[ -p /run/pm-vpad.fifo ]] || VPAD_FIFO=/run/r36s-vpad.fifo; echo 'chord ${EXIT_HOTKEY:-SELECT START} 250' > \"\$VPAD_FIFO\"" || true
  sleep 2.5
  RELAUNCH_EXIT_OK=false
  if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
    RELAUNCH_EXIT_OK=true
  fi
  RELAUNCH_JSON=$(echo "$SAVE_AUDIT" | jq \
    --argjson alive "$RELAUNCH_ALIVE" --argjson ex "$RELAUNCH_EXIT_OK" \
    '. + {checked: true, relaunch_alive: $alive, relaunch_exit_ok: $ex}')
fi

rm -rf "$WORKDIR/guest-shaders" && mkdir -p "$WORKDIR/guest-shaders"
"${SSH_CMD[@]}" "tar -C /tmp/port-shaders -cf - . 2>/dev/null" 2>/dev/null | tar -C "$WORKDIR/guest-shaders" -xf - 2>/dev/null || true
SHADER_SRC="$WORKDIR/guest-shaders"
[[ -z "$(ls -A "$SHADER_SRC" 2>/dev/null)" ]] && SHADER_SRC="$WORKDIR/shaders"
SHADER_SPEC="${SHADER_VALIDATOR:-${MALI_CORE:-none}}"
SHADER_JSON=$("$BENCH_DIR/analyze-media.py" shaders "$SHADER_SRC" "$SHADER_SPEC" "${SHADER_MAX_FRAG_CYCLES:-0}" 2>/dev/null || echo '{"validator":"none","shaders_checked":0,"shader_errors":0,"diagnostics":""}')

base64 -w0 "$WORKDIR/01_boot.png" > "$WORKDIR/f1.b64" 2>/dev/null || : > "$WORKDIR/f1.b64"
base64 -w0 "$WORKDIR/02_ingame.png" > "$WORKDIR/f2.b64" 2>/dev/null || : > "$WORKDIR/f2.b64"
base64 -w0 "$WORKDIR/03_after_exit.png" > "$WORKDIR/f3.b64" 2>/dev/null || : > "$WORKDIR/f3.b64"

jq -n \
  --arg prof "$PROFILE" \
  --arg dev "$DEVICE_NAME" \
  --arg cfw "$CFW_NAME" \
  --arg mode "$MODE" \
  --argjson slot "$SLOT" \
  --argjson warm "$WARM_HIT" \
  --argjson exit_ok "$HOTKEY_OK" \
  --argjson guest "$GUEST_STATS" \
  --argjson audio "$AUDIO_JSON" \
  --argjson fps "$FPS_JSON" \
  --argjson shaders "$SHADER_JSON" \
  --argjson relaunch "$RELAUNCH_JSON" \
  --arg log_tail "$LOG_TAIL" \
  --rawfile f1 "$WORKDIR/f1.b64" --rawfile f2 "$WORKDIR/f2.b64" --rawfile f3 "$WORKDIR/f3.b64" \
  '{
    summary: ($guest + {profile: $prof, device: $dev, cfw: $cfw, mode: $mode, slot: $slot, warm_hit: ($warm == 1), hotkey_exit_ok: $exit_ok, shader_errors: ($shaders.shader_errors // 0)}),
    fps_summary: $fps,
    audio_summary: $audio,
    shader_validation: $shaders,
    port_log_tail: $log_tail,
    frames_b64: [$f1, $f2, $f3]
  } + (if $relaunch != null then {relaunch_verification: $relaunch} else {} end)'
