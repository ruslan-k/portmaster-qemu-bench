#!/usr/bin/env bash
# Reproducible golden image builder for Anbernic H700 (sun50iw9) running muOS
# Builds a 1:1 KMSDRM + pure-ALSA ARM64 guest image (Mesa VirGL, 640x480, ZERO ZRAM & ZERO swapfile
# to reproduce real muOS hard-OOM behavior, /mnt/sdcard/ROMS/Ports + /mnt/mmc/ROMS/Ports symlink,
# PortMaster control.txt + mod_muOS.txt, and measured muOS-Input-Source 0x0001:0x0001 uinput).
#
# Usage:
#   ./profiles/h700-muos/build-image.sh <ArchLinuxARM-aarch64-latest.tar.gz> [muos-portmaster-dir]
set -euo pipefail

ALARM_TGZ="${1:?Path to ArchLinuxARM-aarch64-latest.tar.gz required}"
MUOS_PM_DIR="${2:-}"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASEDIR="$BENCH_DIR/base/h700-muos"
WORKDIR="$BENCH_DIR/work/build-h700-muos"

# shellcheck disable=SC1091
source "$SCRIPT_DIR/profile.env"

mkdir -p "$BASEDIR" "$WORKDIR/alarm"

echo "[1/6] Extracting universal ARM64 kernel, initramfs, and modules from Arch Linux ARM..."
bsdtar -C "$WORKDIR/alarm" -xzf "$ALARM_TGZ" boot/Image boot/initramfs-linux.img usr/lib/modules
cp "$WORKDIR/alarm/boot/Image" "$BASEDIR/Image"
cp "$WORKDIR/alarm/boot/initramfs-linux.img" "$BASEDIR/initramfs.img"
chmod 644 "$BASEDIR/Image" "$BASEDIR/initramfs.img"

echo "[2/6] Generating patched QEMU virt Device Tree ($DTB_MODEL, 4x Cortex-A53)..."
qemu-system-aarch64 -M virt,dumpdtb="$WORKDIR/virt.dtb" -cpu "$QEMU_CPU" -smp "$QEMU_SMP" -m "${QEMU_RAM_MB}M" -nographic >/dev/null 2>&1 || true
dtc -I dtb -O dts "$WORKDIR/virt.dtb" -o "$WORKDIR/virt.dts"
python3 - "$WORKDIR/virt.dts" "$DTB_MODEL" <<'PY'
import sys
from pathlib import Path
dts_path, model = Path(sys.argv[1]), sys.argv[2]
dts = dts_path.read_text()
dts = dts.replace('model = "linux,dummy-virt";', f'model = "{model}";')
dts_path.write_text(dts)
PY
dtc -I dts -O dtb "$WORKDIR/virt.dts" -o "$BASEDIR/virt-device.dtb"

echo "[3/6] Creating 16G sparse exFAT SDCARD disk..."
rm -f "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
truncate -s 16G "$WORKDIR/ports.raw"
mkfs.exfat -L MUOS_ROMS "$WORKDIR/ports.raw" >/dev/null
qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
rm -f "$WORKDIR/ports.raw"

echo "[4/6] Building ARM64 KMSDRM + Mesa VirGL + ALSA userspace rootfs via podman (ubuntu:24.04)..."
CONTAINER_CMD=()
if command -v podman >/dev/null 2>&1; then
  CONTAINER_CMD=(podman)
elif command -v host-spawn >/dev/null 2>&1 && host-spawn podman --version >/dev/null 2>&1; then
  CONTAINER_CMD=(host-spawn podman)
elif command -v docker >/dev/null 2>&1; then
  CONTAINER_CMD=(docker)
else
  echo "Error: podman or docker is required to assemble the ARM64 rootfs." >&2
  exit 1
fi

