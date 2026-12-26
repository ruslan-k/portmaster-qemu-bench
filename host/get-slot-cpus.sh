#!/usr/bin/env bash
# SMT-aware, profile-aware physical CPU core allocator for parallel QEMU slots
# Usage: get-slot-cpus.sh <mode:accurate|smoke> <slot> [cores_per_slot=2] [core_offset=0]
set -euo pipefail

MODE="${1:-accurate}"
SLOT="${2:-1}"
REQ_CORES="${3:-2}"
CORE_OFFSET="${4:-0}"

mapfile -t CORES < <(
  awk -F, '
    { key=$1; if (!(key in seen)) { seen[key]=1; print } }
  ' /sys/devices/system/cpu/cpu[0-9]*/topology/thread_siblings_list 2>/dev/null | sort -n
)

NUM_CORES="${#CORES[@]}"
if (( NUM_CORES == 0 )); then
  echo "0-$(($(nproc) - 1))"
  exit 0
fi

# In smoke mode cap per-slot allocation to 1 core unless explicitly larger
COUNT="$REQ_CORES"
[[ "$MODE" != "accurate" && "$COUNT" -gt 2 ]] && COUNT=2
(( COUNT < 1 )) && COUNT=1
(( COUNT > NUM_CORES )) && COUNT="$NUM_CORES"

# Compute profile pool slice [POOL_START .. NUM_CORES-1] if enough cores exist
POOL_START=0
POOL_LEN="$NUM_CORES"
if (( CORE_OFFSET > 0 && CORE_OFFSET < NUM_CORES )); then
  POOL_START="$CORE_OFFSET"
  POOL_LEN=$(( NUM_CORES - CORE_OFFSET ))
  (( COUNT > POOL_LEN )) && COUNT="$POOL_LEN"
fi

START_IN_POOL=$(( ((SLOT - 1) * COUNT) % POOL_LEN ))
OUT=()
for (( i=0; i<COUNT; i++ )); do
  IDX=$(( POOL_START + ((START_IN_POOL + i) % POOL_LEN) ))
  OUT+=("${CORES[$IDX]}")
done

IFS=',' ; echo "${OUT[*]}"
