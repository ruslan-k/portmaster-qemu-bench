#!/usr/bin/env bash
# Deterministic input trace resolver/replayer and ephemeral QEMU TCG profiling runner

resolve_trace_path() {
  local trace_ref="${1:-latest}"
  local report_base="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/reports"
  local launch_slug
  launch_slug=$(cat "$WORKDIR/launch_sh.name" 2>/dev/null | tr -cs 'A-Za-z0-9._-' '_' | sed 's/^_//; s/_$//')
  [[ -n "$launch_slug" ]] || launch_slug="session"
  local trace_path="" other_prof=""
  if [[ "$trace_ref" == "latest" ]]; then
    trace_path="${report_base}/${PROFILE}/${launch_slug}.latest.trace.json"
  elif [[ "$trace_ref" == *:latest ]]; then
    other_prof="${trace_ref%:latest}"
    trace_path="${report_base}/${other_prof}/${launch_slug}.latest.trace.json"
  elif [[ -f "$trace_ref" ]]; then
    trace_path="$trace_ref"
  elif [[ -f "${report_base}/${PROFILE}/${trace_ref//:/_}.trace.json" ]]; then
    trace_path="${report_base}/${PROFILE}/${trace_ref//:/_}.trace.json"
  elif [[ "$trace_ref" == *:* ]]; then
    other_prof="${trace_ref%%:*}"
    trace_path="${report_base}/${other_prof}/${trace_ref//:/_}.trace.json"
  fi
  if [[ -n "$trace_path" && -f "$trace_path" ]]; then
    printf '%s\n' "$trace_path"
    return 0
  fi
  return 1
}

