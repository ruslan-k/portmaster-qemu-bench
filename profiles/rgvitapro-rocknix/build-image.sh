#!/usr/bin/env bash
# Reproducible golden image builder for Anbernic RG Vita PRO (RK3576) running ROCKNIX
# Usage: ./profiles/rgvitapro-rocknix/build-image.sh <ROCKNIX-RK3576.img.gz> <ArchLinuxARM-aarch64-latest.tar.gz> [f41-mesa-dir]
set -euo pipefail

ROCKNIX_IMG_GZ="${1:?Path to ROCKNIX-RK3576.aarch64-*.img.gz required}"
ALARM_TGZ="${2:?Path to ArchLinuxARM-aarch64-latest.tar.gz required}"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
F41_MESA_DIR="${3:-$BENCH_DIR/work/f41-mesa}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BASEDIR="$BENCH_DIR/base/rgvitapro-rocknix"
WORKDIR="$BENCH_DIR/work/build-rgvitapro-rocknix"

# shellcheck disable=SC1091
source "$SCRIPT_DIR/profile.env"

mkdir -p "$BASEDIR" "$WORKDIR/alarm"

echo "[1/6] Extracting universal ARM64 kernel, initramfs, and modules from Arch Linux ARM..."
bsdtar -C "$WORKDIR/alarm" -xzf "$ALARM_TGZ" boot/Image boot/initramfs-linux.img usr/lib/modules
cp "$WORKDIR/alarm/boot/Image" "$BASEDIR/Image"
cp "$WORKDIR/alarm/boot/initramfs-linux.img" "$BASEDIR/initramfs.img"
chmod 644 "$BASEDIR/Image" "$BASEDIR/initramfs.img"

echo "[2/6] Generating patched QEMU virt Device Tree ($DTB_MODEL + big.LITTLE capacity-dmips-mhz)..."
qemu-system-aarch64 -M virt,dumpdtb="$WORKDIR/virt.dtb" -cpu "$QEMU_CPU" -smp "$QEMU_SMP" -m "${QEMU_RAM_MB}M" -nographic >/dev/null 2>&1 || true
dtc -I dtb -O dts "$WORKDIR/virt.dtb" -o "$WORKDIR/virt.dts"
python3 - "$WORKDIR/virt.dts" "$DTB_MODEL" "${BIGLITTLE_LITTLE_COUNT:-4}" <<'PY'
import re, sys
from pathlib import Path
dts_path, model, little_cnt = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
dts = dts_path.read_text()
dts = dts.replace('model = "linux,dummy-virt";', f'model = "{model}";')
def patch_cpu(m):
    idx, body = int(m.group(1)), m.group(2)
    cap = 485 if idx < little_cnt else 1024
    if "capacity-dmips-mhz" in body:
        return m.group(0)
    return f"cpu@{idx} {{{body}\t\tcapacity-dmips-mhz = <0x{cap:x}>;\n\t}}"
dts = re.sub(r"cpu@(\d+)\s*\{([^}]*)\}", patch_cpu, dts)
dts_path.write_text(dts)
PY
dtc -I dts -O dtb "$WORKDIR/virt.dts" -o "$BASEDIR/virt-device.dtb"

echo "[3/6] Creating 16G sparse exFAT EASYROMS disk..."
rm -f "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
truncate -s 16G "$WORKDIR/ports.raw"
mkfs.exfat -L EASYROMS "$WORKDIR/ports.raw" >/dev/null
qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$WORKDIR/ports.raw" "$BASEDIR/ports-golden.qcow2"
rm -f "$WORKDIR/ports.raw"

echo "[4/6] Unpacking ROCKNIX SYSTEM squashfs into 8G ext4 disk (p2=rootfs, p3=/storage)..."
SRC_IMG="$WORKDIR/rocknix-src.img"
DST_IMG="$WORKDIR/rgvitapro-work.img"
gzip -dc "$ROCKNIX_IMG_GZ" > "$SRC_IMG"
truncate -s 8G "$DST_IMG"
parted -s "$DST_IMG" mklabel msdos
parted -s "$DST_IMG" mkpart primary fat32 1MiB 17MiB
parted -s "$DST_IMG" mkpart primary ext4 17MiB 6200MiB
parted -s "$DST_IMG" mkpart primary ext4 6200MiB 100%

