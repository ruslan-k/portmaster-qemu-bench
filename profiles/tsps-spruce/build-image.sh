#!/usr/bin/env bash
# Reproducible golden image builder for TrimUI Smart Pro S (Allwinner A523 / sun55iw3) running spruceOS 4.7.0
# Builds a 1:1 KMSDRM + pure-ALSA ARM64 guest image (Mesa VirGL, 1280x720, 481 MiB ZRAM + 1 GiB swapfile,
# exact spruceOS /mnt/SDCARD/{Roms/ports,Persistent/portmaster,Saves/flip/home} layout, TRIMUI Player1 uinput).
#
# Usage:
#   ./profiles/tsps-spruce/build-image.sh <ArchLinuxARM-aarch64-latest.tar.gz> [spruce-portmaster-dir]
set -euo pipefail

ALARM_TGZ="${1:?Path to ArchLinuxARM-aarch64-latest.tar.gz required}"
SPRUCE_PM_DIR="${2:-}"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASEDIR="$BENCH_DIR/base/tsps-spruce"
WORKDIR="$BENCH_DIR/work/build-tsps-spruce"

# shellcheck disable=SC1091
source "$SCRIPT_DIR/profile.env"

mkdir -p "$BASEDIR" "$WORKDIR/alarm"

echo "[1/6] Extracting universal ARM64 kernel, initramfs, and modules from Arch Linux ARM..."
bsdtar -C "$WORKDIR/alarm" -xzf "$ALARM_TGZ" boot/Image boot/initramfs-linux.img usr/lib/modules
cp "$WORKDIR/alarm/boot/Image" "$BASEDIR/Image"
cp "$WORKDIR/alarm/boot/initramfs-linux.img" "$BASEDIR/initramfs.img"
chmod 644 "$BASEDIR/Image" "$BASEDIR/initramfs.img"

echo "[2/6] Generating patched QEMU virt Device Tree ($DTB_MODEL, 4x Cortex-A55)..."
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

echo "[3/6] Creating 16G sparse exFAT SDCARD/Roms disk..."
rm -f "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
truncate -s 16G "$WORKDIR/ports.raw"
mkfs.exfat -L SDCARD "$WORKDIR/ports.raw" >/dev/null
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
      python3 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /run/sshd
EOF

"${CONTAINER_CMD[@]}" build --platform linux/arm64 -t pm-tsps-spruce-rootfs:latest -f "$WORKDIR/Containerfile" "$WORKDIR"
CID="$("${CONTAINER_CMD[@]}" create --platform linux/arm64 pm-tsps-spruce-rootfs:latest /bin/true)"
"${CONTAINER_CMD[@]}" export "$CID" -o "$WORKDIR/rootfs.tar"
"${CONTAINER_CMD[@]}" rm -f "$CID" >/dev/null

echo "[5/6] Assembling 6G ext4 sysdisk rootlessly (p2=rootfs, p3=/mnt/UDISK + 1G swapfile)..."
DST_IMG="$WORKDIR/tsps-work.img"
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
SPRUCE_PM_DIR=$(printf '%q' "$SPRUCE_PM_DIR")
PUBKEY_PATH=$(printf '%q' "$PUBKEY_PATH")
VPAD_BIN=$(printf '%q' "$VPAD_BIN")
PROFILE_ID=$(printf '%q' "$PROFILE_ID")
VPAD_NAME=$(printf '%q' "$VPAD_NAME")
VPAD_VENDOR=$(printf '%q' "$VPAD_VENDOR")
VPAD_PRODUCT=$(printf '%q' "$VPAD_PRODUCT")
VPAD_VERSION=$(printf '%q' "${VPAD_VERSION:-0x0114}")
VPAD_BUS=$(printf '%q' "${VPAD_BUS:-usb}")
VPAD_LAYOUT=$(printf '%q' "${VPAD_LAYOUT:-xbox}")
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

# Hide desktop libGL.so.1 so ports missing gl4es fail accurately (real Mali-G57 is GLES-only)
for glp in "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/libGL.so.1" "$WORKDIR/dst_p2/usr/lib/libGL.so.1"; do
  if [[ -e "$glp" && ! -e "${glp}.host_bak" ]]; then
    mv "$glp" "${glp}.host_bak"
  fi
done
rm -f "$WORKDIR/dst_p2/usr/lib/aarch64-linux-gnu/libGL.so" "$WORKDIR/dst_p2/usr/lib/libGL.so"

