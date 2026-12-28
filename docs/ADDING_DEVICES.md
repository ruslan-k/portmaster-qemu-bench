# Adding New Handhelds & Custom Firmwares (CFW)

This test bench is **profile-driven**: every handheld + CFW pair is defined by a single folder under `profiles/<profile_id>/` containing:

1. `profile.env` — hardware specs, QEMU parameters, display resolution, DTB model string, microSD throttling, `SHADER_VALIDATOR`, `EXIT_HOTKEY`, `PROFILE_PREPARE_CMD` / `PROFILE_ENV_VARS`, guest OS paths, and virtual controller VID/PID.
2. `build-image.sh` — script that turns an official firmware `.img.gz` (or `.img.xz`) into read-only QEMU golden artifacts (`sys-golden.qcow2`, `ports-golden.qcow2`, `virt-device.dtb`, `Image`, `initramfs.img`) inside `~/pm-bench/base/<profile_id>/`.

Once those two pieces exist, `start-slot.sh`, `warm-poold.sh`, `session-ctl.sh`, `pool-run-mcp.sh`, and the MCP server automatically discover the new profile with **zero code changes**.

---

## Step-by-Step Workflow to Add Any Device + CFW

### 1. Inspect the Official Firmware Image First

Before writing `build-image.sh`, decompress the official CFW image and inspect its partition layout, init system, glibc version, and Mesa/display stack:

```bash
parted -s firmware.img unit s print
LOOP=$(sudo losetup -Pf --show firmware.img)
sudo mount -o ro "${LOOP}p2" /mnt/root   # or mount p1/SYSTEM squashfs for ROCKNIX/AmberELEC/Knulli
cat /mnt/root/etc/os-release
strings /mnt/root/usr/lib/libc.so.6 | grep "^GNU C Library"
ls -la /mnt/root/usr/lib/dri/ /mnt/root/usr/lib/libmali*
```

Pay attention to five key differences across handheld CFWs:

| Check | Why It Matters in QEMU |
|---|---|
| **Rootfs format** (`ext4` vs `SYSTEM` squashfs) | **Arch-R / ArkOS / muOS** use an `ext4` rootfs partition directly. **ROCKNIX / AmberELEC / Knulli (Batocera)** store the OS in a read-only `SYSTEM` / `batocera` squashfs file on FAT32 p1. Unpack that squashfs onto a 6 GB `ext4` partition (`vda2`) alongside a 2 GB `ext4` `/storage` (`vda3`) so QEMU boots it directly with the universal ALARM kernel! |
| **`systemd-fstab-generator` presence** | **Arch-R** and **ROCKNIX** strip `systemd-fstab-generator`, so `/etc/fstab` is ignored! Use a `Type=oneshot` early systemd service (`pm-mounts.service`, `DefaultDependencies=no`, `Before=local-fs.target`) that calls `modprobe exfat` and mounts `/dev/vda3 -> /storage` and `/dev/vdb -> /storage/roms` directly from devtmpfs. |
| **Mesa `virgl` vs `panfrost` / `libmali`** | Handheld CFWs compile Mesa without `virgl` (e.g. `panfrost` only) or ship proprietary `libmali.so` (which requires real Mali hardware). Replace the DRI/EGL/GBM driver with a glibc-compatible ARM64 Mesa build containing `virtio_gpu_dri.so` (Fedora 41 `aarch64` Mesa 25.0.7 is built against glibc 2.40 — forward-compatible with Arch-R glibc 2.40 and ROCKNIX glibc 2.44!). Hide desktop `/usr/lib/libGL.so.1` so ports missing `gl4es` fail accurately. |
| **Display server, init & hotkeys** | QEMU `virtio-gpu-gl-pci` exposes connector `Virtual-1`. Wayland CFWs (Arch-R / ROCKNIX) patch `111-sway-init` to match `*Virtual*` and set `WLR_DRM_DEVICES=/dev/dri/card0`. Direct KMS/DRM or BusyBox CFWs (muOS / CrossMix / ArkOS) set `GUEST_WAYLAND_DISPLAY=""`, `PROFILE_ENV_VARS="SDL_VIDEODRIVER=kmsdrm"`, `PROFILE_PREPARE_CMD="killall frontend ..."`, and `EXIT_HOTKEY="GUIDE START"` in `profile.env`. |
| **GPU Shader Validator (`SHADER_VALIDATOR`)** | Set `SHADER_VALIDATOR="malioc:Mali-G31"` / `"malioc:Mali-G52"` for Mali SoCs, `"glslang:es"` for strict PowerVR GE8300 GLSL ES validation (A133P), `"glslang"` for Adreno (SM8250), or `"none"` to skip. |
| **Target `MAX_GLIBC_VER` & `virtio-serial`** | Record the CFW's glibc version as `MAX_GLIBC_VER` in `profile.env` (e.g. `2.40` Arch-R, `2.38` ROCKNIX, `2.36` muOS, `2.33` CrossMix) so `pm_lint_port(source_path, profile=...)` catches incompatible ARM64 binaries statically. Inside the guest image, ensure `pm-vpad` starts on boot with access to `/dev/uinput` and `/dev/virtio-ports/org.portmaster.vpad` (or `/sys/class/virtio-ports`) for `< 1 ms` Zero-SSH input. |
| **Device Tree model (`/proc/device-tree/model`)** | PortMaster's `device_info.txt` and CFW hardware quirks identify the handheld from `/proc/device-tree/model`. Dump QEMU's DTB (`-M virt,dumpdtb=virt.dtb`), decompile with `dtc`, patch `model = "<Exact Device Model>";`, and recompile to `virt-device.dtb`. |