SRC_LOOP=$(sudo losetup -Pf --show "$SRC_IMG")
DST_LOOP=$(sudo losetup -Pf --show "$DST_IMG")
cleanup() {
  sudo umount "$WORKDIR/sys" "$WORKDIR/src_p1" "$WORKDIR/dst_p2" "$WORKDIR/dst_p3" 2>/dev/null || true
  sudo losetup -d "$SRC_LOOP" "$DST_LOOP" 2>/dev/null || true
}
trap cleanup EXIT

sudo mkfs.ext4 -q -L ROCKNIX_ROOT "${DST_LOOP}p2"
sudo mkfs.ext4 -q -L STORAGE "${DST_LOOP}p3"
mkdir -p "$WORKDIR/src_p1" "$WORKDIR/sys" "$WORKDIR/dst_p2" "$WORKDIR/dst_p3"
sudo mount -o ro "${SRC_LOOP}p1" "$WORKDIR/src_p1"
sudo mount -o ro,loop "$WORKDIR/src_p1/SYSTEM" "$WORKDIR/sys"
sudo mount "${DST_LOOP}p2" "$WORKDIR/dst_p2"
sudo mount "${DST_LOOP}p3" "$WORKDIR/dst_p3"

sudo cp -a "$WORKDIR/sys/." "$WORKDIR/dst_p2/"

echo "[5/6] Injecting kernel modules, VirGL Mesa, pm-vpad (1920x1080), Sway Virtual-1 fix, and SSH key..."
sudo rm -f "$WORKDIR/dst_p2/usr/lib/modules"
sudo mkdir -p "$WORKDIR/dst_p2/usr/lib/modules"
sudo cp -a "$WORKDIR/alarm/usr/lib/modules/"* "$WORKDIR/dst_p2/usr/lib/modules/"

