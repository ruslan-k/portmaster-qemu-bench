#!/usr/bin/env bash
# Reproducible golden image builder for R36S (RK3326) running Arch-R 3.3.1
# Usage: ./profiles/r36s-archr/build-image.sh <ArchR-R36S.img.gz> <ArchLinuxARM-aarch64-latest.tar.gz> [f41-mesa-dir]
set -euo pipefail

ARCHR_IMG_GZ="${1:?Path to ArchR-R36S.aarch64-*.img.gz required}"
ALARM_TGZ="${2:?Path to ArchLinuxARM-aarch64-latest.tar.gz required}"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
F41_MESA_DIR="${3:-$BENCH_DIR/work/f41-mesa}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASEDIR="$BENCH_DIR/base/r36s-archr"
WORKDIR="$BENCH_DIR/work/build-r36s-archr"

# shellcheck disable=SC1091
source "$SCRIPT_DIR/profile.env"

mkdir -p "$BASEDIR" "$WORKDIR/alarm"

echo "[1/6] Extracting universal ARM64 kernel, initramfs, and modules from Arch Linux ARM..."
bsdtar -C "$WORKDIR/alarm" -xzf "$ALARM_TGZ" boot/Image boot/initramfs-linux.img usr/lib/modules
cp "$WORKDIR/alarm/boot/Image" "$BASEDIR/Image"
cp "$WORKDIR/alarm/boot/initramfs-linux.img" "$BASEDIR/initramfs.img"
chmod 644 "$BASEDIR/Image" "$BASEDIR/initramfs.img"

echo "[2/6] Generating patched QEMU virt Device Tree ($DTB_MODEL)..."
qemu-system-aarch64 -M virt,dumpdtb="$WORKDIR/virt.dtb" -cpu "$QEMU_CPU" -smp "$QEMU_SMP" -m "${QEMU_RAM_MB}M" -nographic >/dev/null 2>&1 || true
dtc -I dtb -O dts "$WORKDIR/virt.dtb" -o "$WORKDIR/virt.dts"
sed -i "s/model = \"linux,dummy-virt\";/model = \"${DTB_MODEL}\";/" "$WORKDIR/virt.dts"
dtc -I dts -O dtb "$WORKDIR/virt.dts" -o "$BASEDIR/virt-device.dtb"

echo "[3/6] Creating 16G sparse exFAT EASYROMS disk..."
rm -f "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
truncate -s 16G "$WORKDIR/ports.raw"
mkfs.exfat -L EASYROMS "$WORKDIR/ports.raw" >/dev/null
qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
rm -f "$WORKDIR/ports.raw"

echo "[4/6] Decompressing Arch-R image and expanding /storage (p3) to 8G total..."
IMG="$WORKDIR/archr-work.img"
gzip -dc "$ARCHR_IMG_GZ" > "$IMG"
truncate -s 8G "$IMG"
parted -s "$IMG" resizepart 3 100%

LOOP=$(sudo losetup -Pf --show "$IMG")
cleanup() {
  sudo umount "$WORKDIR/p2" "$WORKDIR/p3" 2>/dev/null || true
  sudo losetup -d "$LOOP" 2>/dev/null || true
}
trap cleanup EXIT

sudo e2fsck -fy "${LOOP}p3" || true
sudo resize2fs "${LOOP}p3"
mkdir -p "$WORKDIR/p2" "$WORKDIR/p3"
sudo mount "${LOOP}p2" "$WORKDIR/p2"
sudo mount "${LOOP}p3" "$WORKDIR/p3"

echo "[5/6] Injecting kernel modules, VirGL Mesa, pm-vpad, Sway Virtual-1 fix, and SSH key..."
sudo rm -f "$WORKDIR/p2/usr/lib/modules"
sudo mkdir -p "$WORKDIR/p2/usr/lib/modules"
sudo cp -a "$WORKDIR/alarm/usr/lib/modules/"* "$WORKDIR/p2/usr/lib/modules/"

if [[ -d "$F41_MESA_DIR/lib" ]]; then
  sudo rm -f "$WORKDIR/p2/usr/lib/libgallium-"*.so* "$WORKDIR/p2/usr/lib/libEGL_mesa.so"* "$WORKDIR/p2/usr/lib/libgbm.so"*
  sudo rm -rf "$WORKDIR/p2/usr/lib/dri" "$WORKDIR/p2/usr/lib/gbm"
  sudo cp -a "$F41_MESA_DIR/lib/"* "$WORKDIR/p2/usr/lib/"
  for f in "$F41_MESA_DIR/deps/"*; do
    base=$(basename "$f")
    [[ ! -e "$WORKDIR/p2/usr/lib/$base" ]] && sudo cp -a "$f" "$WORKDIR/p2/usr/lib/$base"
  done
  [[ ! -e "$WORKDIR/p2/usr/lib64" ]] && sudo ln -s lib "$WORKDIR/p2/usr/lib64"
fi