cat > "$WORKDIR/Containerfile" <<'EOF'
FROM --platform=linux/arm64 docker.io/library/ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
      systemd systemd-sysv dbus udev kmod initramfs-tools \
      openssh-server sudo bash coreutils procps psmisc iproute2 iputils-ping \
      exfatprogs util-linux mount ca-certificates curl jq unzip tar gzip xz-utils \
      alsa-utils libasound2t64 libasound2-plugins \
      libdrm2 libgbm1 libegl1 libegl-mesa0 libgles2 libgl1-mesa-dri libglvnd0 \
      libsdl2-2.0-0 libsdl2-image-2.0-0 libsdl2-mixer-2.0-0 libsdl2-ttf-2.0-0 \
      libatomic1 libstdc++6 libgcc-s1 zlib1g libfreetype6 libharfbuzz0b \
      libpng16-16t64 libjpeg-turbo8 libopenal1 libvorbisfile3 libogg0 libevdev2 \
      python3 strace gdb \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd
EOF

"${CONTAINER_CMD[@]}" build --platform linux/arm64 -t pm-h700-muos-rootfs:latest -f "$WORKDIR/Containerfile" "$WORKDIR"
CID="$("${CONTAINER_CMD[@]}" create --platform linux/arm64 pm-h700-muos-rootfs:latest /bin/true)"
"${CONTAINER_CMD[@]}" export "$CID" -o "$WORKDIR/rootfs.tar"
"${CONTAINER_CMD[@]}" rm -f "$CID" >/dev/null

echo "[5/6] Assembling 5G ext4 sysdisk rootlessly (p2=rootfs, p3=/mnt/mmc data, ZERO ZRAM/swap)..."
DST_IMG="$WORKDIR/h700-muos-work.img"
if [[ "${CONTAINER_CMD[0]}" == "host-spawn" ]]; then
  host-spawn podman unshare rm -rf "$WORKDIR/dst_p2" "$WORKDIR/dst_p3"
elif [[ "${CONTAINER_CMD[0]}" == "podman" ]]; then
  podman unshare rm -rf "$WORKDIR/dst_p2" "$WORKDIR/dst_p3"
else
  sudo rm -rf "$WORKDIR/dst_p2" "$WORKDIR/dst_p3"
fi
rm -rf "$DST_IMG" "$WORKDIR/p2.ext4" "$WORKDIR/p3.ext4"
mkdir -p "$WORKDIR/dst_p2" "$WORKDIR/dst_p3"

PUBKEY_PATH="$HOME/.ssh/id_ed25519.pub"
VPAD_BIN="$BENCH_DIR/pm-vpad.aarch64"
[[ ! -f "$VPAD_BIN" && -f "$BENCH_DIR/r36s-vpad.aarch64" ]] && VPAD_BIN="$BENCH_DIR/r36s-vpad.aarch64"

cat > "$WORKDIR/assemble-env.sh" <<ENVEOF
WORKDIR=$(printf '%q' "$WORKDIR")
MUOS_PM_DIR=$(printf '%q' "$MUOS_PM_DIR")
PUBKEY_PATH=$(printf '%q' "$PUBKEY_PATH")
VPAD_BIN=$(printf '%q' "$VPAD_BIN")
PROFILE_ID=$(printf '%q' "$PROFILE_ID")
VPAD_NAME=$(printf '%q' "$VPAD_NAME")
VPAD_VENDOR=$(printf '%q' "$VPAD_VENDOR")
VPAD_PRODUCT=$(printf '%q' "$VPAD_PRODUCT")
VPAD_VERSION=$(printf '%q' "${VPAD_VERSION:-0x0100}")
VPAD_BUS=$(printf '%q' "${VPAD_BUS:-host}")
VPAD_LAYOUT=$(printf '%q' "${VPAD_LAYOUT:-nintendo}")
VPAD_STICKS=$(printf '%q' "${VPAD_STICKS:-2}")
DISPLAY_WIDTH=$(printf '%q' "$DISPLAY_WIDTH")
DISPLAY_HEIGHT=$(printf '%q' "$DISPLAY_HEIGHT")
ENVEOF

cat > "$WORKDIR/assemble-rootless.sh" <<'ASSEMBLE_EOF'
#!/usr/bin/env bash
set -euo pipefail
# shellcheck disable=SC1091
source "$(dirname "$0")/assemble-env.sh"
tar -xf "$WORKDIR/rootfs.tar" -C "$WORKDIR/dst_p2"

