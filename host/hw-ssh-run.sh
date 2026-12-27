#!/usr/bin/env bash
# Safely run a test or benchmark command on a physical handheld over SSH with
# automatic frontend pause (essway / emustation / archr-launcher-session),
# isolated process-group teardown (no self-killing `pkill -f`), and a host-side
# trap that guarantees + verifies the handheld UI returns active on exit.
#
# Usage:
#   ./host/hw-ssh-run.sh --ssh root@192.168.50.143 [--port 22] [--stop-svc essway] \
#     [--timeout 180] -- "<remote shell command>"
#   ./host/hw-ssh-run.sh --ssh root@192.168.50.143 --script ./my-bench.sh
set -euo pipefail

SSH_TARGET=""
SSH_PORT="22"
STOP_SVC=""
RUN_TIMEOUT="180"
LOCAL_SCRIPT=""

while (( $# > 0 )); do
  case "$1" in
    --ssh) SSH_TARGET="${2:?}"; shift 2 ;;
    --port) SSH_PORT="${2:?}"; shift 2 ;;
    --stop-svc) STOP_SVC="${2:?}"; shift 2 ;;
    --timeout) RUN_TIMEOUT="${2:?}"; shift 2 ;;
    --script) LOCAL_SCRIPT="${2:?}"; shift 2 ;;
    --) shift; break ;;
    -h|--help)
      sed -n '2,10p' "$0"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

REMOTE_CMD="$*"
if [[ -z "$SSH_TARGET" ]]; then
  echo "Error: --ssh is required" >&2
  exit 1
fi
if [[ -z "$LOCAL_SCRIPT" && -z "$REMOTE_CMD" ]]; then
  echo "Error: provide either --script <file> or -- <remote command>" >&2
  exit 1
fi
if [[ -n "$LOCAL_SCRIPT" && ! -f "$LOCAL_SCRIPT" ]]; then
  echo "Error: script not found: $LOCAL_SCRIPT" >&2
  exit 1
fi

SSH_OPTS=(
  -o ConnectTimeout=8
  -o ServerAliveInterval=5
  -o ServerAliveCountMax=3
  -o ControlMaster=no
  -o StrictHostKeyChecking=accept-new
  -p "$SSH_PORT"
)
SCP_OPTS=(
  -o ConnectTimeout=8
  -o ControlMaster=no
  -o StrictHostKeyChecking=accept-new
  -P "$SSH_PORT"
)

RUN_ID="pm-hw-$$-$(date +%s)"
REMOTE_SCRIPT="/tmp/${RUN_ID}.sh"
REMOTE_PIDFILE="/tmp/${RUN_ID}.pgid"

DETECT_LIST="${STOP_SVC:-essway emustation archr-launcher-session emulationstation}"
RESTORE_SVC="$(timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  for svc in ${DETECT_LIST}; do
    if systemctl is-active --quiet \"\$svc\" 2>/dev/null; then
      printf '%s' \"\$svc\"
      break
    fi
  done
" 2>/dev/null || true)"

restore_frontend() {
  local rc=$?
  trap - EXIT INT TERM
  # Tear down only the tracked workload process group (never `pkill -f`!) and temp files.
  timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    if [ -f '${REMOTE_PIDFILE}' ]; then
      pgid=\$(cat '${REMOTE_PIDFILE}' 2>/dev/null || true)
      if [ -n \"\$pgid\" ] && [ \"\$pgid\" -gt 1 ] 2>/dev/null; then
        kill -TERM -- -\"\$pgid\" 2>/dev/null || true
        sleep 2
        kill -KILL -- -\"\$pgid\" 2>/dev/null || true
      fi
    fi
    rm -f '${REMOTE_SCRIPT}' '${REMOTE_PIDFILE}'
  " 2>/dev/null || true

  if [[ -n "$RESTORE_SVC" ]]; then
    local ok=0
    for _attempt in 1 2 3; do
      if timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
        systemctl is-active --quiet '${RESTORE_SVC}' 2>/dev/null || systemctl start '${RESTORE_SVC}'
        sleep 2
        systemctl is-active --quiet '${RESTORE_SVC}'
      " 2>/dev/null; then
        ok=1
        break
      fi
      sleep 2
    done
    if [[ "$ok" -eq 1 ]]; then
      echo "[hw-ssh-run] Verified frontend active: ${RESTORE_SVC}" >&2
    else
      echo "[hw-ssh-run] ERROR: failed to verify ${RESTORE_SVC} active on ${SSH_TARGET}! Run: ssh ${SSH_TARGET} systemctl start ${RESTORE_SVC}" >&2
      [[ "$rc" -eq 0 ]] && rc=1
    fi
  fi
  exit "$rc"
}
trap restore_frontend EXIT INT TERM

if [[ -n "$LOCAL_SCRIPT" ]]; then
  timeout 20 scp "${SCP_OPTS[@]}" "$LOCAL_SCRIPT" "${SSH_TARGET}:${REMOTE_SCRIPT}"
else
  timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "cat > '${REMOTE_SCRIPT}'" <<<"$REMOTE_CMD"
fi

if [[ -n "$RESTORE_SVC" ]]; then
  echo "[hw-ssh-run] Pausing frontend ${RESTORE_SVC} on ${SSH_TARGET}..." >&2
  timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "systemctl stop '${RESTORE_SVC}' && sleep 1"
fi

echo "[hw-ssh-run] Executing workload (timeout=${RUN_TIMEOUT}s)..." >&2
timeout "$RUN_TIMEOUT" ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  set -euo pipefail
  chmod +x '${REMOTE_SCRIPT}'
  setsid bash '${REMOTE_SCRIPT}' &
  child_pid=\$!
  echo \"\$child_pid\" > '${REMOTE_PIDFILE}'
  wait \"\$child_pid\"
"
