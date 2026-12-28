# PortMaster Headless Virtual Bench QA Playbook (`SKILL.md`)

Install this playbook into your AI coding agent's skills directory (for example `~/.gemini/config/skills/portmaster-bench-qa/SKILL.md` for Antigravity) so every porting session automatically uses the fastest, highest-signal workflow with `portmaster-bench`.

---

```markdown
---
name: portmaster-bench-qa
description: >-
  End-to-end PortMaster QA and playtesting workflow using the portmaster-bench
  (pm_*) headless QEMU + VirGL MCP server (R36S Arch-R, RG Vita PRO ROCKNIX,
  TrimUI Smart Pro S spruceOS, and custom CFW profiles). Use whenever linting,
  deploying, playtesting, debugging, or signing off any PortMaster ARM64/armhf
  port (native, SDL2, Unity, Godot, GameMaker, Mono, or Box64).
---

# PortMaster Headless Virtual Bench QA Workflow (`pm_*`, v4.17)

## 1. Static Pre-Flight First (`pm_lint_port` + `autofix`)
Always run `pm_lint_port(source_path=..., profile="<target_profile>")` before booting a VM. Pass `autofix=True` (`dry_run=True` preview, `dry_run=False` apply, optionally with `case_mismatches` from `gl_stats.enoent_case_mismatches`) to deterministically strip BOM/CRLF, remove build-host `RPATH` via `patchelf`, and apply safe two-step case renames. Fix all static errors and warnings first:
- CRLF endings, **UTF-8 BOM** (`\xef\xbb\xbf` before `#!` or in `.gptk`/`.json`), symlinks, `.gitkeep` files, **exFAT/FAT32 illegal filename chars** (`:*?"<>|\` or trailing `.`/` `), exFAT↔ext4 case collisions, `shellcheck -S error`.
- Mandatory `control.txt` / `get_controls` / `pm_finish`, **`SDL_GAMECONTROLLERCONFIG="$sdl_controllerconfig"`** export check, **`MUOS_NON_PORTABLE_LAUNCHER`** (flags unguarded `systemctl`/`busctl`/`journalctl`/`pactl`/`paplay`/`pw-cli`, hardcoded `SDL_AUDIODRIVER=pulseaudio`, or `SDL_VIDEODRIVER=wayland` that fail on muOS / pure-ALSA / kmsdrm CFWs), `port.json` `attr.runtime`/`arch` alignment, and **`PORTMASTER_PR_METADATA`** catalog audit (valid `attr.genres`/`attr.reqs`, boolean `attr.rtr` + `attr.inst`, unescaped `&` in `gameinfo.xml`, `cover.png` resolution).
- **`gptokeyb` / `gptokeyb2` static audit**: catches missing background `&`, broken or case-mismatched `-c <file.gptk>` paths on ext4, `.sh` wrapper targets, and process names exceeding Linux's 15-byte `/proc/<pid>/comm` limit (`TASK_COMM_LEN - 1`).
- **Dual-SD & `DT_NEEDED` audit**: flags hardcoded `/roms/ports` / `/storage/roms/ports` paths (use `$GAMEDIR` / `$directory`) and unresolved `DT_NEEDED` shared libraries missing from port `libs/` that may not exist on minimal CFWs (muOS/CrossMix).
- **Forbidden system GPU/display driver libs & bundled `libSDL2`**: blocks `libEGL`/`libGLESv2`/`libgbm`/`libdrm`/`libwayland-client`/`libmali` in `libs/` (breaks real handheld `libmali`/Wayland), and warns (`BUNDLED_SDL2_ROTATION_RISK`) if `libSDL2-2.0.so*` is bundled (overrides CFW portrait MIPI-DSI rotation & gamepad mappings).
- Hardcoded build-host `RPATH`/`RUNPATH` (`/home/...`, `/tmp/...`), **per-symbol `GLIBC_*`/`GLIBCXX_*` ABI ceiling** (zero-dependency `.gnu.version_r` + `.dynsym` parser naming exact offending symbols like `__isoc23_strtol`), and `$HOME/.config` save leaks missing `bind_directories`.

