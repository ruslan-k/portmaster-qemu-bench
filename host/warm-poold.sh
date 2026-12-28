#!/usr/bin/env bash
# Profile-aware warm-pool daemon keeping clean pre-booted handheld QEMU slots READY in /dev/shm
# Usage: warm-poold.sh <profile> [mode:accurate|smoke] [max_slots]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
PROFILE="${1:-${PM_PROFILE:-r36s-archr}}"
MODE="${2:-accurate}"

PROFILE_FILE="$BENCH_DIR/profiles/${PROFILE}/profile.env"
if [[ ! -f "$PROFILE_FILE" ]]; then
  echo "[warm-poold] Unknown profile: $PROFILE (missing $PROFILE_FILE)" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$PROFILE_FILE"
if [[ -f "$BENCH_DIR/lib/core.sh" ]]; then
  # shellcheck disable=SC1091
  source "$BENCH_DIR/lib/core.sh"
fi

DEFAULT_SLOTS=$([[ "$MODE" == "accurate" ]] && echo "$MAX_SLOTS_ACCURATE" || echo "$MAX_SLOTS_SMOKE")
MAX_SLOTS="${3:-$DEFAULT_SLOTS}"
LOCKDIR="/dev/shm/pm-${PROFILE}-locks"
mkdir -p "$LOCKDIR"

SSH_OPTS=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=3)
LAST_STALE_CAL_SIG=""

