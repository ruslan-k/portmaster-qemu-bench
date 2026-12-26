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

We empirically benchmarked `qemu-aarch64-static` + `bwrap` (real ROCKNIX rootfs) + `virgl_test_server` (`GALLIUM_DRIVER=virpipe`) on the same Ryzen 7 H 255 / Radeon 780M host running the 8 GB **Nine Sols** Unity port:
- Direct `radeonsi` fails inside `qemu-user` (`amdgpu_query_info` returns `-25 ENOTTY` because `qemu-user` does not translate vendor DRM ioctls), falling back to 1.2 FPS `llvmpipe`.
- `virpipe` + `virgl_test_server` crashes (`SIGSEGV`) on cross-thread EGL sync fences (`UA_PRESENT_THREAD=1`), and with `UA_PRESENT_THREAD=0` runs at **18.9–20.9 FPS** (`12` hitches/s) due to synchronous socket/SHM pixel copies — **~35% slower** than our 8-vCPU `qemu-system-aarch64` + `virtio-gpu-gl-pci` VM (**24.4–28.6 FPS**, `0` hitches/s, `UA_PRESENT_THREAD=1` stable, full 1:1 kernel/exFAT/uinput/PipeWire fidelity).
- For true **1:1 60 FPS** execution, `host/start-slot.sh` automatically switches from MTTCG to **`-accel kvm -cpu host`** whenever deployed on an ARM64 Linux host with `/dev/kvm` (e.g. RK3588 SBC, ARM64 server, or Apple Silicon Linux VM).

## Included & Verified Device Profiles

| Profile ID | Handheld & SoC | CFW | CPU / RAM (QEMU) | Display | Shader Validator / Exit Hotkey | Status |
|---|---|---|---|---|---|---|
| **`rgvitapro-rocknix`** | **Anbernic RG Vita PRO** (RK3576) | **ROCKNIX** | `8× Cortex-A72`, `3072 MiB` UMA (5 dedicated host cores) | `1920×1080` (16:9) | `malioc:Mali-G52` / `SELECT+START` | **Verified live** |
| **`r36s-archr`** | **R36S** (Rockchip RK3326) | **Arch-R 3.3.1** | `4× Cortex-A35`, `768 MiB` UMA + `1 GiB` ZRAM (cores 0..2) | `640×480` (4:3) | `malioc:Mali-G31` / `SELECT+START` | **Verified live** |
| `rk3566-rocknix` *(template)* | Powkiddy RGB30 / X55 / RG353 | ROCKNIX | `4× Cortex-A55`, `896 MiB` | `720×720` / `1280×720` | `malioc:Mali-G52` / `SELECT+START` | Template |
| `h700-muos` *(template)* | Anbernic RG35XX Plus / H / SP / RG40XX | muOS (`kmsdrm`) | `4× Cortex-A53`, `896 MiB` | `640×480` | `malioc:Mali-G31` / `GUIDE+START` | Template |
| `a133p-crossmix` *(template)* | TrimUI Smart Pro | CrossMix (`kmsdrm`) | `4× Cortex-A53`, `896 MiB` | `1280×720` | `glslang:es` (PowerVR strict) / `GUIDE+START` | Template |
| `sm8250-rocknix` *(template)* | Retroid Pocket 5 / Mini / Flip 2 | ROCKNIX | `8× Cortex-A76`, `4096 MiB` | `1920×1080` | `glslang` (Adreno) / `SELECT+START` | Template |

See **[`docs/ADDING_DEVICES.md`](docs/ADDING_DEVICES.md)** for a complete guide to adding any other handheld or custom firmware.

## Key Capabilities