# Pre-create non-sparse 1024 MiB /mnt/UDISK/swapfile matching physical TrimUI Smart Pro S (compresses tightly in qcow2)
dd if=/dev/zero of="$WORKDIR/dst_p3/swapfile" bs=1M count=1024 status=none
chmod 600 "$WORKDIR/dst_p3/swapfile"
mkswap -q "$WORKDIR/dst_p3/swapfile"

# Exact spruceOS 4.7.0 directory layout & PortMaster staging
mkdir -p \
  "$WORKDIR/dst_p2/mnt/UDISK" \
  "$WORKDIR/dst_p2/mnt/SDCARD/Roms/ports" \
  "$WORKDIR/dst_p2/mnt/SDCARD/Persistent/portmaster/PortMaster" \
  "$WORKDIR/dst_p2/mnt/SDCARD/Saves/flip/home/.local/share/PortMaster" \
  "$WORKDIR/dst_p2/mnt/SDCARD/Saves/flip/home/.ssh" \
  "$WORKDIR/dst_p2/mnt/SDCARD/spruce/portmaster" \
  "$WORKDIR/dst_p2/mnt/SDCARD/spruce/scripts" \
  "$WORKDIR/dst_p2/mnt/SDCARD/Emu/PORTS" \
  "$WORKDIR/dst_p2/root/.ssh"

if [[ -n "${SPRUCE_PM_DIR:-}" && -d "$SPRUCE_PM_DIR" ]]; then
  echo "      Injecting staged spruceOS PortMaster files from $SPRUCE_PM_DIR..."
  cp -a "$SPRUCE_PM_DIR/." "$WORKDIR/dst_p2/mnt/SDCARD/"
fi

# Lightweight helperFunctions.sh stub so spruceOS control.txt/mod_spruce.txt source cleanly in QEMU
if [[ ! -f "$WORKDIR/dst_p2/mnt/SDCARD/spruce/scripts/helperFunctions.sh" ]]; then
  cat > "$WORKDIR/dst_p2/mnt/SDCARD/spruce/scripts/helperFunctions.sh" <<'EOF'
#!/bin/sh
export PLATFORM="${PLATFORM:-SmartProS}"
export SPRUCE_PLATFORM="${SPRUCE_PLATFORM:-SmartProS}"
export DISPLAY_WIDTH="${DISPLAY_WIDTH:-1280}"
export DISPLAY_HEIGHT="${DISPLAY_HEIGHT:-720}"
export ANALOG_STICKS="${ANALOG_STICKS:-2}"
export_sdl_gamecontroller_map() { :; }
EOF
  chmod 755 "$WORKDIR/dst_p2/mnt/SDCARD/spruce/scripts/helperFunctions.sh"
fi

if [[ -f "$WORKDIR/dst_p2/mnt/SDCARD/Persistent/portmaster/PortMaster/control.txt" ]]; then
  ln -sfn /mnt/SDCARD/Persistent/portmaster/PortMaster/control.txt \
    "$WORKDIR/dst_p2/mnt/SDCARD/Saves/flip/home/.local/share/PortMaster/control.txt"
fi

echo "smartpros" > "$WORKDIR/dst_p2/etc/hostname"
printf "127.0.0.1 localhost smartpros\n" > "$WORKDIR/dst_p2/etc/hosts"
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
  cp "$PUBKEY_PATH" "$WORKDIR/dst_p2/mnt/SDCARD/Saves/flip/home/.ssh/authorized_keys"
  chmod 700 "$WORKDIR/dst_p2/root/.ssh" "$WORKDIR/dst_p2/mnt/SDCARD/Saves/flip/home/.ssh"
  chmod 600 "$WORKDIR/dst_p2/root/.ssh/authorized_keys" "$WORKDIR/dst_p2/mnt/SDCARD/Saves/flip/home/.ssh/authorized_keys"
fi

cat > "$WORKDIR/dst_p2/etc/pm-bench.env" <<'EOF'
export CFW_NAME="spruce"
export CFW_VERSION="4.7.0"
export DEVICE_NAME="TrimUI Smart Pro S"
export SPRUCE_PLATFORM="SmartProS"
export PLATFORM="SmartProS"
export ANALOG_STICKS="2"
export DISPLAY_WIDTH="1280"
export DISPLAY_HEIGHT="720"
export PORTS_DIR="/mnt/SDCARD/Roms/ports"
export XDG_DATA_HOME="/mnt/SDCARD/Persistent/portmaster"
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
modprobe zram 2>/dev/null || true
modprobe uinput 2>/dev/null || true
modprobe virtio_gpu 2>/dev/null || true
modprobe snd_hda_intel 2>/dev/null || true
mkdir -p /mnt/UDISK /mnt/SDCARD/Roms
mount -t ext4 -o noatime /dev/vda3 /mnt/UDISK 2>/dev/null || true
mount -t exfat -o umask=000 /dev/vdb /mnt/SDCARD/Roms 2>/dev/null || true
mkdir -p /mnt/SDCARD/Roms/ports
if [ -b /dev/zram0 ]; then
  echo 504365056 > /sys/block/zram0/disksize 2>/dev/null || true
  mkswap /dev/zram0 >/dev/null 2>&1 && swapon -p 10 /dev/zram0 2>/dev/null || true