while true; do
  # Yield physical cores while calibrate-slot.py is actively measuring or verifying on slot 9
  if [[ -f /dev/shm/pm-calibrating.lock ]]; then
    _cal_pid=$(cat /dev/shm/pm-calibrating.lock 2>/dev/null || echo 0)
    if [[ "$_cal_pid" =~ ^[0-9]+$ ]] && (( _cal_pid > 1 )) && kill -0 "$_cal_pid" 2>/dev/null; then
      sleep 3
      continue
    else
      rm -f /dev/shm/pm-calibrating.lock 2>/dev/null || true
    fi
  fi
  ROTATED_THIS_CYCLE=0
  CUR_BOOT_SIG=""
  if declare -F compute_slot_boot_sig >/dev/null 2>&1; then
    CUR_BOOT_SIG=$(compute_slot_boot_sig "$PROFILE" 2>/dev/null || true)
  fi
  # Warn once per boot.sig when QEMU/host changed and no calibrated .cal.env overlay matches the current binary
  if [[ -n "$CUR_BOOT_SIG" && "$CUR_BOOT_SIG" != "$LAST_STALE_CAL_SIG" && -x "$BENCH_DIR/calibrate-slot.py" ]]; then
    _expected_cal=$("$BENCH_DIR/calibrate-slot.py" --profile "$PROFILE" --print-cal-path 2>/dev/null || true)
    if [[ -n "$_expected_cal" && ! -f "$_expected_cal" ]]; then
      echo "[warm-poold:${PROFILE}] WARNING: No calibration overlay for current QEMU/host (${_expected_cal}); using profile.env fallback quotas — run: calibrate-slot.py --profile ${PROFILE} --preset game_engine --verify" >&2
      LAST_STALE_CAL_SIG="$CUR_BOOT_SIG"
    fi
  fi
  for s in $(seq 1 "$MAX_SLOTS"); do
    WORKDIR="/dev/shm/pm-${PROFILE}-slot-${s}"
    SSH_PORT=$((SSH_PORT_BASE + s))

    exec 9>"$LOCKDIR/slot-${s}.lock"
    if flock -n 9; then
      if [[ -f "$WORKDIR/READY" && -f "$WORKDIR/qemu.pid" ]] && kill -0 "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null; then
        SLOT_SIG=$(cat "$WORKDIR/boot.sig" 2>/dev/null || true)
        if [[ -n "$CUR_BOOT_SIG" && "$SLOT_SIG" != "$CUR_BOOT_SIG" && ! -f "$WORKDIR/session.id" && "$ROTATED_THIS_CYCLE" -eq 0 && "${PM_DISABLE_AUTO_ROTATE:-0}" != "1" ]]; then
          echo "[warm-poold:${PROFILE}] Lazy-rotating stale READY slot $s (sig ${SLOT_SIG:-none} -> ${CUR_BOOT_SIG})" >&2
          kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
          sleep 0.2
          SLOT="$s"
          declare -F cleanup_slot_cgroup >/dev/null 2>&1 && cleanup_slot_cgroup || true
          rm -rf "$WORKDIR"
          ROTATED_THIS_CYCLE=1
        else
          exec 9>&-
          continue
        fi
      fi
      # Reap orphaned interactive sessions whose lease watchdog died or whose heartbeat expired (> ORPHAN_TTL_SEC)
      if [[ -f "$WORKDIR/session.id" ]]; then
        ORPHAN_TTL="${PM_ORPHAN_TTL_SEC:-900}"
        LPID=$(cat "$WORKDIR/lease.pid" 2>/dev/null || echo 0)
        NOW_S=$(date +%s)
        HB_S=$(stat -c %Y "$WORKDIR/lease.heartbeat" 2>/dev/null || echo 0)
        if ! { [[ "$LPID" =~ ^[0-9]+$ ]] && (( LPID > 1 )) && kill -0 "$LPID" 2>/dev/null; } || (( NOW_S - HB_S > ORPHAN_TTL )); then
          echo "[warm-poold:${PROFILE}] Reaping orphaned session $(cat "$WORKDIR/session.id" 2>/dev/null) on slot $s (age $((NOW_S - HB_S))s)" >&2
          [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
          sleep 0.2
          rm -rf "$WORKDIR"
        else
          exec 9>&-
          continue
        fi
      fi

      echo "[warm-poold:${PROFILE}] Warming slot $s ($MODE)..." >&2
      "$BENCH_DIR/start-slot.sh" "$s" "$MODE" "$PROFILE" 9>&- || { exec 9>&-; continue; }

      READY_OK=0
      for _ in $(seq 1 65); do
        if grep -q 'Freezing execution\.' "$WORKDIR/console.log" 2>/dev/null; then
          echo "[warm-poold:${PROFILE}] Slot $s hit guest PID1 freeze during boot — retrying immediately" >&2
          break
        fi
        if ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1 "true" 2>/dev/null; then
          READY_OK=1
          break
        fi
        sleep 1
      done

      if (( READY_OK == 1 )); then
        WAYLAND_OK=1
        if [[ -n "${GUEST_WAYLAND_DISPLAY:-}" ]]; then
          WAYLAND_OK=0
          for _ in $(seq 1 30); do
            if ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1 \
              "test -S '${GUEST_XDG_RUNTIME_DIR}/${GUEST_WAYLAND_DISPLAY}'" 2>/dev/null; then
              WAYLAND_OK=1
              break
            fi
            sleep 1
          done
        fi
        PREP_CMD="${PROFILE_PREPARE_CMD:-}"
        if [[ -z "$PREP_CMD" && -n "${GUEST_LAUNCHER_SVC:-}" ]]; then
          PREP_CMD="systemctl stop '${GUEST_LAUNCHER_SVC}' 2>/dev/null || true"
        fi
        ssh "${SSH_OPTS[@]}" -p "$SSH_PORT" root@127.0.0.1 "
          for _ in \$(seq 1 40); do
            st=\$(systemctl show -p ActiveState --value rocknix-autostart.service 2>/dev/null || echo inactive)
            [[ \"\$st\" == \"activating\" ]] || break
            sleep 0.5
          done
          ${PREP_CMD:-true}
          systemctl stop systemd-timesyncd chronyd 2>/dev/null || true
          XDG_RUNTIME_DIR='${GUEST_XDG_RUNTIME_DIR}' pw-metadata -n settings 0 clock.force-quantum 2048 >/dev/null 2>&1 || true
          mkdir -p '${GUEST_PORTS_DIR}'
        " || true
        rm -f "$WORKDIR"/shaders/*
        if (( WAYLAND_OK == 1 )); then
          # Freeze idle warm slot via QMP stop (0% CPU, zero L2/L3 cache pollution for active slots!)
          "$BENCH_DIR/analyze-media.py" qmp_stop "$WORKDIR/qmp.sock" >/dev/null 2>&1 || true
          touch "$WORKDIR/READY"
          echo "[warm-poold:${PROFILE}] Slot $s READY (QMP paused, 0% idle CPU)!" >&2
        else
          echo "[warm-poold:${PROFILE}] Slot $s Wayland compositor timed out" >&2
          [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
          rm -rf "$WORKDIR"
        fi
      else
        echo "[warm-poold:${PROFILE}] Slot $s SSH boot timed out" >&2
        [[ -f "$WORKDIR/qemu.pid" ]] && kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
        rm -rf "$WORKDIR"
      fi
    fi
    exec 9>&-
  done
  sleep 2
done
