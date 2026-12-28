#!/usr/bin/env bash
# Build a reusable read-only exFAT CoW backing disk for large (1-15 GB) PortMaster ports
# Runs directly on the worker host NVMe (10x faster than tar|ssh, 0.1s QMP hot-plug per session!)
# Usage: make-port-disk.sh <profile> <disk_name> <port_stage_dir> [size_gb=16]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
PROFILE="${1:?profile required (e.g. rgvitapro-rocknix)}"
DISK_NAME="${2:?disk_name required (e.g. ninesols-rgvitapro)}"
SRC_DIR="${3:?path to unpacked port dir required}"
SIZE_GB="${4:-16}"

BASE_PORTS="$BENCH_DIR/base/${PROFILE}/ports-golden.qcow2"
[[ ! -f "$BASE_PORTS" && "$PROFILE" == "r36s-archr" ]] && BASE_PORTS="$BENCH_DIR/base/ports-golden.qcow2"
if [[ ! -f "$BASE_PORTS" ]]; then
  echo "Missing base ports disk: $BASE_PORTS" >&2
  exit 1
fi

OUT_DIR="$BENCH_DIR/port-disks"
OUT_QCOW2="$OUT_DIR/${DISK_NAME}.qcow2"
WORK="$BENCH_DIR/work/portdisk-${DISK_NAME}-$$"
mkdir -p "$OUT_DIR" "$WORK/mnt"

cleanup() {
  sudo umount "$WORK/mnt" 2>/dev/null || true
  [[ -n "${LOOP:-}" ]] && sudo losetup -d "$LOOP" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

QEMU_IMG=(qemu-img)
if ! command -v qemu-img >/dev/null 2>&1; then
  QEMU_IMG=(distrobox enter "${PM_DISTROBOX:-pm-lab}" -- qemu-img)
fi

echo "[make-port-disk] Converting base $BASE_PORTS -> raw ($SIZE_GB GB)..."
"${QEMU_IMG[@]}" convert -f qcow2 -O raw "$BASE_PORTS" "$WORK/ports.raw"
CUR_BYTES=$(stat -c %s "$WORK/ports.raw")
REQ_BYTES=$((SIZE_GB * 1024 * 1024 * 1024))
if (( REQ_BYTES > CUR_BYTES )); then
  truncate -s "${SIZE_GB}G" "$WORK/ports.raw"
  mkfs.exfat -L EASYROMS "$WORK/ports.raw" >/dev/null
fi

LOOP=$(sudo losetup -f --show "$WORK/ports.raw")
sudo mount -t exfat -o umask=000 "$LOOP" "$WORK/mnt"
mkdir -p "$WORK/mnt/ports"

echo "[make-port-disk] Auditing $SRC_DIR for exFAT case-folding collisions..."
python3 - "$SRC_DIR" <<'PY'
import os, sys
from pathlib import Path

root = Path(sys.argv[1])
seen: dict[str, str] = {}
collisions: list[tuple[str, str]] = []
for dirpath, dirnames, filenames in os.walk(root):
    rel_dir = os.path.relpath(dirpath, root)
    for name in list(dirnames) + list(filenames):
        rel = name if rel_dir == "." else f"{rel_dir}/{name}"
        key = rel.lower()
        if key in seen and seen[key] != rel:
            collisions.append((seen[key], rel))
        else:
            seen[key] = rel
if collisions:
    print("[make-port-disk] ERROR: exFAT case-folding collision(s) would silently overwrite files:", file=sys.stderr)
    for a, b in collisions[:20]:
        print(f"  - {a}  <-->  {b}", file=sys.stderr)
    sys.exit(2)
PY

echo "[make-port-disk] Copying $SRC_DIR -> exFAT /ports/..."
cp -r "$SRC_DIR/." "$WORK/mnt/ports/"
sync
df -h "$WORK/mnt"

sudo umount "$WORK/mnt"
sudo losetup -d "$LOOP"
LOOP=""

chmod 644 "$OUT_QCOW2" 2>/dev/null || true
echo "[make-port-disk] Converting to read-only CoW backing disk $OUT_QCOW2..."
"${QEMU_IMG[@]}" convert -f raw -O qcow2 -o cluster_size=65536 "$WORK/ports.raw" "$OUT_QCOW2"
chmod 444 "$OUT_QCOW2"
ls -lh "$OUT_QCOW2"