cmd_session_replay() {
  SID="$1"
  TRACE_REF="${2:-latest}"
  FRAME_MODE="${3:-compact}"
  FREEZE_AFTER="${4:-0}"
  TELEMETRY="${5:-full}"
  SYNC_VISUAL="${6:-0}"
  VISUAL_TIMEOUT_SEC="${7:-12}"
  VISUAL_MAX_HAMMING="${8:-12}"
  REPEAT="${9:-1}"
  [[ "$REPEAT" =~ ^[0-9]+$ ]] || REPEAT=1
  (( REPEAT < 1 )) && REPEAT=1
  (( REPEAT > 10 )) && REPEAT=10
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

  LEAK_SAMPLES_FILE="$WORKDIR/leak_samples.jsonl"
  rm -f "$LEAK_SAMPLES_FILE" "$WORKDIR/leak_analysis.json"

  sample_leak_point() {
    local ports_q raw_pt
    ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
    raw_pt=$("${SSH_CMD[@]}" "PORTS_DIR=${ports_q} bash -s" <<'LKEOF' 2>/dev/null || true
best_pid=0; best_fr=0; best_vram=0
for gf in /tmp/port-glstats/stats.*.json; do
  case "$gf" in *.passes.json|*.crash.json) continue ;; esac
  [ -s "$gf" ] || continue
  line=$(cat "$gf" 2>/dev/null || true)
  pid=$(printf '%s' "$line" | sed -n 's/.*"pid":\([0-9]*\).*/\1/p')
  fr=$(printf '%s' "$line" | sed -n 's/.*"frames":\([0-9]*\).*/\1/p')
  vram=$(printf '%s' "$line" | sed -n 's/.*"uma_vram_mb":\([0-9.]*\).*/\1/p')
  if [ -n "${pid:-}" ] && [ "${fr:-0}" -ge "$best_fr" ]; then
    best_pid="$pid"; best_fr="${fr:-0}"; best_vram="${vram:-0}"
  fi
done
if [ "$best_pid" -eq 0 ]; then
  best_pid=$(cat /tmp/port.pid 2>/dev/null || echo 0)
fi
rss_kb=0
if [ "$best_pid" -gt 0 ] && [ -r "/proc/${best_pid}/status" ]; then
  rss_kb=$(awk '/^VmRSS:/{print $2; exit}' "/proc/${best_pid}/status" 2>/dev/null || echo 0)
fi
awk -v f="${best_fr:-0}" -v rk="${rss_kb:-0}" -v v="${best_vram:-0}" 'BEGIN{printf "{\"frames\":%d,\"rss_mb\":%.2f,\"vram_mb\":%.2f}\n", f+0, rk/1024.0, v+0.0}'
LKEOF
)
    [[ -n "$raw_pt" ]] && printf '%s\n' "$raw_pt" >> "$LEAK_SAMPLES_FILE"
  }

  for (( _rep=1; _rep<=REPEAT; _rep++ )); do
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
      if (( _rep == 1 )); then
        record_trace_step "$STEP_LINE" "$TELEMETRY" "$FREEZE_AFTER" "$STEP_ANCHOR"
      fi
      STEPS_REPLAYED=$((STEPS_REPLAYED + 1))
      STEP_ACT_CNT=$(printf '%s' "$STEP_LINE" | awk -F';' '{c=0; for(i=1;i<=NF;i++){gsub(/^[ \t]+|[ \t]+$/,"",$i); if(length($i)>0) c++} print c}')
      ACTIONS_REPLAYED=$((ACTIONS_REPLAYED + STEP_ACT_CNT))
      if [[ "$INPUT_ELAPSED_MS" =~ ^[0-9]+(\.[0-9]+)?$ ]]; then
        TOTAL_ELAPSED_MS=$(awk -v a="$TOTAL_ELAPSED_MS" -v b="$INPUT_ELAPSED_MS" 'BEGIN {printf "%.1f", a + b}')
      fi
    done
    if (( REPEAT >= 3 )); then
      sample_leak_point
    fi
  done

  LEAK_JSON="null"
  if [[ -s "$LEAK_SAMPLES_FILE" ]]; then
    LEAK_JSON=$(jq -s '.' "$LEAK_SAMPLES_FILE" 2>/dev/null | "$BENCH_DIR/analyze-media.py" leak_slope - 2>/dev/null || echo 'null')
    LEAK_JSON=$(sanitize_json "$LEAK_JSON" "null")
    [[ "$LEAK_JSON" != "null" ]] && printf '%s\n' "$LEAK_JSON" > "$WORKDIR/leak_analysis.json"
  fi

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
      --argjson rep_cnt "$REPEAT" --argjson leak "$LEAK_JSON" \
      --arg fmime "$FRAME_MIME" --rawfile frame "$WORKDIR/frame.b64" \
      '{
        session_id: $sid, profile: $prof, device: $dev, cfw: $cfw, slot: ($slot|tonumber),
        replayed: true, repeat: $rep_cnt, trace_path: $tpath,
        trace_source_profile: (if $tprof == "" then null else $tprof end),
        steps_replayed: $srep, actions_replayed: $arep, visual_sync: $vsync,
        telemetry: "fast", input_transport: $transport, input_ping_ms: $ping, input_elapsed_ms: $elapsed,
        vm_paused: $paused, audio_live: $audio, frame_mime: $fmime, frame_b64: $frame
      } + (if $leak != null then {memory_leak_analysis: $leak} else {} end)'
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
      --argjson rep_cnt "$REPEAT" --argjson leak "$LEAK_JSON" \
      '. + {
        replayed: true, repeat: $rep_cnt, trace_path: $tpath,
        trace_source_profile: (if $tprof == "" then null else $tprof end),
        steps_replayed: $srep, actions_replayed: $arep, visual_sync: $vsync,
        telemetry: "full", input_transport: $transport, input_ping_ms: $ping, input_elapsed_ms: $elapsed,
        vm_paused: $paused
      } + (if $leak != null then {memory_leak_analysis: $leak} else {} end)'
  fi
}