## 2. Smart Session Start & Default Mali-Strict Mode (GLES + Vulkan Venus)
- Small ports (< 300 MB): pass `source_path` directly (guest `drop_caches` runs automatically after tar unpack).
- Large ports (>= 500 MB): stage once via `make-port-disk.sh` (includes pre-copy exFAT case-folding collision audit) and launch in ~0.1s with `port_disk="<name>"`.
- **Strict non-Xbox controller check (`strict_input=True` or persona `'retrogame'`/`'muos'`/`'h700'`/`'rg40xxh'`):** pass `strict_input=True` to `pm_session_start` to switch guest `pm-vpad` to a real `BUS_HOST` non-Xbox persona, inject its SDL mapping ONLY into PortMaster `control.txt`, and unset global `SDL_GAMECONTROLLERCONFIG` — immediately catching launchers missing `$sdl_controllerconfig` on Step 1.
- **`PM_MALI_STRICT=1` is enabled by default on all Mali profiles** (disabled on Adreno `sm8250-rocknix`, overridable via `env={"PM_MALI_STRICT": "0"}`): hides VirGL `S3TC`/`DXT`/`BPTC`/`RGTC`/`LATC` extensions + `GL_COMPRESSED_TEXTURE_FORMATS`, masks Vulkan `textureCompressionBC` + **`dualSrcBlend = VK_FALSE`** + `vkGetPhysicalDeviceFormatProperties*` / `vkGetPhysicalDeviceImageFormatProperties*` (`VK_ERROR_FORMAT_NOT_SUPPORTED` for BC1..BC7), clamps `GL_MAX_TEXTURE_SIZE`/`maxImageDimension2D` (`8192` Bifrost / `4096` Utgard), and rejects `eglBindAPI(EGL_OPENGL_API)` unless `PM_ALLOW_DESKTOP_GL=1` is set. Also tracks Vulkan render passes (`fbo_switches_avg`), late Vulkan PSO compiles (`vk_late_pipelines`), runtime `EXFAT_COMPAT_RISK` (`symlink`/illegal write paths inside ports dir), splits mapped vs unmapped `vk_vram` in `UMA_OOM_RISK`, and auto-scrubs `LD_PRELOAD` for `box64`/`box86` internal loaders.
- **Parallel cross-profile sessions:** `rgvitapro-rocknix` and `tsps-spruce` share host physical cores `4..7`; `session-ctl.sh` serializes active steps via a cross-profile `flock` and flags `CPU_CORE_CONTENTION` if two unpaused `accurate` sessions overlap — always use `freeze_on_think: true` when keeping both open.
- Iterate via `pm_session_patch` + `pm_session_relaunch`; save warm shader/progress checkpoints with `pm_session_checkpoint`.

## 3. Fast Interactive Playtesting, Visual-Sync Replay & Matrix Sign-Off
- Navigate menus and gameplay in `telemetry: "fast"` (100% Zero-SSH via `virtio-serial` + `vnc.sock` + `audio.wav`).
- Use `freeze_on_think: true` + `@<ms>` timelines + `frame_mode: "strip"` for action/combat; use `frame_mode: "full"` for text/font/shader inspection.
- Every `pm_session_step` is automatically recorded with a resolution-independent 64-bit **`visual_anchor_dhash`** and persisted to `*.trace.json` (+ `*.latest.trace.json`) on `pm_session_close`. After applying an optimization or porting to another device profile, run **`pm_session_replay(session_id=sid, trace="latest")`** (or `trace="rgvitapro-rocknix:latest", sync_visual=True` for cross-profile parity, or **`repeat=4`** to run OLS regression across passes and catch slow **`MEMORY_LEAK_SLOPE_RISK`** RAM/VRAM leaks!) followed by `pm_session_close(baseline_report="latest")` for repeatable apples-to-apples A/B benchmarks.
- For final multi-device sign-off in a single call, use **`pm_bench_matrix(launch_script=..., preset="all"|"1gb-strict"|"mid-high", trace="...", sync_visual=True, verify_relaunch=True, hw_ssh_target="root@<ip>")`** (`preset="1gb-strict"` targets `["h700-muos", "r36s-archr"]`, fails automatically on `GUEST_OOM_KILLED` / `UMA_OOM_RISK`, optionally appends a hybrid physical hardware / ARM64 KVM SBC row with `--compare-hw`, and emits **`recommended_attr_reqs`** such as `"power"` or `"!lowres"`). To verify square 1:1 (RG CubeXX/RGB30) or 3:2 (RG34XX) UI scaling without a dedicated warm pool, call **`pm_test_port(..., profile="h700-muos", override_res="720x720")`** (or `"720x480"`).
- Per-profile button layout: `r36s-archr` / `h700-muos` (Nintendo: `B`=Confirm, `A`=Cancel; `h700-muos` has `zram=0` hard OOM & `GUIDE+START` exit) vs `rgvitapro-rocknix` / `tsps-spruce` (Xbox: `A`=Confirm, `B`=Cancel).

