#!/usr/bin/env bash
# Multi-profile interactive session controller v4.16 (runs inside distrobox pm-lab or Linux host)
# Usage:
#   session-ctl.sh start <mode> <archive_or_port_disk> <launch_sh> [boot_wait=5] [lease_ttl=600] [profile=rgvitapro-rocknix] [frame_mode=compact] [env_b64=""] [checkpoint=""] [freeze=0] [strict_input=0]
#   session-ctl.sh step <session_id> <actions> [frame_mode=compact] [freeze_after=0] [telemetry=full]
#   session-ctl.sh replay <session_id> [trace_ref="latest"] [frame_mode=compact] [freeze_after=0] [telemetry=full] [sync_visual=0] [visual_timeout_sec=12] [visual_max_hamming=12]
#   session-ctl.sh checkpoint <session_id> <save|load|list|delete> [name=""] [relaunch=1] [boot_wait=5] [frame_mode=compact]
#   session-ctl.sh inspect <session_id> <kind>
#   session-ctl.sh inspect-passes <session_id>
#   session-ctl.sh debug-hang <session_id>
#   session-ctl.sh profile-tcg <profile> <archive_or_port_disk> <launch_sh> [tcg_profile=rk3326-cache] [trace_ref=""] [boot_wait=5] [run_sec=4]
#   session-ctl.sh test-res <profile> <archive_or_port_disk> <launch_sh> <override_res> [input_seq] [boot_wait=5]
#   session-ctl.sh patch <session_id> <tar_gz_path>
#   session-ctl.sh exec <session_id> <command_b64>
#   session-ctl.sh relaunch <session_id> [boot_wait=5] [frame_mode=compact]
#   session-ctl.sh close <session_id> [test_exit=1] [baseline_report=""]
#   session-ctl.sh status [profile]
#   session-ctl.sh profiles
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
CMD="${1:?command required}"
shift
SSH_BASE=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5)

