#!/usr/bin/env bash
# Capture a physical handheld hardware passport (fingerprint.json) over SSH.
# Compiles/caches static ARM64 guest/pm-probe.c, uploads it to the device, pauses the CFW
# frontend briefly (~15-20s) for clean idle MemAvailable & CPU cluster readings, downloads
# fingerprint.json, and guarantees + verifies frontend restoration on exit.
#
# Usage:
#   ./host/capture-fingerprint.sh --ssh root@192.168.1.50 --out profiles/<device>/fingerprint.json \
#     [--port 22] [--ports-dir /storage/roms/ports] [--stop-svc essway] [--duration-ms 800]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PROBE_SRC="$REPO_ROOT/guest/pm-probe.c"
[[ ! -f "$PROBE_SRC" && -f "$SCRIPT_DIR/pm-probe.c" ]] && PROBE_SRC="$SCRIPT_DIR/pm-probe.c"

SSH_TARGET=""
SSH_PORT="22"
OUT_JSON=""
PORTS_DIR=""
STOP_SVC=""
DURATION_MS="800"
PROBE_BIN=""

while (( $# > 0 )); do
  case "$1" in
    --ssh) SSH_TARGET="${2:?}"; shift 2 ;;
    --port) SSH_PORT="${2:?}"; shift 2 ;;
    --out) OUT_JSON="${2:?}"; shift 2 ;;
    --ports-dir) PORTS_DIR="${2:?}"; shift 2 ;;
    --stop-svc) STOP_SVC="${2:?}"; shift 2 ;;
    --duration-ms) DURATION_MS="${2:?}"; shift 2 ;;
    --probe-bin) PROBE_BIN="${2:?}"; shift 2 ;;
    -h|--help)
      echo "Usage: $0 --ssh user@host --out profiles/<dev>/fingerprint.json [--port 22] [--ports-dir /storage/roms/ports] [--stop-svc svc] [--duration-ms 800] [--probe-bin path]"
      exit 0
      ;;
    *) echo "Unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -z "$SSH_TARGET" || -z "$OUT_JSON" ]]; then
  echo "Error: --ssh and --out are required" >&2
  exit 1
fi

CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench"
mkdir -p "$CACHE_DIR" "$(dirname "$OUT_JSON")"

if [[ -z "$PROBE_BIN" ]]; then
  PROBE_BIN="$CACHE_DIR/pm-probe.aarch64"
  if [[ ! -x "$PROBE_BIN" || "$PROBE_SRC" -nt "$PROBE_BIN" ]]; then
    if command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
      echo "[capture-fingerprint] Compiling static ARM64 pm-probe (aarch64-linux-gnu-gcc)..." >&2
      aarch64-linux-gnu-gcc -static -O2 -Wall -Wextra -Werror "$PROBE_SRC" -o "$PROBE_BIN" -lm
    elif command -v zig >/dev/null 2>&1; then
      echo "[capture-fingerprint] Compiling static ARM64 pm-probe (zig cc musl)..." >&2
      zig cc -target aarch64-linux-musl -static -O2 -Wall -Wextra "$PROBE_SRC" -o "$PROBE_BIN" -lm
    else
      echo "Error: neither aarch64-linux-gnu-gcc nor zig found. Install one or pass --probe-bin <path>." >&2
      exit 1
    fi
  fi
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

# Detect which frontend service is active BEFORE pausing anything so host-side cleanup
# can unconditionally verify and restore it even if the probe SSH session drops or is killed.
RESTORE_SVC=""
IS_SPRUCE=0
DETECT_LIST="${STOP_SVC:-essway emustation archr-launcher-session emulationstation}"
DETECT_OUT="$(timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
  if command -v systemctl >/dev/null 2>&1; then
    for svc in ${DETECT_LIST}; do
      if systemctl is-active --quiet \"\$svc\" 2>/dev/null; then
        printf 'systemd:%s' \"\$svc\"
        exit 0
      fi
    done
  fi
  if [ -f /mnt/SDCARD/spruce/scripts/principal.sh ] && ps w 2>/dev/null | grep -q '[M]ainUI'; then
    printf 'spruce:MainUI'
  fi
" 2>/dev/null || true)"
case "$DETECT_OUT" in
  systemd:*) RESTORE_SVC="${DETECT_OUT#systemd:}" ;;
  spruce:*)  IS_SPRUCE=1 ;;
esac