if [[ -d "$F41_MESA_DIR/lib" ]]; then
  sudo rm -f "$WORKDIR/dst_p2/usr/lib/libgallium-"*.so* "$WORKDIR/dst_p2/usr/lib/libEGL_mesa.so"* "$WORKDIR/dst_p2/usr/lib/libgbm.so"*
  sudo rm -rf "$WORKDIR/dst_p2/usr/lib/dri" "$WORKDIR/dst_p2/usr/lib/gbm"
  sudo cp -a "$F41_MESA_DIR/lib/"* "$WORKDIR/dst_p2/usr/lib/"
  if [[ -d "$F41_MESA_DIR/glvnd-libs" ]]; then
    # Replace ROCKNIX RK3576 libmali wrapper stubs & /usr/lib/mali with genuine libglvnd -> Mesa VirGL
    sudo rm -f "$WORKDIR/dst_p2/usr/lib/libEGL.so"* "$WORKDIR/dst_p2/usr/lib/libGLESv2.so"* "$WORKDIR/dst_p2/usr/lib/libGLESv1_CM.so"* "$WORKDIR/dst_p2/usr/lib/libGLdispatch.so"*
    [ -d "$WORKDIR/dst_p2/usr/lib/mali" ] && sudo mv "$WORKDIR/dst_p2/usr/lib/mali" "$WORKDIR/dst_p2/usr/lib/mali.host_bak"
    sudo cp -a "$F41_MESA_DIR/glvnd-libs/"* "$WORKDIR/dst_p2/usr/lib/"
    sudo ln -sf libEGL.so.1 "$WORKDIR/dst_p2/usr/lib/libEGL.so"
    sudo ln -sf libGLESv2.so.2 "$WORKDIR/dst_p2/usr/lib/libGLESv2.so"
    sudo ln -sf libGLESv1_CM.so.1 "$WORKDIR/dst_p2/usr/lib/libGLESv1_CM.so"
  fi
  for f in "$F41_MESA_DIR/deps/"*; do
    base=$(basename "$f")
    [[ ! -e "$WORKDIR/dst_p2/usr/lib/$base" ]] && sudo cp -a "$f" "$WORKDIR/dst_p2/usr/lib/$base"
  done
  [[ ! -e "$WORKDIR/dst_p2/usr/lib64" ]] && sudo ln -s lib "$WORKDIR/dst_p2/usr/lib64"
  if [[ -f "$F41_MESA_DIR/vulkan/libvulkan_virtio.so" && -f "$F41_MESA_DIR/vulkan/virtio_icd.aarch64.json" ]]; then
    # Install Mesa Venus guest Vulkan ICD (virtio_gpu) and mask physical-only Mali ICD/WSI layer inside VM
    sudo cp -a "$F41_MESA_DIR/vulkan/libvulkan_virtio.so" "$WORKDIR/dst_p2/usr/lib/libvulkan_virtio.so"
    sudo mkdir -p "$WORKDIR/dst_p2/usr/share/vulkan/icd.d"
    sudo cp -a "$F41_MESA_DIR/vulkan/virtio_icd.aarch64.json" "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/virtio_icd.aarch64.json"
    [[ -f "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/mali.json" ]] && sudo mv "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/mali.json" "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/mali.json.host_bak"
    [[ -c "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/panfrost_icd.aarch64.json" ]] && sudo rm -f "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/panfrost_icd.aarch64.json"
    [[ -c "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/panfrost_icd.armv8-a.lib32.json" ]] && sudo rm -f "$WORKDIR/dst_p2/usr/share/vulkan/icd.d/panfrost_icd.armv8-a.lib32.json"
    [[ -f "$WORKDIR/dst_p2/usr/share/vulkan/implicit_layer.d/VkLayer_window_system_integration.json" ]] && sudo mv "$WORKDIR/dst_p2/usr/share/vulkan/implicit_layer.d/VkLayer_window_system_integration.json" "$WORKDIR/dst_p2/usr/share/vulkan/implicit_layer.d/VkLayer_window_system_integration.json.host_bak"
  fi
fi

if [[ -e "$WORKDIR/dst_p2/usr/lib/libGL.so.1" && ! -e "$WORKDIR/dst_p2/usr/lib/libGL.so.1.host_bak" ]]; then
  sudo mv "$WORKDIR/dst_p2/usr/lib/libGL.so.1" "$WORKDIR/dst_p2/usr/lib/libGL.so.1.host_bak"
  sudo rm -f "$WORKDIR/dst_p2/usr/lib/libGL.so"
fi

sudo sed -i 's/DP|HDMI|DSI|eDP/DP|HDMI|DSI|eDP|Virtual/' "$WORKDIR/dst_p2/usr/lib/autostart/common/111-sway-init"
sudo sed -i 's/systemctl unmask essway.service/true # masked by portmaster-qemu-bench/' "$WORKDIR/dst_p2/usr/lib/autostart/common/111-sway-init"

sudo mkdir -p "$WORKDIR/dst_p2/usr/lib/systemd/system/sway.service.d" "$WORKDIR/dst_p2/usr/lib/systemd/system/local-fs.target.wants"
sudo tee "$WORKDIR/dst_p2/usr/lib/systemd/system/sway.service.d/99-pm-bench.conf" >/dev/null <<EOF
[Service]
Environment=WLR_DRM_DEVICES=/dev/dri/card0
Environment=WLR_NO_HARDWARE_CURSORS=1
Environment=LIBGL_DRIVERS_PATH=/usr/lib/dri
Environment=GBM_BACKENDS_PATH=/usr/lib/gbm
EOF

sudo ln -sf ../sway.service "$WORKDIR/dst_p2/usr/lib/systemd/system/multi-user.target.wants/sway.service"