### 2. Create `profiles/<profile_id>/profile.env`

Pick a unique `SSH_PORT_BASE` (e.g. `2400`, `2500`, `2600` — spaced by 100 so multiple device warm-pools can run concurrently on the same host without port collisions!):

```bash
mkdir -p profiles/mydevice-mycfw
cp profiles/templates/rk3566-rocknix.env profiles/mydevice-mycfw/profile.env
# Edit QEMU_CPU, QEMU_SMP, QEMU_RAM_MB, HOST_CORES_PER_SLOT, HOST_CORE_OFFSET,
# DISPLAY_WIDTH, DISPLAY_HEIGHT, DTB_MODEL, SHADER_VALIDATOR, EXIT_HOTKEY, SSH_PORT_BASE, GUEST_*
```

### 3. Build Golden Images & Enable Warm-Pool

```bash
# 1. Build ~/pm-bench/base/<profile_id>/{sys-golden.qcow2,ports-golden.qcow2,virt-device.dtb,Image,initramfs.img}
./profiles/mydevice-mycfw/build-image.sh /path/to/firmware.img.gz ~/pm-bench/downloads/ArchLinuxARM-aarch64-latest.tar.gz

# 2. Start its dedicated systemd warm-pool service (runs alongside existing profiles!)
systemctl --user enable --now portmaster-warm-poold@mydevice-mycfw.service

# 3. Verify via MCP
# Call pm_list_profiles -> shows your new profile with golden_images_ready: true and warm_ready_slots > 0
# Call pm_session_start with profile: "mydevice-mycfw"
```

---

## Hardware-Twin Fingerprinting & Host Auto-Calibration

> **Configuration separation rule:** commit only immutable physical device specs into Git (`profiles/<device>/fingerprint.json`, `profile.env`, `build-image.sh`). Host-specific CPU quotas (`cpu.max`) and adjusted `QEMU_RAM_MB` are generated locally in `~/.cache/portmaster-bench/<host-id>/<device>-<profile-hash>.cal.env` and automatically sourced by `host/start-slot.sh`. Editing `QEMU_CPU`, `KERNEL_APPEND`, `QEMU_VIRGL_BLOB`, `fingerprint.json`, or rebuilding QEMU automatically invalidates stale calibration caches.

### Step A: Capture `fingerprint.json` from the Physical Handheld

