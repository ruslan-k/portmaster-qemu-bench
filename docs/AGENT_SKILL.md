# PortMaster Headless Virtual Bench QA Playbook (`SKILL.md`)

Install this playbook into your AI coding agent's skills directory (for example `~/.gemini/config/skills/portmaster-bench-qa/SKILL.md` for Antigravity) so every porting session automatically uses the fastest, highest-signal workflow with `portmaster-bench`.

---

```markdown
---
name: portmaster-bench-qa
description: >-
  End-to-end PortMaster QA and playtesting workflow using the portmaster-bench
  (pm_*) headless QEMU + VirGL MCP server (R36S Arch-R, RG Vita PRO ROCKNIX,
  and custom CFW profiles). Use whenever linting, deploying, playtesting,
  debugging, or signing off any PortMaster ARM64 port (native, SDL2, Unity,
  Godot, GameMaker, Mono, or Box64).
---

# PortMaster Headless Virtual Bench QA Workflow (`pm_*`)

## 1. Static Pre-Flight First (`pm_lint_port`)
Always run `pm_lint_port(source_path=..., profile="<target_profile>")` before booting a VM. Fix all static errors first: CRLF endings, symlinks, `.gitkeep` files, exFAT/ext4 case collisions, `shellcheck -S error`, mandatory `control.txt`/`get_controls`/`pm_finish`, ELF arch/SONAME/`MAX_GLIBC_VER` compatibility, and `port.json` `attr.runtime` references.

## 2. Smart Session Start & Large Port Deployment
- Small ports (< 300 MB): pass `source_path` directly (guest `drop_caches` runs automatically after tar unpack).
- Large ports (>= 500 MB): stage once via `make-port-disk.sh` and launch in ~0.1s with `port_disk="<name>"`.
- Iterate via `pm_session_patch` + `pm_session_relaunch`; save warm shader/progress checkpoints with `pm_session_checkpoint`.

## 3. Fast Interactive Playtesting (`telemetry: "fast"`)
- Navigate menus and gameplay in `telemetry: "fast"` (100% Zero-SSH via `virtio-serial` + `vnc.sock` + `audio.wav`).
- Use `freeze_on_think: true` + `@<ms>` timelines + `frame_mode: "strip"` for action/combat; use `frame_mode: "full"` for text/font/shader inspection.
- Per-profile button layout: `r36s-archr` (Nintendo: `B`=Confirm, `A`=Cancel) vs `rgvitapro-rocknix` (Xbox: `A`=Confirm, `B`=Cancel).

## 4. Targeted Diagnostics & Headless FPS / Audio Checks
Call `pm_session_inspect` only at checkpoints or failures:
- `video`: native `resolution_ok`, `viewport_warning`, motion, and zero-overlay headless Mesa `fps_hud` (`GALLIUM_HUD_VISIBLE=false`).
- `audio`: ALSA `RUNNING`, `has_audible_signal`, and `dropout_events == 0` (`audio_underrun_warning: false`).
- `saves`: exFAT writes via `bind_directories`/`bind_files` with zero `$HOME` leaks.
- `log` / `maps` / `input` / `psi`: crash/lib/input/OOM diagnostics.

## 5. Mandatory Relaunch & Teardown Sign-Off
1. Run `pm_session_relaunch` once to confirm save persistence, `.installed` idempotency, and clean exit.
2. Close with `pm_session_close(test_hotkey_exit=True)` and verify `hotkey_exit_ok: true`, zero orphans/squashfs/`$HOME` leaks, `shader_errors: 0`, `audio_underrun_warning: false`, and healthy headless `fps_summary`.
```
