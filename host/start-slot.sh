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

# Auto-source host-specific Hardware-Twin calibration overlay (~/.cache/portmaster-bench/<host-id>/<profile>.cal.env)
if [[ "${PM_SKIP_CAL_ENV:-0}" != "1" && -x "$BENCH_DIR/calibrate-slot.py" ]]; then
  CAL_FILE=$("$BENCH_DIR/calibrate-slot.py" --profile "$PROFILE" --print-cal-path 2>/dev/null || true)
  if [[ -n "$CAL_FILE" && -f "$CAL_FILE" ]]; then
    # shellcheck disable=SC1090
    source "$CAL_FILE"
  fi
fi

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
TB_MB="${QEMU_TB_SIZE_MB:-${PM_TCG_TB_MB:-512}}"
if [[ "$(uname -m)" == "aarch64" && -w /dev/kvm && "${PM_FORCE_TCG:-0}" != "1" ]]; then
  ACCEL_ARGS=(-accel kvm -cpu host)
else
  ACCEL_ARGS=(-accel "tcg,thread=multi,tb-size=${TB_MB}" -cpu "$QEMU_CPU")
fi

# Auto-enable 2 MiB HugePages (memfd) when requested by heavy profiles and enough free hugepages exist
MACHINE_ARGS=(-M virt -m "${QEMU_RAM_MB}M")
if [[ "${QEMU_USE_HUGEPAGES:-0}" == "1" ]]; then
  NEED_HP=$(( (QEMU_RAM_MB + 1) / 2 ))
  FREE_HP=$(awk '/^HugePages_Free:/ {print $2}' /proc/meminfo 2>/dev/null || echo 0)
  if (( FREE_HP >= NEED_HP )); then
    MACHINE_ARGS=(
      -M virt,memory-backend=ram0
      -m "${QEMU_RAM_MB}M"
      -object "memory-backend-memfd,id=ram0,size=${QEMU_RAM_MB}M,hugetlb=on,hugetlbsize=2M,prealloc=on"
    )
  fi
fi

# Optional VirGL Vulkan (Venus) pass-through for profiles targeting PanVK / Turnip / Godot 4 Vulkan
GPU_DEV="virtio-gpu-gl-pci,xres=${DISPLAY_WIDTH},yres=${DISPLAY_HEIGHT}"
if [[ "${QEMU_VIRGL_VENUS:-0}" == "1" ]]; then
  GPU_DEV="${GPU_DEV},hostmem=${QEMU_VIRGL_HOSTMEM:-2G},blob=true,venus=true"
fi

DTB_PATH="$BASEDIR/virt-device.dtb"
[[ ! -f "$DTB_PATH" && -f "$BASEDIR/virt-r36s.dtb" ]] && DTB_PATH="$BASEDIR/virt-r36s.dtb"

QEMU_ARGS=(
  -name "pm-${PROFILE}-slot-${SLOT}"
  "${MACHINE_ARGS[@]}"
  "${ACCEL_ARGS[@]}"
  -smp "$QEMU_SMP"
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
  -device "$GPU_DEV"
  -display "egl-headless,rendernode=${RENDER_NODE}"
  -vnc "unix:$WORKDIR/vnc.sock"
  -qmp "unix:$WORKDIR/qmp.sock,server=on,wait=off"
  -audiodev "wav,id=snd0,path=$WORKDIR/audio.wav,timer-period=4000"
  -device ich9-intel-hda -device hda-duplex,audiodev=snd0
  -netdev "user,id=net0,hostfwd=tcp:127.0.0.1:${SSH_PORT}-:22"
  -device virtio-net-pci,netdev=net0,romfile=
  -serial "file:$WORKDIR/console.log"
  -daemonize
  -pidfile "$WORKDIR/qemu.pid"
)

QEMU_BIN="${PM_QEMU_BIN:-}"
QEMU_DATADIR_ARGS=()
if [[ -z "$QEMU_BIN" && -x "$BENCH_DIR/bin/qemu-system-aarch64" ]]; then
  QEMU_BIN="$BENCH_DIR/bin/qemu-system-aarch64"
fi
if [[ -n "$QEMU_BIN" && "$QEMU_BIN" != "qemu-system-aarch64" && -d /usr/share/qemu ]]; then
  QEMU_DATADIR_ARGS=(-L /usr/share/qemu)
fi
QEMU_BIN="${QEMU_BIN:-qemu-system-aarch64}"

taskset -c "$CPUS" "$QEMU_BIN" "${QEMU_DATADIR_ARGS[@]}" "${QEMU_ARGS[@]}" </dev/null >/dev/null 2>"$WORKDIR/qemu.err"

# Apply asymmetric big.LITTLE OR uniform 1:1 non-SMT vCPU pinning & sub-frame 8ms rootless cgroup throttling
PIN_BIG_CORES="${BIGLITTLE_BIG_CORES:-}"
if [[ -z "${BIGLITTLE_LITTLE_COUNT:-}" && -z "$PIN_BIG_CORES" && "$MODE" == "accurate" ]]; then
  _off="${HOST_CORE_OFFSET:-0}"
  _cnt="${HOST_CORES_PER_SLOT:-2}"
  if (( _cnt >= QEMU_SMP )); then
    PIN_BIG_CORES=$(seq -s, "$_off" $((_off + _cnt - 1)))
  fi
fi

if [[ -x "$BENCH_DIR/pin-biglittle.sh" && -f "$WORKDIR/qemu.pid" ]] && \
   { [[ -n "${BIGLITTLE_LITTLE_COUNT:-}" ]] || \
     [[ -n "$PIN_BIG_CORES" ]] || \
     [[ -n "${UNIFORM_VCPU_CPU_MAX:-}" && "${UNIFORM_VCPU_CPU_MAX}" != "max" ]] || \
     [[ -n "${BIG_VCPU_CPU_MAX:-}" && "${BIG_VCPU_CPU_MAX}" != "max" ]]; }; then
  BIG_VCPU_CPU_MAX="${BIG_VCPU_CPU_MAX:-max}" \
  UNIFORM_VCPU_CPU_MAX="${UNIFORM_VCPU_CPU_MAX:-max}" \
  "$BENCH_DIR/pin-biglittle.sh" \
    "$WORKDIR/qmp.sock" \
    "$(cat "$WORKDIR/qemu.pid")" \
    "${BIGLITTLE_LITTLE_COUNT:-0}" \
    "${BIGLITTLE_LITTLE_CORES:-2,3}" \
    "${PIN_BIG_CORES}" \
    "${LITTLE_VCPU_CPU_MAX:-3840 8000}" \
    "pm-${PROFILE}-slot-${SLOT}" 2>>"$WORKDIR/qemu.err" || true
fi