Ensure the handheld is charged, cool (not thermal-throttling), running its standard performance governor, with its normal exFAT microSD card inserted.

**Option 1 — Handheld with Wi-Fi / USB SSH (e.g. RG Vita PRO, ROCKNIX, muOS):**
```bash
# Compiles static ARM64 guest/pm-probe.c, pauses the CFW frontend briefly (~15-20s),
# captures CPU clusters, idle RAM/ZRAM, microSD I/O, ABI/GLIBC & gamepad, and restores frontend.
./host/capture-fingerprint.sh \
  --ssh root@192.168.1.50 \
  --out profiles/<device>/fingerprint.json
```

**Option 2 — Offline Handheld without Wi-Fi (e.g. stock R36S):**
```bash
# 1. Build a standalone offline PortMaster zip:
./host/build-probe-port.sh /tmp/PMProbe.zip

# 2. Unpack PMProbe.sh + pmprobe/ into /roms/ports/ on the handheld microSD.
# 3. Launch "PMProbe" from PortMaster (~15-20s), then copy ports/pmprobe/fingerprint.json
#    into profiles/<device>/fingerprint.json.
```

### Step B: Run Closed-Loop Calibration on Your Worker Host

```bash
# Solves sub-frame 4ms (4000 us) per-cluster cgroup v2 cpu.max quotas via Amdahl's Law
# weighted harmonic mean + damped secant iterations, auto-computes QEMU -m minus UMA_VRAM_TAX_MB,
# sets microSD throttle-group, writes ~/.cache/portmaster-bench/<host-id>/<device>-<hash>.cal.env,
# and verifies tolerances:
./host/calibrate-slot.py --profile <device> --preset game_engine --verify

# Or invoke directly from an AI agent via MCP:
# pm_calibrate_profile(profile="<device>", preset="game_engine", verify=True)
```

Available workload presets:
- `game_engine` (default, Amdahl harmonic mean across INT / NEON / MEM + `pm-probe-2.0` SoftMMU `ptr_chase` / JIT `indirect` / Box2D `fp_phys`) — prevents fast host L3 `mem_mbps` from masking slow TCG NEON and causing false throttling.
- `balanced` (`0.50 INT / 0.30 NEON / 0.20 MEM`) — general-purpose calibration.
- `vector_heavy` (`0.25 INT / 0.55 NEON / 0.20 MEM`) — software renderers, audio mixers, SIMD-heavy games.
- `logic_heavy` (`0.70 INT / 0.15 NEON / 0.15 MEM`) — GML, Lua, Mono, and script-heavy VMs.

### Step B.1: v4.6–v4.10 Performance, Mali-Strict & Telemetry Defaults for New Profiles

