#!/usr/bin/env bash
# Safely run a test or benchmark command on a physical handheld over SSH with
# automatic frontend pause (essway / emustation / archr-launcher-session),
# isolated process-group teardown (no self-killing `pkill -f`), optional
# pm-glstats.aarch64.so + /proc/meminfo (MemAvailable + CmaFree) hardware
# cross-validation telemetry, and a host-side trap that guarantees + verifies
# the handheld UI returns active on exit.
#
# Usage:
#   ./host/hw-ssh-run.sh --ssh root@192.168.50.143 [--port 22] [--stop-svc essway] \
#     [--timeout 180] [--glstats] [--ports-dir /storage/roms/ports] \
#     [--telemetry-out /tmp/hw-telemetry.json] -- "<remote shell command>"
#   ./host/hw-ssh-run.sh --ssh root@192.168.50.143 --glstats --script ./my-bench.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="${PM_BENCH_DIR:-$SCRIPT_DIR}"

SSH_TARGET=""
SSH_PORT="22"
STOP_SVC=""
RUN_TIMEOUT="180"
LOCAL_SCRIPT=""
ENABLE_GLSTATS=0
REMOTE_PORTS_DIR=""
TELEMETRY_OUT=""

while (( $# > 0 )); do
  case "$1" in
    --ssh) SSH_TARGET="${2:?}"; shift 2 ;;
    --port) SSH_PORT="${2:?}"; shift 2 ;;
    --stop-svc) STOP_SVC="${2:?}"; shift 2 ;;
    --timeout) RUN_TIMEOUT="${2:?}"; shift 2 ;;
    --script) LOCAL_SCRIPT="${2:?}"; shift 2 ;;
    --glstats) ENABLE_GLSTATS=1; shift ;;
    --ports-dir) REMOTE_PORTS_DIR="${2:?}"; shift 2 ;;
    --telemetry-out) TELEMETRY_OUT="${2:?}"; ENABLE_GLSTATS=1; shift 2 ;;
    --) shift; break ;;
    -h|--help)
      sed -n '2,14p' "$0"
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

