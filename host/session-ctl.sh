#!/usr/bin/env bash
# Multi-profile interactive session controller (runs inside distrobox r36s-lab or Linux QEMU host)
# Usage:
#   session-ctl.sh start <mode> <archive> <launch_sh> [boot_wait=5] [lease_ttl=600] [profile=r36s-archr]
#   session-ctl.sh step <session_id> <actions>
#   session-ctl.sh inspect <session_id> <kind>
#   session-ctl.sh relaunch <session_id> [boot_wait=5]
#   session-ctl.sh close <session_id> [test_exit=1]
#   session-ctl.sh status [profile]
#   session-ctl.sh profiles
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/r36s-bench}"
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
  mkdir -p "$LOCKDIR"
}

qmp_shot() {
  local workdir="$1" out_png="$2"
  rm -f "$out_png"
  if "$BENCH_DIR/analyze-media.py" qmp_shot "${workdir}/qmp.sock" "$out_png" >/dev/null 2>&1 && [[ -s "$out_png" ]]; then
    return 0
  fi
  "${SSH_CMD[@]}" "XDG_RUNTIME_DIR=${GUEST_XDG_RUNTIME_DIR} WAYLAND_DISPLAY=${GUEST_WAYLAND_DISPLAY} grim -" > "$out_png" 2>/dev/null || true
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

launch_guest_port() {
  local launch_sh="$1"
  local launch_q ports_q user_q uid_q home_q xdg_q wl_q
  launch_q=$(printf '%q' "$launch_sh")
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  user_q=$(printf '%q' "$GUEST_USER")
  uid_q=$(printf '%q' "$GUEST_UID")
  home_q=$(printf '%q' "$GUEST_HOME")
  xdg_q=$(printf '%q' "$GUEST_XDG_RUNTIME_DIR")
  wl_q=$(printf '%q' "$GUEST_WAYLAND_DISPLAY")

  "${SSH_CMD[@]}" "LAUNCH_SH=${launch_q} PORTS_DIR=${ports_q} GUEST_USER=${user_q} GUEST_UID=${uid_q} GUEST_HOME=${home_q} XDG_RUNTIME_DIR=${xdg_q} WAYLAND_SOCK=${wl_q} bash -s" <<'EOF'
set -euo pipefail
rm -f /tmp/port.log /tmp/port.log.offset /tmp/port.pid
touch /tmp/port.start_marker
[[ -p /run/r36s-vpad.fifo ]] && echo 'reset' > /run/r36s-vpad.fifo || true

if [[ -f /etc/r36s-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/r36s-bench.env
fi
if [[ -z "${WAYLAND_SOCK:-}" ]]; then
  for s in "${XDG_RUNTIME_DIR}"/wayland-* "/run/user/${GUEST_UID}"/wayland-*; do
    [[ -S "$s" ]] && { XDG_RUNTIME_DIR="$(dirname "$s")"; WAYLAND_SOCK="$(basename "$s")"; break; }
  done
fi

chmod +x "${PORTS_DIR}/${LAUNCH_SH}" 2>/dev/null || true

if [[ "$GUEST_USER" == "root" ]]; then
  export HOME="$GUEST_HOME"
  export XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR"
  [[ -n "${WAYLAND_SOCK:-}" ]] && export WAYLAND_DISPLAY="$WAYLAND_SOCK"
  export MESA_GLES_VERSION_OVERRIDE=3.1
  export LIBGL_DRIVERS_PATH=/usr/lib/dri
  export GBM_BACKENDS_PATH=/usr/lib/gbm
  rm -rf /tmp/port-shaders && mkdir -p /tmp/port-shaders
  export MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders
  cd "$PORTS_DIR"
  nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  echo $! > /tmp/port.pid
else
  su - "$GUEST_USER" -c "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} WAYLAND_DISPLAY=${WAYLAND_SOCK} MESA_GLES_VERSION_OVERRIDE=3.1 MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders; rm -rf /tmp/port-shaders && mkdir -p /tmp/port-shaders; cd '${PORTS_DIR}' && nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & echo \$! > /tmp/port.pid"
fi
EOF
}

audit_teardown_json() {
  local ports_q home_q
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  home_q=$(printf '%q' "$GUEST_HOME")
  "${SSH_CMD[@]}" "PORTS_DIR=${ports_q} GUEST_HOME=${home_q} bash -s" <<'EOF'
[[ -f /etc/r36s-bench.env ]] && source /etc/r36s-bench.env
orphans=$(ps -eo comm= | grep -E '^(gptokeyb|gptokeyb2|box64|box86|gmloader|gmloadernext|love|godot|frt|higu-native)' | paste -sd ',' - || true)
ports_procs=$(for exe in /proc/[0-9]*/exe; do
  t=$(readlink "$exe" 2>/dev/null || true)
  if [[ "$t" == "${PORTS_DIR}/"* ]]; then
    p=$(echo "$exe" | cut -d/ -f3)
    cat "/proc/$p/comm" 2>/dev/null || true
  fi
done | sort -u | paste -sd ',' - || true)
if [[ -n "$ports_procs" ]]; then
  if [[ -n "$orphans" ]]; then orphans="${orphans},${ports_procs}"; else orphans="$ports_procs"; fi
fi
squash_mounts=$(awk '$3 == "squashfs" && $2 !~ /^\/(usr|lib|var|sysroot|flash)/ {print $2}' /proc/mounts 2>/dev/null | paste -sd ',' - || true)
snd_holders=$(fuser /dev/snd/* 2>/dev/null | tr '\n\r\t ' ',' | sed 's/,,*/,/g; s/^,//; s/,$//' || true)
home_leaks=""
if [[ -d "$GUEST_HOME" && -f /tmp/port.start_marker ]]; then
  home_leaks=$(find "$GUEST_HOME" -xdev -mindepth 1 -newer /tmp/port.start_marker -type f \
    ! -path '*/.cache/*' ! -name '.bash_history' ! -path '*/.local/share/sway*' \
    ! -path '*/.local/state/wireplumber/*' ! -path '*/.config/PortMaster/*' ! -name 'pm_dialog.txt' \
    2>/dev/null | head -n 20 | paste -sd ',' - || true)
fi
printf '{"orphan_processes":"%s","leftover_squashfs":"%s","audio_dev_holders":"%s","unbound_home_files":"%s"}' \
  "$orphans" "$squash_mounts" "$snd_holders" "$home_leaks"
EOF
}

collect_state_json() {
  local sid="$1"
  qmp_shot "$WORKDIR" "$WORKDIR/frame.png"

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

last=$(cat /tmp/port.log.offset 2>/dev/null || echo 0)
cur=$(stat -c %s /tmp/port.log 2>/dev/null || echo 0)
delta=''
if (( cur > last )); then
  delta=$(tail -c +$((last + 1)) /tmp/port.log | tail -n 60 | base64 -w0)
  echo "$cur" > /tmp/port.log.offset
fi
printf '{"port_running":%s,"oom_kills":%d,"mem_avail_mb":%d,"zram_used_mb":%d,"gl4es_mapped_procs":%d,"alsa_pcm_running":%d,"delta_b64":"%s"}' \
  "$alive" "$oom" "$mem_avail" "$zram_mb" "$gl4es_proc" "$alsa_running" "$delta"
EOF
)

  local delta_txt audio_json
  delta_txt=$(echo "$guest_raw" | jq -r '.delta_b64' | base64 -d 2>/dev/null || true)
  base64 -w0 "$WORKDIR/frame.png" > "$WORKDIR/frame.b64" 2>/dev/null || : > "$WORKDIR/frame.b64"
  audio_json=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 2.5 2>/dev/null || echo '{}')

  echo "$guest_raw" | jq \
    --arg sid "$sid" \
    --arg prof "$PROFILE" \
    --arg dev "$DEVICE_NAME" \
    --arg cfw "$CFW_NAME" \
    --arg slot "$SLOT" \
    --arg log_delta "$delta_txt" \
    --rawfile frame "$WORKDIR/frame.b64" \
    --argjson audio "$audio_json" \
    'del(.delta_b64) + {session_id: $sid, profile: $prof, device: $dev, cfw: $cfw, slot: ($slot|tonumber), audio_live: $audio, log_delta: $log_delta, frame_b64: $frame}'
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
      items+=("$(jq -n \
        --arg id "$PROFILE_ID" --arg dev "$DEVICE_NAME" --arg cfw "$CFW_NAME" \
        --arg cpu "$QEMU_CPU" --argjson smp "$QEMU_SMP" --argjson ram "$QEMU_RAM_MB" \
        --arg res "${DISPLAY_WIDTH}x${DISPLAY_HEIGHT}" --arg mali "$MALI_CORE" \
        --argjson img "$has_img" --argjson ready "$ready" \
        '{profile:$id,device:$dev,cfw:$cfw,cpu:$cpu,smp:$smp,ram_mb:$ram,resolution:$res,mali_core:$mali,golden_images_ready:$img,warm_ready_slots:$ready}')")
    done
    printf '%s\n' "${items[@]}" | jq -s '{profiles: .}'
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
    PROFILE_ARG="${6:-${PM_PROFILE:-r36s-archr}}"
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

    SID="${PROFILE}:s${SLOT}-$(head -c 4 /dev/urandom | od -An -tx1 | tr -d ' \n')"
    echo "$SID" > "$WORKDIR/session.id"
    echo "$LAUNCH_SH" > "$WORKDIR/launch_sh.name"
    touch "$WORKDIR/lease.heartbeat"
    rm -f "$WORKDIR"/shaders/*

    (
      exec </dev/null >/dev/null 2>&1
      while [[ -f "$WORKDIR/lease.heartbeat" ]]; do
        now=$(date +%s)
        last=$(stat -c %Y "$WORKDIR/lease.heartbeat" 2>/dev/null || echo "$now")
        (( now - last > LEASE_TTL )) && break
        sleep 5
      done
      [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
      rm -rf "$WORKDIR"
    ) &
    echo $! > "$WORKDIR/lease.pid"
    exec 9>&-

    cat "$ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/')"
    launch_guest_port "$LAUNCH_SH"
    sleep "$BOOT_WAIT"
    collect_state_json "$SID" | jq --argjson warm "$WARM_HIT" --arg mode "$MODE" '. + {warm_hit: ($warm == 1), mode: $mode}'
    ;;

  step)
    SID="$1"
    ACTIONS="$2"
    verify_session "$SID"

    ACTIONS_Q=$(printf '%q' "$ACTIONS")
    "${SSH_CMD[@]}" "ACTIONS=${ACTIONS_Q} bash -s" <<'EOF'
IFS=';' read -ra STEPS <<< "$ACTIONS"
for raw in "${STEPS[@]}"; do
  st="$(echo "$raw" | xargs)"
  [[ -z "$st" ]] && continue
  if [[ "$st" =~ ^sleep[[:space:]]+([0-9.]+)$ ]]; then
    sleep "${BASH_REMATCH[1]}"
  elif [[ "$st" =~ ^(tap|down|up|chord|stick|dpad|mouse_move|mouse_click|mouse_rclick|mouse_wheel|reset)([[:space:]][-A-Za-z0-9.]+)*$ ]]; then
    echo "$st" > /run/r36s-vpad.fifo
  fi
done
EOF
    collect_state_json "$SID"
    ;;

  relaunch)
    SID="$1"
    BOOT_WAIT="${2:-5}"
    verify_session "$SID"
    LAUNCH_SH="$(cat "$WORKDIR/launch_sh.name")"

    "${SSH_CMD[@]}" "echo 'chord SELECT START 250' > /run/r36s-vpad.fifo" || true
    sleep 2.5
    FIRST_EXIT_CLEAN=false
    if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
      FIRST_EXIT_CLEAN=true
    else
      "${SSH_CMD[@]}" "kill -TERM \$(cat /tmp/port.pid 2>/dev/null) 2>/dev/null || true"
      sleep 1
    fi
    TEARDOWN_MID=$(audit_teardown_json)

    launch_guest_port "$LAUNCH_SH"
    sleep "$BOOT_WAIT"
    STATE_JSON=$(collect_state_json "$SID")
    echo "$STATE_JSON" | jq \
      --argjson clean "$FIRST_EXIT_CLEAN" \
      --argjson td "$TEARDOWN_MID" \
      '. + {relaunched: true, pre_relaunch_hotkey_exit_ok: $clean, pre_relaunch_teardown: $td}'
    ;;

  inspect)
    SID="$1"
    KIND="${2:-ps}"
    verify_session "$SID"

    if [[ "$KIND" == "video" ]]; then
      qmp_shot "$WORKDIR" "$WORKDIR/frame_a.png"
      sleep 0.3
      qmp_shot "$WORKDIR" "$WORKDIR/frame_b.png"
      cp -f "$WORKDIR/frame_b.png" "$WORKDIR/frame.png"
      VID_JSON=$("$BENCH_DIR/analyze-media.py" video "$WORKDIR/frame_a.png" "$WORKDIR/frame_b.png" "$DISPLAY_WIDTH" "$DISPLAY_HEIGHT")
      base64 -w0 "$WORKDIR/frame.png" > "$WORKDIR/frame.b64" 2>/dev/null || : > "$WORKDIR/frame.b64"
      jq -n --arg sid "$SID" --arg prof "$PROFILE" --argjson video "$VID_JSON" --rawfile frame "$WORKDIR/frame.b64" \
        '{session_id: $sid, profile: $prof, inspect_kind: "video", video_analysis: $video, frame_b64: $frame}'
      exit 0
    fi

    qmp_shot "$WORKDIR" "$WORKDIR/frame.png"
    base64 -w0 "$WORKDIR/frame.png" > "$WORKDIR/frame.b64" 2>/dev/null || : > "$WORKDIR/frame.b64"

    if [[ "$KIND" == "audio" ]]; then
      ALSA_TXT=$("${SSH_CMD[@]}" "head -n 30 /proc/asound/card*/pcm*p/sub*/status /proc/asound/card*/pcm*p/sub*/hw_params 2>/dev/null || true")
      WAV_JSON=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 3.0)
      jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg alsa "$ALSA_TXT" --argjson wav "$WAV_JSON" --rawfile frame "$WORKDIR/frame.b64" \
        '{session_id: $sid, profile: $prof, inspect_kind: "audio", pcm_signal: $wav, guest_alsa_status: $alsa, frame_b64: $frame}'
      exit 0
    fi

    PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
    HOME_Q=$(printf '%q' "$GUEST_HOME")
    KIND_Q=$(printf '%q' "$KIND")
    DIAG=$("${SSH_CMD[@]}" "KIND=${KIND_Q} PORTS_DIR=${PORTS_Q} GUEST_HOME=${HOME_Q} bash -s" <<'EOF'
[[ -f /etc/r36s-bench.env ]] && source /etc/r36s-bench.env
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
    for fd in /proc/[0-9]*/fd/*; do
      t=$(readlink "$fd" 2>/dev/null || true)
      if [[ "$t" == /dev/input/* || "$t" == /dev/uinput ]]; then
        p=$(echo "$fd" | cut -d/ -f3)
        echo "PID $p ($(cat /proc/$p/comm 2>/dev/null)): $t"
      fi
    done | sort -u
    ;;
  maps) grep -E '\.so|gl4es|box64|gmloader' /proc/[0-9]*/maps 2>/dev/null | awk '{print $NF}' | sort -u | head -n 80 ;;
  psi)  head -n 20 /proc/pressure/memory /proc/pressure/cpu /proc/meminfo 2>/dev/null ;;
  log)  tail -n 100 /tmp/port.log 2>/dev/null || echo '(empty)' ;;
  *)    ps -eo pid,ppid,rss,pcpu,comm --sort=-rss | head -n 25 ;;