fi
[ -f /mnt/UDISK/swapfile ] && swapon -p 1 /mnt/UDISK/swapfile 2>/dev/null || true
cat > /tmp/spruce_device_info.env <<'ENVEOF'
CFW_NAME="spruce"
CFW_VERSION="4.7.0"
DEVICE_NAME="TrimUI Smart Pro S"
SPRUCE_PLATFORM="SmartProS"
ANALOG_STICKS="2"
ENVEOF
amixer -c 0 sset Master 100% unmute >/dev/null 2>&1 || true
amixer -c 0 sset PCM 100% unmute >/dev/null 2>&1 || true
exit 0
MOUNTEOF
chmod 755 "$WORKDIR/dst_p2/usr/local/sbin/pm-mounts.sh"

mkdir -p "$WORKDIR/dst_p2/etc/tmpfiles.d"
cat > "$WORKDIR/dst_p2/etc/tmpfiles.d/spruce.conf" <<'TMPEOF'
f /tmp/spruce_device_info.env 0644 root root - CFW_NAME="spruce"\nCFW_VERSION="4.7.0"\nDEVICE_NAME="TrimUI Smart Pro S"\nSPRUCE_PLATFORM="SmartProS"\nANALOG_STICKS="2"\n
TMPEOF

cat > "$WORKDIR/dst_p2/etc/systemd/system/pm-mounts.service" <<'EOF'
[Unit]
Description=TrimUI Smart Pro S (spruceOS) mounts, ZRAM (481 MiB), swapfile (1 GiB), and device env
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
Environment=VPAD_VERSION=${VPAD_VERSION:-0x0114}
Environment=VPAD_BUS=${VPAD_BUS:-usb}
Environment=VPAD_LAYOUT=${VPAD_LAYOUT:-xbox}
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

# Ensure root:root ownership on injected files before building ext4 images
chown -R 0:0 "$WORKDIR/dst_p2/mnt" "$WORKDIR/dst_p2/root" "$WORKDIR/dst_p2/etc/pm-bench.env" \
  "$WORKDIR/dst_p2/etc/asound.conf" "$WORKDIR/dst_p2/etc/systemd/system" \
  "$WORKDIR/dst_p2/etc/systemd/network" "$WORKDIR/dst_p2/etc/ssh" "$WORKDIR/dst_p2/usr/local" \
  "$WORKDIR/dst_p3" 2>/dev/null || true

mkfs.ext4 -q -F -L TSPS_ROOT -d "$WORKDIR/dst_p2" "$WORKDIR/p2.ext4" 4483M
mkfs.ext4 -q -F -L UDISK -d "$WORKDIR/dst_p3" "$WORKDIR/p3.ext4" 1500M
ASSEMBLE_EOF
chmod +x "$WORKDIR/assemble-rootless.sh"

export WORKDIR SPRUCE_PM_DIR PUBKEY_PATH VPAD_BIN PROFILE_ID VPAD_NAME VPAD_VENDOR VPAD_PRODUCT VPAD_VERSION VPAD_BUS VPAD_LAYOUT VPAD_STICKS DISPLAY_WIDTH DISPLAY_HEIGHT
if [[ "${CONTAINER_CMD[0]}" == "host-spawn" ]]; then
  host-spawn podman unshare bash "$WORKDIR/assemble-rootless.sh"
elif [[ "${CONTAINER_CMD[0]}" == "podman" ]]; then
  podman unshare bash "$WORKDIR/assemble-rootless.sh"
else
  sudo -E bash "$WORKDIR/assemble-rootless.sh"
fi

truncate -s 6G "$DST_IMG"
parted -s "$DST_IMG" mklabel msdos
parted -s "$DST_IMG" mkpart primary fat32 1MiB 17MiB
parted -s "$DST_IMG" mkpart primary ext4 17MiB 4500MiB
parted -s "$DST_IMG" mkpart primary ext4 4500MiB 6000MiB
dd if="$WORKDIR/p2.ext4" of="$DST_IMG" bs=1M seek=17 conv=notrunc status=none
dd if="$WORKDIR/p3.ext4" of="$DST_IMG" bs=1M seek=4500 conv=notrunc status=none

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