cmd_session_profile_tcg() {
  PROFILE_ARG="${1:?profile required}"
  ARCHIVE="${2:?archive or port_disk:name required}"
  LAUNCH_SH="${3:?launch_script required}"
  TCG_PROF="${4:-rk3326-cache}"
  TRACE_REF="${5:-}"
  BOOT_WAIT="${6:-5}"
  RUN_SEC="${7:-4}"
  load_profile "$PROFILE_ARG"

  if [[ "$TCG_PROF" != "rk3326-cache" && "$TCG_PROF" != "hotblocks" ]]; then
    echo "Unsupported tcg_profile: $TCG_PROF (use 'rk3326-cache' or 'hotblocks')" >&2
    exit 1
  fi
  SLOT=49
  exec 9>"$LOCKDIR/slot-${SLOT}.lock"
  flock 9
  WORKDIR="/dev/shm/pm-${PROFILE}-slot-${SLOT}"
  SSH_PORT=$((SSH_PORT_BASE + SLOT))
  SSH_CMD=(ssh "${SSH_BASE[@]}" -p "${SSH_PORT}" root@127.0.0.1)

  cleanup_tcg_slot() {
    [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
    sleep 0.2
    cleanup_slot_cgroup
    rm -rf "$WORKDIR"
    exec 9>&- 2>/dev/null || true
  }
  trap cleanup_tcg_slot EXIT

  PM_TCG_PROFILE="$TCG_PROF" "$BENCH_DIR/start-slot.sh" "$SLOT" accurate "$PROFILE" 9>&-
  BOOT_LIMIT=120
  [[ "$TCG_PROF" == "rk3326-cache" ]] && BOOT_LIMIT=240
  BOOT_OK=0
  for _ in $(seq 1 "$BOOT_LIMIT"); do
    if "${SSH_CMD[@]}" "true" 2>/dev/null; then
      BOOT_OK=1; break
    fi
    sleep 1
  done
  if (( BOOT_OK == 0 )); then
    echo '{"ok":false,"error":"Ephemeral TCG profiling VM failed to boot within timeout"}'
    exit 0
  fi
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
      for _ in \$(seq 1 30); do [ -b /dev/sda ] && break; sleep 0.1; done
      modprobe exfat 2>/dev/null || true
      for _ in 1 2 3; do umount -l ${ROMS_ROOT_Q} 2>/dev/null || break; done
      mkdir -p ${ROMS_ROOT_Q}
      mount -t exfat -o umask=000 /dev/sda ${ROMS_ROOT_Q}
    "
  else
    cat "$ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/') && sync"
  fi

  echo "$LAUNCH_SH" > "$WORKDIR/launch_sh.name"
  launch_guest_port "$LAUNCH_SH" ""
  sleep "$BOOT_WAIT"

  if [[ -n "$TRACE_REF" ]]; then
    TRACE_FILE=$(resolve_trace_path "$TRACE_REF" || true)
    if [[ -n "$TRACE_FILE" && -f "$TRACE_FILE" ]]; then
      mapfile -t _tsteps < <(jq -r '.steps[]?.actions // empty' "$TRACE_FILE" 2>/dev/null | head -n 8)
      for _act in "${_tsteps[@]}"; do
        run_step_actions "$_act" 0 || true
      done
    else
      sleep "$RUN_SEC"
    fi
  else
    sleep "$RUN_SEC"
  fi

  # Snapshot active game /proc/<pid>/maps BEFORE cleanly stopping QEMU so TCG plugin flushes summary
  PORTS_Q=$(printf '%q' "$GUEST_PORTS_DIR")
  "${SSH_CMD[@]}" "PORTS_DIR=${PORTS_Q} bash -s" <<'MAPEOF' > "$WORKDIR/game.maps" 2>/dev/null || true
target_pid=""
for gf in /tmp/port-glstats/stats.*.json; do
case "$gf" in *.passes.json|*.crash.json) continue ;; esac
[ -s "$gf" ] || continue
base=$(basename "$gf"); p="${base#stats.}"; p="${p%.json}"
[[ "$p" =~ ^[0-9]+$ ]] && kill -0 "$p" 2>/dev/null && { target_pid="$p"; break; }
done
if [ -z "$target_pid" ]; then
for exe in /proc/[0-9]*/exe; do
  t=$(readlink "$exe" 2>/dev/null || true)
  if [[ "$t" == "${PORTS_DIR}/"* ]]; then
    p="${exe#/proc/}"; target_pid="${p%/exe}"; break
  fi
done
fi
[ -z "$target_pid" ] && target_pid=$(cat /tmp/port.pid 2>/dev/null || true)
[ -n "$target_pid" ] && [ -r "/proc/${target_pid}/maps" ] && cat "/proc/${target_pid}/maps"
MAPEOF

  # Graceful SIGTERM lets QEMU invoke TCG plugin atexit() callbacks and flush tcg-*.log
  if [[ -f "$WORKDIR/qemu.pid" ]]; then
    QPID=$(cat "$WORKDIR/qemu.pid")
    kill -TERM "$QPID" 2>/dev/null || true
    for _ in $(seq 1 40); do
      kill -0 "$QPID" 2>/dev/null || break
      sleep 0.2
    done
  fi

  TCG_LOG="$WORKDIR/tcg-cache.log"
  [[ "$TCG_PROF" == "hotblocks" ]] && TCG_LOG="$WORKDIR/tcg-hotblocks.log"
  TCG_RES=$("$BENCH_DIR/analyze-media.py" parse_tcg_plugin "$TCG_LOG" "$WORKDIR/game.maps" 15 2>/dev/null || echo '{"ok":false,"error":"TCG plugin log missing (rebuild QEMU with --enable-plugins?)"}')
  TCG_RES=$(sanitize_json "$TCG_RES" '{"ok":false,"error":"parse_tcg_plugin failed"}')
  jq -n --arg prof "$PROFILE" --arg tp "$TCG_PROF" --arg ls "$LAUNCH_SH" --argjson res "$TCG_RES" \
    '{profile: $prof, tcg_profile: $tp, launch_script: $ls} + $res'
}

