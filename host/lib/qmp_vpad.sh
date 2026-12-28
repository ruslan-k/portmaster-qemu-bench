#!/usr/bin/env bash
# QMP control, virtio-serial input, trace recording, frame encoding, and session verification helpers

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