When creating a new `profile.env`, keep these defaults enabled (already synced into `profiles/templates/*.env`):
- **`KERNEL_APPEND`:** add `mitigations=off nosoftlockup` (disables ARM64 KPTI page-table switches in TCG SoftMMU; on Arch/ROCKNIX systemd images you can also add `audit=0 nowatchdog`, while Ubuntu-based `systemd 255` images should omit `audit=0 nowatchdog`).
- **VirGL zero-copy & Vulkan Venus (`QEMU_VIRGL_BLOB="1"` / `QEMU_VIRGL_VENUS="1"`):** enables host-visible `virgl` blob resources over shared `memfd` for zero-copy uploads. For **Vulkan Venus** profiles (`QEMU_VIRGL_VENUS="1"`, e.g. `rgvitapro-rocknix`), inject glibc-matched `libvulkan_virtio.so` + `virtio_icd.aarch64.json` into the guest image and mask physical-only `mali.json` and `VkLayer_window_system_integration.json` (`-> .host_bak`) so Mesa Venus initializes cleanly (`build-image.sh` handles this automatically when `$F41_MESA_DIR/vulkan/` is present).
- **Default Mali strictness (`PM_MALI_STRICT="1"`):** automatically enabled by `session-ctl.sh` on all profiles with `MALI_CORE="Mali*"` (set `PM_MALI_STRICT="0"` explicitly on Adreno/Snapdragon templates like `sm8250-rocknix.env`). Masks VirGL/Venus `S3TC`/`DXT`/`BPTC`/`RGTC`/`LATC` extensions, `GL_COMPRESSED_TEXTURE_FORMATS`, Vulkan `textureCompressionBC` & BC1..BC7 format properties, clamps `GL_MAX_TEXTURE_SIZE`/`maxImageDimension2D`, and rejects `eglBindAPI(EGL_OPENGL_API)` unless `PM_ALLOW_DESKTOP_GL=1`.
- **Host-optimized QEMU binary (`./host/build-qemu-turbo.sh --pgo --bolt`):** builds `-O3 -march=native --enable-lto` + optional 2-stage PGO + optional LLVM BOLT (`--reorder-blocks=ext-tsp --hugify`) QEMU 10.2.2 with **2-way set-associative `CPUJumpCache`** (`TB_JMP_CACHE_BITS=14`, 32,768 entries), larger dynamic SoftMMU TLB, optional `PM_FAST_FPU=1`, and lazy on-demand `glReadPixels`, auto-detected by `host/start-slot.sh` (verify after rebuilds via `./host/run-golden-corpus.sh`).
- **Automatic dual-arch GLES/Vulkan & ext4 profiling (`guest/pm-glstats.c`):** preloaded via `$PLATFORM` (`aarch64` + `v8l`/`v7l`/`armv7l` `armhf`, auto-scrubbed for `box64`/`box86` internal loaders; opt out via `PM_DISABLE_GLSTATS=1`) to capture `draw_calls_avg`, `fbo_switches_avg` (GLES FBOs + Vulkan render passes), unmapped `estimated_uma_vram_mb` / `UMA_OOM_RISK`, `VIEWPORT_CLIP_RISK`, `DESKTOP_GL_CONTEXT_RISK`, `CASE_MISMATCH_ENOENT`, and Vulkan `vkQueuePresentKHR` FPS/frametime fallback.
- **Physical hardware cross-check & A/B diffs:** run `./host/hw-ssh-run.sh --ssh root@<ip> --glstats --telemetry-out hw.json -- "<cmd>"` on a physical handheld and feed `vm_close.json` + `hw.json` into `./host/calibrate-slot.py --compare-hw vm_close.json hw.json` to verify real Mali UMA overhead and FPS scaling. Use `pm_session_close(..., baseline_report="latest")` (or `./host/analyze-media.py diff_reports base.json cur.json`) for automated A/B `regression_diff` tracking (ring-buffer keeps latest 10 session reports + `*.latest.json`).
- **Headless Radeon iGPU stability & 4-profile HugePages (`sudo ./host/tune-host-zen4.sh`):** allocates `3072 × 2 MiB` (6 GiB) HugePages so all 4 warm-pool profiles (`rgvitapro-rocknix`, `tsps-spruce`, `h700-muos`, `r36s-archr`) stay on HugePages concurrently, tunes `sched_cfs_bandwidth_slice_us=1000`, unlocks `EPP=performance`, and sets Radeon DPM `profile_standard` to eliminate idle clock dips on `frametime_p99_ms`.
- **Shared read-only `.squashfs` runtime cache & official manifest (`./host/make-runtimes-disk.sh --fetch popular` or `<dir_with_squashfs>`):** downloads and MD5-verifies official PortMaster runtimes from `host/runtimes-manifest.json` (`weston_pkg_0.2`, `frt_3.5.2`, `godot_4.3`, `gmtoolkit`, `dotnet-8.0.12`, `mono`, `pyxel`, `zulu17`) and packs them rootlessly (`mkfs.ext4 -d`) into `~/pm-bench/port-disks/runtimes-cache.qcow2`, attached read-only (`readonly=on,serial=PM_RUNTIMES`) across all warm slots and auto-symlinked into `$controlfolder/libs/`.
- **Offline guest sandbox (`restrict=on`) & lazy warm-pool auto-rotation (`boot.sig`):** `start-slot.sh` defaults to `-netdev user,...,restrict=on` (set `PM_ALLOW_NET=1` to opt out) and records `$WORKDIR/boot.sig` (`mtime:size` hash of `profile.env`, `.cal.env`, `runtimes-cache.qcow2`, QEMU binary, and golden images) so `warm-poold.sh` smoothly rotates stale idle `READY` slots one by one without disrupting active sessions.