## 4. Targeted Diagnostics, Deep Tracing & Reverse-Engineering Loop (`v4.17`)
Inspect `gl_stats` (including pre-frame `+32 MiB` VRAM checkpoints, `zram=0`/`cma` strict `UMA_OOM_RISK`, offline `NET_CALL_ATTEMPT` / `NET_CALL_OFFLINE_RISK`, `flight_recorder` cold-path `caller` RVAs & `shader_compile_errors`), `guest_oom_killed` (kernel `dmesg` OOM-killer victims), `shader_validation` (including `runtime_failed_shaders` GLSL source + `InfoLog` AND binary SPIR-V Mali complexity analysis `spirv_heavy_shaders` / `mali_heavy_shader_risk` for both GLES `glslangValidator -G` AND direct Vulkan `vkCreateShaderModule` `.spv` captures), `io_streaming`, `zram_thrashing`, `estimated_hw_fps`, `tcg_jit_summary`, `crash_report` (including `first_app_frame_rva` below `libc`/`libpthread` for Mono/box64 `SIGABRT` & `box64_emulated_crash` `x64_rip`), and `remediation_hints` on `step(telemetry="full")`, `inspect`, and `close`:
- `video`: `resolution_ok`, `viewport_warning`, motion, headless `fps_hud` (Mesa `GALLIUM_HUD` → `VK_LAYER_MESA_overlay` CSV → `pm-glstats.so` Vulkan `vkQueuePresentKHR` fallback), and `gl_stats` (GLES + Vulkan VRAM/draws + FBO 0 `glViewport` vs EGL surface geometry + `flight_recorder` caller RVAs for `PIPE_STALL`/`DESKTOP_TEX`/`SHADER_ERR`/`DLOPEN_NULL`/`EXFAT_COMPAT`/`NET_CALL_ATTEMPT`).
- `pm_session_inspect(session_id, kind="passes")`: one-shot `SIGUSR1` capture of every GLES FBO / `VkRenderPass` in a single presented frame (`size`, `draws`, `clears`, `stalls`, `program`, `caller=module+0xRVA`) + dumps active pass shader GLSL (`pass_prog_*.{vert,frag}`) for SPIR-V / Mali cost auditing on close.
- `pm_session_inspect(session_id, kind="hang")` & `diag_trace`: on frozen/deadlocked ports, inspect per-thread `wchan`, guest `gdb` backtraces, host QEMU `gdb.sock`, kernel OOM-killer victims (`guest_oom_killed`), and resolved post-mortem `crash_report` (`pc_rva`, `lr_rva`, `first_app_frame_rva`, `backtrace_rva`, `box64_emulated_crash`, `flight_tail`). For silent early exits before frame 1, relaunch with `pm_session_start(..., diag_trace="ld"|"syscalls")`.
- `pm_test_port(..., tcg_profile="rk3326-cache"|"hotblocks", trace="latest")`: runs an ephemeral cold-slot QEMU TCG plugin profiling pass (`libcache.so` 256 KB L2 RK3326 model or `libhotblocks.so`) and resolves raw softmmu PCs against `/proc/<pid>/maps` into top-15 `module+0xRVA` hotspots.
- `pm_decompile_target(port_dir, target)` + **`host/patch-elf.py`** + **`port-shims/`**: feed any `module+0xRVA` from `flight_recorder` / `passes.json` / `crash_report` / `profile-tcg` (or `Assembly-CSharp.dll::Type.Method`) OR use search selectors **`[file::]str:<pattern>`** / **`[file::]xref:<symbol_or_hex>`** to locate & inspect culprit functions via local headless `r2`+`r2ghidra` (`pdg`), `ilspycmd`, `Il2CppDumper`, or `objdump`. Apply surgical native binary patches transactionally via `host/patch-elf.py`, patch Unity Mono / FNA `.dll` methods via `port-shims/mono-il-patcher/` (`Mono.Cecil`), or drop in `libpm_compat.so` (`host/build-compat-shim.sh` → `$GAMEDIR/libs/libpm_compat.so` with `PM_SHIM_NO_GLFINISH=1`, `PM_SHIM_FAST_OFFLINE=1`, `PM_SHIM_ICASE_OPEN=1`).
- `audio`: ALSA `RUNNING`, `has_audible_signal`, and `dropout_events == 0` (`audio_underrun_warning: false`).
- `saves`: exFAT writes via `bind_directories`/`bind_files` with zero `$HOME` leaks.
- `psi`: memory/CPU pressure + `tcg_jit` (`code_gen_pct`, `tb_flush_count_delta`, `tb_invalidate_per_sec_gameplay`).