- **True CFW Environments (Not Containers):** Boots real **Arch-R**, **ROCKNIX**, and KMS CFW userspace (`systemd` or BusyBox via `PROFILE_PREPARE_CMD` / `PROFILE_ENV_VARS`, `Sway` or `SDL_VIDEODRIVER=kmsdrm`, `PipeWire`, real `PortMaster` `control.txt` / `funcs.txt` / `gptokeyb` / `gptokeyb2`, patched `/proc/device-tree/model`, hidden `/usr/lib/libGL.so.1` to catch missing `gl4es`).
- **Hardware-Accelerated Headless VirGL + Auto Native ARM64 KVM:** Renders guest OpenGL ES 2.0/3.1 on the host GPU via `virtio-gpu-gl-pci` + `-display egl-headless,rendernode=/dev/dri/renderD128` over headless SSH; auto-enables `-accel kvm -cpu host` on ARM64 `/dev/kvm` hosts.
- **Instant Warm-Pool & Isolated CoW Slots:** Each VM runs from thin CoW `qcow2` overlays inside `/dev/shm` tmpfs (`~50 MiB` per idle slot), pinned to isolated non-overlapping physical CPU core slices (`HOST_CORES_PER_SLOT` + `HOST_CORE_OFFSET` in `get-slot-cpus.sh`), with throttled exFAT `EASYROMS` virtual microSD (`ports.qcow2`) and lease-holder TTL watchdogs.
- **Direct `< 1 ms` Input + Zero-SSH Capture:**
  - `virtio-serial` channel (`org.portmaster.vpad` ↔ `vpad.sock`) delivers gamepad, analog trigger, mouse, and keyboard actions straight to `pm-vpad` with **~1–4 ms RTT and zero guest SSH**, supporting millisecond simultaneous multi-finger timeline macros (`@0 stick L 32000 0`, `@150 tap A 220`, `@280 tap R2 120`, `@400 capture`).
  - Direct local Unix `vnc.sock` capture grabs full 1920×1080 VirGL `egl-headless` frames in **~6–20 ms** (zero SSH, zero guest CPU, works on Wayland & KMS and even while paused!).
- **Bullet-Time Pause-While-Thinking (`freeze_on_think: true`):** Uses QMP `stop` (~0.5 ms) / `cont` (~0.3 ms) to freeze the guest virtual clock while the LLM thinks — giving agents **0 ms effective reaction latency** during tight platforming and combat. Combined with `telemetry: "fast"`, an entire `step` executes with **100% zero SSH**.
- **Hybrid Checkpoints (`pm_session_checkpoint`):** Tries instant QMP VM RAM+device snapshots (`savevm`/`loadvm`) first, and transparently falls back on VirGL (`virgl is not yet migratable`) to persistent **`disk_state` checkpoints** (`~/pm-bench/checkpoints/<profile>/<name>.tar.gz`) preserving exFAT saves, compiled shader caches (`ua_progcache`, `UnityShaderCache`), and configs across sessions (`pm_session_start(..., checkpoint=...)`).
- **Instant 0.1s Multi-GB Port Hot-Plug (`host/make-port-disk.sh` + QMP `virtio-scsi-pci`):** Build a read-only exFAT `.qcow2` once on host NVMe and attach a thin CoW overlay via `port_disk: "<name>"` in **< 0.2 seconds** with zero `/dev/shm` bloat (verified live with the **8.0 GB Nine Sols** Unity port on virtual RG Vita PRO!).
- **Universal Virtual Gamepad + Triggers + Mouse + Keyboard (`guest/pm-vpad.c`):** Static ARM64 `uinput` daemon (`-Wall -Wextra -Werror` clean) supporting **Nintendo (`GO-Super Gamepad`)** and **1:1 Linux `xpad` Xbox 360 (`Microsoft X-Box 360 pad`, `045e:028e`, analog `ABS_Z`/`ABS_RZ` triggers, `ABS_HAT0X`/`Y`, `BTN_MODE` / `GUIDE` / `MENU`)** layouts, plus virtual mouse & keyboard, listening simultaneously on `virtio-serial` (`ping`/`sync`) and `/run/pm-vpad.fifo`.
- **Profile-Aware Shader Validation & Teardown Audits (`host/analyze-media.py`):**
  - Live WAV PCM RMS dBFS & peak detection directly from QEMU HDA audio.
  - Native-resolution active bounding-box & 300 ms motion checks (`compact` 960px JPEG previews for LLM speed, lossless native frames for `analyze-media.py`).
  - Profile-driven `SHADER_VALIDATOR`: Arm `malioc:Mali-G31` / `malioc:Mali-G52`, strict `glslang:es` (catches non-ES desktop headers and PowerVR GE8300 GLSL ES violations), `glslang` (Adreno), or `none`.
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

## MCP Tools Reference (v4.0.0)