### Step C: Calibration Verification Criteria (`--verify`)

| Check | Target Tolerance | Notes |
|---|---|---|
| **CPU cluster score** | Within **±7%** of physical `fingerprint.json` (or `fidelity_ratio >= 0.85`) | If host TCG is slower than the physical core (`S_unthrottled < S_target`), quota stays `max` and `calibration_fidelity` (`η`) is surfaced in MCP responses (`recommend_hardware_ssh: true` when `η < 0.75`). |
| **Idle `MemAvailable`** | Within **±32 MiB** of `target_mem_avail_idle_mb - UMA_VRAM_TAX_MB` | `UMA_VRAM_TAX_MB` defaults to ~`200` (480p), `350` (720p), or `700` (1080p) and can be overridden in `profile.env`. |
| **microSD exFAT I/O** | Within **±12%** of `storage_ports` after `drop_caches` | Derived directly from `seq_read_bps`, `seq_write_bps`, and `rand_4k_iops`. |
| **Static GLIBC lint** | `pm_lint_port(source_path, profile="<device>")` | Reads conservative `MAX_GLIBC_VER` from `profile.env` / templates first (falling back to `abi.max_glibc` in `fingerprint.json`), so fresh CFW snapshots never silently weaken backward compatibility checks. |

---

## Concrete Recipes for Popular Handhelds & Firmwares

Ready-to-adapt `.env` templates live in [`profiles/templates/`](../profiles/templates/).

### 1. R36S / Powkiddy RGB20S / Anbernic RG351MP — RK3326 (`r36s-archr`, Included & Live-Verified)

- **Hardware:** 4× Cortex-A35, Mali-G31 MP2, 1 GB RAM (`768M` UMA in QEMU + `1G` ZRAM), `640×480` 4:3.
- **CFW Variants:**
  - **Arch-R** (`profiles/r36s-archr/`): `ext4` rootfs on p2 + `/storage` on p3, Wayland/Sway 1.11 + PipeWire, `root` user (`HOME=/storage`), PortMaster in `/storage/roms/ports/PortMaster`.
  - **ArkOS** (Ubuntu 19.10/20.04 `arm64`, glibc 2.30–2.31): Uses `ark` user (UID 1000, `HOME=/home/ark`), `ports` at `/roms/ports` (or `/roms2/ports`), **DRM/KMS (no Sway)**, proprietary `libmali-bifrost`. To virtualize ArkOS in QEMU: install Ubuntu `arm64` `libgl1-mesa-dri` (`virgl`) + `libegl-mesa0` + `libgles2-mesa`, remove `libmali` symlinks, set `GUEST_WAYLAND_DISPLAY=""`, and set `GUEST_USER="ark"` (screen capture works out-of-the-box on KMS via host-local `vnc.sock` with zero SSH or `fbgrab` needed!).
  - **AmberELEC** (LibreELEC/squashfs fork, `SYSTEM` squashfs on p1): Unpack `SYSTEM` to `ext4` just like ROCKNIX, mask `emustation.service`, swap `libmali` for glibc-matched Mesa `virgl`, set `GUEST_PORTS_DIR="/storage/roms/ports"`.

### 2. Anbernic RG Vita PRO — RK3576 (`rgvitapro-rocknix`, Included & Live-Verified)

