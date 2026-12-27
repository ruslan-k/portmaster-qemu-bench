#!/usr/bin/env bash
# Asymmetric big.LITTLE vCPU thread pinner + rootless cgroup v2 threaded per-vCPU quota for QEMU MTTCG
# - Big-cluster vCPUs (e.g. Cortex-A72 vCPU 4..7): pinned 1:1 to exclusive physical host cores
#   (first SMT thread only, ZERO SMT sibling sharing, NO quota).
# - Little-cluster vCPUs (e.g. Cortex-A53 vCPU 0..3): pinned to shared lower physical cores AND
#   each little vCPU gets its own rootless threaded cgroup v2 (`little-<idx>/cpu.max`), so BOTH
#   single-thread (`taskset -c 0`) and 4-thread little workloads match real big/LITTLE ratios!
#
# Usage:
#   pin-biglittle.sh <qmp_sock> <qemu_pid> <little_count> <little_core_indices> <big_core_indices> [little_vcpu_cpu_max] [cg_name]
# Example (RK3576 on 8-core Zen 4):
#   pin-biglittle.sh /dev/shm/.../qmp.sock 12345 4 "2,3" "4,5,6,7" "48000 100000" "pm-rgvitapro-rocknix-slot-1"
set -euo pipefail

QMP_SOCK="${1:?qmp_sock required}"
QEMU_PID="${2:?qemu_pid required}"
LITTLE_COUNT="${3:-4}"
LITTLE_CORE_IDXS="${4:-2,3}"
BIG_CORE_IDXS="${5-}"
LITTLE_VCPU_CPU_MAX="${6:-960 2000}"
CG_NAME="${7:-pm-biglittle-${QEMU_PID}}"
BIG_VCPU_CPU_MAX="${BIG_VCPU_CPU_MAX:-max}"
UNIFORM_VCPU_CPU_MAX="${UNIFORM_VCPU_CPU_MAX:-max}"

# Wait briefly for QMP socket to come up after -daemonize
for _ in $(seq 1 40); do
  [[ -S "$QMP_SOCK" ]] && break
  sleep 0.1
done
[[ -S "$QMP_SOCK" ]] || { echo "[pin-biglittle] QMP socket missing: $QMP_SOCK" >&2; exit 0; }

# First and second (SMT sibling) hardware threads of each physical CPU core
mapfile -t FIRST_THREADS < <(
  for c in /sys/devices/system/cpu/cpu[0-9]*/topology/thread_siblings_list; do
    cut -d',' -f1 "$c" | cut -d'-' -f1
  done 2>/dev/null | sort -nu
)
mapfile -t SECOND_THREADS < <(
  for first in "${FIRST_THREADS[@]}"; do
    sib=$(cat "/sys/devices/system/cpu/cpu${first}/topology/thread_siblings_list" 2>/dev/null || echo "$first")
    second=$(echo "$sib" | awk -F'[,-]' '{print ($NF != $1) ? $NF : ""}')
    echo "${second}"
  done
)
NUM_PHYS="${#FIRST_THREADS[@]}"
(( NUM_PHYS > 0 )) || exit 0