sudo tee "$WORKDIR/dst_p2/usr/lib/systemd/system/pm-mounts.service" >/dev/null <<EOF
[Unit]
Description=Mount /storage (vda3) and /storage/roms (vdb exFAT)
DefaultDependencies=no
Before=local-fs.target systemd-tmpfiles-setup.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/bin/sh -c "modprobe exfat 2>/dev/null || true; mkdir -p /storage && mount -t ext4 -o noatime /dev/vda3 /storage && mkdir -p /storage/roms && (mount -t exfat -o umask=000 /dev/vdb /storage/roms || true)"

[Install]
WantedBy=local-fs.target
EOF
sudo ln -sf ../pm-mounts.service "$WORKDIR/dst_p2/usr/lib/systemd/system/local-fs.target.wants/pm-mounts.service"

VPAD_BIN="$BENCH_DIR/pm-vpad.aarch64"
[[ ! -f "$VPAD_BIN" && -f "$BENCH_DIR/r36s-vpad.aarch64" ]] && VPAD_BIN="$BENCH_DIR/r36s-vpad.aarch64"
if [[ -f "$VPAD_BIN" ]]; then
  sudo mkdir -p "$WORKDIR/dst_p2/usr/local/bin"
  sudo cp "$VPAD_BIN" "$WORKDIR/dst_p2/usr/local/bin/pm-vpad"
  sudo chmod 755 "$WORKDIR/dst_p2/usr/local/bin/pm-vpad"
fi

sudo tee "$WORKDIR/dst_p2/usr/lib/systemd/system/pm-vpad.service" >/dev/null <<EOF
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
sudo ln -sf ../pm-vpad.service "$WORKDIR/dst_p2/usr/lib/systemd/system/multi-user.target.wants/pm-vpad.service"

sudo mkdir -p "$WORKDIR/dst_p2/etc/systemd/system"
for svc in essway.service emustation.service; do
  sudo ln -sf /dev/null "$WORKDIR/dst_p2/etc/systemd/system/$svc"
done

sudo mkdir -p "$WORKDIR/dst_p3/.ssh" "$WORKDIR/dst_p3/roms" "$WORKDIR/dst_p3/.config/modules-load.d" "$WORKDIR/dst_p3/.config/system/configs" "$WORKDIR/dst_p3/.config/PortMaster" "$WORKDIR/dst_p3/.cache/services" "$WORKDIR/dst_p3/.cache/ssh"
sudo ln -sf /usr/config/SDL-GameControllerDB/gamecontrollerdb.txt "$WORKDIR/dst_p3/.config/PortMaster/gamecontrollerdb.txt"
cat ~/.ssh/id_ed25519.pub | sudo tee "$WORKDIR/dst_p3/.ssh/authorized_keys" >/dev/null
sudo chmod 700 "$WORKDIR/dst_p3/.ssh"
sudo chmod 600 "$WORKDIR/dst_p3/.ssh/authorized_keys"
printf 'SSH_ARGS=""\n' | sudo tee "$WORKDIR/dst_p3/.cache/services/sshd.conf" >/dev/null
printf 'ssh.enabled=1\nsystem.ssh.enabled=1\n' | sudo tee "$WORKDIR/dst_p3/.config/system/configs/system.cfg" >/dev/null
printf "uinput\nvirtio_gpu\nsnd_hda_intel\nzram\nexfat\n" | sudo tee "$WORKDIR/dst_p3/.config/modules-load.d/pm-bench.conf" >/dev/null

sync
sudo umount "$WORKDIR/sys" "$WORKDIR/src_p1" "$WORKDIR/dst_p2" "$WORKDIR/dst_p3"
sudo losetup -d "$SRC_LOOP" "$DST_LOOP"
trap - EXIT

echo "[6/6] Converting to read-only sys-golden.qcow2..."
qemu-img convert -f raw -O qcow2 -o cluster_size=65536 "$DST_IMG" "$BASEDIR/sys-golden.qcow2"
chmod 444 "$BASEDIR/sys-golden.qcow2" "$BASEDIR/ports-golden.qcow2"
rm -rf "$WORKDIR"
echo "Done! Golden artifacts ready in $BASEDIR (unpack PortMaster.zip on first boot if desired)."
