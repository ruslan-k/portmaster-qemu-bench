#!/usr/bin/env bash
# Profile-aware QEMU + VirGL egl-headless slot launcher (auto-enables native ARM64 KVM when available)
# Usage: start-slot.sh <slot> [mode:accurate|smoke] [profile:rgvitapro-rocknix]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
SLOT="${1:-1}"
MODE="${2:-accurate}"
PROFILE="${3:-${PM_PROFILE:-r36s-archr}}"

PROFILE_FILE="$BENCH_DIR/profiles/${PROFILE}/profile.env"
if [[ ! -f "$PROFILE_FILE" ]]; then
  echo "Unknown profile: $PROFILE (missing $PROFILE_FILE)" >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$PROFILE_FILE"

BASEDIR="$BENCH_DIR/base/${PROFILE}"
if [[ ! -d "$BASEDIR" && "$PROFILE" == "r36s-archr" && -d "$BENCH_DIR/base" ]]; then
  BASEDIR="$BENCH_DIR/base"
fi

CPUS="$("$BENCH_DIR/get-slot-cpus.sh" "$MODE" "$SLOT" "${HOST_CORES_PER_SLOT:-2}" "${HOST_CORE_OFFSET:-0}")"
SSH_PORT=$((SSH_PORT_BASE + SLOT))
WORKDIR="/dev/shm/pm-${PROFILE}-slot-${SLOT}"
RENDER_NODE="${PM_RENDER_NODE:-/dev/dri/renderD128}"

if [[ -f "$WORKDIR/qemu.pid" ]]; then
  kill "$(cat "$WORKDIR/qemu.pid")" 2>/dev/null || true
fi
rm -rf "$WORKDIR"
mkdir -p "$WORKDIR/shaders"

# Instant CoW qcow2 overlays inside /dev/shm tmpfs
qemu-img create -q -f qcow2 -b "$BASEDIR/sys-golden.qcow2" -F qcow2 "$WORKDIR/sys.qcow2"
qemu-img create -q -f qcow2 -b "$BASEDIR/ports-golden.qcow2" -F qcow2 "$WORKDIR/ports.qcow2"

export MESA_SHADER_CAPTURE_PATH="$WORKDIR/shaders"

# Auto-enable native ARM64 KVM (1:1 60 FPS!) when running on an aarch64 Linux host with /dev/kvm
if [[ "$(uname -m)" == "aarch64" && -w /dev/kvm && "${PM_FORCE_TCG:-0}" != "1" ]]; then
  ACCEL_ARGS=(-accel kvm -cpu host)
else
  ACCEL_ARGS=(-accel "tcg,thread=multi,tb-size=${PM_TCG_TB_MB:-512}" -cpu "$QEMU_CPU")
fi

DTB_PATH="$BASEDIR/virt-device.dtb"
[[ ! -f "$DTB_PATH" && -f "$BASEDIR/virt-r36s.dtb" ]] && DTB_PATH="$BASEDIR/virt-r36s.dtb"

QEMU_ARGS=(
  -name "pm-${PROFILE}-slot-${SLOT}"
  -M virt
  "${ACCEL_ARGS[@]}"
  -smp "$QEMU_SMP"
  -m "${QEMU_RAM_MB}M"
  -dtb "$DTB_PATH"
  -kernel "$BASEDIR/Image"
  -initrd "$BASEDIR/initramfs.img"
  -append "$KERNEL_APPEND"
  -object "throttle-group,id=sdcard_io,x-bps-read=${SD_BPS_READ},x-bps-write=${SD_BPS_WRITE},x-iops-total=${SD_IOPS}"
  -drive "file=$WORKDIR/sys.qcow2,format=qcow2,if=none,id=sysdisk,cache=unsafe"
  -device virtio-blk-pci,drive=sysdisk
  -drive "file=$WORKDIR/ports.qcow2,format=qcow2,if=none,id=romsdisk,cache=unsafe,throttling.group=sdcard_io"
  -device virtio-blk-pci,drive=romsdisk
  -device virtio-scsi-pci,id=scsi0
  -device virtio-serial-pci,id=vser0
  -chardev "socket,id=vpad0,path=$WORKDIR/vpad.sock,server=on,wait=off"
  -device virtserialport,bus=vser0.0,chardev=vpad0,name=org.portmaster.vpad
  -device "virtio-gpu-gl-pci,xres=${DISPLAY_WIDTH},yres=${DISPLAY_HEIGHT}"
  -display "egl-headless,rendernode=${RENDER_NODE}"
  -vnc "unix:$WORKDIR/vnc.sock"
  -qmp "unix:$WORKDIR/qmp.sock,server=on,wait=off"
  -audiodev "wav,id=snd0,path=$WORKDIR/audio.wav"
  -device ich9-intel-hda -device hda-duplex,audiodev=snd0
  -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:${SSH_PORT}-:22"
  -device virtio-net-pci,netdev=net0
  -serial "file:$WORKDIR/console.log"
  -daemonize
  -pidfile "$WORKDIR/qemu.pid"
)

taskset -c "$CPUS" qemu-system-aarch64 "${QEMU_ARGS[@]}" </dev/null >/dev/null 2>"$WORKDIR/qemu.err"
