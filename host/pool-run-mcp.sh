#!/usr/bin/env bash
# Multi-profile one-shot batch runner using warm-pool slots
# Usage: pool-run-mcp.sh <mode> <archive> <launch_sh> [input_script] [profile=r36s-archr]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/r36s-bench}"
MODE="${1:-accurate}"
ARCHIVE="$2"
LAUNCH_SH="$3"
INPUT_SCRIPT="${4:-sleep 6; tap START 150; sleep 2; tap A 150; sleep 5}"
PROFILE="${5:-${PM_PROFILE:-r36s-archr}}"

PROFILE_FILE="$BENCH_DIR/profiles/${PROFILE}/profile.env"
if [[ ! -f "$PROFILE_FILE" ]]; then
  echo "Unknown profile: $PROFILE (missing $PROFILE_FILE)" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$PROFILE_FILE"

MAX_SLOTS=$([[ "$MODE" == "accurate" ]] && echo "$MAX_SLOTS_ACCURATE" || echo "$MAX_SLOTS_SMOKE")
LOCKDIR="/dev/shm/pm-${PROFILE}-locks"
mkdir -p "$LOCKDIR"
SSH_BASE=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5)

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

cleanup() {
  [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
  rm -rf "$WORKDIR"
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
  "${SSH_CMD[@]}" "[ -n '${GUEST_LAUNCHER_SVC:-}' ] && systemctl stop '${GUEST_LAUNCHER_SVC}' 2>/dev/null || true; mkdir -p '${GUEST_PORTS_DIR}'"
fi

rm -f "$WORKDIR"/shaders/*
cat "$ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/')"

LAUNCH_Q=$(printf '%q' "$LAUNCH_SH")
PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
USER_Q=$(printf '%q' "$GUEST_USER")
HOME_Q=$(printf '%q' "$GUEST_HOME")
XDG_Q=$(printf '%q' "$GUEST_XDG_RUNTIME_DIR")
WL_Q=$(printf '%q' "$GUEST_WAYLAND_DISPLAY")

"${SSH_CMD[@]}" "LAUNCH_SH=${LAUNCH_Q} PORTS_DIR=${PORTS_Q} GUEST_USER=${USER_Q} GUEST_HOME=${HOME_Q} XDG_RUNTIME_DIR=${XDG_Q} WAYLAND_SOCK=${WL_Q} bash -s" <<'EOF'
set -euo pipefail
rm -f /tmp/port.log /tmp/port.pid
touch /tmp/port.start_marker
[[ -f /etc/r36s-bench.env ]] && source /etc/r36s-bench.env
chmod +x "${PORTS_DIR}/${LAUNCH_SH}" 2>/dev/null || true
if [[ "$GUEST_USER" == "root" ]]; then
  export HOME="$GUEST_HOME" XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" MESA_GLES_VERSION_OVERRIDE=3.1 LIBGL_DRIVERS_PATH=/usr/lib/dri GBM_BACKENDS_PATH=/usr/lib/gbm
  [[ -n "${WAYLAND_SOCK:-}" ]] && export WAYLAND_DISPLAY="$WAYLAND_SOCK"
  rm -rf /tmp/port-shaders && mkdir -p /tmp/port-shaders
  export MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders
  cd "$PORTS_DIR"
  nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null & echo $! > /tmp/port.pid
else
  su - "$GUEST_USER" -c "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} WAYLAND_DISPLAY=${WAYLAND_SOCK} MESA_GLES_VERSION_OVERRIDE=3.1 MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders; rm -rf /tmp/port-shaders && mkdir -p /tmp/port-shaders; cd '${PORTS_DIR}' && nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & echo \$! > /tmp/port.pid"
fi
EOF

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
    "${SSH_CMD[@]}" "echo '${step}' > /run/r36s-vpad.fifo"
  fi
done
(( FIRST_SHOT == 0 )) && qmp_shot "$WORKDIR/01_boot.png"
qmp_shot "$WORKDIR/02_ingame.png"

AUDIO_JSON=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 3.5 2>/dev/null || echo '{}')
GUEST_STATS=$("${SSH_CMD[@]}" "oom=\$(dmesg | grep -c 'Out of memory' || true); \
  mem_avail=\$(awk '/MemAvailable/ {print int(\$2/1024)}' /proc/meminfo); \
  zram_orig=\$(awk '{print int(\$1/1048576)}' /sys/block/zram0/mm_stat 2>/dev/null || echo 0); \
  gl4es_hit=\$(grep -sl 'gl4es' /proc/[0-9]*/maps 2>/dev/null | wc -l || echo 0); \
  printf '{\"oom_kills\":%d,\"mem_avail_mb\":%d,\"zram_used_mb\":%d,\"gl4es_mapped_procs\":%d}' \
    \"\$oom\" \"\$mem_avail\" \"\$zram_orig\" \"\$gl4es_hit\"")

LOG_TAIL=$("${SSH_CMD[@]}" "tail -n 60 /tmp/port.log 2>/dev/null || true")

"${SSH_CMD[@]}" "echo 'chord SELECT START 250' > /run/r36s-vpad.fifo" || true
sleep 2.5
HOTKEY_OK=false
if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
  HOTKEY_OK=true
fi
qmp_shot "$WORKDIR/03_after_exit.png"

rm -rf "$WORKDIR/guest-shaders" && mkdir -p "$WORKDIR/guest-shaders"
"${SSH_CMD[@]}" "tar -C /tmp/port-shaders -cf - . 2>/dev/null" 2>/dev/null | tar -C "$WORKDIR/guest-shaders" -xf - 2>/dev/null || true
SHADER_SRC="$WORKDIR/guest-shaders"
[[ -z "$(ls -A "$SHADER_SRC" 2>/dev/null)" ]] && SHADER_SRC="$WORKDIR/shaders"
SHADER_JSON=$("$BENCH_DIR/analyze-media.py" shaders "$SHADER_SRC" "$MALI_CORE" 2>/dev/null || echo '{"validator":"none","shaders_checked":0,"shader_errors":0,"diagnostics":""}')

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
  --argjson shaders "$SHADER_JSON" \
  --arg log_tail "$LOG_TAIL" \
  --rawfile f1 "$WORKDIR/f1.b64" --rawfile f2 "$WORKDIR/f2.b64" --rawfile f3 "$WORKDIR/f3.b64" \
  '{
    summary: ($guest + {profile: $prof, device: $dev, cfw: $cfw, mode: $mode, slot: $slot, warm_hit: ($warm == 1), hotkey_exit_ok: $exit_ok, mali_shader_errors: ($shaders.shader_errors // 0)}),
    audio_summary: $audio,
    shader_validation: $shaders,
    port_log_tail: $log_tail,
    frames_b64: [$f1, $f2, $f3]
  }'
