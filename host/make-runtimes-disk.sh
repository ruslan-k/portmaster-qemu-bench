#!/usr/bin/env bash
# Build a compact read-only ext4 qcow2 disk caching PortMaster *.squashfs runtimes
# (mono, westonpack, godot/frt, gmtoolkit, dotnet, python3, java) shared read-only across all warm QEMU slots.
# Usage:
#   make-runtimes-disk.sh <src_dir_with_squashfs> [out_qcow2=$BENCH_DIR/port-disks/runtimes-cache.qcow2]
#   make-runtimes-disk.sh --list-runtimes
#   make-runtimes-disk.sh --fetch <popular|frt_3.5.2,mono,...> [downloads_dir] [out_qcow2]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
MANIFEST="${PM_RUNTIMES_MANIFEST:-$SCRIPT_DIR/runtimes-manifest.json}"
[[ ! -f "$MANIFEST" && -f "$BENCH_DIR/runtimes-manifest.json" ]] && MANIFEST="$BENCH_DIR/runtimes-manifest.json"

if [[ "${1:-}" == "--list-runtimes" ]]; then
  if [[ ! -f "$MANIFEST" ]]; then
    echo "Missing runtimes manifest: $MANIFEST" >&2
    exit 1
  fi
  jq -r '.runtimes | to_entries[] | "\(.key)\t\(.value.kind)\t\(.value.file_name)\t\(.value.size // 0) bytes"' "$MANIFEST"
  exit 0
fi

FETCH_KEYS=""
if [[ "${1:-}" == "--fetch" ]]; then
  FETCH_KEYS="${2:?runtime key(s) required (e.g. popular or frt_3.5.2,mono)}"
  SRC_DIR="${3:-$BENCH_DIR/downloads/runtimes}"
  OUT_QCOW2="${4:-$BENCH_DIR/port-disks/runtimes-cache.qcow2}"
  mkdir -p "$SRC_DIR"
else
  SRC_DIR="${1:?source directory containing *.squashfs runtimes required (or --list-runtimes / --fetch)}"
  OUT_QCOW2="${2:-$BENCH_DIR/port-disks/runtimes-cache.qcow2}"
fi

if [[ -n "$FETCH_KEYS" ]]; then
  if [[ ! -f "$MANIFEST" ]]; then
    echo "Missing runtimes manifest: $MANIFEST" >&2
    exit 1
  fi
  IFS=',' read -ra KEYS <<< "$FETCH_KEYS"
  for key in "${KEYS[@]}"; do
    key="${key// /}"
    [[ -n "$key" ]] || continue
    entry=$(jq -c --arg k "$key" '.runtimes[$k] // empty' "$MANIFEST")
    if [[ -z "$entry" ]]; then
      echo "Unknown runtime key '$key' in $MANIFEST (use --list-runtimes)" >&2
      exit 1
    fi
    kind=$(echo "$entry" | jq -r '.kind')
    fname=$(echo "$entry" | jq -r '.file_name')
    url=$(echo "$entry" | jq -r '.url')
    exp_md5=$(echo "$entry" | jq -r '.md5 // empty')
    md5_url=$(echo "$entry" | jq -r '.md5_url // empty')
    dest="$SRC_DIR/$fname"

    if [[ ! -f "$dest" ]]; then
      echo "[make-runtimes-disk] Downloading $fname..."
      curl -fL --retry 3 --connect-timeout 15 -o "${dest}.part" "$url"
      mv -f "${dest}.part" "$dest"
    else
      echo "[make-runtimes-disk] Reusing cached $dest"
    fi

    if [[ -z "$exp_md5" && -n "$md5_url" ]]; then
      exp_md5=$(curl -fsSL --connect-timeout 10 "$md5_url" 2>/dev/null | awk '{print $1}' | tr 'A-F' 'a-f' || true)
    fi
    if [[ -n "$exp_md5" ]]; then
      act_md5=$(md5sum "$dest" | awk '{print $1}')
      if [[ "$act_md5" != "$exp_md5" ]]; then
        echo "[make-runtimes-disk] ERROR: MD5 mismatch for $fname (expected $exp_md5, got $act_md5)" >&2
        rm -f "$dest"
        exit 1
      fi
      echo "[make-runtimes-disk] Verified MD5 OK: $fname ($act_md5)"
    fi

    if [[ "$kind" == "zip_bundle" ]]; then
      echo "[make-runtimes-disk] Extracting *.squashfs from $fname..."
      if command -v bsdtar >/dev/null 2>&1; then
        bsdtar -xf "$dest" -C "$SRC_DIR" --include='*.squashfs'
      else
        unzip -o -j "$dest" '*.squashfs' -d "$SRC_DIR" >/dev/null
      fi
    fi
  done
fi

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

OUT_TMP="${OUT_QCOW2}.new.$$"
echo "[make-runtimes-disk] Converting to read-only qcow2 (atomic swap): $OUT_QCOW2"
"${QEMU_IMG[@]}" convert -f raw -O qcow2 -o cluster_size=65536 "$WORK/runtimes.raw" "$OUT_TMP"
chmod 444 "$OUT_TMP"
mv -f "$OUT_TMP" "$OUT_QCOW2"
ls -lh "$OUT_QCOW2"