restore_frontend() {
  local rc=$?
  trap - EXIT INT TERM
  timeout 15 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" '
    if [ -f /tmp/pm_gov_backup ]; then
      while IFS="|" read -r gp gv; do
        [ -w "$gp" ] && [ -n "$gv" ] && echo "$gv" > "$gp" 2>/dev/null || true
      done < /tmp/pm_gov_backup
      rm -f /tmp/pm_gov_backup
    fi
    rm -f /tmp/pm-probe /tmp/fingerprint.json /tmp/pm_probe_done
  ' 2>/dev/null || true
  if [[ -n "$RESTORE_SVC" ]]; then
    local ok=0
    for _attempt in 1 2 3; do
      if timeout 20 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
        systemctl is-active --quiet '${RESTORE_SVC}' 2>/dev/null || systemctl start '${RESTORE_SVC}'
        sleep 1
        systemctl is-active --quiet '${RESTORE_SVC}'
      " 2>/dev/null; then
        ok=1
        break
      fi
      sleep 2
    done
    if [[ "$ok" -eq 1 ]]; then
      echo "[capture-fingerprint] Verified frontend active: ${RESTORE_SVC}" >&2
    else
      echo "[capture-fingerprint] ERROR: failed to verify ${RESTORE_SVC} active on ${SSH_TARGET}! Run: ssh ${SSH_TARGET} systemctl start ${RESTORE_SVC}" >&2
      [[ "$rc" -eq 0 ]] && rc=1
    fi
  elif [[ "$IS_SPRUCE" -eq 1 ]]; then
    local ok=0
    for _attempt in 1 2 3 4 5; do
      if timeout 10 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "ps w 2>/dev/null | grep -q '[M]ainUI'" 2>/dev/null; then
        ok=1
        break
      fi
      sleep 2
    done
    if [[ "$ok" -eq 1 ]]; then
      echo "[capture-fingerprint] Verified spruceOS MainUI active" >&2
    else
      echo "[capture-fingerprint] WARNING: spruceOS MainUI did not reappear within 10s on ${SSH_TARGET}" >&2
      [[ "$rc" -eq 0 ]] && rc=1
    fi
  fi
  exit "$rc"
}
trap restore_frontend EXIT INT TERM

echo "[capture-fingerprint] Uploading $PROBE_BIN -> ${SSH_TARGET}:/tmp/pm-probe..." >&2
timeout 30 scp "${SCP_OPTS[@]}" "$PROBE_BIN" "${SSH_TARGET}:/tmp/pm-probe"

REMOTE_ARGS=(--out /tmp/fingerprint.json --duration-ms "$DURATION_MS")
[[ -n "$PORTS_DIR" ]] && REMOTE_ARGS+=(--ports-dir "$PORTS_DIR")

if [[ "$IS_SPRUCE" -eq 1 ]]; then
  echo "[capture-fingerprint] Running pm-probe via spruceOS principal.sh on ${SSH_TARGET} (~15-20s)..." >&2
  timeout 90 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    set -eu
    chmod +x /tmp/pm-probe
    rm -f /tmp/fingerprint.json /tmp/pm_probe_done
    [ -f /mnt/SDCARD/spruce/flags/lastgame.lock ] && cp /mnt/SDCARD/spruce/flags/lastgame.lock /tmp/lastgame.lock.bak || true
    cat > /tmp/cmd_to_run.sh <<'CMDEOF'
