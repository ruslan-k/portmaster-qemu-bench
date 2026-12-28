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

# PortMaster Headless Virtual Bench QA Workflow (`pm_*`, v4.8)

## 1. Static Pre-Flight First (`pm_lint_port`)
Always run `pm_lint_port(source_path=..., profile="<target_profile>")` before booting a VM. Fix all static errors and warnings first:
- CRLF endings, symlinks, `.gitkeep` files, exFAT↔ext4 case collisions, `shellcheck -S error`.
- Mandatory `control.txt` / `get_controls` / `pm_finish`, `port.json` `attr.runtime` and `attr.arch` ELF `e_machine` alignment.
- **Forbidden system GPU/display driver libs** (`libEGL.so*`, `libGLESv2.so*`, `libgbm.so*`, `libdrm.so*`, `libwayland-client.so*`, `libmali.so*`) accidentally bundled in `libs/` — breaks real handheld `libmali`/Wayland even when Mesa in QEMU tolerates them.
- Hardcoded build-host `RPATH`/`RUNPATH` (`/home/...`, `/tmp/...`), `MAX_GLIBC_VER` ceiling, and `$HOME/.config` save leaks missing `bind_directories`.

## 2. Smart Session Start & Mali-Strict Mode
- Small ports (< 300 MB): pass `source_path` directly (guest `drop_caches` runs automatically after tar unpack).
- Large ports (>= 500 MB): stage once via `make-port-disk.sh` and launch in ~0.1s with `port_disk="<name>"`.
- **`PM_MALI_STRICT=1` (`env={"PM_MALI_STRICT": "1"}`)**: use on `gl4es`, Box64, FNA, Unity, or Godot ports to hide host VirGL `S3TC`/`DXT`/`BPTC`/`RGTC` extensions and clamp `GL_MAX_TEXTURE_SIZE` (`8192` Bifrost / `4096` Utgard). Forces the exact software texture decompression branch used on physical `libmali`/`Panfrost`, exposing hidden 4–8× UMA VRAM explosions inside QEMU.
- Iterate via `pm_session_patch` + `pm_session_relaunch`; save warm shader/progress checkpoints with `pm_session_checkpoint`.

## 3. Fast Interactive Playtesting (`telemetry: "fast"`)
- Navigate menus and gameplay in `telemetry: "fast"` (100% Zero-SSH via `virtio-serial` + `vnc.sock` + `audio.wav`).
- Use `freeze_on_think: true` + `@<ms>` timelines + `frame_mode: "strip"` for action/combat; use `frame_mode: "full"` for text/font/shader inspection.
- Per-profile button layout: `r36s-archr` (Nintendo: `B`=Confirm, `A`=Cancel) vs `rgvitapro-rocknix` / `tsps-spruce` (Xbox: `A`=Confirm, `B`=Cancel).

## 4. Targeted Diagnostics & v4.8 Risk Telemetry
Inspect `gl_stats`, `io_streaming`, `estimated_hw_fps`, `tcg_jit_summary`, and `remediation_hints` on `step(telemetry="full")`, `inspect`, and `close`:
- `video`: `resolution_ok`, `viewport_warning`, motion, headless Mesa `fps_hud` (`avg`/`p1_low`/`frametime_p99_ms`), and `gl_stats`.
- `audio`: ALSA `RUNNING`, `has_audible_signal`, and `dropout_events == 0` (`audio_underrun_warning: false`).
- `saves`: exFAT writes via `bind_directories`/`bind_files` with zero `$HOME` leaks.
- `psi`: memory/CPU pressure + `tcg_jit` (`code_gen_pct`, `tb_flush_count_delta`, `tb_invalidate_per_sec_gameplay`).

## 5. Automated Remediation Map (`remediation_hints`)

| Risk Flag / Signal | Root Cause on Physical Handheld | Concrete Fix |
|---|---|---|
| `MALI_DESKTOP_TEX_RISK` | Port uploads S3TC/DXT/BPTC/RGTC textures that VirGL accepts but native Mali GLES lacks (`GL_INVALID_ENUM` / black sprites / 4–8× gl4es RAM blowup) | Transcode textures to ASTC/ETC2 (or verify fallback under `PM_MALI_STRICT=1`) |
| `MALI_TEX_SIZE_RISK` | Atlas exceeds `8192px` (Bifrost Mali-G31/G52/G57) or `4096px` (Utgard) | Downscale oversized spritesheets/atlases within target `GL_MAX_TEXTURE_SIZE` |
| `UMA_OOM_RISK` | CPU RAM + peak `estimated_uma_vram_peak_mb` leaves `< 96 MB` on 1 GB UMA device | Halve texture resolution / mipmaps (`masterTextureLimit=1`) & shrink render targets |
| `MALI_TBDR_FBO_OR_STALL` | `fbo_switches_avg > 12` or `glReadPixels`/`glFinish` mid-frame stalls flush Mali TBDR tiles | Disable fullscreen post-FX (bloom/CRT/MSAA/heavy shadows) & remove mid-frame readbacks |
| `LATE_SHADER_STUTTER_RISK` | `>= 5` shaders/programs compiled during gameplay (`frames >= 120`) | Pre-warm shaders at load or persist GLES program cache (`ua_progcache` / `MESA_SHADER_CACHE_DIR`) |
| `CASE_MISMATCH_ENOENT` | Windows→Linux ext4 case mismatch (`Audio/Hit.wav` vs `audio/hit.wav`) | Rename files/dirs to exact requested case from `gl_stats.enoent_case_mismatches` (no symlinks!) |
| `SDCARD_STREAMING_RISK` | Block-layer `read_mb_s` or `read_iops` exceeds 75% of real microSD budget | Repackage large streaming audio/asset bundles into smaller chunks or preload hot banks |
| `TCG_TB_PRESSURE` | QEMU `code_gen_buffer >= 85%` or `tb_flush_count_delta > 0` | Raise `QEMU_TB_SIZE_MB` (1024/2048) in `profile.env` (host-only RAM) |

## 6. Mandatory Relaunch, Teardown & Hardware Cross-Check
1. Run `pm_session_relaunch` once to confirm save persistence, `.installed` idempotency, and clean exit.
2. Close with `pm_session_close(test_hotkey_exit=True)` and verify `hotkey_exit_ok: true`, empty `teardown_audit`, `shader_errors: 0`, `audio_underrun_warning: false`, `uma_oom_risk: false`, and empty/resolved `remediation_hints`.
3. When validating on physical hardware over Wi-Fi SSH, run `host/hw-ssh-run.sh --glstats --telemetry-out hw.json` and feed both outputs into `host/calibrate-slot.py --compare-hw vm_close.json hw.json` to calibrate real Mali UMA overhead and post-PGO FPS multipliers.
```
