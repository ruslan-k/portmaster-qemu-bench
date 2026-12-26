# PortMaster QEMU Bench — Headless Handheld Virtualization + Warm-Pool + MCP Server

A **1:1 headless QEMU + VirGL + Warm-Pool + MCP** testing framework for **PortMaster ARM64 ports**, enabling AI coding agents (Antigravity, Claude Code, Cursor) and developers to boot real handheld CFW images (**Arch-R**, **ROCKNIX**, and more) inside isolated QEMU VMs with hardware-accelerated OpenGL ES (VirGL), live audio PCM analysis, gamepad + mouse input injection, exFAT microSD throttling, and GLES shader validation — with **instant sub-second slot claims** from a pre-warmed VM pool.

## Architecture

The bench cleanly separates the **Zero-SSH Real-Time Data Plane** (used on every interactive `step` during gameplay) from the **Control Plane** (used only for session setup, hot-patching, inspection, and checkpoints):

```mermaid
flowchart LR
  Agent["AI Agent / CLI (Antigravity / MCP)"] -->|"stdio JSON-RPC"| MCP["portmaster_bench_mcp.py\n(multi-threaded + lint_port.py)"]
  MCP -->|"SSH ControlMaster (remote worker)"| Host["Worker Host (Bazzite / Linux + GPU)\ndistrobox r36s-lab"]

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
| **Gameplay Input** (Host → Guest) | **`virtio-serial`** (`vpad.sock` ↔ `/dev/virtio-ports/org.portmaster.vpad`) | **~1–4 ms**, **Zero SSH** | Every `r36s_session_step`, `relaunch`, `close` (`ping`/`sync` verified; auto-falls back to SSH FIFO only for `wait_log` or legacy images) |
| **Screen Capture** (Guest → Host) | **Local Unix VNC** (`vnc.sock` direct VirGL readback) | **~6–20 ms**, **Zero SSH** | Every `capture` / storyboard `strip` / `compact` / `full` frame — works even while VM is paused! |
| **Bullet-Time & Hot-Plug** (Host ↔ QEMU) | **QMP Unix socket** (`qmp.sock`) | **0.3–0.5 ms** (`stop`/`cont`), **0.1 s** (`port_disk` SCSI) | `freeze_on_think`, `port_disk`, `savevm`/`loadvm` |
| **Live Audio PCM** (Guest → Host) | **Host `/dev/shm` WAV file** (`audio.wav`) | **~2 ms**, **Zero SSH** | Every `step`, `inspect audio`, `close` |
| **Guest Control Plane** (Host → Guest) | Guest `sshd` (`127.0.0.1:220x` / `230x`) | ~150–300 ms | **Skipped completely** in `step(..., telemetry="fast")`; used only for `start`, `patch`, `exec`, `inspect`, `disk_state` checkpoints, `wait_log`, and `teardown_audit` |
| **MCP Client → Worker Host** | Host SSH `ControlMaster` (persistent mux) | ~5–15 ms | Remote worker topology (e.g. local workstation → `aoostar` GPU host) |

## Included & Verified Device Profiles

| Profile ID | Handheld & SoC | CFW | CPU / RAM (QEMU) | Display | GPU / Shader Target | Status |
|---|---|---|---|---|---|---|
| **`r36s-archr`** | **R36S** (Rockchip RK3326) | **Arch-R 3.3.1** | `4× Cortex-A35`, `768 MiB` UMA + `1 GiB` ZRAM | `640×480` (4:3) | VirGL GLES 3.1 / `Mali-G31` | **Verified live** |
| **`rgvitapro-rocknix`** | **Anbernic RG Vita PRO** (Rockchip RK3576) | **ROCKNIX** (`20261201`) | `8× Cortex-A72`, `3072 MiB` UMA + ZRAM (5 dedicated host cores) | `1920×1080` (16:9) | VirGL GLES 3.1 / `Mali-G52` | **Verified live** |
| `rk3566-rocknix` *(template)* | Powkiddy RGB30 / X55 / RG353 | ROCKNIX | `4× Cortex-A55`, `896 MiB` | `720×720` / `1280×720` | VirGL / `Mali-G52` | Template |
| `h700-muos` *(template)* | Anbernic RG35XX Plus / H / SP / RG40XX | muOS / Knulli | `4× Cortex-A53`, `896 MiB` | `640×480` | VirGL / `Mali-G31` | Template |
| `a133p-crossmix` *(template)* | TrimUI Smart Pro | CrossMix / Knulli | `4× Cortex-A53`, `896 MiB` | `1280×720` | VirGL / `glslangValidator` | Template |
| `sm8250-rocknix` *(template)* | Retroid Pocket 5 / Mini / Flip 2 | ROCKNIX | `4× Cortex-A76`, `4096 MiB` | `1920×1080` | VirGL / `glslangValidator` | Template |

See **[`docs/ADDING_DEVICES.md`](docs/ADDING_DEVICES.md)** for a complete guide to adding any other handheld or custom firmware.

## Key Capabilities

- **True CFW Environments (Not Containers):** Boots real **Arch-R** and **ROCKNIX** userspace (`systemd`, `Sway` Wayland compositor, `PipeWire`, real `PortMaster` `control.txt` / `funcs.txt` / `gptokeyb` / `gptokeyb2`, patched `/proc/device-tree/model`, hidden `/usr/lib/libGL.so.1` to catch missing `gl4es`).
- **Hardware-Accelerated Headless VirGL:** Renders guest OpenGL ES 2.0/3.1 on the host GPU via `virtio-gpu-gl-pci` + `-display egl-headless,rendernode=/dev/dri/renderD128` — works over headless SSH with no desktop login required.
- **Instant Warm-Pool & Isolated CoW Slots:** Each VM runs from thin CoW `qcow2` overlays inside `/dev/shm` tmpfs (`~50 MiB` per idle slot), pinned to isolated physical CPU cores (`get-slot-cpus.sh`), with separate throttled exFAT `EASYROMS` virtual microSD (`ports.qcow2`) and lease-holder TTL watchdogs.
- **Direct `< 1 ms` Input + Zero-SSH Capture (`v3.3.0`):**
  - `virtio-serial` channel (`org.portmaster.vpad` ↔ `vpad.sock`) delivers gamepad, analog trigger, mouse, and keyboard actions straight to `r36s-vpad` v3 with **~1–4 ms RTT and zero guest SSH**, supporting millisecond simultaneous multi-finger timeline macros (`@0 stick L 32000 0`, `@150 tap A 220`, `@280 tap R2 120`, `@400 capture`).
  - Direct local Unix `vnc.sock` capture grabs full 1920×1080 VirGL `egl-headless` frames in **~6–20 ms** (zero SSH, zero guest CPU, works even while the VM is paused!).
- **Bullet-Time Pause-While-Thinking (`freeze_on_think: true`):** Uses QMP `stop` (~0.5 ms) / `cont` (~0.3 ms) to freeze the guest virtual clock while the LLM thinks — giving agents **0 ms effective reaction latency** during tight platforming and combat. Combined with `telemetry: "fast"`, an entire `step` executes with **100% zero SSH** (~65 ms total host overhead for a 3-capture timeline!).
- **Hybrid Checkpoints (`r36s_session_checkpoint`):** Tries instant QMP VM RAM+device snapshots (`savevm`/`loadvm`) first, and transparently falls back on VirGL (`virgl is not yet migratable`) to persistent **`disk_state` checkpoints** (`~/r36s-bench/checkpoints/<profile>/<name>.tar.gz`) preserving exFAT saves, compiled shader caches (`ua_progcache`, `UnityShaderCache`), and configs across sessions (`r36s_session_start(..., checkpoint=...)`).
- **Instant 0.1s Multi-GB Port Hot-Plug (`host/make-port-disk.sh` + QMP `virtio-scsi-pci`):** Build a read-only exFAT `.qcow2` once on host NVMe (`make-port-disk.sh`) and attach a thin CoW overlay via `port_disk: "<name>"` in **< 0.2 seconds** with zero `/dev/shm` bloat (verified live with the **8.0 GB Nine Sols** Unity port on virtual RG Vita PRO!).
- **Virtual Gamepad + Analog Triggers + Mouse + Keyboard (`guest/r36s-vpad.c` v3):** Native static ARM64 `uinput` daemon supporting both **Nintendo / R36S (`GO-Super Gamepad`)** and **1:1 Linux `xpad` Xbox 360 (`Microsoft X-Box 360 pad`, `045e:028e`, `ABS_Z`/`ABS_RZ` triggers, `ABS_HAT0X`/`Y`, `BTN_MODE`)** layouts, plus `PortMaster Virtual Mouse` and `PortMaster Virtual Keyboard` (`key`/`kdown`/`kup`), listening simultaneously on `virtio-serial` (`ping`/`sync`) and `/run/r36s-vpad.fifo`.
- **Playtest-Optimized MCP Media & Logs:**
  - `frame_mode`: `compact` (960px JPEG ~35–55 KB — 40× smaller than 1080p PNG), `full` (native lossless PNG), `strip` (labeled 2×2 storyboard contact sheet via `capture` checkpoints), or `none`.
  - Auto port-log discovery (tails both `/tmp/port.log` and `$GAMEDIR/log.txt`) with automatic `[hitch]` suppression and consecutive duplicate line collapsing (`[x20]`).
  - `wait_log REGEX [timeout_sec]` action inside `step` to block until heavy Unity/Godot scenes finish loading without guesswork.
  - Hot-patch overlay (`r36s_session_patch`) + `r36s_session_relaunch` + fast ad-hoc guest shell (`r36s_session_exec`) for sub-second iteration cycles on multi-GB games.
- **Real Media & Teardown Audits (`host/analyze-media.py`):**
  - Live WAV PCM RMS dBFS & peak detection directly from QEMU HDA audio (catches muted/broken PipeWire/ALSA pipelines).
  - Framebuffer resolution, active bounding-box & 300 ms motion checks (catches black screens, freezes, and unscaled quarter-screen viewports).
  - Unmodified guest GLES shader capture (`MESA_SHADER_CAPTURE_PATH`) validated by Arm `malioc --core <MALI_CORE>` (when installed) or `glslangValidator`.
  - Teardown audit verifying `SELECT+START` hotkey exit, zero orphan processes (`gptokeyb`, `box64`, `gmloadernext`, port binaries), zero leftover `.squashfs` mounts, and zero `$HOME` save leaks outside exFAT.

## Quick Setup

### 1. Worker Host (Bazzite / Fedora / Ubuntu Linux with GPU)

Create an isolated `r36s-lab` Distrobox (keeps immutable hosts like Bazzite 100% untouched):

```bash
distrobox create --name r36s-lab --image docker.io/library/fedora:44
distrobox enter r36s-lab -- sudo dnf install -y \
  qemu-system-aarch64 qemu-img qemu-device-display-virtio-gpu-gl \
  qemu-ui-egl-headless qemu-ui-opengl dtc exfatprogs socat jq \
  openssh-clients ShellCheck python3-pillow binutils file bsdtar \
  parted e2fsprogs mesa-dri-drivers mesa-libEGL mesa-libGLES \
  virglrenderer glslang curl