map_core_list() {
  local csv="$1" out=() idx
  IFS=',' read -ra idxs <<< "$csv"
  for idx in "${idxs[@]}"; do
    (( idx >= 0 && idx < NUM_PHYS )) && out+=("${FIRST_THREADS[$idx]}")
  done
  if (( ${#out[@]} == 0 )); then
    echo "${FIRST_THREADS[0]}"
  else
    IFS=','; echo "${out[*]}"
  fi
}

LITTLE_CPUS="$(map_core_list "$LITTLE_CORE_IDXS")"
IFS=',' read -ra BIG_IDX_ARR <<< "$BIG_CORE_IDXS"

# Query QMP for vCPU thread-ids (retry briefly until all vCPUs are initialized)
CPUS_JSON=""
for _ in $(seq 1 20); do
  CPUS_JSON=$(python3 - "$QMP_SOCK" 2>/dev/null <<'PY' || true
import json, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(2.0)
s.connect(sys.argv[1])
f = s.makefile("rwb", buffering=0)
def rline():
    while True:
        ln = f.readline()
        if not ln:
            return {}
        m = json.loads(ln.decode("utf-8", errors="replace"))
        if "QMP" in m or "return" in m or "error" in m:
            return m
rline()
f.write(b'{"execute":"qmp_capabilities"}\n')
rline()
f.write(b'{"execute":"query-cpus-fast"}\n')
rep = rline()
print(json.dumps(rep))
PY
  )
  if echo "$CPUS_JSON" | jq -e '.return | length > 0' >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done

if ! echo "$CPUS_JSON" | jq -e '.return | length > 0' >/dev/null 2>&1; then
  echo "[pin-biglittle] query-cpus-fast failed; keeping process affinity" >&2
  exit 0
fi

# Pin each vCPU thread according to cluster and collect (vcpu, tid) pairs
LITTLE_PAIRS=()
BIG_PAIRS=()
VCPU_TIDS=" "
BIG_POS=0
while IFS=$'\t' read -r vcpu tid; do
  [[ -n "$tid" && "$tid" != "null" ]] || continue
  VCPU_TIDS+="${tid} "
  if (( LITTLE_COUNT > 0 && vcpu < LITTLE_COUNT )); then
    taskset -pc "$LITTLE_CPUS" "$tid" >/dev/null 2>&1 || true
    LITTLE_PAIRS+=("${vcpu}:${tid}")
  else
    if (( ${#BIG_IDX_ARR[@]} > 0 )) && [[ -n "${BIG_CORE_IDXS:-}" ]]; then
      b_idx="${BIG_IDX_ARR[$((BIG_POS % ${#BIG_IDX_ARR[@]}))]}"
      (( b_idx >= NUM_PHYS )) && b_idx=$((NUM_PHYS - 1))
      phys_cpu="${FIRST_THREADS[$b_idx]}"
      taskset -pc "$phys_cpu" "$tid" >/dev/null 2>&1 || true
      BIG_POS=$((BIG_POS + 1))
    fi
    BIG_PAIRS+=("${vcpu}:${tid}")
  fi
done < <(echo "$CPUS_JSON" | jq -r '.return[] | "\(.["cpu-index"])\t\(.["thread-id"])"')

# Move QEMU host helper threads (main-loop, virglrenderer gl0/gdrv0/cs0, audio, virtio I/O)
# onto OTHER free physical cores so SMT siblings of the 1:1 pinned vCPU cores stay 100% idle
# (exclusive decoder, ROB, FPU & L1/L2 cache per vCPU). Falls back to SMT siblings on 4-core hosts.
if (( ${#BIG_IDX_ARR[@]} > 0 )) && [[ -n "${BIG_CORE_IDXS:-}" ]]; then
  USED_PHYS=" "
  for b_idx in "${BIG_IDX_ARR[@]}"; do USED_PHYS+="${b_idx} "; done
  if (( LITTLE_COUNT > 0 )) && [[ -n "${LITTLE_CORE_IDXS:-}" ]]; then
    IFS=',' read -ra _L_ARR <<< "$LITTLE_CORE_IDXS"
    for l_idx in "${_L_ARR[@]}"; do USED_PHYS+="${l_idx} "; done
  fi
  HELPER_ARR=()
  for (( idx=0; idx<NUM_PHYS; idx++ )); do
    if [[ "$USED_PHYS" != *" ${idx} "* ]]; then
      HELPER_ARR+=("${FIRST_THREADS[$idx]}")
      [[ -n "${SECOND_THREADS[$idx]:-}" ]] && HELPER_ARR+=("${SECOND_THREADS[$idx]}")
    fi
  done
  if (( ${#HELPER_ARR[@]} == 0 )); then
    for b_idx in "${BIG_IDX_ARR[@]}"; do
      if (( b_idx >= 0 && b_idx < NUM_PHYS )) && [[ -n "${SECOND_THREADS[$b_idx]:-}" ]]; then
        HELPER_ARR+=("${SECOND_THREADS[$b_idx]}")
      fi
    done
  fi
  if (( ${#HELPER_ARR[@]} > 0 )); then
    HELPER_CPUS=$(IFS=','; echo "${HELPER_ARR[*]}")
    for tdir in "/proc/${QEMU_PID}/task"/*; do
      tid="${tdir##*/}"
      [[ "$tid" =~ ^[0-9]+$ ]] || continue
      [[ "$VCPU_TIDS" == *" ${tid} "* ]] && continue
      taskset -pc "$HELPER_CPUS" "$tid" >/dev/null 2>&1 || true
    done
  fi
fi

# Effective quota for big/uniform cluster (supports sub-frame 8000 us period or 'max' to unthrottle)
EFF_BIG_MAX="$BIG_VCPU_CPU_MAX"
if (( LITTLE_COUNT == 0 )) && [[ -n "$UNIFORM_VCPU_CPU_MAX" && "$UNIFORM_VCPU_CPU_MAX" != "max" ]]; then
  EFF_BIG_MAX="$UNIFORM_VCPU_CPU_MAX"
fi

# Apply per-vCPU rootless threaded cgroup v2 quotas (automatically bridging via distrobox-host-exec if inside container)
NEED_CG=0
(( ${#LITTLE_PAIRS[@]} > 0 )) && [[ -n "$LITTLE_VCPU_CPU_MAX" && "$LITTLE_VCPU_CPU_MAX" != "max" ]] && NEED_CG=1
(( ${#BIG_PAIRS[@]} > 0 )) && [[ -n "$EFF_BIG_MAX" && "$EFF_BIG_MAX" != "max" ]] && NEED_CG=1
# Always check host cgroup (including via distrobox-host-exec) so stale sub-cgroups from earlier calibrations reset to 'max'
USER_CG="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service"
CG_HELPER=(bash -c)
IN_CONTAINER=0
if [[ ! -w "$USER_CG" ]] && command -v distrobox-host-exec >/dev/null 2>&1; then
  CG_HELPER=(distrobox-host-exec bash -c)
  IN_CONTAINER=1
fi
if (( NEED_CG == 1 || IN_CONTAINER == 1 )) || [[ -d "$USER_CG/${CG_NAME}.slice" ]]; then
  L_STR="${LITTLE_PAIRS[*]:-}"
  B_STR="${BIG_PAIRS[*]:-}"
  "${CG_HELPER[@]}" '
    set -euo pipefail
    QPID="$1"; CG_NAME="$2"; L_MAX="$3"; L_PAIRS="$4"; B_MAX="$5"; B_PAIRS="$6"; NEED_CG="$7"
    USER_CG="/sys/fs/cgroup/user.slice/user-$(id -u).slice/user@$(id -u).service"
    [[ -d "$USER_CG" && -w "$USER_CG" ]] || exit 0
    CG_PARENT="$USER_CG/${CG_NAME}.slice"
    if [[ "$NEED_CG" != "1" ]]; then
      if [[ -d "$CG_PARENT" ]]; then
        for d in "$CG_PARENT"/little-* "$CG_PARENT"/big-*; do
          [[ -f "$d/cpu.max" ]] && echo "max" > "$d/cpu.max" 2>/dev/null || true
        done
      fi
      exit 0
    fi
    mkdir -p "$CG_PARENT"
    echo "$QPID" > "$CG_PARENT/cgroup.procs" 2>/dev/null || true
    echo "+cpu" > "$CG_PARENT/cgroup.subtree_control" 2>/dev/null || true
    for pair in $L_PAIRS; do
      vcpu="${pair%%:*}"; tid="${pair##*:}"
      child="$CG_PARENT/little-${vcpu}"
      mkdir -p "$child"
      echo threaded > "$child/cgroup.type" 2>/dev/null || true
      echo "$L_MAX" > "$child/cpu.max" 2>/dev/null || true
      echo "$tid" > "$child/cgroup.threads" 2>/dev/null || true
    done
    if [[ -n "$B_MAX" && "$B_MAX" != "max" ]] || ls -d "$CG_PARENT"/big-* >/dev/null 2>&1; then
      for pair in $B_PAIRS; do
        vcpu="${pair%%:*}"; tid="${pair##*:}"
        child="$CG_PARENT/big-${vcpu}"
        mkdir -p "$child"
        echo threaded > "$child/cgroup.type" 2>/dev/null || true
        echo "${B_MAX:-max}" > "$child/cpu.max" 2>/dev/null || true
        echo "$tid" > "$child/cgroup.threads" 2>/dev/null || true
      done
    fi
  ' _ "$QEMU_PID" "$CG_NAME" "${LITTLE_VCPU_CPU_MAX:-max}" "$L_STR" "${EFF_BIG_MAX:-max}" "$B_STR" "$NEED_CG" 2>/dev/null || true
fi