#!/bin/sh
sleep 1
rm -f /tmp/pm_gov_backup
for gp in /sys/devices/system/cpu/cpufreq/policy*/scaling_governor /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
  if [ -w \"\$gp\" ]; then
    cur=\"\$(cat \"\$gp\" 2>/dev/null || true)\"
    [ -n \"\$cur\" ] && printf '%s|%s\n' \"\$gp\" \"\$cur\" >> /tmp/pm_gov_backup
    echo performance > \"\$gp\" 2>/dev/null || true
  fi
done
/tmp/pm-probe ${REMOTE_ARGS[*]}
rc=\$?
if [ -f /tmp/pm_gov_backup ]; then
  while IFS='|' read -r gp gv; do
    [ -w \"\$gp\" ] && [ -n \"\$gv\" ] && echo \"\$gv\" > \"\$gp\" 2>/dev/null || true
  done < /tmp/pm_gov_backup
  rm -f /tmp/pm_gov_backup
fi
if [ -f /tmp/lastgame.lock.bak ]; then
  mv -f /tmp/lastgame.lock.bak /mnt/SDCARD/spruce/flags/lastgame.lock
else
  rm -f /mnt/SDCARD/spruce/flags/lastgame.lock
fi
echo \"\$rc\" > /tmp/pm_probe_done
CMDEOF
    chmod +x /tmp/cmd_to_run.sh
    MAIN_PID=\"\$(pidof MainUI 2>/dev/null || ps w | awk '/MainUI.*mainui\.py/ && !/awk/{print \$1; exit}')\"
    [ -n \"\$MAIN_PID\" ] && kill -TERM \"\$MAIN_PID\" || /tmp/cmd_to_run.sh
    for _ in \$(seq 1 60); do
      [ -f /tmp/pm_probe_done ] && break
      sleep 1
    done
    test \"\$(cat /tmp/pm_probe_done 2>/dev/null || echo 1)\" = \"0\"
  "
else
  echo "[capture-fingerprint] Running pm-probe on ${SSH_TARGET} (frontend=${RESTORE_SVC:-none}, ~15-20s)..." >&2
  timeout 90 ssh "${SSH_OPTS[@]}" "$SSH_TARGET" "
    set -euo pipefail
    chmod +x /tmp/pm-probe
    STOPPED_SVC=''
    cleanup_remote() {
      if [ -f /tmp/pm_gov_backup ]; then
        while IFS='|' read -r gp gv; do
          [ -w \"\$gp\" ] && [ -n \"\$gv\" ] && echo \"\$gv\" > \"\$gp\" 2>/dev/null || true
        done < /tmp/pm_gov_backup
        rm -f /tmp/pm_gov_backup
      fi
      rm -f /tmp/pm-probe
      if [ -n \"\$STOPPED_SVC\" ]; then
        systemctl start \"\$STOPPED_SVC\" 2>/dev/null || true
      fi
    }
    trap cleanup_remote EXIT INT TERM HUP
    if [ -n '${RESTORE_SVC}' ]; then
      if systemctl is-active --quiet '${RESTORE_SVC}' 2>/dev/null; then
        systemctl stop '${RESTORE_SVC}'
        STOPPED_SVC='${RESTORE_SVC}'
        sleep 1
      fi
    fi
    rm -f /tmp/pm_gov_backup
    for gp in /sys/devices/system/cpu/cpufreq/policy*/scaling_governor /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
      if [ -w \"\$gp\" ]; then
        cur=\"\$(cat \"\$gp\" 2>/dev/null || true)\"
        [ -n \"\$cur\" ] && printf '%s|%s\n' \"\$gp\" \"\$cur\" >> /tmp/pm_gov_backup
        echo performance > \"\$gp\" 2>/dev/null || true
      fi
    done
    /tmp/pm-probe ${REMOTE_ARGS[*]}
  "
fi

timeout 20 scp "${SCP_OPTS[@]}" "${SSH_TARGET}:/tmp/fingerprint.json" "$OUT_JSON"

python3 - "$OUT_JSON" <<'PY'
import json, sys
p = sys.argv[1]
d = json.load(open(p, encoding="utf-8"))
for k in ("schema_version", "abi", "cpu_clusters", "memory", "storage_ports"):
    assert k in d, f"Missing key in fingerprint: {k}"
print(f"[capture-fingerprint] OK: {p}")
mem = d["memory"]
cma_str = f" | CMA: {mem['cma_free_mb']}/{mem['cma_total_mb']} MiB" if "cma_total_mb" in mem else ""
print(f"  Model: {d.get('device_tree_model')} | GLIBC: {d['abi'].get('max_glibc')} | RAM avail: {mem.get('mem_avail_idle_mb')} MiB | ZRAM: {mem.get('zram_mb', 0)} MiB{cma_str}")
for c in d["cpu_clusters"]:
    v2 = ""
    if "game_score" in c:
        v2 = f" ptr={c.get('ptr_chase_mops')} ind={c.get('indirect_mops')} fp={c.get('fp_phys_mops')} game={c.get('game_score')}"
    if "smc_kops" in c:
        v2 += f" smc={c.get('smc_kops')}k"
    gov = f" gov={c.get('scaling_governor')}@{c.get('scaling_cur_freq_mhz')}MHz" if c.get("scaling_cur_freq_mhz") else ""
    print(f"  Cluster {c['index']} (cpus={c['cpus']}, cap={c['capacity']}{gov}): int={c['int_mops']} neon={c['neon_mops']} mem={c['mem_mbps']} -> score={c['composite_score']}{v2}")
sp = d["storage_ports"]
print(f"  Storage ({sp['dir']}): read={sp['seq_read_bps']/1e6:.1f} MB/s, write={sp['seq_write_bps']/1e6:.1f} MB/s, 4K={sp['rand_4k_iops']:.0f} IOPS")
PY