# Inject universal ALARM kernel modules
rm -rf "$WORKDIR/dst_p2/usr/lib/modules" "$WORKDIR/dst_p2/lib/modules"
mkdir -p "$WORKDIR/dst_p2/usr/lib/modules"
cp -a "$WORKDIR/alarm/usr/lib/modules/"* "$WORKDIR/dst_p2/usr/lib/modules/"
[[ ! -e "$WORKDIR/dst_p2/lib/modules" ]] && ln -s ../usr/lib/modules "$WORKDIR/dst_p2/lib/modules"

# Symlink /usr/lib/{dri,gbm} -> aarch64-linux-gnu/{dri,gbm} so LIBGL_DRIVERS_PATH=/usr/lib/dri works uniformly
ln -sfn aarch64-linux-gnu/dri "$WORKDIR/dst_p2/usr/lib/dri"
ln -sfn aarch64-linux-gnu/gbm "$WORKDIR/dst_p2/usr/lib/gbm"

# Unversioned EGL/GLESv2/DRM/GBM symlinks required by PortMaster weston_pkg_0.2.squashfs (crusty_gbm/findlib)
for _pair in "libdrm.so:libdrm.so.2" "libgbm.so:libgbm.so.1" "libEGL.so:libEGL.so.1" "libGLESv2.so:libGLESv2.so.2"; do
  _u="${_pair%%:*}"; _v="${_pair##*:}"
  if [[ -e "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/${_v}" && ! -e "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/${_u}" ]]; then
    ln -sf "$_v" "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/${_u}"
  fi
done

# Hide desktop libGL.so.1 so ports missing gl4es fail accurately (real Mali-G31 is GLES-only)
for glp in "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/libGL.so.1" "$WORKDIR/dst_p2/usr/lib/libGL.so.1"; do
  if [[ -e "$glp" && ! -e "${glp}.host_bak" ]]; then
    mv "$glp" "${glp}.host_bak"
  fi
done
rm -f "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/libGL.so" "$WORKDIR/dst_p2/usr/lib/libGL.so"

# Exact muOS directory layout: /mnt/sdcard/ROMS/Ports (exFAT vdb) + /mnt/mmc/ROMS/Ports symlink + /opt/muos + PortMaster
mkdir -p \
  "$WORKDIR/dst_p2/mnt/sdcard/ROMS/Ports" \
  "$WORKDIR/dst_p2/mnt/mmc/ROMS" \
  "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster" \
  "$WORKDIR/dst_p2/opt/muos" \
  "$WORKDIR/dst_p2/root/.local/share/PortMaster" \
  "$WORKDIR/dst_p2/root/.ssh"

if [[ -n "${MUOS_PM_DIR:-}" && -d "$MUOS_PM_DIR" ]]; then
  echo "      Injecting staged muOS PortMaster files from $MUOS_PM_DIR..."
  cp -a "$MUOS_PM_DIR/." "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/"
fi

# Self-contained PortMaster control.txt & mod_muOS.txt so standard PortMaster launchers run out of the box
if [[ ! -f "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/control.txt" ]]; then
  cat > "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/control.txt" <<'PMCTRL'
#!/bin/bash
export controlfolder="${controlfolder:-/mnt/mmc/MUOS/PortMaster}"
export directory="mnt/sdcard/ROMS"
export CFW_NAME="muOS"
export CFW_VERSION="2508"
export DEVICE_NAME="RG35XX"
export DEVICE_ARCH="aarch64"
export ANALOG_STICKS="${ANALOG_STICKS:-2}"
export DISPLAY_WIDTH="${DISPLAY_WIDTH:-640}"
export DISPLAY_HEIGHT="${DISPLAY_HEIGHT:-480}"
export DISPLAY_ORIENTATION="${DISPLAY_ORIENTATION:-0}"
export LOWRES="Y"
export ESUDO=""
export GPTOKEYB="${controlfolder}/gptokeyb"
export GPTOKEYB2="${controlfolder}/gptokeyb2"
export SDL_GAMECONTROLLERCONFIG_FILE="${controlfolder}/gamecontrollerdb.txt"

