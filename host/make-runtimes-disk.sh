#!/usr/bin/env bash
# Build a compact read-only ext4 qcow2 disk caching PortMaster *.squashfs runtimes
# (mono, godot, westonpack, python3, etc.) shared read-only across all warm QEMU slots.
# Usage: make-runtimes-disk.sh <src_dir_with_squashfs> [out_qcow2=$BENCH_DIR/port-disks/runtimes-cache.qcow2]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
SRC_DIR="${1:?source directory containing *.squashfs runtimes required}"
OUT_QCOW2="${2:-$BENCH_DIR/port-disks/runtimes-cache.qcow2}"

if [[ ! -d "$SRC_DIR" ]]; then
  echo "Source directory not found: $SRC_DIR" >&2
  exit 1
fi

mapfile -t SQ_FILES < <(find "$SRC_DIR" -maxdepth 2 -type f -name '*.squashfs' | sort)
if (( ${#SQ_FILES[@]} == 0 )); then
  echo "No *.squashfs files found under: $SRC_DIR" >&2
  exit 1
fi

OUT_DIR="$(dirname "$OUT_QCOW2")"
WORK="$BENCH_DIR/work/runtimes-disk-$$"
mkdir -p "$OUT_DIR" "$WORK/stage" "$WORK/mnt"

cleanup() {
  sudo umount "$WORK/mnt" 2>/dev/null || true
  [[ -n "${LOOP:-}" ]] && sudo losetup -d "$LOOP" 2>/dev/null || true
  rm -rf "$WORK"
}
trap cleanup EXIT

total_bytes=0
for f in "${SQ_FILES[@]}"; do
  bn="$(basename "$f")"
  sz=$(stat -c %s "$f")
  total_bytes=$((total_bytes + sz))
  ln "$f" "$WORK/stage/$bn" 2>/dev/null || cp -L "$f" "$WORK/stage/$bn"
done

# Compute raw image size: content + 15% + 64 MiB ext4 overhead (minimum 128 MiB)
img_mb=$(( (total_bytes / 1048576) + (total_bytes / 7340032) + 64 ))
(( img_mb < 128 )) && img_mb=128

QEMU_IMG=(qemu-img)
if ! command -v qemu-img >/dev/null 2>&1; then
  QEMU_IMG=(distrobox enter "${PM_DISTROBOX:-pm-lab}" -- qemu-img)
fi

echo "[make-runtimes-disk] Packing ${#SQ_FILES[@]} runtime(s) (${total_bytes} bytes) into ${img_mb} MiB ext4..."
truncate -s "${img_mb}M" "$WORK/runtimes.raw"

if mkfs.ext4 -q -F -L PM_RUNTIMES -m 0 -d "$WORK/stage" "$WORK/runtimes.raw" 2>/dev/null; then
  echo "[make-runtimes-disk] Populated ext4 rootlessly via mkfs.ext4 -d"
else
  mkfs.ext4 -q -F -L PM_RUNTIMES -m 0 "$WORK/runtimes.raw"
  LOOP=$(sudo losetup -f --show "$WORK/runtimes.raw")
  sudo mount -t ext4 "$LOOP" "$WORK/mnt"
  sudo cp -a "$WORK/stage/." "$WORK/mnt/"
  sync
  sudo umount "$WORK/mnt"
  sudo losetup -d "$LOOP"
  LOOP=""
fi

chmod 644 "$OUT_QCOW2" 2>/dev/null || true
echo "[make-runtimes-disk] Converting to read-only qcow2: $OUT_QCOW2"
"${QEMU_IMG[@]}" convert -f raw -O qcow2 -o cluster_size=65536 "$WORK/runtimes.raw" "$OUT_QCOW2"
chmod 444 "$OUT_QCOW2"
ls -lh "$OUT_QCOW2"