cmd_session_test_res() {
  local PROFILE_ARG="${1:?profile required}"
  local ARCHIVE="${2:?archive or port_disk:name required}"
  local LAUNCH_SH="${3:?launch_script required}"
  local OVERRIDE_RES="${4:?override_res WxH required (e.g. 720x720)}"
  local INPUT_SEQ="${5:-sleep 3; tap START 150; sleep 2}"
  local BOOT_WAIT="${6:-5}"
  load_profile "$PROFILE_ARG"

  if [[ ! "$OVERRIDE_RES" =~ ^([0-9]{3,4})x([0-9]{3,4})$ ]]; then
    echo "Invalid override_res: $OVERRIDE_RES (expected WxH, e.g. 720x720)" >&2
    exit 1
  fi
  local OVR_W="${BASH_REMATCH[1]}"
  local OVR_H="${BASH_REMATCH[2]}"
  DISPLAY_WIDTH="$OVR_W"
  DISPLAY_HEIGHT="$OVR_H"

  SLOT=48
  exec 9>"$LOCKDIR/slot-${SLOT}.lock"
  flock 9
  WORKDIR="/dev/shm/pm-${PROFILE}-slot-${SLOT}"
  SSH_PORT=$((SSH_PORT_BASE + SLOT))
  SSH_CMD=(ssh "${SSH_BASE[@]}" -p "${SSH_PORT}" root@127.0.0.1)

  cleanup_res_slot() {
    [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
    sleep 0.2
    cleanup_slot_cgroup
    rm -rf "$WORKDIR"
    exec 9>&- 2>/dev/null || true
  }
  trap cleanup_res_slot EXIT

  PM_OVERRIDE_RES="$OVERRIDE_RES" "$BENCH_DIR/start-slot.sh" "$SLOT" accurate "$PROFILE" 9>&-
  local BOOT_OK=0
  for _ in $(seq 1 90); do
    if "${SSH_CMD[@]}" "true" 2>/dev/null; then
      BOOT_OK=1; break
    fi
    sleep 1
  done
  if (( BOOT_OK == 0 )); then
    echo '{"ok":false,"error":"Cold override_res VM failed to boot within timeout"}'
    exit 0
  fi
  if [[ -n "${GUEST_WAYLAND_DISPLAY:-}" ]]; then
    for _ in $(seq 1 25); do
      "${SSH_CMD[@]}" "test -S '${GUEST_XDG_RUNTIME_DIR}/${GUEST_WAYLAND_DISPLAY}'" 2>/dev/null && break
      sleep 1
    done
  fi
  local PREP_CMD="${PROFILE_PREPARE_CMD:-}"
  if [[ -z "$PREP_CMD" && -n "${GUEST_LAUNCHER_SVC:-}" ]]; then
    PREP_CMD="systemctl stop '${GUEST_LAUNCHER_SVC}' 2>/dev/null || true"
  fi
  "${SSH_CMD[@]}" "${PREP_CMD:-true}; mkdir -p '${GUEST_PORTS_DIR}'"

  if [[ "$ARCHIVE" == port_disk:* ]]; then
    local DISK_NAME="${ARCHIVE#port_disk:}"
    local BACKING="$BENCH_DIR/port-disks/${DISK_NAME}.qcow2"
    if [[ ! -f "$BACKING" ]]; then
      echo "Cached port disk not found: $BACKING" >&2
      exit 1
    fi
    qemu-img create -q -f qcow2 -b "$BACKING" -F qcow2 "$WORKDIR/game.qcow2"
    "$BENCH_DIR/analyze-media.py" qmp_hotplug_scsi "$WORKDIR/qmp.sock" "$WORKDIR/game.qcow2" sdcard_io >/dev/null
    local ROMS_ROOT ROMS_ROOT_Q
    ROMS_ROOT="$(dirname "$GUEST_PORTS_DIR")"
    ROMS_ROOT_Q="$(printf '%q' "$ROMS_ROOT")"
    "${SSH_CMD[@]}" "
      for _ in \$(seq 1 30); do [ -b /dev/sda ] && break; sleep 0.1; done
      modprobe exfat 2>/dev/null || true
      for _ in 1 2 3; do umount -l ${ROMS_ROOT_Q} 2>/dev/null || break; done
      mkdir -p ${ROMS_ROOT_Q}
      mount -t exfat -o umask=000 /dev/sda ${ROMS_ROOT_Q}
    "
  else
    cat "$ARCHIVE" | "${SSH_CMD[@]}" "mkdir -p '${GUEST_PORTS_DIR}' && (tar --no-same-owner --no-same-permissions -xzf - -C '${GUEST_PORTS_DIR}/' 2>/dev/null || tar -xzf - -C '${GUEST_PORTS_DIR}/') && sync"
  fi

  local ENV_OVR_B64
  ENV_OVR_B64=$(printf 'export DISPLAY_WIDTH=%s\nexport DISPLAY_HEIGHT=%s\n' "$OVR_W" "$OVR_H" | base64 -w0)
  echo "$LAUNCH_SH" > "$WORKDIR/launch_sh.name"
  launch_guest_port "$LAUNCH_SH" "$ENV_OVR_B64"
  sleep "$BOOT_WAIT"
  qmp_shot "$WORKDIR" "$WORKDIR/res_boot.png"

  if [[ -n "$INPUT_SEQ" ]]; then
    run_step_actions "$INPUT_SEQ" 0 || true
  fi
  qmp_shot "$WORKDIR" "$WORKDIR/res_ingame.png"

  local VID_JSON GLSTATS_RAW GLSTATS_JSON HOTKEY_OK=false
  VID_JSON=$("$BENCH_DIR/analyze-media.py" video "$WORKDIR/res_boot.png" "$WORKDIR/res_ingame.png" "$OVR_W" "$OVR_H" 2>/dev/null || echo '{}')
  VID_JSON=$(sanitize_json "$VID_JSON" '{}')
  GLSTATS_RAW=$("${SSH_CMD[@]}" "for gf in /tmp/port-glstats/stats.*.json; do case \"\$gf\" in *.passes.json|*.crash.json) continue ;; esac; [ -s \"\$gf\" ] && cat \"\$gf\" && echo; done" 2>/dev/null || true)
  GLSTATS_JSON="null"
  if [[ -n "$GLSTATS_RAW" ]]; then
    GLSTATS_JSON=$(printf '%s' "$GLSTATS_RAW" | "$BENCH_DIR/analyze-media.py" glstats - -1 "${UMA_VRAM_TAX_MB:-0}" "${QEMU_RAM_MB:-0}" 1 "${MALI_CORE:-}" 2>/dev/null || echo 'null')
    GLSTATS_JSON=$(sanitize_json "$GLSTATS_JSON" 'null')
  fi

  vpad_send_quick "chord ${EXIT_HOTKEY:-SELECT START} 300"
  sleep 2
  local ALIVE_AFTER
  ALIVE_AFTER=$("${SSH_CMD[@]}" "p=\$(cat /tmp/port.pid 2>/dev/null || echo 0); [ \"\$p\" -gt 0 ] && kill -0 \"\$p\" 2>/dev/null && echo 1 || echo 0" 2>/dev/null || echo 0)
  [[ "$ALIVE_AFTER" == "0" ]] && HOTKEY_OK=true

  : > "$WORKDIR/res_boot.b64"
  : > "$WORKDIR/res_ingame.b64"
  [[ -s "$WORKDIR/res_boot.png" ]] && base64 -w0 "$WORKDIR/res_boot.png" > "$WORKDIR/res_boot.b64" 2>/dev/null || true
  [[ -s "$WORKDIR/res_ingame.png" ]] && base64 -w0 "$WORKDIR/res_ingame.png" > "$WORKDIR/res_ingame.b64" 2>/dev/null || true

  jq -n \
    --arg prof "$PROFILE" \
    --arg ls "$LAUNCH_SH" \
    --arg ores "$OVERRIDE_RES" \
    --argjson w "$OVR_W" \
    --argjson h "$OVR_H" \
    --argjson vid "$VID_JSON" \
    --argjson gs "$GLSTATS_JSON" \
    --argjson hok "$HOTKEY_OK" \
    --rawfile b1 "$WORKDIR/res_boot.b64" \
    --rawfile b2 "$WORKDIR/res_ingame.b64" \
    '{
      ok: true,
      profile: $prof,
      launch_script: $ls,
      override_res: $ores,
      display_width: $w,
      display_height: $h,
      hotkey_exit_ok: $hok,
      video: $vid,
      gl_stats: $gs,
      viewport_clip_risk: (($gs.viewport_clip_risk // false) or (($vid.resolution_ok // true) == false)),
      viewport_unscaled_risk: ($gs.viewport_unscaled_risk // false),
      frames_b64: ([$b1, $b2] | map(select(length > 0)))
    }'
}