if [ -x /usr/local/bin/pm-vpad ]; then
  _pm_map="$(VPAD_NAME="${VPAD_NAME:-muOS-Input-Source}" VPAD_VENDOR="${VPAD_VENDOR:-0x0001}" VPAD_PRODUCT="${VPAD_PRODUCT:-0x0001}" VPAD_VERSION="${VPAD_VERSION:-0x0100}" VPAD_BUS="${VPAD_BUS:-host}" VPAD_LAYOUT="${VPAD_LAYOUT:-nintendo}" VPAD_STICKS="${VPAD_STICKS:-2}" /usr/local/bin/pm-vpad --print-sdl-mapping 2>/dev/null || true)"
  if [ -n "$_pm_map" ]; then
    export sdl_controllerconfig="$_pm_map"
  fi
fi
[ -f "${controlfolder}/control.extra.txt" ] && source "${controlfolder}/control.extra.txt"

get_controls() {
  export SDL_GAMECONTROLLERCONFIG="${sdl_controllerconfig:-${SDL_GAMECONTROLLERCONFIG:-}}"
}

pm_message() { echo "[PortMaster] $*"; }
pm_platform_helper() { :; }
pm_finish() {
  pkill -f gptokeyb 2>/dev/null || true
}
PMCTRL
  chmod 755 "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/control.txt"
fi

if [[ ! -x "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/gptokeyb" ]]; then
  cat > "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/gptokeyb" <<'GPTEOF'
#!/bin/sh
# Minimal sleep-loop stub when real gptokeyb binary is not supplied
trap 'exit 0' TERM INT
while true; do sleep 60; done
GPTEOF
  chmod 755 "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/gptokeyb"
  cp "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/gptokeyb" "$WORKDIR/dst_p2/mnt/mmc/MUOS/PortMaster/gptokeyb2"
fi

ln -sfn /mnt/mmc/MUOS/PortMaster/control.txt "$WORKDIR/dst_p2/root/.local/share/PortMaster/control.txt"
ln -sfn /mnt/mmc/MUOS/PortMaster/gptokeyb "$WORKDIR/dst_p2/root/.local/share/PortMaster/gptokeyb"
ln -sfn /mnt/mmc/MUOS/PortMaster/gptokeyb2 "$WORKDIR/dst_p2/root/.local/share/PortMaster/gptokeyb2"

echo "muos-h700" > "$WORKDIR/dst_p2/etc/hostname"
printf "127.0.0.1 localhost muos-h700\n" > "$WORKDIR/dst_p2/etc/hosts"
mkdir -p "$WORKDIR/dst_p2/etc/systemd/network" "$WORKDIR/dst_p2/etc/ssh/sshd_config.d"
cat > "$WORKDIR/dst_p2/etc/systemd/network/20-virtio.network" <<'EOF'
[Match]
Name=en* eth*

[Network]
DHCP=yes
EOF
cat > "$WORKDIR/dst_p2/etc/ssh/sshd_config.d/99-pm-bench.conf" <<'EOF'
PermitRootLogin prohibit-password
PubkeyAuthentication yes
PasswordAuthentication no
UseDNS no
EOF

if [[ -f "$PUBKEY_PATH" ]]; then
  cp "$PUBKEY_PATH" "$WORKDIR/dst_p2/root/.ssh/authorized_keys"
  chmod 700 "$WORKDIR/dst_p2/root/.ssh"
  chmod 600 "$WORKDIR/dst_p2/root/.ssh/authorized_keys"
fi

cat > "$WORKDIR/dst_p2/etc/pm-bench.env" <<'EOF'
export CFW_NAME="muOS"
export CFW_VERSION="2508"
export DEVICE_NAME="RG35XX"
export ANALOG_STICKS="2"
export DISPLAY_WIDTH="640"
export DISPLAY_HEIGHT="480"
export PORTS_DIR="/mnt/sdcard/ROMS/Ports"
export SDL_VIDEODRIVER="kmsdrm"
export SDL_AUDIODRIVER="alsa"
EOF