esac
EOF
)
    jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg kind "$KIND" --arg out "$DIAG" --rawfile frame "$WORKDIR/frame.b64" \
      '{session_id: $sid, profile: $prof, inspect_kind: $kind, output: $out, frame_b64: $frame}'
    ;;

  close)
    SID="$1"
    TEST_EXIT="${2:-1}"
    verify_session "$SID"

    AUDIO_FINAL=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 4.0 2>/dev/null || echo '{}')

    "${SSH_CMD[@]}" "echo 'reset' > /run/r36s-vpad.fifo" || true
    HOTKEY_OK=false
    if [[ "$TEST_EXIT" == "1" ]]; then
      "${SSH_CMD[@]}" "echo 'chord SELECT START 250' > /run/r36s-vpad.fifo" || true
      sleep 2.5
      if ! "${SSH_CMD[@]}" "pid=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -0 \$pid 2>/dev/null"; then
        HOTKEY_OK=true
      fi
    fi

    TEARDOWN_JSON=$(audit_teardown_json 2>/dev/null || echo '{}')
    echo "$TEARDOWN_JSON" | jq empty 2>/dev/null || TEARDOWN_JSON='{}'
    qmp_shot "$WORKDIR" "$WORKDIR/final.png" 2>/dev/null || true
    base64 -w0 "$WORKDIR/final.png" > "$WORKDIR/final.b64" 2>/dev/null || : > "$WORKDIR/final.b64"

    rm -rf "$WORKDIR/guest-shaders" && mkdir -p "$WORKDIR/guest-shaders"
    "${SSH_CMD[@]}" "tar -C /tmp/port-shaders -cf - . 2>/dev/null" 2>/dev/null | tar -C "$WORKDIR/guest-shaders" -xf - 2>/dev/null || true
    SHADER_SRC="$WORKDIR/guest-shaders"
    [[ -z "$(ls -A "$SHADER_SRC" 2>/dev/null)" ]] && SHADER_SRC="$WORKDIR/shaders"
    SHADER_JSON=$("$BENCH_DIR/analyze-media.py" shaders "$SHADER_SRC" "$MALI_CORE" 2>/dev/null || echo '{"validator":"none","shaders_checked":0,"shader_errors":0,"diagnostics":""}')

    OUT_JSON=$(jq -n \
      --arg sid "$SID" \
      --arg prof "$PROFILE" \
      --argjson exit_ok "$HOTKEY_OK" \
      --argjson shaders "$SHADER_JSON" \
      --argjson audio "$AUDIO_FINAL" \
      --argjson teardown "$TEARDOWN_JSON" \
      --rawfile frame "$WORKDIR/final.b64" \
      '{
        session_id: $sid,
        profile: $prof,
        closed: true,
        hotkey_exit_ok: $exit_ok,
        teardown_audit: $teardown,
        audio_summary: $audio,
        shader_validation: $shaders,
        mali_shader_errors: ($shaders.shader_errors // 0),
        frame_b64: $frame
      }')

    rm -f "$WORKDIR/lease.heartbeat"
    [[ -f "$WORKDIR/lease.pid" ]] && kill "$(cat "$WORKDIR/lease.pid")" 2>/dev/null || true
    [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
    rm -rf "$WORKDIR"
    printf '%s\n' "$OUT_JSON"
    ;;

  *)
    echo "Unknown command: $CMD" >&2
    exit 1
    ;;
esac