find_or_build_glstats_so() {
  local arch="${1:-aarch64}"
  local cache_so="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/pm-glstats.${arch}.so"
  local prebuilt="$BENCH_DIR/pm-glstats.${arch}.so"
  local src=""
  for cand in "$BENCH_DIR/pm-glstats.c" "$BENCH_DIR/../guest/pm-glstats.c" "$SCRIPT_DIR/../guest/pm-glstats.c"; do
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

RUN_ID="pm-hw-$$-$(date +%s)"
REMOTE_SCRIPT="/tmp/${RUN_ID}.sh"
REMOTE_PIDFILE="/tmp/${RUN_ID}.pgid"
REMOTE_GLSTATS_LIB="/tmp/${RUN_ID}-glstats-lib"
REMOTE_GLSTATS_DIR="/tmp/${RUN_ID}-glstats"
REMOTE_MEM_LOG="/tmp/${RUN_ID}-mem.log"

DETECT_LIST="${STOP_SVC:-essway emustation archr-launcher-session emulationstation}"
RESTORE_SVC="$(timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  for svc in ${DETECT_LIST}; do
    if systemctl is-active --quiet \"\$svc\" 2>/dev/null; then
      printf '%s' \"\$svc\"
      break
    fi
  done
" 2>/dev/null || true)"

collect_hw_telemetry() {
  (( ENABLE_GLSTATS == 1 )) || return 0
  local gl_raw mem_raw
  gl_raw=$(timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "for f in '${REMOTE_GLSTATS_DIR}'/stats.*.json; do case \"\$f\" in *.passes.json|*.crash.json) continue;; esac; [ -s \"\$f\" ] && cat \"\$f\" && printf '\\n'; done 2>/dev/null || true" 2>/dev/null || true)
  mem_raw=$(timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "cat '${REMOTE_MEM_LOG}' 2>/dev/null || true" 2>/dev/null || true)
  local summary_json
  summary_json=$(GL_RAW="$gl_raw" MEM_RAW="$mem_raw" python3 - <<'PY'
import json, os

mem_samples = []
for line in os.environ.get("MEM_RAW", "").splitlines():
    parts = line.split()
    if len(parts) >= 4:
        try:
            mem_samples.append({
                "mem_total_mb": round(int(parts[0]) / 1024.0, 1),
                "mem_avail_mb": round(int(parts[1]) / 1024.0, 1),
                "cma_total_mb": round(int(parts[2]) / 1024.0, 1),
                "cma_free_mb": round(int(parts[3]) / 1024.0, 1),
            })
        except ValueError:
            pass

gl_entries = []
for line in os.environ.get("GL_RAW", "").splitlines():
    line = line.strip()
    if line.startswith("{"):
        try:
            obj = json.loads(line)
            if int(obj.get("frames") or 0) > 0:
                gl_entries.append(obj)
        except Exception:
            pass

gl_primary = max(gl_entries, key=lambda e: (int(e.get("draw_calls_total") or 0), int(e.get("frames") or 0))) if gl_entries else None
out = {"hardware_gl_stats": gl_primary}
if mem_samples:
    before = mem_samples[0]
    min_avail = min(s["mem_avail_mb"] for s in mem_samples)
    min_cma = min(s["cma_free_mb"] for s in mem_samples)
    out["meminfo_before"] = before
    out["meminfo_peak_used"] = {
        "min_mem_avail_mb": min_avail,
        "min_cma_free_mb": min_cma,
        "real_ram_drop_mb": round(before["mem_avail_mb"] - min_avail, 1),
        "real_cma_drop_mb": round(before["cma_free_mb"] - min_cma, 1),
        "samples": len(mem_samples),
    }
print(json.dumps(out, ensure_ascii=False, indent=2))
PY
  )
  if [[ -n "$TELEMETRY_OUT" ]]; then
    mkdir -p "$(dirname "$TELEMETRY_OUT")"
    printf '%s\n' "$summary_json" > "$TELEMETRY_OUT"
    echo "[hw-ssh-run] Saved hardware telemetry -> ${TELEMETRY_OUT}" >&2
  else
    echo "[hw-ssh-run] Hardware telemetry:" >&2
    printf '%s\n' "$summary_json" >&2
  fi
}

restore_frontend() {
  local rc=$?
  trap - EXIT INT TERM
  # Tear down only the tracked workload process group (never `pkill -f`!) and collect telemetry before cleanup.
  timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    if [ -f '${REMOTE_PIDFILE}' ]; then
      pgid=\$(cat '${REMOTE_PIDFILE}' 2>/dev/null || true)
      if [ -n \"\$pgid\" ] && [ \"\$pgid\" -gt 1 ] 2>/dev/null; then
        kill -TERM -- -\"\$pgid\" 2>/dev/null || true
        sleep 2
        kill -KILL -- -\"\$pgid\" 2>/dev/null || true
      fi
    fi
  " 2>/dev/null || true

  collect_hw_telemetry || true

  timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    rm -rf '${REMOTE_SCRIPT}' '${REMOTE_SCRIPT%.sh}.wrap.sh' '${REMOTE_PIDFILE}' '${REMOTE_GLSTATS_LIB}' '${REMOTE_GLSTATS_DIR}' '${REMOTE_MEM_LOG}'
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

GLSTATS_DEPLOYED=0
if (( ENABLE_GLSTATS == 1 )); then
  LOCAL_GL_64=$(find_or_build_glstats_so aarch64 2>/dev/null || true)
  LOCAL_GL_32=$(find_or_build_glstats_so armhf 2>/dev/null || true)
  if [[ -n "$LOCAL_GL_64" && -f "$LOCAL_GL_64" ]]; then
    timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "mkdir -p '${REMOTE_GLSTATS_LIB}/aarch64'"
    timeout 20 scp "${SCP_OPTS[@]}" "$LOCAL_GL_64" "${SSH_TARGET}:${REMOTE_GLSTATS_LIB}/aarch64/pm-glstats.so"
    GLSTATS_DEPLOYED=1
    echo "[hw-ssh-run] Deployed pm-glstats.aarch64.so -> ${SSH_TARGET}:${REMOTE_GLSTATS_LIB}/aarch64/pm-glstats.so" >&2
  fi
  if [[ -n "$LOCAL_GL_32" && -f "$LOCAL_GL_32" ]]; then
    timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "mkdir -p '${REMOTE_GLSTATS_LIB}/v8l' '${REMOTE_GLSTATS_LIB}/v7l' '${REMOTE_GLSTATS_LIB}/armv7l'"
    timeout 20 scp "${SCP_OPTS[@]}" "$LOCAL_GL_32" "${SSH_TARGET}:${REMOTE_GLSTATS_LIB}/v8l/pm-glstats.so"
    timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "chmod 755 '${REMOTE_GLSTATS_LIB}/v8l/pm-glstats.so' && ln -sf '${REMOTE_GLSTATS_LIB}/v8l/pm-glstats.so' '${REMOTE_GLSTATS_LIB}/v7l/pm-glstats.so' && ln -sf '${REMOTE_GLSTATS_LIB}/v8l/pm-glstats.so' '${REMOTE_GLSTATS_LIB}/armv7l/pm-glstats.so'"
    GLSTATS_DEPLOYED=1
    echo "[hw-ssh-run] Deployed pm-glstats.armhf.so -> ${SSH_TARGET}:${REMOTE_GLSTATS_LIB}/{v8l,v7l,armv7l}/pm-glstats.so" >&2
  fi
  if (( GLSTATS_DEPLOYED == 0 )); then
    echo "[hw-ssh-run] Warning: pm-glstats.{aarch64,armhf}.so unavailable locally; collecting /proc/meminfo only" >&2
  fi
fi

if [[ -n "$RESTORE_SVC" ]]; then
  echo "[hw-ssh-run] Pausing frontend ${RESTORE_SVC} on ${SSH_TARGET}..." >&2
  timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "systemctl stop '${RESTORE_SVC}' && sleep 1"
fi

echo "[hw-ssh-run] Executing workload (timeout=${RUN_TIMEOUT}s, glstats=${GLSTATS_DEPLOYED})..." >&2
REMOTE_WRAP="/tmp/${RUN_ID}.wrap.sh"
timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "cat > '${REMOTE_WRAP}'" <<EOF
#!/usr/bin/env bash
set -euo pipefail
sample_mem() {
  awk '/^MemTotal:/{t=\$2} /^MemAvailable:/{a=\$2} /^CmaTotal:/{ct=\$2} /^CmaFree:/{cf=\$2} END{printf "%d %d %d %d\n", t+0, a+0, ct+0, cf+0}' /proc/meminfo >> '${REMOTE_MEM_LOG}'
}
MEM_PID=""
cleanup_mem() {
  [[ -n "\$MEM_PID" ]] && kill "\$MEM_PID" 2>/dev/null || true
}
trap cleanup_mem EXIT
if [[ '${ENABLE_GLSTATS}' == '1' ]]; then
  rm -rf '${REMOTE_GLSTATS_DIR}' '${REMOTE_MEM_LOG}' && mkdir -p '${REMOTE_GLSTATS_DIR}'
  sample_mem
  (while true; do sleep 1; sample_mem; done) >/dev/null 2>&1 &
  MEM_PID=\$!
fi
if [[ '${GLSTATS_DEPLOYED}' == '1' && -d '${REMOTE_GLSTATS_LIB}' ]]; then
  chmod -R a+rX '${REMOTE_GLSTATS_LIB}' 2>/dev/null || true
  export PM_GLSTATS_DIR='${REMOTE_GLSTATS_DIR}'
  if [[ -n '${REMOTE_PORTS_DIR}' ]]; then
    export PM_GLSTATS_PORTS_DIR='${REMOTE_PORTS_DIR}'
  fi
  export LD_PRELOAD="${REMOTE_GLSTATS_LIB}/\\\$PLATFORM/pm-glstats.so\${LD_PRELOAD:+:\$LD_PRELOAD}"
fi
bash '${REMOTE_SCRIPT}'
EOF

timeout "$RUN_TIMEOUT" ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  set -euo pipefail
  chmod +x '${REMOTE_SCRIPT}' '${REMOTE_WRAP}'
  setsid bash '${REMOTE_WRAP}' &
  child_pid=\$!
  echo \"\$child_pid\" > '${REMOTE_PIDFILE}'
  wait \"\$child_pid\"
"