- **Hardware:** Rockchip RK3576 (4× Cortex-A53 @ 1.8 GHz + 4× Cortex-A72 @ 2.2 GHz), Mali-G52 MC3 @ 950 MHz (~2.85 GPix/s), 4 GB LPDDR4X (`3328M` UMA on 2 MiB HugePages), `1920×1080` 16:9 IPS/OLED.
- **Asymmetric big.LITTLE & 1:1 Performance Tuning (`v4.1.0`):**
  - `build-image.sh` patches `capacity-dmips-mhz = <0x1e5>` (485) on `cpu@0..3` and `<0x400>` (1024) on `cpu@4..7` in `virt-device.dtb` so ROCKNIX enables true Linux EAS scheduling (`cat /sys/devices/system/cpu/cpu*/cpu_capacity`).
  - `host/pin-biglittle.sh` pins `vCPU 4..7` 1:1 to 4 exclusive physical host cores (`4,5,6,7`, first SMT thread only, no quota), puts each little `vCPU 0..3` in its own rootless threaded cgroup v2 (`cpu.max = 1920 4000`, 48% on a sub-frame 4 ms period), and isolates QEMU/VirGL helper threads onto free physical cores so vCPU SMT siblings remain 100% idle.
  - Run `sudo ./host/tune-host-zen4.sh` once per boot on x86_64 hosts to enable 2 MiB HugePages (`QEMU_USE_HUGEPAGES=1`), `EPP=performance`, and Radeon `profile_standard` DPM stability.
  - Enables `QEMU_TB_SIZE_MB="2048"`, Vulkan Venus (`QEMU_VIRGL_VENUS="1"` → `cap set 4`), `SHADER_MAX_FRAG_CYCLES="18"` (`fillrate_bottleneck_1080p_risk` in `malioc --format json`), and optional Radeon fillrate capping via `PM_GPU_DPM=low` (drops Nine Sols to `36–40 FPS` worst-case fillrate mode).
