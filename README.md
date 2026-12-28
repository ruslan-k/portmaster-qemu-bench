# PortMaster QEMU Bench — Headless Handheld Virtualization + Warm-Pool + MCP Server

[![CI](https://github.com/ruslan-k/portmaster-qemu-bench/actions/workflows/ci.yml/badge.svg)](https://github.com/ruslan-k/portmaster-qemu-bench/actions/workflows/ci.yml)

A **1:1 headless QEMU + VirGL + Warm-Pool + MCP** testing framework for **PortMaster ARM64 ports**, enabling AI coding agents (Antigravity, Claude Code, Cursor) and developers to boot real handheld CFW images (**Arch-R**, **ROCKNIX**, **muOS**, **CrossMix**, **Knulli**, and more) inside isolated QEMU VMs with hardware-accelerated OpenGL ES (VirGL), live audio PCM analysis, gamepad + mouse + keyboard input injection, exFAT microSD throttling, and per-GPU GLES shader validation — with **instant sub-second slot claims** from a pre-warmed VM pool.

## Architecture

The bench cleanly separates the **Zero-SSH Real-Time Data Plane** (used on every interactive `step` during gameplay) from the **Control Plane** (used only for session setup, hot-patching, inspection, and checkpoints):

```mermaid
flowchart LR
  Agent["AI Agent / CLI (Antigravity / MCP)"] -->|"stdio JSON-RPC (pm_*)"| MCP["portmaster_bench_mcp.py\n(multi-threaded + lint_port.py)"]
  MCP -->|"SSH ControlMaster (remote worker)"| Host["Worker Host (Linux + GPU)\ndistrobox pm-lab"]

  subgraph Worker["Worker Host (/dev/shm tmpfs + NVMe CoW Cache)"]
    Host --> Ctl["session-ctl.sh + analyze-media.py\n(VNC capture, WAV RMS, QMP, Shaders)"]
    Host --> Pool["warm-poold.sh\n(systemd template per profile)"]
    Disks["NVMe Read-Only Cache\nport-disks/*.qcow2 & checkpoints/"] -.->|"0.1s CoW QMP SCSI hot-plug"| Slot1
    Disks -.->|"0.1s CoW QMP SCSI hot-plug"| Slot2
    Pool --> Slot1["/dev/shm CoW Slot\nR36S / Arch-R (640x480, cores 0..2)"]
    Pool --> Slot2["/dev/shm CoW Slot\nRG Vita PRO / ROCKNIX (1920x1080, 8 vCPU, cores 3..7)"]
    Slot1 -->|"egl-headless VirGL"| GPU["Host GPU (/dev/dri/renderD128)"]
    Slot2 -->|"egl-headless VirGL"| GPU
    Ctl <-->|"Zero-SSH Data Plane:\nvpad.sock (virtio-serial <4ms)\nvnc.sock (1080p frame ~6ms)\nqmp.sock (stop/cont 0.5ms)\naudio.wav (live HDA PCM)"| Slot2
    Ctl -.->|"Control Plane (SSH port 220x/230x):\nstart/patch/exec/inspect/checkpoint/teardown"| Slot2
  end
```

### Transport Breakdown (Where SSH Is vs. Isn't Used)

| Path | Transport | Latency / Overhead | When Used |
|---|---|---|---|
| **Gameplay Input** (Host → Guest) | **`virtio-serial`** (`vpad.sock` ↔ `/dev/virtio-ports/org.portmaster.vpad`) | **~1–4 ms**, **Zero SSH** | Every `pm_session_step`, `relaunch`, `close` (`ping`/`sync` verified; auto-falls back to SSH FIFO only for `wait_log` or legacy images) |
| **Screen Capture** (Guest → Host) | **Local Unix VNC** (`vnc.sock` direct VirGL readback) | **~6–20 ms**, **Zero SSH** | Every `capture` / storyboard `strip` / `compact` / `full` frame — works even while VM is paused! |
| **Bullet-Time & Hot-Plug** (Host ↔ QEMU) | **QMP Unix socket** (`qmp.sock`) | **0.3–0.5 ms** (`stop`/`cont`), **0.1 s** (`port_disk` SCSI) | `freeze_on_think`, `port_disk`, `savevm`/`loadvm` |
| **Live Audio PCM** (Guest → Host) | **Host `/dev/shm` WAV file** (`audio.wav`) | **~2 ms**, **Zero SSH** | Every `step`, `inspect audio`, `close` |
| **Guest Control Plane** (Host → Guest) | Guest `sshd` (`127.0.0.1:220x` / `230x`) | ~150–300 ms | **Skipped completely** in `step(..., telemetry="fast")`; used only for `start`, `patch`, `exec`, `inspect`, `disk_state` checkpoints, `wait_log`, and `teardown_audit` |
| **MCP Client → Worker Host** | Host SSH `ControlMaster` (persistent mux) | ~5–15 ms | Remote worker topology (e.g. workstation → GPU worker host) |

### Why Full `qemu-system-aarch64` + VirGL (and Native ARM64 KVM) Instead of `qemu-user-static`?

We empirically benchmarked the 8 GB **Nine Sols** Unity port (`960×540` → `1080p`, `UA_FRAME_LOCK=0`) on an **AMD Ryzen 7 H 255 / Radeon 780M** worker host across architectures:

| Setup | Animated Title FPS | `p50` Frame Time | Notes |
|---|---|---|---|
| `qemu-aarch64-static` + `radeonsi` | `1.2 FPS` (`llvmpipe`) | — | `qemu-user` drops AMDGPU DRM ioctls (`-25 ENOTTY`) |
| `qemu-aarch64-static` + `virpipe` (`vtest`) | `18.9–20.9 FPS` | `~50 ms` (`12` hitches/s) | `SIGSEGV` with `UA_PRESENT_THREAD=1`; synchronous socket/SHM copies |
| `qemu-system-aarch64` v3.2 (4 vCPU) | `14–16 FPS` | `~65 ms` | Under-provisioned TCG threads |
| `qemu-system-aarch64` v3.3 (8 vCPU, SMT-shared) | `24.4–28.6 FPS` | `34.5 ms` (`0` hitches/s) | Better, but TLB/SMT contention |
| **`qemu-system-aarch64` v4.1 (RK3576 1:1: 2 MiB HugePages + `tb-size=2048` + `EPP=performance` + 1:1 non-SMT A72 cores + DTB `485/1024` + Venus)** | **`52.9–63.9 FPS`** | **`15.5–18.7 ms` (`0` hitches/s)** | **Matches real RG Vita PRO (50–60 FPS) on x86_64 TCG!** |
| Same v4.1 + `PM_GPU_DPM=low` (Radeon 780M capped to min DPM) | **`35.8–40.1 FPS`** | **`25.0–27.8 ms`** | Strict worst-case Mali-G52 MC3 1080p fillrate stress mode |

For heavy **double-JIT (`box64`/`box86`)** ports or true native speed, `host/start-slot.sh` automatically switches to **`-accel kvm -cpu host`** on ARM64 Linux hosts with `/dev/kvm`, and `profiles/templates/rgvitapro-hardware-ssh.env` documents running final FPS sign-off over Wi-Fi SSH on physical hardware.

## Included & Verified Device Profiles

| Profile ID | Handheld & SoC | CFW | CPU / RAM (QEMU) | Display | Shader Validator / Exit Hotkey | Status |
|---|---|---|---|---|---|---|
| **`rgvitapro-rocknix`** | **Anbernic RG Vita PRO** (RK3576) | **ROCKNIX** | `4× A53 + 4× A76 (FEAT_LSE, 1:1 exclusive cores, empty SMT)`, `3248 MiB`, 2M HugePages, `tb-size=2048`, Venus, `22.3/21.3 MB/s` microSD | `1920×1080` (16:9) | `malioc:Mali-G52` (≤18 cyc 1080p budget) / `SELECT+START` | **Verified live + physical `fingerprint.json` (`znver4-LTO+PGO+BOLT`, `η_1T=0.578 / η_MT=0.378`, `Laika` title `75 FPS` / `Wasteland_01_01` `11.0–12.5 FPS` @ `106.7 TB inv/s`, `vulkan_venus_strict` PASS)** |
| **`tsps-spruce`** | **TrimUI Smart Pro S** (Allwinner A523) | **spruceOS 4.7.0** | `4× Cortex-A55` (`cpu4..7 @ 1992 MHz`, 1:1 exclusive cores `4..7`, helpers on `0–3,8–11`, `3252/4000` 4ms cgroup on `znver4-LTO+PGO+BOLT`), `688 MiB` + `481 MiB` ZRAM + `1 GiB` swapfile, VirGL blob zero-copy, direct KMSDRM + ALSA | `1280×720` (16:9) | `malioc:Mali-G57` / `SELECT+START` | **Verified live + 1:1 Amdahl calibrated (`η=1.000`, `6.04%` CPU err, `+11 MiB` RAM err, `verified: true`)** |
| **`r36s-archr`** | **R36S** (Rockchip RK3326) | **Arch-R 3.3.1** | `4× Cortex-A35` (1:1 exclusive cores `4..7`, helpers on `0–3,8–11`), `816 MiB` UMA + `1 GiB` ZRAM (`65.4/27.6 MB/s` microSD) | `640×480` (4:3) | `malioc:Mali-G31` / `SELECT+START` | **Verified live + 1:1 calibrated (`η = 0.966`, `3.39%` CPU err, `-5 MiB` RAM err, `AOT 1.00× / JIT 1.02×`, `verified: true`, `armhf` corpus PASS)** |
| **`h700-muos`** | **Anbernic RG35XX H / SP / RG40XX** (Allwinner H700 / `sun50iw9`) | **muOS** (`kmsdrm`) | `4× Cortex-A53` (1:1 exclusive cores `4..7`, helpers on `0–3,8–11`), `832 MiB` UMA + **`0 MiB` ZRAM** (hard-OOM, `23.3/11.9 MB/s` microSD, `muOS-Input-Source 0x0001:0x0001`, `/mnt/sdcard/ROMS/Ports`) | `640×480` (4:3) | `malioc:Mali-G31` / `GUIDE+START` | **Verified live + 1:1 calibrated (`η 0.578 → 0.785`, `RAM -15 MiB`, `verified: true`, `zram=0`, `strict_input`, `profile-tcg`)** |
| `rg40xxh-rocknix` *(template)* | Anbernic RG40XX H (H700 Mainline @ `1.42 GHz`) | ROCKNIX / Knulli (`kmsdrm`) | `4× Cortex-A53`, `768 MiB` + `0 MiB` ZRAM, `H700 Gamepad 0x484b:0x14df` | `640×480` (4:3) | `malioc:Mali-G31` / `SELECT+START` | Template + physical `fingerprint.json` |
| `rk3566-rocknix` *(template)* | Powkiddy RGB30 / X55 / RG353 | ROCKNIX | `4× Cortex-A55`, `896 MiB` | `720×720` / `1280×720` | `malioc:Mali-G52` / `SELECT+START` | Template |
| `a133p-crossmix` *(template)* | TrimUI Smart Pro | CrossMix (`kmsdrm`) | `4× Cortex-A53`, `896 MiB` | `1280×720` | `glslang:es` (PowerVR strict) / `GUIDE+START` | Template |
| `sm8250-rocknix` *(template)* | Retroid Pocket 5 / Mini / Flip 2 | ROCKNIX | `8× Cortex-A76` big.LITTLE, `4096 MiB` HugePages, Venus | `1920×1080` | `glslang` (Adreno) / `SELECT+START` | Template |
| `rgvitapro-hardware-ssh` *(template)* | Physical RG Vita PRO / RK3576 KVM SBC | ROCKNIX (Hardware) | Native silicon over Wi-Fi SSH (`box64` final FPS checks) | `1920×1080` | `malioc:Mali-G52` (≤18 cyc) / `SELECT+START` | Template |

See **[`docs/ADDING_DEVICES.md`](docs/ADDING_DEVICES.md)** for a complete guide to adding any other handheld or custom firmware.

## Key Capabilities

- **True CFW Environments (Not Containers):** Boots real **Arch-R**, **ROCKNIX**, and KMS CFW userspace (`systemd` or BusyBox via `PROFILE_PREPARE_CMD` / `PROFILE_ENV_VARS`, `Sway` or `SDL_VIDEODRIVER=kmsdrm`, `PipeWire`, real `PortMaster` `control.txt` / `funcs.txt` / `gptokeyb` / `gptokeyb2`, patched `/proc/device-tree/model`, hidden `/usr/lib/libGL.so.1` to catch missing `gl4es`).
- **Hardware-Accelerated Headless VirGL + Auto Native ARM64 KVM:** Renders guest OpenGL ES 2.0/3.1 on the host GPU via `virtio-gpu-gl-pci` + `-display egl-headless,rendernode=/dev/dri/renderD128` over headless SSH; auto-enables `-accel kvm -cpu host` on ARM64 `/dev/kvm` hosts.
- **Instant Warm-Pool, Offline Sandbox (`restrict=on`), & Lazy `boot.sig` Auto-Rotation:** Each VM runs from thin CoW `qcow2` overlays inside `/dev/shm` tmpfs (`~50 MiB` per idle slot), pinned to isolated non-overlapping physical CPU core slices (`HOST_CORES_PER_SLOT` + `HOST_CORE_OFFSET` in `get-slot-cpus.sh`), with throttled exFAT `EASYROMS` virtual microSD (`ports.qcow2`), offline-first SLIRP sandboxing (`-netdev user,...,restrict=on`, blocking guest outbound internet/DNS while keeping incoming host SSH; opt-out via `PM_ALLOW_NET=1`), lease-holder TTL watchdogs, and automatic lazy rotation of stale idle `READY` slots in `warm-poold.sh` whenever `boot.sig` (`profile.env`, `.cal.env`, `runtimes-cache.qcow2`, `qemu-system-aarch64`, or golden images) changes.
- **Direct `< 1 ms` Input + Zero-SSH Capture:**
  - `virtio-serial` channel (`org.portmaster.vpad` ↔ `vpad.sock`) delivers gamepad, analog trigger, mouse, and keyboard actions straight to `pm-vpad` with **~1–4 ms RTT and zero guest SSH**, supporting millisecond simultaneous multi-finger timeline macros (`@0 stick L 32000 0`, `@150 tap A 220`, `@280 tap R2 120`, `@400 capture`).
  - Direct local Unix `vnc.sock` capture grabs full 1920×1080 VirGL `egl-headless` frames in **~6–20 ms** (zero SSH, zero guest CPU, works on Wayland & KMS and even while paused!).
- **Bullet-Time Pause-While-Thinking (`freeze_on_think: true`):** Uses QMP `stop` (~0.5 ms) / `cont` (~0.3 ms) to freeze the guest virtual clock while the LLM thinks — giving agents **0 ms effective reaction latency** during tight platforming and combat. Combined with `telemetry: "fast"`, an entire `step` executes with **100% zero SSH**.
- **Hybrid Checkpoints (`pm_session_checkpoint`):** Tries instant QMP VM RAM+device snapshots (`savevm`/`loadvm`) first, and transparently falls back on VirGL (`virgl is not yet migratable`) to persistent **`disk_state` checkpoints** (`~/pm-bench/checkpoints/<profile>/<name>.tar.gz`) preserving exFAT saves, compiled shader caches (`ua_progcache`, `UnityShaderCache`), and configs across sessions (`pm_session_start(..., checkpoint=...)`).
- **Instant 0.1s Multi-GB Port Hot-Plug (`host/make-port-disk.sh` + QMP `virtio-scsi-pci`) & Shared Read-Only `.squashfs` Runtime Cache (`host/make-runtimes-disk.sh`):** Build a read-only exFAT `.qcow2` once on host NVMe and attach a thin CoW overlay via `port_disk: "<name>"` in **< 0.2 seconds** with zero `/dev/shm` bloat (verified live with the **8.0 GB Nine Sols** Unity port on virtual RG Vita PRO!). Optionally pack PortMaster `*.squashfs` runtimes (`mono`, `godot`, `westonpack`, `python3`) rootlessly via `host/make-runtimes-disk.sh` into `port-disks/runtimes-cache.qcow2` — `start-slot.sh` attaches it read-only (`readonly=on,serial=PM_RUNTIMES`) across all warm slots and `guest_runtime.sh` auto-mounts `/mnt/pm-runtimes` and symlinks runtimes into `$controlfolder/libs/`.
- **Universal Virtual Gamepad + Triggers + Mouse + Keyboard (`guest/pm-vpad.c`):** Static ARM64 `uinput` daemon (`-Wall -Wextra -Werror` clean) supporting **Nintendo (`GO-Super Gamepad`)** and **1:1 Linux `xpad` Xbox 360 (`Microsoft X-Box 360 pad`, `045e:028e`, analog `ABS_Z`/`ABS_RZ` triggers, `ABS_HAT0X`/`Y`, `BTN_MODE` / `GUIDE` / `MENU`)** layouts, optional **`VPAD_STICKS=0|1|2`** analog-stick emulation (e.g. stickless RG35XX SP or 1-stick handhelds), **`VPAD_PERSONA`** presets (`h700`, `retrogame`, `r36s`, `tsps`, `xbox360`) + unprivileged **`--print-sdl-guid` / `--print-sdl-mapping`** (exact SDL2 CRC16 + wildcard mappings), plus virtual mouse & keyboard, listening simultaneously on `virtio-serial` (`ping`/`sync`) and `/run/pm-vpad.fifo`.
- **True Asymmetric big.LITTLE + 2 MiB HugePages + Vulkan Venus (`v4.1.0`):**
  - Patches `capacity-dmips-mhz` (`485` for `cpu@0..3`, `1024` for `cpu@4..7`) into `virt-device.dtb` so guest Linux EAS scheduling mirrors real RK3576 / SM8250 silicon.
  - `host/pin-biglittle.sh` queries QMP `query-cpus-fast` to pin big-cluster vCPUs **1:1 onto exclusive physical host cores** (first SMT thread only, no quota) while placing each little-cluster vCPU into its own rootless **threaded cgroup v2 (`little-<n>/cpu.max`)** — exposing real `taskset -c 0` bugs while lifting big-cluster TCG to **53–64 FPS** on Nine Sols.
  - Auto-enables 2 MiB `memfd` HugePages (`QEMU_USE_HUGEPAGES=1`, run `sudo host/tune-host-zen4.sh`), `tb-size=2048`, optional Vulkan Venus (`blob=true,venus=true`), and optional Radeon DPM fillrate capping (`HOST_GPU_DPM="low"` / `PM_GPU_DPM=low`).
- **Profile-Aware Shader, Audio XRUN & Zero-Overlay FPS Audits (`host/analyze-media.py`):**
  - Live WAV PCM RMS dBFS, peak detection, **ALSA XRUN audio dropout detector** (`dropout_events`, `audio_underrun_warning`), and **PCM clipping / static-noise detector** (`clip_ratio`, `dc_offset_norm`, `zero_crossing_rate`, `AUDIO_STATIC_NOISE_RISK`) directly from QEMU HDA audio, plus **Unity `#FF00FF` magenta error-shader detector** (`MAGENTA_SHADER_FALLBACK_RISK`) on captured frames.
  - **Zero-overlay headless FPS + `pm-glstats` GLES/Vulkan & ext4/exFAT telemetry (`GALLIUM_HUD=fps,frametime` + `VK_LAYER_MESA_overlay` CSV + `guest/pm-glstats.c` dual-arch `aarch64`/`armhf` `LD_PRELOAD`)**: collects exact guest GLES & Vulkan frame rates (`avg`, `min`, `p1_low`, `max`, `last`, `frametime_avg_ms`, `frametime_p99_ms`) without drawing HUD bars on screenshots. Defaults to **`PM_MALI_STRICT=1`** on all Mali profiles (hides VirGL `S3TC`/`DXT`/`BPTC`/`RGTC`/`LATC` extensions + `GL_COMPRESSED_TEXTURE_FORMATS`, masks Vulkan `textureCompressionBC` + **`dualSrcBlend = VK_FALSE`** + `vkGetPhysicalDeviceFormatProperties*` / `vkGetPhysicalDeviceImageFormatProperties*` returning `VK_ERROR_FORMAT_NOT_SUPPORTED` for BC1..BC7, clamps `GL_MAX_TEXTURE_SIZE`/`maxImageDimension2D`, rejects `eglBindAPI(EGL_OPENGL_API)` unless `PM_ALLOW_DESKTOP_GL=1`, and auto-scrubs `LD_PRELOAD` inside `box64`/`box86`). Profiles **`draw_calls_avg`/`draw_calls_max`**, **`fbo_switches_avg`** (GLES FBOs + Vulkan render passes), **`pipeline_stalls_avg`** (`glReadPixels`/`glFinish`), **Desktop GL context (`DESKTOP_GL_CONTEXT_RISK`)**, **FBO 0 `glViewport` vs EGL surface geometry (`VIEWPORT_CLIP_RISK` / `VIEWPORT_UNSCALED_RISK`)**, **`late_shader_compiles` / `vk_late_pipelines`**, **runtime `EXFAT_COMPAT_RISK`** (`symlink`/illegal write paths inside ports dir), **ext4 case-mismatch `ENOENT` & poll-spam** (merged across child PIDs), **GLES + unmapped Vulkan `estimated_uma_vram_mb` / `UMA_OOM_RISK`**, **1 GB ZRAM thrashing (`ZRAM_THRASH_RISK` from `/proc/vmstat` `pswpin`/`pswpout` + `/proc/pressure/memory`)**, block-layer **`sdcard_streaming_risk`**, QEMU **`tcg_jit_summary`**, cross-profile **physical core `4..7` contention locks** + `warm-poold` orphan-lease reaping, automatic **input trace recording (`*.trace.json` with 64-bit `visual_anchor_dhash`) + `pm_session_replay(sync_visual=True)`**, one-call **`pm_bench_matrix`**, and A/B **`--diff-baseline` / `baseline_report`** (`regression_diff` with 10-report/10-trace ring rotation).
  - **Pre-flight Static Packaging Linter (`mcp/lint_port.py`):** Checks CRLF, symlinks, **exFAT/FAT32 illegal filename chars** (`:*?"<>|\` or trailing `.`/` `), case collisions, `shellcheck -S error`, `control.txt`/`get_controls`/`SDL_GAMECONTROLLERCONFIG`/`pm_finish`, `gptokeyb`/`gptokeyb2` (missing `&`, broken/case-mismatched `-c .gptk`, `.sh` targets, 15-byte `TASK_COMM_LEN-1` comm limit), hardcoded dual-SD paths (`/roms/ports`, `/storage/roms/ports`), unresolved `DT_NEEDED` libraries, forbidden bundled GPU/Wayland system libs (`libEGL`/`libGLESv2`/`libgbm`/`libdrm`/`libmali`), **`BUNDLED_SDL2_ROTATION_RISK`** (`libSDL2-2.0.so*`), build-host `RPATH`/`RUNPATH`, ELF arch vs `port.json`, `MAX_GLIBC_VER`, and `$HOME` save leaks.
  - Native-resolution active bounding-box & 300 ms motion checks (`compact` 960px JPEG previews for LLM speed, lossless native frames for `analyze-media.py`).
  - Honest microSD I/O testing (`sync && echo 3 > /proc/sys/vm/drop_caches` after `tar` / checkpoint unpack) and refcount-safe `PM_GPU_DPM=low` cleanup across `close`, lease-timeout watchdog, and systemd `ExecStopPost` (with `0664 video` permissions configured in `host/tune-host-zen4.sh`).
  - Profile-driven `SHADER_VALIDATOR`: Arm `malioc:Mali-G31` / `malioc:Mali-G52` (`--format json` with `fillrate_bottleneck_1080p_risk` when fragment shaders exceed `SHADER_MAX_FRAG_CYCLES`, e.g. 18 cycles on Mali-G52 1080p60, plus `stack_spilling_shaders`), strict `glslang:es` (PowerVR GE8300), `glslang` (Adreno), or `none`.
  - Profile-driven `EXIT_HOTKEY` (`SELECT START` or `GUIDE START`) exit verification + BusyBox-safe teardown audit (zero orphan processes, leftover `.squashfs` mounts, or `$HOME` save leaks).

## Quick Setup

### 1. Worker Host (Bazzite / Fedora / Ubuntu Linux with GPU)

Create an isolated `pm-lab` Distrobox (keeps immutable hosts like Bazzite 100% untouched):

```bash
distrobox create --name pm-lab --image docker.io/library/fedora:44
distrobox enter pm-lab -- sudo dnf install -y \
  qemu-system-aarch64 qemu-img qemu-device-display-virtio-gpu-gl \
  qemu-ui-egl-headless qemu-ui-opengl dtc exfatprogs socat jq \
  openssh-clients ShellCheck python3-pillow binutils file bsdtar \
  parted e2fsprogs mesa-dri-drivers mesa-libEGL mesa-libGLES \
  virglrenderer glslang curl
```

Deploy scripts & profiles to `~/pm-bench/` on the worker host:

```bash
mkdir -p ~/pm-bench/profiles ~/pm-bench/downloads ~/pm-bench/base
cp -a host/* ~/pm-bench/
cp -a profiles/* ~/pm-bench/profiles/
cp -a guest/pm-vpad.c ~/pm-bench/
chmod +x ~/pm-bench/*.sh ~/pm-bench/*.py
```

Build golden images for the profiles you want (`rgvitapro-rocknix` and/or `r36s-archr`):

```bash
# Ensure passwordless SSH key exists for host -> guest SSH
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519

# Build RG Vita PRO (ROCKNIX) and/or R36S (Arch-R) golden images
./profiles/rgvitapro-rocknix/build-image.sh \
  ~/pm-bench/downloads/ROCKNIX-RK3576.aarch64-*.img.gz \
  ~/pm-bench/downloads/ArchLinuxARM-aarch64-latest.tar.gz

./profiles/r36s-archr/build-image.sh \
  ~/pm-bench/downloads/ArchR-R36S.aarch64-*.img.gz \
  ~/pm-bench/downloads/ArchLinuxARM-aarch64-latest.tar.gz
```

Enable persistent warm-pools (one or multiple profiles simultaneously!):

```bash
mkdir -p ~/.config/systemd/user
cp host/portmaster-warm-poold@.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now portmaster-warm-poold@rgvitapro-rocknix.service
systemctl --user enable --now portmaster-warm-poold@r36s-archr.service
```

### 2. Local MCP Client (Antigravity / Claude Code / Cursor)

Add `mcp/portmaster_bench_mcp.py` to your MCP config (e.g. `~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "portmaster-bench": {
      "command": "python3",
      "args": ["/path/to/portmaster-qemu-bench/mcp/portmaster_bench_mcp.py"],
      "env": {
        "PM_SSH_TARGET": "aoostar",
        "PM_DISTROBOX": "pm-lab",
        "PM_BENCH_DIR": "~/pm-bench",
        "PM_DEFAULT_PROFILE": "rgvitapro-rocknix"
      }
    }
  }
}
```

## MCP Tools Reference (v4.21.0)

| Tool | Description |
|---|---|
| `pm_list_profiles` | List all configured device/CFW profiles (`rgvitapro-rocknix`, `tsps-spruce`, `h700-muos`, `r36s-archr`, custom), specs, `MAX_GLIBC_VER`, `SHADER_VALIDATOR`, `EXIT_HOTKEY`, local `calibration` fidelity status (`fidelity_1t`/`fidelity_mt`), warm slot counts, cached `port_disk` images, and saved checkpoints |
| `pm_calibrate_profile` | Closed-loop Hardware-Twin auto-calibrator (`host/calibrate-slot.py`): aligns sub-frame `4ms` cgroup v2 `cpu.max` quotas per cluster via Amdahl harmonic scoring + `/dev/shm/pm-calibrating.lock` warm-pool yield, writes thread-aware `PM_CPU_FIDELITY_1T`/`PM_CPU_FIDELITY_MT` & subsystem-weighted AOT/JIT scales, auto-computes `-m` RAM minus UMA VRAM tax, tunes microSD `throttle-group`, writes profile-hashed `~/.cache/portmaster-bench/<host-id>/<profile>-<hash>.cal.env`, and reports `calibration_fidelity` |
| `pm_lint_port` | Local pre-flight PortMaster static linter (modular `mcp/linter/`: CRLF, **UTF-8 BOM**, symlinks, exFAT illegal filename chars & case collisions, `shellcheck -S error`, `control.txt`/`get_controls`/`SDL_GAMECONTROLLERCONFIG`/`pm_finish`, **`MUOS_NON_PORTABLE_LAUNCHER`** non-systemd/pure-ALSA/Wayland audit, `gptokeyb`/`gptokeyb2` audit, hardcoded dual-SD paths, ELF arch/SONAME/unresolved `DT_NEEDED`/forbidden GPU libs/`BUNDLED_SDL2_ROTATION_RISK`/per-symbol `GLIBC_*`/`GLIBCXX_*` `.gnu.version_r` audit, streaming **Godot `.pck` (`GDPC`)**, **GameMaker `data.win`/`game.droid` (`IFF/FORM`)**, **LÖVE `.love` (LuaJIT `\x1bLJ` bytecode & `conf.lua` desktop window)**, and **Box64/Box86 `x86_64`/`i386` ELF (bundled system lib shadowing & AVX2/AVX-512)** inspectors, `port.json` `attr.runtime`/`arch`/`genres`/`reqs`/`rtr`/`inst` + `gameinfo.xml` `&`-escaping + `cover.png` **PortMaster PR metadata audit**, screenshot, 90 MB limit) + deterministic **`autofix`** (`dry_run=True`/`False`) + transactional **`optimize`** (`host/optimize-port-assets.py`: `.love` `conf.lua`, PNG/JPG atlas downscale, in-place 4-bit IMA ADPCM `--wav-to-adpcm` / `--wav-to-ogg` + `revert`) + safe **`package_zip`** & **`build_patcher`** (`host/package-port.py`: auto-generates first-run `xdelta3` deltas + PortMaster `patcher.txt`/`apply-patches.sh` from `.orig` pairs, enforces `NON_RTR_ASSET_LEAK_ERROR`, and injects `README.md` matrix tables) |
| `pm_pool_status` | Show warm READY slots per profile, active session IDs, and free `/dev/shm` |
| `pm_session_start` | Claim a warm VM slot (`profile: "rgvitapro-rocknix"`, `"tsps-spruce"`, `"h700-muos"`, `"r36s-archr"`, etc.), deploy via tar archive (with `drop_caches`) OR 0.1s CoW `port_disk`, optionally pre-inject `checkpoint`, `env` overrides (`{"UA_FPS":"1"}`), `diag_trace` (`"ld"` \| `"syscalls"`), **`strict_input`** (`true` or persona `'retrogame'`/`'muos'`/`'h700'`/`'rg40xxh'`), and `freeze_on_think: true` |
| `pm_session_step` | Execute sequential OR millisecond `@<ms>` simultaneous timeline macros over direct `<1ms` `virtio-serial` + `vnc.sock` capture (automatically recorded with 64-bit `visual_anchor_dhash`), with optional Bullet-Time `freeze_on_think: true` (QMP `stop`/`cont`) and 100% zero-SSH `telemetry: "fast"` mode |
| `pm_session_replay` | Deterministically replay a recorded `*.trace.json` (`"latest"`, `"<other_profile>:latest"`, prior `session_id`, or explicit path) over `<1ms` `virtio-serial`, with optional **`sync_visual: true`** (64-bit dHash anchor wait for cross-profile CPU speed parity) and **`repeat: 1..10`** (when `repeat >= 3`, runs OLS linear regression on `VmRSS + uma_vram_mb` to flag slow **`MEMORY_LEAK_SLOPE_RISK`** leaks) |
| `pm_session_checkpoint` | `save` / `load` / `list` / `delete` checkpoints: tries instant QMP VM RAM `savevm`/`loadvm` first, falling back seamlessly on VirGL to persistent `disk_state` checkpoints (exFAT saves + `ua_progcache` shader cache + configs) |
| `pm_session_patch` | Upload a small changed-file overlay (`.sh`, shaders, `.dll`, `port.env`) into a running session in `< 0.5s` without re-uploading multi-GB assets |
| `pm_session_exec` | Run a fast diagnostic shell command inside a live guest VM (auto-resumes & re-pauses if VM is in Bullet-Time freeze) |
| `pm_session_inspect` | Consolidated read-only & deep diagnostics (`10` modes): `ps`, `maps`, `psi`, `log` (incl. `LD_DEBUG`/`strace`), `audio` (ALSA + live WAV RMS + `dropout_events` XRUN & static-noise detector), `video` (bbox + 300 ms motion + `#FF00FF` magenta shader detector + headless Mesa/Vulkan `fps_hud`), `saves` (exFAT writes + `$HOME` leaks), `input` (`gptokeyb` + `/dev/input/event*` holders), **`passes`** (one-shot `SIGUSR1` GLES FBO / Vulkan `VkRenderPass` breakdown with caller `module+0xRVA` + active program GLSL dump `pass_prog_*.frag`), and **`hang`** (per-thread `wchan`, guest `gdb -batch` bt, host `gdb.sock`, kernel OOM-killer victim parsing `guest_oom_killed`, and resolved `crash_report` with `first_app_frame_rva` + `box64_emulated_crash`) |
| `pm_decompile_target` | Local headless decompilation, asset-archive inspection, search & transactional patch router (`mcp/decompile_target.py`): translates `module+0xRVA` or `Assembly-CSharp.dll::Type.Method` into bounded C/C# pseudocode via `r2`/`rizin` + Ghidra (`pdg`), `ilspycmd`, `Il2CppDumper`, or `objdump`, returns exact `PT_LOAD` **`file_offset_hex`** + 16-byte **`orig_bytes_hex`** on native ELFs, routes **`patch_action="apply"\|"status"\|"revert"`** directly to **`host/patch-elf.py`** (ELF) or **`MonoIlPatcher`** (`.dll`), streams Godot **`.pck`**, GameMaker **`data.win`**, LÖVE **`.love`**, and **`box64:<elf>`**, AND supports **`[file::]str:<pattern>`** & **`[file::]xref:<symbol_or_hex>`** searches |
| `pm_session_relaunch` | Exit via the profile's `EXIT_HOTKEY`, audit teardown, and relaunch inside the **same** VM & exFAT disk (preserving hot-patches, `env`, and saves) |
| `pm_session_close` | Final audio/XRUN check, headless `fps_summary` (`avg`/`min`/`p1_low`/`frametime_p99_ms`), thread-aware `estimated_hw_fps` (`proc_cpu_pct` -> `effective_threads`), `gl_stats` (incl. pre-frame `+32 MiB` VRAM OOM checkpoints, `zram=0`/`cma` strict `UMA_OOM_RISK`, offline `NET_CALL_ATTEMPT` / `NET_CALL_OFFLINE_RISK`, zero-header ALSA PCM hooks `ALSA_HARDCODED_HW_RISK` / `ALSA_SMALL_PERIOD_RISK`, `/proc/<pid>/fd` `INPUT_DEVICE_UNOPENED_RISK`, `flight_recorder` caller RVAs & `shader_compile_errors`), `guest_oom_killed` (`dmesg` OOM-killer victims), `zram_thrashing`, resolved `crash_report`, `EXIT_HOTKEY` exit test, BusyBox-safe teardown audit, guest GLES + **direct Vulkan `vkCreateShaderModule` `.spv`** binary SPIR-V Mali complexity audit (`MALI_HEAVY_SHADER_RISK`) + runtime failed-shader GLSL/`InfoLog` dumps, compact report + `*.trace.json` persistence, optional A/B `regression_diff` (`baseline_report="latest"`), refcount-safe DPM restore, and slot teardown/replenishment |
| `pm_test_port` | One-shot batch run returning 3 PNG frames (boot, in-game, post-exit), headless `fps_summary`, audio RMS + XRUN dropouts, memory/OOM stats, shader diagnostics, optional **`verify_relaunch: true`** idempotency + save-leak check, ephemeral cold-slot QEMU TCG profiling via **`tcg_profile: "rk3326-cache" \| "hotblocks"`** (`module+0xRVA` hotspots), OR ephemeral cold-boot aspect-ratio testing via **`override_res: "720x720" \| "720x480"`** (1:1 RG CubeXX/RGB30 & 3:2 RG34XX UI check without extra warm-pool HugePages) |
| `pm_bench_matrix` | High-level cross-profile compatibility runner: executes `pm_lint_port` once and sequentially tests a list of handheld profiles (or **`preset`: `"all"` \| `"1gb-strict"` \| `"mid-high"`**) (`start -> replay/actions -> optional relaunch -> close`) with optional `sync_visual` dHash sync, optional hybrid **`hw_ssh_target`** row (`hw-ssh-run.sh --glstats` + `calibrate-slot.py --compare-hw`), failing automatically on `GUEST_OOM_KILLED` / `UMA_OOM_RISK` and outputting **`recommended_attr_reqs`** (`"power"`, `"!lowres"`), returning a single compact compatibility matrix |

## Multi-GB + Bullet-Time Playtest Workflow (Verified on 8 GB Nine Sols)

```bash
# 1. Stage unpacked port once on worker host and pack reusable read-only exFAT CoW backing disk (~6s on NVMe):
~/pm-bench/make-port-disk.sh rgvitapro-rocknix ninesols-rgvitapro ~/pm-bench/test-ports/ninesols-stage 16

# 2. Launch via MCP in 0.1s with CoW hot-plug (optional pre-loaded warm shader/save checkpoint!):
#    pm_session_start(port_disk="ninesols-rgvitapro", launch_script="Nine Sols.sh",
#                     profile="rgvitapro-rocknix", checkpoint="ninesols_title_cache",
#                     freeze_on_think=True, env={"UA_FPS":"1"})
#
# 3. Play in Zero-SSH Bullet-Time (~65ms overhead for a 3-capture millisecond multi-finger combo!):
#    pm_session_step(session_id=sid,
#                    actions=["@0 stick L 32000 0", "@150 tap A 220", "@280 tap R2 120", "@450 capture"],
#                    frame_mode="strip", freeze_on_think=True, telemetry="fast")
#
# 4. Save reusable progress/shader-cache checkpoints at any point:
#    pm_session_checkpoint(session_id=sid, action="save", name="ninesols_village")
```

## Recommended 5-Step Agent Verification Loop

A ready-to-install Antigravity agent skill playbook is included in **[`docs/AGENT_SKILL.md`](docs/AGENT_SKILL.md)**.

1. **Static Filter (`pm_lint_port`)** — Pass `profile` to check `MAX_GLIBC_VER`, exFAT/ext4 case collisions, `attr.runtime`, CRLF, symlinks, shellcheck errors, missing `pm_finish`, or wrong ELF arch before booting a VM.
2. **Cold Boot (`pm_session_start`)** — Pick `profile` (`rgvitapro-rocknix`, `r36s-archr`, etc.), verify `port_running == true`, `oom_kills == 0`, and visual boot frame.
3. **Render, Audio & Input (`pm_session_inspect` + `pm_session_step`)** — Check `video` (`resolution_ok == true`, `viewport_warning == null`, headless `fps_hud`), `audio` (`has_audible_signal == true`, `audio_underrun_warning == false`), `input`, and navigate into gameplay in Zero-SSH `telemetry: "fast"` mode.
4. **Saves & Idempotency (`pm_session_inspect saves` → `pm_session_relaunch`)** — Confirm saves land on exFAT (zero `$HOME` leaks) and persist across relaunch.
5. **Teardown, FPS & Shaders (`pm_session_close`)** — Confirm `hotkey_exit_ok == true`, empty `orphan_processes`/`leftover_squashfs`, `shader_errors == 0`, `audio_underrun_warning == false`, and healthy `fps_summary`.

## Running Local Checks & Unit Tests

```bash
shellcheck -S error host/*.sh host/lib/*.sh profiles/*/build-image.sh
gcc -O2 -Wall -Wextra -Werror guest/pm-vpad.c -o /tmp/pm-vpad
aarch64-linux-gnu-gcc -static -O2 -Wall -Wextra -Werror guest/pm-vpad.c -o /tmp/pm-vpad-arm64
python3 -m unittest discover -s tests -v   # or: pytest -v tests/
```

## Hardware-Twin Auto-Calibration & Architecture Highlights (`v4.4`–`v4.21`)

To keep virtual handheld profiles portable across different worker CPUs and QEMU/kernel upgrades, immutable physical device passports (`profiles/<device>/fingerprint.json`, committed in Git) are decoupled from host-specific tuning overlays (`~/.cache/portmaster-bench/<host-id>/<profile>.cal.env`):

- [x] **Universal Zero-Dependency Fingerprinter (`guest/pm-probe.c`, v2.2) & Safe Hardware-SSH Wrapper (`host/hw-ssh-run.sh`)**: static ARM64 binary measuring per-cluster CPU (`INT ALU`, `ARM NEON SIMD`, `L2/DRAM bandwidth`, **32 MiB SoftMMU pointer-chasing**, **indirect virtual-dispatch interpreter**, **scalar IEEE-754 2D physics**, **I-cache SMC `smc_kops`**, and live `scaling_governor`/`scaling_cur_freq_mhz`), idle `MemAvailable`/ZRAM/`CmaTotal`/`CmaFree`, microSD sequential & 4K IOPS (`POSIX_FADV_DONTNEED`), system ABI (`GLIBC_`, `PAGESIZE`, `compat_armhf`), display & gamepad identity — capturable via SSH (`host/capture-fingerprint.sh`) OR offline via microSD PortMaster zip (`host/build-probe-port.sh`), both locking `cpufreq/policy*/scaling_governor=performance` with guaranteed `trap EXIT` restoration. Both `capture-fingerprint.sh` and `hw-ssh-run.sh` auto-detect `essway` / `emustation` / `archr-launcher-session`, isolate remote workloads by process group (avoiding `pkill -f` self-kill), and verify `systemctl is-active` in a host-side `trap` so physical handhelds never get left on a black screen.
- [x] **Closed-Loop Auto-Calibrator & Hardware Cross-Validation (`host/calibrate-slot.py`, `host/hw-ssh-run.sh`, v4.8.0)**:
  - Sub-frame **4 ms (`4000 µs`)** cgroup v2 `cpu.max` period (4 micro-quanta per 60 Hz frame, avoiding Linux 1 ms CFS tick-overshoot cliffs) + `sched_cfs_bandwidth_slice_us=1000` in `host/tune-host-zen4.sh` + **QMP-frozen `READY` warm slots (`0.0%` idle CPU)** + 1:1 exclusive physical core pinning with QEMU/VirGL helpers moved to separate physical cores (keeping vCPU SMT siblings 100% idle).
  - Profile-aware cache invalidation (`<profile>-<profile-hash>.cal.env` + custom QEMU binary size/mtime in `<host-id>`): editing `QEMU_CPU`, `KERNEL_APPEND`, `QEMU_VIRGL_BLOB`, `fingerprint.json`, or rebuilding QEMU automatically invalidates stale `.cal.env` caches.
  - Optional **`host/build-qemu-turbo.sh [--pgo] [--bolt]`**: builds host-native `-O3 -march=native --enable-lto` + optional **2-stage Profile-Guided Optimization (`--pgo`)** + optional **LLVM BOLT post-link pass (`--bolt`, `--reorder-blocks=ext-tsp --hugify`)** `qemu-system-aarch64` with **2-way set-associative `CPUJumpCache`** (`TB_JMP_CACHE_BITS=14`, 32,768 entries / 512 KB in L2), enlarged SoftMMU TLB (`MIN=10/DEFAULT=12`), runtime opt-in `PM_FAST_FPU=1`, and lazy on-demand `glReadPixels` in `ui/egl-headless.c` (auto-detected by `start-slot.sh` & `calibrate-slot.py`).
  - **Drop-in Shims, Asset Optimizer, Standalone Mono AOT, First-Run `xdelta3` Patcher Packager & 6-Test Golden Corpus (`port-shims/`, `host/optimize-port-assets.py`, `host/aot-mono-port.sh`, `host/package-port.py`, `host/run-golden-corpus.sh`):** MIT-licensed `port-shims/pm-compat-shim.c` (`libpm_compat.so`, cross-compiled in CI for `x86_64`/`aarch64`/`armhf` + `time64`), `port-shims/mono-il-patcher/` (`Mono.Cecil` CLI built in CI with `.NET 8`, directly callable via `pm_decompile_target(patch_action=...)`), **`host/aot-mono-port.sh`** (pre-AOT standalone Mono/FNA `.dll` → native ARM64 `.dll.so`), **`host/optimize-port-assets.py`** (transactional `.orig` + `--revert` optimizer for `.love` `conf.lua`, oversized PNG/JPG atlases, in-place 4-bit IMA ADPCM `--wav-to-adpcm` preserving `.wav` filenames, and `--wav-to-ogg`, callable via `pm_lint_port(optimize=...)`), **`host/package-port.py`** (`--build-patcher` auto-converting `.orig` pairs into first-run `xdelta3` deltas + PortMaster `patcher.txt`/`apply-patches.sh`, also wired into `pm_lint_port(build_patcher=True)`), `PM_SMC_PENALTY_RATIO` quantitative SMC-adjusted FPS estimates (`est_hw_fps_smc_adjusted`), `leftover_bind_mounts` `/proc/self/mountinfo` teardown audit, and the 6-test live regression corpus.
  - **Multi-arch `ldconfig` GLES/Vulkan + ext4 `LD_PRELOAD` profiler (`guest/pm-glstats.c`, `LD_PRELOAD="libpm_glstats.so"` registered via `/etc/ld.so.conf.d/zz-pm-glstats.conf` + `ldconfig`, fallback `$PLATFORM`)**: zero-dependency `.so` (`39 KB`, `GLIBC_2.17+` / `GLIBC_2.4+`) that survives double-`eval` wrappers (`westonwrap.sh`) and selects the exact `aarch64` vs `armhf` ELF class per PID in mixed process trees; captures real `draw_calls_avg`/`draw_calls_max`, `fbo_switches_avg` (Mali TBDR tile-flush risk), synchronous `pipeline_stalls_avg` (`glReadPixels`/`glFinish`), desktop texture compression (`S3TC`/`BPTC`/`RGTC`) & `GL_MAX_TEXTURE_SIZE` violations, `late_shader_compiles` after warm-up, Windows→Linux ext4 `case_mismatch_enoent` & poll-spam, live/peak `estimated_uma_vram_mb` + `UMA_OOM_RISK`, AND optional **`PM_MALI_STRICT=1`** active masking (`glGetString`/`glGetStringi`/`glGetIntegerv`) to hide desktop VirGL extensions and force real Mali fallback decompression paths in `gl4es`/Unity/Godot.
  - **Block-layer microSD streaming risk (`io_streaming` from `/sys/block/{sda,vdb}/stat`), `TCG_TB_PRESSURE` + gameplay SMC deltas (`tb_invalidate_per_sec_gameplay`), & `remediation_hints`**: surfaces actionable fix hints directly in MCP responses and `docs/AGENT_SKILL.md`, paired with `--compare-hw` in `host/calibrate-slot.py` for 1-command VM-vs-HW UMA/FPS calibration against `host/hw-ssh-run.sh --glstats`.
  - **Amdahl's Law weighted harmonic scoring** (`η = 1 / Σ(w_k / r_k)`) across presets (`game_engine` default, `balanced`, `vector_heavy`, `logic_heavy`, auto-using all 6 v2 metrics when present) — eliminates false throttling caused by fast host L3 cache masking slow QEMU TCG NEON/FP/SoftMMU bottlenecks.
  - Automatic `QEMU_RAM_MB` calculation from live idle `MemAvailable` minus resolution-scaled `UMA_VRAM_TAX_MB`, plus microSD `throttle-group` derivation and headless Radeon `profile_standard` DPM stabilization in `host/tune-host-zen4.sh`.
  - **`calibration_fidelity`, `gl_stats`, and `estimated_hw_fps` telemetry** surfaced in `pm_list_profiles`, `pm_session_start`, `pm_session_step`, `pm_session_inspect("video")`, and `pm_session_close` (reporting projected AOT/JIT handheld FPS ranges + Mali GPU draw-call/FBO/UMA-OOM advisories, and recommending `hardware-ssh` if `η < 0.75`).
- [x] **Physical Fingerprint — `rgvitapro-rocknix`** ([`profiles/rgvitapro-rocknix/fingerprint.json`](profiles/rgvitapro-rocknix/fingerprint.json)): captured on real Anbernic RG Vita PRO (`RK3576`, ROCKNIX `7.3.5`, `4×A53 @ 2016 MHz` score `1515.6` + `4×A72 @ 2208 MHz` score `3397.7`, `3923 MiB` RAM / `3381 MiB` idle, `22.3 / 21.3 MB/s` & `2145 IOPS` microSD) and cross-validated 1:1 against real hardware (`QEMU_RAM_MB=3248` within `±5 MiB`, `PM_CPU_FIDELITY=0.596` on Ryzen 7 255).
- [x] **Physical Fingerprint & 1:1 Calibrated KMSDRM Profile — `tsps-spruce`** ([`profiles/tsps-spruce/fingerprint.json`](profiles/tsps-spruce/fingerprint.json)): captured on real TrimUI Smart Pro S (`Allwinner A523 / sun55iw3`, spruceOS `4.7.0`, `glibc 2.38`, `4×A55 @ 1992 MHz` score `1667.4`, `962 MiB` RAM / `734 MiB` idle, `481 MiB` ZRAM, `Mali-G57 MC1`, `1280×720` KMSDRM + ALSA, `TRIMUI Player1` `045e:028e`) and calibrated to **`1.00×` fidelity (`2.94%` CPU error, `±4 MiB` RAM error, `verified: true`)** with rootless `podman` builder [`profiles/tsps-spruce/build-image.sh`](profiles/tsps-spruce/build-image.sh).
- [x] **Physical Fingerprint & KMSDRM Zero-ZRAM Profile — `h700-muos`** ([`profiles/h700-muos/fingerprint.json`](profiles/h700-muos/fingerprint.json)): captured on real Allwinner H700 (`sun50iw9`, muOS, `4×A53 @ 1800 MHz` `game_score=293.3`, narrow `576.8 MB/s` RAM, `973 MiB` RAM / `847 MiB` idle, **`0 MiB` ZRAM**, `64 MiB` CMA, `23.3 / 11.9 MB/s` microSD, `muOS-Input-Source 0x0001:0x0001`), with rootless `podman` builder [`profiles/h700-muos/build-image.sh`](profiles/h700-muos/build-image.sh) (`QEMU_RAM_MB=832`, `-9 MiB` idle RAM error, `zram=0`), plus worst-case mainline `1.42 GHz` H700 template + fingerprint ([`profiles/templates/rg40xxh-rocknix.env`](profiles/templates/rg40xxh-rocknix.env)).
- [x] **RK3326 v2 Reference Fingerprint — `r36s-archr`** ([`profiles/r36s-archr/fingerprint.json`](profiles/r36s-archr/fingerprint.json)): hardware-identical RK3326 `pm-probe-2.0` passport (`BatleXP G350`, `4×A35 @ 1416 MHz`, `game_score=226.5`, `983 MiB` RAM / `712 MiB` idle, `1024 MiB` ZRAM, `32 MiB` CMA, `QEMU_RAM_MB=816`, **`1:1 4-core` `η = 0.966`, `3.39%` CPU err, `-5 MiB` RAM err, `verified: true`**).

## Adding Your Own Device / CFW

Additional handheld profiles and community-submitted physical `fingerprint.json` passports (for example `a133p-crossmix`, `rk3566-rocknix`, `sm8250-rocknix`, or any other PortMaster device) can be added at any time via PR — capture a passport with `./host/capture-fingerprint.sh` (SSH) or `./host/build-probe-port.sh` (offline microSD zip) and validate with `./host/calibrate-slot.py --profile <id> --verify`.

See **[`docs/ADDING_DEVICES.md`](docs/ADDING_DEVICES.md)** for full step-by-step instructions and concrete examples for **RG Vita PRO (ROCKNIX)**, **R36S (Arch-R / ArkOS / AmberELEC)**, **RG35XX / RG40XX (H700 muOS / Knulli)**, **TrimUI Smart Pro (CrossMix / Knulli)**, **RGB30 / X55 / RG353 (RK3566 ROCKNIX)**, and **Retroid Pocket 5 / Odin 2 (Snapdragon ROCKNIX)**.

## License

Licensed under the [MIT License](LICENSE).