LIB_DIR="$SCRIPT_DIR/lib"
[[ ! -d "$LIB_DIR" && -d "$BENCH_DIR/lib" ]] && LIB_DIR="$BENCH_DIR/lib"
# shellcheck source=host/lib/core.sh
source "$LIB_DIR/core.sh"
# shellcheck source=host/lib/qmp_vpad.sh
source "$LIB_DIR/qmp_vpad.sh"
# shellcheck source=host/lib/guest_runtime.sh
source "$LIB_DIR/guest_runtime.sh"
# shellcheck source=host/lib/trace_replay.sh
source "$LIB_DIR/trace_replay.sh"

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
    STRICT_INPUT_ARG="${11:-0}"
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

    # Optional strict non-Xbox BUS_HOST controller test: restart guest pm-vpad with a non-Xbox persona,
    # inject its SDL mapping ONLY into PortMaster control.txt / control.extra.txt, and unset global
    # SDL_GAMECONTROLLERCONFIG so launchers missing $sdl_controllerconfig fail immediately on step 1.
    STRICT_INPUT_JSON="null"
    if [[ -n "${STRICT_INPUT_ARG:-}" && "$STRICT_INPUT_ARG" != "0" && "$STRICT_INPUT_ARG" != "false" ]]; then
      STRICT_PERSONA="$STRICT_INPUT_ARG"
      if [[ "$STRICT_PERSONA" == "1" || "$STRICT_PERSONA" == "true" ]]; then
        case "$PROFILE" in
          h700-muos) STRICT_PERSONA="muos" ;;
          *)         STRICT_PERSONA="retrogame" ;;
        esac
      fi
      STRICT_RAW=$("${SSH_CMD[@]}" "PERSONA=$(printf '%q' "$STRICT_PERSONA") DW=$(printf '%q' "${DISPLAY_WIDTH:-640}") DH=$(printf '%q' "${DISPLAY_HEIGHT:-480}") bash -s" <<'STEOF'
VPAD_BIN=""
for cand in /usr/local/bin/pm-vpad /usr/local/bin/r36s-vpad; do
  [ -x "$cand" ] && { VPAD_BIN="$cand"; break; }
done
if [ -z "$VPAD_BIN" ]; then
  echo '{"enabled":false,"error":"pm-vpad not found in guest"}'
  exit 0
fi
GUID=$(VPAD_PERSONA="$PERSONA" "$VPAD_BIN" --print-sdl-guid 2>/dev/null | head -n1 || true)
MAP_LINES=$(VPAD_PERSONA="$PERSONA" "$VPAD_BIN" --print-sdl-mapping 2>/dev/null || true)
systemctl stop pm-vpad.service 2>/dev/null || true
pkill -x pm-vpad 2>/dev/null || pkill -x r36s-vpad 2>/dev/null || true
sleep 0.2
nohup env VPAD_PERSONA="$PERSONA" VPAD_FIFO=/run/pm-vpad.fifo VPAD_WIDTH="$DW" VPAD_HEIGHT="$DH" "$VPAD_BIN" </dev/null >/dev/null 2>&1 &
sleep 0.4
touch /tmp/pm-strict-input.flag
PATCHED=""
for cfdir in /opt/system/Tools/PortMaster /opt/tools/PortMaster /mnt/mmc/MUOS/PortMaster /mnt/SDCARD/Persistent/portmaster/PortMaster /storage/.config/PortMaster /root/.local/share/PortMaster /storage/.local/share/PortMaster; do
  if [ -d "$cfdir" ] && [ -f "$cfdir/control.txt" ]; then
    {
      printf '\n# Injected by portmaster-qemu-bench strict_input (%s)\n' "$PERSONA"
      printf 'export sdl_controllerconfig="${sdl_controllerconfig:+${sdl_controllerconfig}\n}%s"\n' "$MAP_LINES"
    } > "$cfdir/control.extra.txt" 2>/dev/null || true
    if ! grep -q 'control.extra.txt' "$cfdir/control.txt" 2>/dev/null; then
      printf '\n[ -f "%s/control.extra.txt" ] && source "%s/control.extra.txt"\n' "$cfdir" "$cfdir" >> "$cfdir/control.txt" 2>/dev/null || true
    fi
    PATCHED="${PATCHED:+${PATCHED},}${cfdir}/control.txt"
  fi
done
printf '{"enabled":true,"persona":"%s","guid":"%s","control_files_patched":"%s"}\n' "$PERSONA" "$GUID" "$PATCHED"
STEOF
)
      STRICT_INPUT_JSON=$(sanitize_json "$STRICT_RAW" '{"enabled":false}')
    else
      "${SSH_CMD[@]}" "rm -f /tmp/pm-strict-input.flag" 2>/dev/null || true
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
      --argjson warm "$WARM_HIT" --arg mode "$MODE" --arg ckpt "$CHECKPOINT_LOADED" --argjson paused "$VM_PAUSED" --argjson cal "$CAL_JSON" --argjson sinput "$STRICT_INPUT_JSON" \
      '. + {warm_hit: ($warm == 1), mode: $mode, checkpoint_loaded: (if $ckpt == "" then null else $ckpt end), vm_paused: $paused, calibration_fidelity: $cal} + (if $sinput != null then {strict_input: $sinput} else {} end)'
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
    cmd_session_replay "$@"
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
    "${SSH_CMD[@]}" 'cat /tmp/port.log 2>/dev/null || true' 2>/dev/null > "$WORKDIR/port.log" || true
    "${SSH_CMD[@]}" 'dmesg 2>/dev/null | grep -iE "Out of memory|Killed process|oom-kill" | tail -n 12 || true' 2>/dev/null > "$WORKDIR/oom.dmesg" || true
    CRASH_JSON=$("$BENCH_DIR/analyze-media.py" parse_crash_dir "$WORKDIR/crashes" "$WORKDIR/port.log" 2>/dev/null || echo 'null')
    CRASH_JSON=$(sanitize_json "$CRASH_JSON" "null")
    OOM_JSON=$("$BENCH_DIR/analyze-media.py" parse_oom "$WORKDIR/oom.dmesg" 2>/dev/null || echo 'null')
    OOM_JSON=$(sanitize_json "$OOM_JSON" "null")
    (( WAS_PAUSED == 1 )) && vm_pause
    GDB_SOCK=""
    [[ -S "$WORKDIR/gdb.sock" ]] && GDB_SOCK="$WORKDIR/gdb.sock"
    jq -n --arg sid "$SID" --arg prof "$PROFILE" --arg out "$HANG_TXT" --arg gs "$GDB_SOCK" --argjson cr "$CRASH_JSON" --argjson oom "$OOM_JSON" \
      '{session_id: $sid, profile: $prof, threads: $out, gdb_sock: (if $gs == "" then null else $gs end)} + (if $cr != null then {crash_report: $cr} else {} end) + (if $oom != null then {guest_oom_killed: $oom} else {} end)'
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
    "${SSH_CMD[@]}" 'cat /tmp/port.log 2>/dev/null || true' 2>/dev/null > "$WORKDIR/port.log" || true
    "${SSH_CMD[@]}" 'dmesg 2>/dev/null | grep -iE "Out of memory|Killed process|oom-kill" | tail -n 12 || true' 2>/dev/null > "$WORKDIR/oom.dmesg" || true
    CRASH_FINAL=$("$BENCH_DIR/analyze-media.py" parse_crash_dir "$WORKDIR/crashes" "$WORKDIR/port.log" 2>/dev/null || echo 'null')
    CRASH_FINAL=$(sanitize_json "$CRASH_FINAL" "null")
    OOM_FINAL=$("$BENCH_DIR/analyze-media.py" parse_oom "$WORKDIR/oom.dmesg" 2>/dev/null || echo 'null')
    OOM_FINAL=$(sanitize_json "$OOM_FINAL" "null")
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
    ZRAM_CAL_FINAL=$(echo "$CAL_JSON" | jq -r '.zram_mb // -1' 2>/dev/null || echo "-1")
    CMA_CAL_FINAL=$(echo "$CAL_JSON" | jq -r '.cma_total_mb // 0' 2>/dev/null || echo "0")
    DEV_RAM_FINAL=$(( ${QEMU_RAM_MB:-0} + ${UMA_TAX_FINAL%.*} ))
    GLSTATS_FINAL="null"
    if [[ -n "$GLS_FINAL_B64" ]]; then
      GLSTATS_FINAL=$("$BENCH_DIR/analyze-media.py" glstats "$GLS_FINAL_B64" "$MEM_FINAL_MB" "$UMA_TAX_FINAL" "$DEV_RAM_FINAL" 0 "${MALI_CORE:-}" "$ZRAM_CAL_FINAL" "$CMA_CAL_FINAL" 2>/dev/null || echo 'null')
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
    EST_HW_FINAL=$("$BENCH_DIR/analyze-media.py" hw_fps_est "$FPS_FINAL" "$CAL_JSON" "${DISPLAY_REFRESH:-60}" "${MALI_CORE:-}" "$SHADER_JSON" "$GLSTATS_FINAL" "-1" "$JIT_FINAL" 2>/dev/null || echo 'null')
    [[ -n "$EST_HW_FINAL" ]] || EST_HW_FINAL="null"
    ZRAM_FINAL="null"
    if [[ -s "$WORKDIR/zram_worst.json" ]]; then
      ZRAM_FINAL=$(cat "$WORKDIR/zram_worst.json" 2>/dev/null || echo 'null')
    elif [[ -s "$WORKDIR/zram_last.json" ]]; then
      ZRAM_FINAL=$(cat "$WORKDIR/zram_last.json" 2>/dev/null || echo 'null')
    fi
    ZRAM_FINAL=$(sanitize_json "$ZRAM_FINAL" "null")
    LEAK_FINAL="null"
    if [[ -s "$WORKDIR/leak_analysis.json" ]]; then
      LEAK_FINAL=$(cat "$WORKDIR/leak_analysis.json" 2>/dev/null || echo 'null')
    fi
    LEAK_FINAL=$(sanitize_json "$LEAK_FINAL" "null")
    HINTS_FINAL=$("$BENCH_DIR/analyze-media.py" remediation "$GLSTATS_FINAL" "null" "$JIT_FINAL" "$AUDIO_FINAL" "$SHADER_JSON" "null" "$ZRAM_FINAL" "$LEAK_FINAL" 2>/dev/null || echo '[]')
    [[ -n "$HINTS_FINAL" ]] || HINTS_FINAL="[]"
    CONT_FINAL=$(detect_core_contention_json 2>/dev/null || echo '[]')
    if [[ "$(echo "$CONT_FINAL" | jq 'length')" -gt 0 ]]; then
      HINTS_FINAL=$(echo "$HINTS_FINAL" | jq '. + [{code:"CPU_CORE_CONTENTION", action:"Another active unpaused accurate session overlapped physical host cores; use freeze_on_think=true or close peer sessions for repeatable FPS/p99."}]')
    fi
    if [[ "$OOM_FINAL" != "null" ]]; then
      HINTS_FINAL=$(echo "$HINTS_FINAL" | jq '. + [{code:"GUEST_OOM_KILLED", action:"Guest Linux oom-killer sent SIGKILL (exit 137) — inspect guest_oom_killed victims (anon-rss/shmem-rss) and reduce texture/audio/heap memory for 1 GB / zram=0 handhelds."}]')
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
      --argjson oom "$OOM_FINAL" \
      --argjson leak "$LEAK_FINAL" \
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
      } + (if ($peers|length) > 0 then {cpu_contention_warning: true, cpu_contention_peers: $peers} else {} end) + (if $crash != null then {crash_report: $crash} else {} end) + (if $oom != null then {guest_oom_killed: $oom} else {} end) + (if $leak != null then {memory_leak_analysis: $leak} else {} end)')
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

  profile-tcg)
    cmd_session_profile_tcg "$@"
    ;;

  test-res)
    cmd_session_test_res "$@"
    ;;

  *)
    echo "Unknown command: $CMD" >&2
    exit 1
    ;;
esac