if [[ -e "$WORKDIR/p2/usr/lib/libGL.so.1" && ! -e "$WORKDIR/p2/usr/lib/libGL.so.1.host_bak" ]]; then
  sudo mv "$WORKDIR/p2/usr/lib/libGL.so.1" "$WORKDIR/p2/usr/lib/libGL.so.1.host_bak"
  sudo rm -f "$WORKDIR/p2/usr/lib/libGL.so"
fi

sudo sed -i 's/\*DP\*|\*HDMI\*|\*DSI\*)/\*DP\*|\*HDMI\*|\*DSI\*|\*Virtual\*)/' "$WORKDIR/p2/usr/lib/autostart/common/111-sway-init"
sudo sed -i 's/systemctl unmask archr-launcher-session.service/true # masked by portmaster-qemu-bench/' "$WORKDIR/p2/usr/lib/autostart/common/111-sway-init"

sudo mkdir -p "$WORKDIR/p2/usr/lib/systemd/system/sway.service.d" "$WORKDIR/p2/usr/lib/systemd/system/local-fs.target.wants"
sudo tee "$WORKDIR/p2/usr/lib/systemd/system/sway.service.d/99-pm-bench.conf" >/dev/null <<EOF
[Service]
Environment=WLR_DRM_DEVICES=/dev/dri/card0
Environment=WLR_NO_HARDWARE_CURSORS=1
Environment=LIBGL_DRIVERS_PATH=/usr/lib/dri
Environment=GBM_BACKENDS_PATH=/usr/lib/gbm
EOF

sudo tee "$WORKDIR/p2/usr/lib/systemd/system/pm-mounts.service" >/dev/null <<EOF
[Unit]
Description=Mount /storage (vda3) and /storage/roms (vdb exFAT)
DefaultDependencies=no
Before=local-fs.target storage-log.service systemd-tmpfiles-setup.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c "modprobe exfat 2>/dev/null || true; mkdir -p /storage && mount -t ext4 -o noatime /dev/vda3 /storage && mkdir -p /storage/roms && (mount -t exfat -o umask=000 /dev/vdb /storage/roms || true)"

[Install]
WantedBy=local-fs.target
EOF
sudo ln -sf ../pm-mounts.service "$WORKDIR/p2/usr/lib/systemd/system/local-fs.target.wants/pm-mounts.service"

VPAD_BIN="$BENCH_DIR/pm-vpad.aarch64"
[[ ! -f "$VPAD_BIN" && -f "$BENCH_DIR/r36s-vpad.aarch64" ]] && VPAD_BIN="$BENCH_DIR/r36s-vpad.aarch64"
if [[ -f "$VPAD_BIN" ]]; then
  sudo mkdir -p "$WORKDIR/p2/usr/local/bin"
  sudo cp "$VPAD_BIN" "$WORKDIR/p2/usr/local/bin/pm-vpad"
  sudo chmod 755 "$WORKDIR/p2/usr/local/bin/pm-vpad"
fi

sudo tee "$WORKDIR/p2/usr/lib/systemd/system/pm-vpad.service" >/dev/null <<EOF
[Unit]
Description=PortMaster Virtual Gamepad and Mouse Daemon (${PROFILE_ID})
After=systemd-modules-load.service
Before=sway.service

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
sudo ln -sf ../pm-vpad.service "$WORKDIR/p2/usr/lib/systemd/system/multi-user.target.wants/pm-vpad.service"

sudo mkdir -p "$WORKDIR/p2/etc/systemd/system"
for svc in archr-launcher-session.service archr-battery-guard.service archr-battery-learn.service archr-ddr-speed.service archr-wifi-mcu-guard.service archr-wifi-usb-guard.service led-poweroff.service; do
  sudo ln -sf /dev/null "$WORKDIR/p2/etc/systemd/system/$svc"
done

sudo rm -f "$WORKDIR/p3/.please_resize_me"
sudo mkdir -p "$WORKDIR/p3/.ssh" "$WORKDIR/p3/roms" "$WORKDIR/p3/.config/modules-load.d" "$WORKDIR/p3/.cache/ssh"
cat ~/.ssh/id_ed25519.pub | sudo tee "$WORKDIR/p3/.ssh/authorized_keys" >/dev/null
sudo chmod 700 "$WORKDIR/p3/.ssh"
sudo chmod 600 "$WORKDIR/p3/.ssh/authorized_keys"
printf "uinput\nvirtio_gpu\nsnd_hda_intel\nzram\nexfat\n" | sudo tee "$WORKDIR/p3/.config/modules-load.d/pm-bench.conf" >/dev/null

sync
sudo umount "$WORKDIR/p2" "$WORKDIR/p3"
sudo losetup -d "$LOOP"
trap - EXIT

echo "[6/6] Converting to read-only sys-golden.qcow2..."
qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$IMG" "$BASEDIR/sys-golden.qcow2"
chmod 444 "$BASEDIR/sys-golden.qcow2" "$BASEDIR/ports-golden.qcow2"
rm -rf "$WORKDIR"
echo "Done! Golden artifacts ready in $BASEDIR"
