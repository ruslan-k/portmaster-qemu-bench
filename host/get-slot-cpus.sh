#!/usr/bin/env bash
# SMT-aware CPU core allocator for parallel QEMU slots (supports any host CPU topology)
set -euo pipefail

MODE="${1:-accurate}"
SLOT="${2:-1}"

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

if [[ "$MODE" == "accurate" ]]; then
  IDX1=$(( ((SLOT - 1) * 2) % NUM_CORES ))
  IDX2=$(( (IDX1 + 1) % NUM_CORES ))
  if (( IDX1 == IDX2 )); then
    echo "${CORES[$IDX1]}"
  else
    echo "${CORES[$IDX1]},${CORES[$IDX2]}"
  fi
else
  IDX=$(( (SLOT - 1) % NUM_CORES ))
  echo "${CORES[$IDX]}"
fi