```

Deploy scripts & profiles to `~/r36s-bench/` on the worker host:

```bash
mkdir -p ~/r36s-bench/profiles ~/r36s-bench/downloads ~/r36s-bench/base
cp -a host/* ~/r36s-bench/
cp -a profiles/* ~/r36s-bench/profiles/
cp -a guest/r36s-vpad.c ~/r36s-bench/
chmod +x ~/r36s-bench/*.sh ~/r36s-bench/*.py
```

Build golden images for the profiles you want (`r36s-archr` and/or `rgvitapro-rocknix`):

```bash
# Ensure passwordless SSH key exists for host -> guest SSH
[ -f ~/.ssh/id_ed25519 ] || ssh-keygen -t ed25519 -N "" -f ~/.ssh/id_ed25519

# Build R36S (Arch-R) and/or RG Vita PRO (ROCKNIX) golden images
./profiles/r36s-archr/build-image.sh \
  ~/r36s-bench/downloads/ArchR-R36S.aarch64-*.img.gz \
  ~/r36s-bench/downloads/ArchLinuxARM-aarch64-latest.tar.gz

./profiles/rgvitapro-rocknix/build-image.sh \
  ~/r36s-bench/downloads/ROCKNIX-RK3576.aarch64-*.img.gz \
  ~/r36s-bench/downloads/ArchLinuxARM-aarch64-latest.tar.gz
```

Enable persistent warm-pools (one or multiple profiles simultaneously!):

```bash
mkdir -p ~/.config/systemd/user
cp host/portmaster-warm-poold@.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now portmaster-warm-poold@r36s-archr.service
systemctl --user enable --now portmaster-warm-poold@rgvitapro-rocknix.service
```

### 2. Local MCP Client (Antigravity / Claude Code / Cursor)

Add `mcp/portmaster_bench_mcp.py` to your MCP config (e.g. `~/.gemini/config/mcp_config.json`):

```json
{
  "mcpServers": {
    "r36s-bench": {
      "command": "python3",
      "args": ["/path/to/portmaster-qemu-bench/mcp/portmaster_bench_mcp.py"],
      "env": {
        "PM_SSH_TARGET": "aoostar",
        "PM_DISTROBOX": "r36s-lab",
        "PM_DEFAULT_PROFILE": "r36s-archr"
      }
    }
  }
}
```

## MCP Tools Reference (v3.3.0)

| Tool | Description |
|---|---|
| `r36s_list_profiles` | List all configured device/CFW profiles (`r36s-archr`, `rgvitapro-rocknix`, custom), specs, warm slot counts, cached `port_disk` images, and saved checkpoints |
| `r36s_lint_port` | Local pre-flight PortMaster static linter (CRLF, symlinks, `shellcheck -S error`, `control.txt`/`pm_finish`, ELF arch/SONAME, `port.json`, `gameinfo.xml`, screenshot, 90 MB limit) |
| `r36s_pool_status` | Show warm READY slots per profile, active session IDs, and free `/dev/shm` |
| `r36s_session_start` | Claim a warm VM slot (`profile: "r36s-archr"` or `"rgvitapro-rocknix"`), deploy via tar archive OR 0.1s CoW `port_disk`, optionally pre-inject `checkpoint` & `env` overrides (`{"UA_FPS":"1"}`) and set `freeze_on_think: true` |
| `r36s_session_step` | Execute sequential OR millisecond `@<ms>` simultaneous timeline macros over direct `<1ms` `virtio-serial` + `vnc.sock` capture, with optional Bullet-Time `freeze_on_think: true` (QMP `stop`/`cont`) and 100% zero-SSH `telemetry: "fast"` mode |
| `r36s_session_checkpoint` | `save` / `load` / `list` / `delete` checkpoints: tries instant QMP VM RAM `savevm`/`loadvm` first, falling back seamlessly on VirGL to persistent `disk_state` checkpoints (exFAT saves + `ua_progcache` shader cache + configs) |
| `r36s_session_patch` | Upload a small changed-file overlay (`.sh`, shaders, `.dll`, `port.env`) into a running session in `< 0.5s` without re-uploading multi-GB assets |
| `r36s_session_exec` | Run a fast diagnostic shell command inside a live guest VM (auto-resumes & re-pauses if VM is in Bullet-Time freeze) |
| `r36s_session_inspect` | Read-only inspection: `ps`, `maps`, `psi`, `log`, `audio` (ALSA + live WAV RMS), `video` (bbox + 300 ms motion), `saves` (exFAT writes + `$HOME` leaks), `input` (`gptokeyb` + `/dev/input/event*` holders) |
| `r36s_session_relaunch` | Exit via `SELECT+START`, audit teardown, and relaunch inside the **same** VM & exFAT disk (preserving hot-patches, `env`, and saves) |
| `r36s_session_close` | Final audio check, `SELECT+START` exit test, BusyBox-safe teardown audit, guest GLES shader validation, and slot teardown/replenishment |
| `r36s_test_port` | One-shot batch run returning 3 PNG frames (boot, in-game, post-exit), audio RMS, memory/OOM stats, and shader diagnostics |

## Multi-GB + Bullet-Time Playtest Workflow (Verified on 8 GB Nine Sols)

```bash
# 1. Stage unpacked port once on worker host and pack reusable read-only exFAT CoW backing disk (~6s on NVMe):
~/r36s-bench/make-port-disk.sh ~/r36s-bench/test-ports/ninesols-stage ninesols-rgvitapro 16G

# 2. Launch via MCP in 0.1s with CoW hot-plug (optional pre-loaded warm shader/save checkpoint!):
#    r36s_session_start(port_disk="ninesols-rgvitapro", launch_script="Nine Sols.sh",
#                       profile="rgvitapro-rocknix", checkpoint="ninesols_title_cache",
#                       freeze_on_think=True, env={"UA_FPS":"1"})
#
# 3. Play in Zero-SSH Bullet-Time (~65ms overhead for a 3-capture millisecond multi-finger combo!):
#    r36s_session_step(session_id=sid,
#                      actions=["@0 stick L 32000 0", "@150 tap A 220", "@280 tap R2 120", "@450 capture"],
#                      frame_mode="strip", freeze_on_think=True, telemetry="fast")
#
# 4. Save reusable progress/shader-cache checkpoints at any point:
#    r36s_session_checkpoint(session_id=sid, action="save", name="ninesols_village")
```

## Recommended 5-Step Agent Verification Loop

1. **Static Filter (`r36s_lint_port`)** — Catch CRLF, symlinks, shellcheck errors, missing `pm_finish`, or wrong ELF arch before booting a VM.
2. **Cold Boot (`r36s_session_start`)** — Pick `profile` (`r36s-archr` or `rgvitapro-rocknix`), verify `port_running == true`, `oom_kills == 0`, and visual boot frame.
3. **Render, Audio & Input (`r36s_session_inspect` + `r36s_session_step`)** — Check `video` (`resolution_ok == true`, `viewport_warning == null`), `audio` (`has_audible_signal == true`), `input`, and navigate into gameplay via gamepad or mouse.
4. **Saves & Idempotency (`r36s_session_inspect saves` → `r36s_session_relaunch`)** — Confirm saves land on exFAT (zero `$HOME` leaks) and persist across relaunch.
5. **Teardown & Shaders (`r36s_session_close`)** — Confirm `hotkey_exit_ok == true`, empty `orphan_processes`/`leftover_squashfs`, and `mali_shader_errors == 0`.

## Adding Your Own Device / CFW

See **[`docs/ADDING_DEVICES.md`](docs/ADDING_DEVICES.md)** for full step-by-step instructions and concrete examples for **RG Vita PRO (ROCKNIX)**, **R36S (Arch-R / ArkOS / AmberELEC)**, **RG35XX / RG40XX (H700 muOS / Knulli)**, **TrimUI Smart Pro (CrossMix / Knulli)**, **RGB30 / X55 / RG353 (RK3566 ROCKNIX)**, and **Retroid Pocket 5 / Odin 2 (Snapdragon ROCKNIX)**.

## License

Licensed under the [MIT License](LICENSE).