| Tool | Description |
|---|---|
| `pm_list_profiles` | List all configured device/CFW profiles (`rgvitapro-rocknix`, `r36s-archr`, custom), specs, `SHADER_VALIDATOR`, `EXIT_HOTKEY`, warm slot counts, cached `port_disk` images, and saved checkpoints |
| `pm_lint_port` | Local pre-flight PortMaster static linter (CRLF, symlinks, `shellcheck -S error`, `control.txt`/`pm_finish`, ELF arch/SONAME, `port.json`, `gameinfo.xml`, screenshot, 90 MB limit) |
| `pm_pool_status` | Show warm READY slots per profile, active session IDs, and free `/dev/shm` |
| `pm_session_start` | Claim a warm VM slot (`profile: "rgvitapro-rocknix"`, `"r36s-archr"`, etc.), deploy via tar archive OR 0.1s CoW `port_disk`, optionally pre-inject `checkpoint` & `env` overrides (`{"UA_FPS":"1"}`) and set `freeze_on_think: true` |
| `pm_session_step` | Execute sequential OR millisecond `@<ms>` simultaneous timeline macros over direct `<1ms` `virtio-serial` + `vnc.sock` capture, with optional Bullet-Time `freeze_on_think: true` (QMP `stop`/`cont`) and 100% zero-SSH `telemetry: "fast"` mode |
| `pm_session_checkpoint` | `save` / `load` / `list` / `delete` checkpoints: tries instant QMP VM RAM `savevm`/`loadvm` first, falling back seamlessly on VirGL to persistent `disk_state` checkpoints (exFAT saves + `ua_progcache` shader cache + configs) |
| `pm_session_patch` | Upload a small changed-file overlay (`.sh`, shaders, `.dll`, `port.env`) into a running session in `< 0.5s` without re-uploading multi-GB assets |
| `pm_session_exec` | Run a fast diagnostic shell command inside a live guest VM (auto-resumes & re-pauses if VM is in Bullet-Time freeze) |
| `pm_session_inspect` | Read-only inspection: `ps`, `maps`, `psi`, `log`, `audio` (ALSA + live WAV RMS), `video` (bbox + 300 ms motion), `saves` (exFAT writes + `$HOME` leaks), `input` (`gptokeyb` + `/dev/input/event*` holders) |
| `pm_session_relaunch` | Exit via the profile's `EXIT_HOTKEY`, audit teardown, and relaunch inside the **same** VM & exFAT disk (preserving hot-patches, `env`, and saves) |
| `pm_session_close` | Final audio check, `EXIT_HOTKEY` exit test, BusyBox-safe teardown audit, guest GLES shader validation (`SHADER_VALIDATOR`), and slot teardown/replenishment |
| `pm_test_port` | One-shot batch run returning 3 PNG frames (boot, in-game, post-exit), audio RMS, memory/OOM stats, and shader diagnostics |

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

1. **Static Filter (`pm_lint_port`)** — Catch CRLF, symlinks, shellcheck errors, missing `pm_finish`, or wrong ELF arch before booting a VM.
2. **Cold Boot (`pm_session_start`)** — Pick `profile` (`rgvitapro-rocknix`, `r36s-archr`, etc.), verify `port_running == true`, `oom_kills == 0`, and visual boot frame.
3. **Render, Audio & Input (`pm_session_inspect` + `pm_session_step`)** — Check `video` (`resolution_ok == true`, `viewport_warning == null`), `audio` (`has_audible_signal == true`), `input`, and navigate into gameplay via gamepad or mouse.
4. **Saves & Idempotency (`pm_session_inspect saves` → `pm_session_relaunch`)** — Confirm saves land on exFAT (zero `$HOME` leaks) and persist across relaunch.
5. **Teardown & Shaders (`pm_session_close`)** — Confirm `hotkey_exit_ok == true`, empty `orphan_processes`/`leftover_squashfs`, and `shader_errors == 0`.

## Running Local Checks & Unit Tests

```bash
shellcheck -S error host/*.sh profiles/*/build-image.sh
gcc -O2 -Wall -Wextra -Werror guest/pm-vpad.c -o /tmp/pm-vpad
python3 -m unittest discover -s tests -v   # or: pytest -v tests/
```

## Adding Your Own Device / CFW

See **[`docs/ADDING_DEVICES.md`](docs/ADDING_DEVICES.md)** for full step-by-step instructions and concrete examples for **RG Vita PRO (ROCKNIX)**, **R36S (Arch-R / ArkOS / AmberELEC)**, **RG35XX / RG40XX (H700 muOS / Knulli)**, **TrimUI Smart Pro (CrossMix / Knulli)**, **RGB30 / X55 / RG353 (RK3566 ROCKNIX)**, and **Retroid Pocket 5 / Odin 2 (Snapdragon ROCKNIX)**.

## License

Licensed under the [MIT License](LICENSE).