cat > "$WORKDIR/dst_p2/etc/asound.conf" <<'EOF'
pcm.pm_dmix {
  type dmix
  ipc_key 1024
  slave {
    pcm "hw:0,0"
    rate 48000
    period_size 2048
    buffer_size 8192
  }
}
pcm.!default {
  type plug
  slave.pcm "pm_dmix"
}
ctl.!default {
  type hw
  card 0
}
EOF

mkdir -p "$WORKDIR/dst_p2/usr/local/sbin"
cat > "$WORKDIR/dst_p2/usr/local/sbin/pm-mounts.sh" <<'MOUNTEOF'
#!/usr/bin/env bash
set -u
modprobe exfat 2>/dev/null || true
modprobe uinput 2>/dev/null || true
modprobe virtio_gpu 2>/dev/null || true
modprobe snd_hda_intel 2>/dev/null || true
mkdir -p /mnt/sdcard/ROMS /mnt/mmc/ROMS
mount -t exfat -o umask=000 /dev/vdb /mnt/sdcard/ROMS 2>/dev/null || true
mkdir -p /mnt/sdcard/ROMS/Ports
ln -sfn /mnt/sdcard/ROMS/Ports /mnt/mmc/ROMS/Ports
# Intentionally NO ZRAM and NO swapfile (matches physical H700 muOS zram_mb=0 hard-OOM behavior)
swapoff -a 2>/dev/null || true
amixer -c 0 sset Master 100% unmute >/dev/null 2>&1 || true
amixer -c 0 sset PCM 100% unmute >/dev/null 2>&1 || true
exit 0
MOUNTEOF
chmod 755 "$WORKDIR/dst_p2/usr/local/sbin/pm-mounts.sh"

cat > "$WORKDIR/dst_p2/etc/systemd/system/pm-mounts.service" <<'EOF'
[Unit]
Description=Allwinner H700 (muOS) exFAT /mnt/sdcard/ROMS/Ports mount (zero ZRAM/swap)
DefaultDependencies=no
Before=local-fs.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/pm-mounts.sh

[Install]
WantedBy=local-fs.target
EOF

if [[ -n "${VPAD_BIN:-}" && -f "$VPAD_BIN" ]]; then
  mkdir -p "$WORKDIR/dst_p2/usr/local/bin"
  cp "$VPAD_BIN" "$WORKDIR/dst_p2/usr/local/bin/pm-vpad"
  chmod 755 "$WORKDIR/dst_p2/usr/local/bin/pm-vpad"
fi

cat > "$WORKDIR/dst_p2/etc/systemd/system/pm-vpad.service" <<EOF
[Unit]
Description=PortMaster Virtual Gamepad and Mouse Daemon (${PROFILE_ID})
After=systemd-modules-load.service pm-mounts.service

[Service]
Type=simple
Environment="VPAD_NAME=${VPAD_NAME}"
Environment=VPAD_VENDOR=${VPAD_VENDOR}
Environment=VPAD_PRODUCT=${VPAD_PRODUCT}
Environment=VPAD_VERSION=${VPAD_VERSION:-0x0100}
Environment=VPAD_BUS=${VPAD_BUS:-host}
Environment=VPAD_LAYOUT=${VPAD_LAYOUT:-nintendo}
Environment=VPAD_STICKS=${VPAD_STICKS:-2}
Environment=VPAD_FIFO=/run/pm-vpad.fifo
Environment=VPAD_WIDTH=${DISPLAY_WIDTH}
Environment=VPAD_HEIGHT=${DISPLAY_HEIGHT}
ExecStart=/usr/local/bin/pm-vpad
Restart=always
RestartSec=1

[Install]
WantedBy=multi-user.target
EOF

mkdir -p \
  "$WORKDIR/dst_p2/etc/systemd/system/local-fs.target.wants" \
  "$WORKDIR/dst_p2/etc/systemd/system/multi-user.target.wants"
rm -f "$WORKDIR/dst_p2/etc/systemd/system/sockets.target.wants/ssh.socket" \
      "$WORKDIR/dst_p2/etc/systemd/system/ssh.service.requires/ssh.socket"