## 5. Automated Remediation Map (`remediation_hints`)

| Risk Flag / Signal | Root Cause on Physical Handheld | Concrete Fix |
|---|---|---|
| `DESKTOP_GL_CONTEXT_RISK` | Port requests Desktop OpenGL (`eglBindAPI(EGL_OPENGL_API)` or non-`"OpenGL ES"` `GL_VERSION`) which Mesa VirGL allows but `libmali` rejects | Force OpenGL ES (`SDL_VIDEO_GL_DRIVER` / `LIBGL_ES=2`) or wrap Desktop GL with `gl4es` |
| `MALI_DESKTOP_TEX_RISK` | Port uploads S3TC/DXT/BPTC/RGTC textures that VirGL accepts but native Mali GLES lacks (`GL_INVALID_ENUM` / black sprites / 4–8× gl4es RAM blowup) | Transcode textures to ASTC/ETC2 (verified automatically under default `PM_MALI_STRICT=1`) |
| `MALI_TEX_SIZE_RISK` | Atlas exceeds `8192px` (Bifrost Mali-G31/G52/G57) or `4096px` (Utgard) | Downscale oversized spritesheets/atlases within target `GL_MAX_TEXTURE_SIZE` |
| `VIEWPORT_CLIP_RISK` | FBO 0 `glViewport` exceeds EGL surface dimensions (e.g. hardcoded 720p/1080p clipped on 640×480 screen) | Query `DISPLAY_WIDTH`/`DISPLAY_HEIGHT` or scale backbuffer to window dimensions |
| `VIEWPORT_UNSCALED_RISK` | FBO 0 `glViewport` covers `< 85%` on both axes (unscaled corner render, distinct from centered letterbox/pillarbox) | Scale viewport to fit surface preserving aspect ratio |
| `UMA_OOM_RISK` | CPU RAM + peak `estimated_uma_vram_peak_mb` (GLES + Vulkan) leaves `< 96 MB` (or `< 128 MB + CMA` on `zram=0` profiles like `h700-muos`) | Halve texture resolution / mipmaps (`masterTextureLimit=1`) & shrink render targets |
| `GUEST_OOM_KILLED` | Linux kernel OOM killer sent `SIGKILL` to the game process (parsed from `dmesg`; pre-frame `+32 MiB` VRAM checkpoints preserve peak allocation) | Reduce asset/texture memory footprint or texture streaming budget to fit within 1 GB `zram=0` hard ceiling |
| `MALI_HEAVY_SHADER_RISK` | SPIR-V static audit (GLES or direct Vulkan `.spv`) flagged heavy fragment shaders (loops with texture fetches, `discard` breaking Mali Early-Z, high transcendentals, or `highp` FP32 dominance) | Simplify fullscreen post-FX, replace `discard` with alpha blend where possible, and switch fragment math to `mediump` (FP16) |
| `NET_CALL_OFFLINE_RISK` | Runtime called external `getaddrinfo()` or non-local `connect()` (recorded under offline `restrict=on` sandbox in `flight_recorder` `NET_CALL_ATTEMPT` with caller RVA) | Stub Steamworks/analytics/leaderboard calls or preload `libpm_compat.so` with `PM_SHIM_FAST_OFFLINE=1` so offline handhelds never stall 30–60s |
| `MEMORY_LEAK_SLOPE_RISK` | Cyclic `pm_session_replay(repeat>=3)` detected sustained `>= 4 MB/1000 frames` (`R² >= 0.70`) monotonic RAM/VRAM growth after warm-up | Enable `LIBGL_SHRINK` on `gl4es`, audit missing `glDeleteTextures`/`UnloadUnusedAssets`, and re-verify with `repeat=4` |
| `ZRAM_THRASH_RISK` | Sustained `/proc/vmstat` ZRAM paging (`>= 250 pages/s` or `PSI mem some avg10 >= 15%`) during gameplay on 1 GB profiles | Shrink active RAM/VRAM working set (half-res textures, smaller audio/stream caches) to eliminate 100–250 ms ZRAM hitches |
| `MALI_TBDR_FBO_OR_STALL` | `fbo_switches_avg > 12` or `glReadPixels`/`glFinish` mid-frame stalls flush Mali TBDR tiles | Disable fullscreen post-FX (bloom/CRT/MSAA/heavy shadows) & remove mid-frame readbacks |
| `LATE_SHADER_STUTTER_RISK` | `>= 5` GLES shaders/programs or Vulkan PSOs compiled during gameplay (`frames >= 120`) | Pre-warm shaders/PSOs at load or persist GLES/Vulkan pipeline cache (`ua_progcache` / `MESA_SHADER_CACHE_DIR`) |
| `EXFAT_COMPAT_RISK` | Runtime called `symlink()`/`symlinkat()` or tried creating exFAT-illegal filenames (`:*?"<>|\`, trailing `.`/` `) inside ports dir | Replace runtime symlinks with `bind_directories`/`bind_files` and sanitize save/cache filenames |
| `CASE_MISMATCH_ENOENT` | Windows→Linux ext4 case mismatch (`Audio/Hit.wav` vs `audio/hit.wav`) | Rename files/dirs to exact requested case from `gl_stats.enoent_case_mismatches` (no symlinks!) |
| `SDCARD_STREAMING_RISK` | Block-layer `read_mb_s` or `read_iops` exceeds 75% of real microSD budget | Repackage large streaming audio/asset bundles into smaller chunks or preload hot banks |
| `TCG_TB_PRESSURE` | QEMU `code_gen_buffer >= 85%` or `tb_flush_count_delta > 0` | Raise `QEMU_TB_SIZE_MB` (1024/2048) in `profile.env` (host-only RAM) |
| `CPU_CORE_CONTENTION` | Two unpaused `accurate` sessions overlap host cores `4..7` | Use `freeze_on_think: true` or close the overlapping session for repeatable FPS/p99 |
| `MAGENTA_SHADER_FALLBACK_RISK` | `>= 0.5%` of frame is pure `#FF00FF` (Unity `Hidden/InternalErrorShader`) despite `shader_errors: 0` | Inspect/patch missing GLES3/Vulkan shader variants in AssetBundle |
| `AUDIO_STATIC_NOISE_RISK` | Full-scale PCM clipping (`clip_ratio >= 15%`), DC offset, or loud white noise (`F32LE -> S16LE` mismatch) | Fix audio sample format / ALSA sink / ARM Vorbis/ADPCM decoder |

## 6. Mandatory Relaunch, A/B Diff, Teardown & Hardware Cross-Check
1. Run `pm_session_relaunch` once to confirm save persistence, `.installed` idempotency, and clean exit.
2. Close with `pm_session_close(test_hotkey_exit=True, baseline_report="latest")` during iterative optimization to get a compact `regression_diff` (`fps_delta_pct`, `p99_delta_ms`, `uma_vram_delta_mb`, `resolved_risks`, `new_risks`, `verdict`) alongside `hotkey_exit_ok: true`, empty `teardown_audit`, `shader_errors: 0`, `audio_underrun_warning: false`, `uma_oom_risk: false`, and empty `remediation_hints`.
3. When validating on physical hardware over Wi-Fi SSH, run `host/hw-ssh-run.sh --glstats --telemetry-out hw.json` (deploys dual-arch `aarch64` + `armhf` `pm-glstats.so`) and feed both outputs into `host/calibrate-slot.py --compare-hw vm_close.json hw.json` to calibrate real Mali UMA overhead and post-PGO FPS multipliers.
```