- **Double-JIT (`box64`/`box86`) Final FPS Sign-Off:** See [`profiles/templates/rgvitapro-hardware-ssh.env`](../profiles/templates/rgvitapro-hardware-ssh.env) for deploying `pm-vpad` onto a Wi-Fi-connected physical RG Vita PRO or RK3576/RK3588 KVM SBC (e.g. Radxa ROCK 4D) when benchmarking x86-on-ARM double-JIT games.
- **CFW:** Official **ROCKNIX RK3576** (`ROCKNIX-RK3576.aarch64-*.img.gz`).
- **Key ROCKNIX Details (handled automatically by `profiles/rgvitapro-rocknix/build-image.sh`):**
  - Unpacks `p1/SYSTEM` squashfs (`glibc 2.44`) to `ext4` `vda2`, mounts `vda3 -> /storage` and `vdb -> /storage/roms` via `pm-mounts.service` (with `modprobe exfat`).
  - Masks `essway.service` + `emustation.service` and enables `sway.service` directly in `multi-user.target.wants` so Sway boots standalone at `1920×1080`.
  - Patches `/usr/lib/autostart/common/111-sway-init` (`DP|HDMI|DSI|eDP` -> `DP|HDMI|DSI|eDP|Virtual`) and sets `DTB_MODEL="Anbernic RG Vita Pro"` (triggers ROCKNIX's real `quirks/devices/Anbernic RG Vita Pro/`).
  - Configures `pm-vpad` as a 1:1 USB **Xbox 360 Controller** (`VPAD_LAYOUT=xbox`, `VPAD_BUS=usb`, `045e:028e`, analog `ABS_Z`/`ABS_RZ` triggers, `BTN_MODE`/`GUIDE`, `VPAD_WIDTH=1920`, `VPAD_HEIGHT=1080`, direct `virtio-serial` `org.portmaster.vpad` + `/run/pm-vpad.fifo`) and symlinks `/storage/.config/PortMaster/gamecontrollerdb.txt -> /usr/config/SDL-GameControllerDB/gamecontrollerdb.txt`.
  - Enables `ssh.enabled=1` in `/storage/.config/system/configs/system.cfg` for control-plane ops (`start`, `patch`, `exec`, `inspect`, `checkpoint`, `teardown_audit`); active gameplay (`step` with `telemetry="fast"`) runs 100% Zero-SSH via `virtio-serial` + `vnc.sock` + `qmp.sock` + `audio.wav`.

### 3. Powkiddy RGB30 / X55 & Anbernic RG353M/V/P — RK3566 (`profiles/templates/rk3566-rocknix.env`)

- **Hardware:** 4× Cortex-A55 (`-cpu cortex-a55 -smp 4`), Mali-G52, 1 GB RAM (`896M` UMA in QEMU) or 2 GB RAM (X55 -> `1536M`).
- **Displays:** `720×720` 1:1 (RGB30), `1280×720` 16:9 (X55), `640×480` 4:3 (RG353 series).
- **CFW:** **ROCKNIX RK3566** (`ROCKNIX-RK3566.aarch64-*-Generic.img.gz`).
- **How to build:** Identical to `profiles/rgvitapro-rocknix/build-image.sh`! Simply copy `profiles/rgvitapro-rocknix/build-image.sh`, point it at `ROCKNIX-RK3566.aarch64-*-Generic.img.gz`, and set `DTB_MODEL="Powkiddy RGB30"` (or `"Powkiddy x55"` / `"Anbernic RG353M"`), `DISPLAY_WIDTH=720`, `DISPLAY_HEIGHT=720`.

### 4. Anbernic RG35XX Plus / H / SP / RG40XX — Allwinner H700 (`h700-muos`, Included & Live-Verified + `rg40xxh-rocknix` template)

- **Hardware:** 4× Cortex-A53 (`-cpu cortex-a53 -smp 4`), Mali-G31 MP2, 1 GB LPDDR4 (`0 MiB` ZRAM hard-OOM ceiling, narrow `~540–577 MB/s` RAM bandwidth, `64 MiB` CMA on muOS / `32 MiB` on mainline), `640×480` 4:3 (`720×720` on RG CubeXX).
- **CFW Variants:**
  - **muOS** (`profiles/h700-muos/`, Included & Live-Verified): Rootless `podman` KMSDRM + ALSA builder (`profiles/h700-muos/build-image.sh`) matching real `sun50iw9` muOS (`4×A53 @ 1.8 GHz`, `0 MiB` ZRAM/swap, `/mnt/sdcard/ROMS/Ports` + `/mnt/mmc/ROMS/Ports` symlink, `GUIDE+START` exit hotkey, `23.3/11.9 MB/s` microSD, measured `muOS-Input-Source 0x0001:0x0001` uinput, self-contained PortMaster `control.txt`).
  - **Mainline ROCKNIX / Knulli on RG40XX H** (`profiles/templates/rg40xxh-rocknix.env` + `rg40xxh-rocknix.fingerprint.json`): Worst-case `1.416 GHz` mainline H700 profile (`0 MiB` ZRAM, `/storage/roms/ports`, measured `H700 Gamepad 0x484b:0x14df`).

### 5. TrimUI Smart Pro / Brick — Allwinner A133P (`profiles/templates/a133p-crossmix.env`)

- **Hardware:** 4× Cortex-A53 (`-cpu cortex-a53 -smp 4`), PowerVR GE8300 (GLES 3.2), 1 GB RAM (`896M` UMA), `1280×720` 16:9 (Smart Pro) or `1024×768` 4:3 (Brick).
- **CFW Variants:**
  - **CrossMix-OS** (layered on stock Tina Linux / Debian-derived `arm64` userspace, `glibc 2.33–2.36`, `libPVR`/IMG driver, PortMaster at `/mnt/SDCARD/Data/ports`).
    - **QEMU tips:** Extract stock rootfs (or use **Knulli A133P** `batocera` squashfs for an easier mainline-compatible rootfs!), replace PowerVR `libGLESv2`/`libEGL` with Debian Bookworm (`glibc 2.36`) Mesa `virgl`, and test strictly with `glslangValidator` (note: PowerVR GE8300 is stricter than Mesa on uninitialized `out` variables and GLSL ES precision qualifiers!).
  - **NextUI / PakUI** (TrimUI Brick): Minimal KMS/SDL2 environment — same Mesa `virgl` substitution applies.

### 6. Retroid Pocket 5 / Mini / Flip 2 / Odin 2 — Snapdragon SM8250 / SM8550 (`profiles/templates/sm8250-rocknix.env`)

- **Hardware:** Octa-core Kryo (`-cpu cortex-a76 -smp 8`, or `-cpu max,pauth=off,sve=off` for ARMv8.2+ without software QARMA5 Pointer Authentication overhead), Adreno 650/740 (`SHADER_VALIDATOR="glslang"`), 8 GB RAM (`4096M` in QEMU), `1920×1080` 16:9 OLED (`1280×960` on RP Mini).
- **CFW:** **ROCKNIX SM8250 / SM8550** (`ROCKNIX-SM8250.aarch64-*.img.gz`).
- **How to build:** Identical to `profiles/rgvitapro-rocknix/build-image.sh`! Unpack `p1/SYSTEM` squashfs, overlay Fedora 41 `aarch64` Mesa `virgl`, patch `111-sway-init` for `Virtual`, set `DTB_MODEL="Retroid Pocket 5"`, `DISPLAY_WIDTH=1920`, `DISPLAY_HEIGHT=1080`, `QEMU_RAM_MB=4096`.

---

## Troubleshooting New Profiles

| Symptom | Root Cause & Fix |
|---|---|
| `Job dev-vda3.device/start running (1min 30s)` | Systemd `.mount` unit waits for `udev` before `local-fs.target`. Replace `.mount` units with a `Type=oneshot` `pm-mounts.service` mounting directly from devtmpfs. |
| Sway exits with `Failed to open device: '/dev/dri/card'` | CFW's `111-sway-init` only scans `DP|HDMI|DSI|eDP`. Add `Virtual` to the connector filter and set `WLR_DRM_DEVICES=/dev/dri/card0`. |
| `GL renderer: softpipe` or `No mali devices found` | CFW's Mesa lacks `virgl` or its `libEGL.so.1`/`libGLESv2.so.2` are `libmali` wrapper stubs (as on ROCKNIX RK3576!). Replace `/usr/lib/{libgallium*,libEGL_mesa*,libgbm*,dri/,gbm/}` AND `libglvnd` (`libEGL.so.1`, `libGLESv2.so.2`, `libGLESv1_CM.so.1`, `libGLdispatch.so.0`) with glibc-compatible ARM64 Mesa+libglvnd, and ensure `/usr/lib64 -> lib` exists if built on Fedora. |
| `mount: unknown filesystem type 'exfat'` | Load the kernel module (`modprobe exfat`) before mounting `/dev/vdb` in `pm-mounts.service`. |
| `QMP screendump error: no surface` | Normal for `virtio-gpu-gl-pci` + `egl-headless` on Wayland direct scanout. `analyze-media.py` reads the framebuffer directly from QEMU's host-local `-vnc unix:$WORKDIR/vnc.sock` (~6–20 ms, zero SSH, works on both Wayland & KMS and even while paused!). |
| `input_transport: "ssh-fifo"` instead of `"virtio-serial"` | Ensure the guest runs `pm-vpad` (listening on `/dev/virtio-ports/org.portmaster.vpad` or `/dev/vport*`) and kernel has `virtio_console` (built-in on Arch Linux ARM `Image`). |
| `malioc` not found | Install Arm Performance Studio's `malioc` binary into `/usr/local/bin/malioc` inside `pm-lab` (optional). Without it, `analyze-media.py` automatically falls back to `glslangValidator`. |
| Control-plane SSH drops ~30s after boot on ROCKNIX | `rocknix-autostart.service` stops `sshd.service` unless `ssh.enabled=1` is present in `/storage/.config/system/configs/system.cfg`. Ensure `build-image.sh` writes `ssh.enabled=1` into `p3/.config/system/configs/system.cfg` (needed for control-plane ops like `patch`/`inspect`/`checkpoint`; active gameplay itself uses zero guest SSH). |