ln -sf /etc/systemd/system/pm-mounts.service "$WORKDIR/dst_p2/etc/systemd/system/local-fs.target.wants/pm-mounts.service"
ln -sf /etc/systemd/system/pm-vpad.service "$WORKDIR/dst_p2/etc/systemd/system/multi-user.target.wants/pm-vpad.service"
ln -sf /usr/lib/systemd/system/systemd-networkd.service "$WORKDIR/dst_p2/etc/systemd/system/multi-user.target.wants/systemd-networkd.service"
ln -sf /usr/lib/systemd/system/ssh.service "$WORKDIR/dst_p2/etc/systemd/system/multi-user.target.wants/ssh.service"
for mask_svc in systemd-networkd-wait-online.service getty@tty1.service serial-getty@ttyAMA0.service; do
  ln -sf /dev/null "$WORKDIR/dst_p2/etc/systemd/system/$mask_svc"
done

chown -R 0:0 "$WORKDIR/dst_p2/mnt" "$WORKDIR/dst_p2/opt" "$WORKDIR/dst_p2/root" \
  "$WORKDIR/dst_p2/etc/pm-bench.env" "$WORKDIR/dst_p2/etc/asound.conf" \
  "$WORKDIR/dst_p2/etc/systemd/system" "$WORKDIR/dst_p2/etc/systemd/network" \
  "$WORKDIR/dst_p2/etc/ssh" "$WORKDIR/dst_p2/usr/local" "$WORKDIR/dst_p3" 2>/dev/null || true

mkfs.ext4 -q -F -L MUOS_ROOT -d "$WORKDIR/dst_p2" "$WORKDIR/p2.ext4" 4200M
mkfs.ext4 -q -F -L MUOS_DATA -d "$WORKDIR/dst_p3" "$WORKDIR/p3.ext4" 512M
ASSEMBLE_EOF
chmod +x "$WORKDIR/assemble-rootless.sh"

export WORKDIR MUOS_PM_DIR PUBKEY_PATH VPAD_BIN PROFILE_ID VPAD_NAME VPAD_VENDOR VPAD_PRODUCT VPAD_VERSION VPAD_BUS VPAD_LAYOUT VPAD_STICKS DISPLAY_WIDTH DISPLAY_HEIGHT
if [[ "${CONTAINER_CMD[0]}" == "host-spawn" ]]; then
  host-spawn podman unshare bash "$WORKDIR/assemble-rootless.sh"
elif [[ "${CONTAINER_CMD[0]}" == "podman" ]]; then
  podman unshare bash "$WORKDIR/assemble-rootless.sh"
else
  sudo -E bash "$WORKDIR/assemble-rootless.sh"
fi

truncate -s 5G "$DST_IMG"
parted -s "$DST_IMG" mklabel msdos
parted -s "$DST_IMG" mkpart primary fat32 1MiB 17MiB
parted -s "$DST_IMG" mkpart primary ext4 17MiB 4217MiB
parted -s "$DST_IMG" mkpart primary ext4 4217MiB 4729MiB
dd if="$WORKDIR/p2.ext4" of="$DST_IMG" bs=1M seek=17 conv=notrunc status=none
dd if="$WORKDIR/p3.ext4" of="$DST_IMG" bs=1M seek=4217 conv=notrunc status=none

echo "[6/6] Converting to read-only sys-golden.qcow2..."
rm -f "$BASEDIR/sys-golden.qcow2"
qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$DST_IMG" "$BASEDIR/sys-golden.qcow2"
chmod 444 "$BASEDIR/sys-golden.qcow2" "$BASEDIR/ports-golden.qcow2"
if [[ "${CONTAINER_CMD[0]}" == "host-spawn" ]]; then
  host-spawn podman unshare rm -rf "$WORKDIR"
elif [[ "${CONTAINER_CMD[0]}" == "podman" ]]; then
  podman unshare rm -rf "$WORKDIR"
else
  sudo rm -rf "$WORKDIR"
fi
echo "Done! Golden artifacts ready in $BASEDIR."
