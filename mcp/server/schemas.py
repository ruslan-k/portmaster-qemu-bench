"""MCP JSON tool schemas (16 consolidated device-agnostic pm_* tools)."""
from __future__ import annotations

from .transport import DEFAULT_PROFILE

PROFILE_PROP = {
    "type": "string",
    "description": (
        "Target handheld/CFW profile ID (e.g. 'r36s-archr' for R36S 640x480 Arch-R, "
        "'rgvitapro-rocknix' for Anbernic RG Vita PRO 1920x1080 ROCKNIX, or any custom profile). "
        f"Defaults to '{DEFAULT_PROFILE}'."
    ),
    "default": DEFAULT_PROFILE,
}

FRAME_MODE_PROP = {
    "type": "string",
    "enum": ["compact", "full", "none", "strip"],
    "default": "compact",
    "description": "'compact' (960px JPEG ~50KB), 'full' (native lossless PNG), 'strip' (2x2 labeled storyboard contact sheet for compound action macros), or 'none' (skip frame capture).",
}

TOOLS = [
    {
        "name": "pm_list_profiles",
        "description": (
            "List all configured handheld/CFW QEMU profiles on the worker host (CPU, RAM, display resolution, "
            "shader validator, exit hotkey, calibration fidelity, golden image readiness, warm READY slots), "
            "cached instant-mount multi-GB port disks, and saved checkpoints."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "pm_calibrate_profile",
        "description": (
            "Run closed-loop Hardware-Twin auto-calibration (host/calibrate-slot.py) against a physical device's "
            "profiles/<profile>/fingerprint.json: solves sub-frame 4ms cgroup v2 cpu.max quotas per cluster via "
            "Amdahl harmonic scoring + damped secant iterations, computes exact QEMU -m RAM minus UMA VRAM tax, "
            "tunes microSD throttling, writes host-local ~/.cache/portmaster-bench/<host-id>/<profile>-<hash>.cal.env, "
            "and reports calibration_fidelity."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {
                    "type": "string",
                    "description": "Target handheld profile ID (e.g. 'r36s-archr', 'rgvitapro-rocknix').",
                },
                "preset": {
                    "type": "string",
                    "enum": ["game_engine", "balanced", "vector_heavy", "logic_heavy"],
                    "default": "game_engine",
                    "description": "CPU Amdahl harmonic weighting preset: game_engine (default; avoids L3/NEON false throttling and uses pm-probe-2.0 ptr_chase/indirect/fp_phys when present), balanced, vector_heavy, logic_heavy.",
                },
                "verify": {
                    "type": "boolean",
                    "default": True,
                    "description": "Re-boot calibration slot with the generated .cal.env and verify CPU/RAM/SD tolerances.",
                },
                "fingerprint_path": {
                    "type": "string",
                    "description": "Optional explicit path to fingerprint.json on the worker host (defaults to profiles/<profile>/fingerprint.json).",
                },
            },
            "required": ["profile"],
        },
    },
    {
        "name": "pm_lint_port",
        "description": (
            "Fast local pre-flight PortMaster packaging check before VM boot: CRLF/BOM line endings, symlinks, "
            "exFAT/FAT32 illegal filename chars and case collisions, shellcheck -S error, control.txt/get_controls/"
            "SDL_GAMECONTROLLERCONFIG/pm_finish, muOS/non-systemd/pure-ALSA portability audit, gptokeyb/gptokeyb2 "
            "background '&' / -c .gptk path / 15-byte comm audit, hardcoded dual-SD paths, ELF architecture/SONAMEs/"
            "unresolved DT_NEEDED/RPATH/forbidden GPU libs/bundled libSDL2 rotation risk/GLIBC ceiling, Godot .pck/"
            "GameMaker data.win/LÖVE .love (LuaJIT bytecode & conf.lua)/Box64 x86_64 (emulated sys libs & AVX2/AVX-512) "
            "streaming inspectors, port.json attr.runtime/arch cross-check, gameinfo.xml, screenshot, and 90MB limit. "
            "Pass autofix=True (default dry_run=True; set dry_run=False to apply) to deterministically strip BOM/CRLF, "
            "remove hardcoded build-host RPATH via patchelf, and apply two-step case renames from case_mismatches. "
            "Pass package_zip=True (or output_zip='<path>.zip') to run host/package-port.py: strips scratch artifacts, "
            "enforces NON_RTR_ASSET_LEAK_ERROR on rtr=false ports, and optionally updates README.md from matrix_report."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Local directory of the unpacked port."},
                "profile": {
                    "type": "string",
                    "description": "Optional target handheld profile ID (e.g. 'r36s-archr', 'h700-muos', 'tsps-spruce', 'rgvitapro-rocknix') to auto-select MAX_GLIBC_VER from profile.env.",
                },
                "max_glibc": {
                    "type": "string",
                    "description": "Optional explicit GLIBC version ceiling overriding profile MAX_GLIBC_VER (default '2.36' when neither profile nor max_glibc is set).",
                },
                "autofix": {
                    "type": "boolean",
                    "default": False,
                    "description": "Run deterministic safe autofix (BOM/CRLF strip, host RPATH removal via patchelf, two-step case_mismatches rename).",
                },
                "dry_run": {
                    "type": "boolean",
                    "default": True,
                    "description": "When autofix=True, preview planned fixes without modifying files (set dry_run=False to apply).",
                },
                "case_mismatches": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "requested": {"type": "string"},
                            "actual": {"type": "string"},
                        },
                        "required": ["requested", "actual"],
                    },
                    "description": "Optional list of {requested, actual} case mismatches (e.g. from gl_stats.exfat_case_mismatches) for safe two-step case rename.",
                },
                "package_zip": {
                    "type": "boolean",
                    "default": False,
                    "description": "Build a clean PortMaster-New release .zip via host/package-port.py (strips scratch files & enforces NON_RTR_ASSET_LEAK_ERROR).",
                },
                "output_zip": {
                    "type": "string",
                    "description": "Explicit output .zip path (implies package_zip=True).",
                },
                "package_dry_run": {
                    "type": "boolean",
                    "default": False,
                    "description": "Validate packaging & non-RTR leak guard without writing the .zip.",
                },
                "allow_assets": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional allowlist globs for free/original files in rtr=false ports.",
                },
                "matrix_report": {
                    "type": "string",
                    "description": "Optional pm_bench_matrix JSON report path to generate a README compatibility table.",
                },
                "update_readme": {
                    "type": "boolean",
                    "default": False,
                    "description": "Write/update the compatibility table inside the port's README.md during packaging.",
                },
                "build_patcher": {
                    "type": "boolean",
                    "default": False,
                    "description": "Generate xdelta3 deltas + PortMaster first-run patcher.txt from all modified .orig pairs before packaging (implies package_zip=True).",
                },
                "exclude_commercial": {
                    "type": "boolean",
                    "default": False,
                    "description": "When packaging rtr=false ports from a full test staging dir, exclude unmodified commercial assets instead of failing.",
                },
                "optimize": {
                    "type": "object",
                    "description": "Optional transactional asset optimization via host/optimize-port-assets.py ({fix_love, max_win, downscale_tex, wav_to_adpcm, wav_to_ogg, min_wav_mb, dry_run, revert}).",
                    "properties": {
                        "fix_love": {"type": "boolean", "default": False},
                        "max_win": {"type": "string", "default": "1280x720"},
                        "downscale_tex": {"type": "integer", "default": 0},
                        "wav_to_adpcm": {"type": "boolean", "default": False},
                        "wav_to_ogg": {"type": "boolean", "default": False},
                        "min_wav_mb": {"type": "number", "default": 2.0},
                        "dry_run": {"type": "boolean", "default": False},
                        "revert": {"type": "boolean", "default": False},
                    },
                },
            },
            "required": ["source_path"],
        },
    },
    {
        "name": "pm_pool_status",
        "description": "Show warm ready QEMU slots across all device profiles (or a single profile), active session IDs, and free /dev/shm.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "profile": {"type": "string", "description": "Optional profile filter (omit to show all profiles)."},
            },
        },
    },
    {
        "name": "pm_session_start",
        "description": (
            "Claim a pre-warmed handheld QEMU + VirGL slot in interactive mode (e.g. 'rgvitapro-rocknix' 1920x1080, "
            "'r36s-archr' 640x480, or any custom profile), deploy via tar archive OR instant 0.1s CoW hot-plug "
            "`port_disk` (for multi-GB games), optionally inject `env` overrides (e.g. UA_FPS=1) or a saved `checkpoint`, "
            "launch the port, and return session_id + telemetry + preview frame."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string", "description": "Local directory or .tar.gz path (omit when using port_disk)."},
                "port_disk": {"type": "string", "description": "Name of cached read-only exFAT port disk on worker host (e.g. 'ninesols-rgvitapro') for 0.1s CoW hot-plug."},
                "launch_script": {"type": "string", "description": "Launcher script filename, e.g. 'Nine Sols.sh'."},
                "profile": PROFILE_PROP,
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "boot_wait_sec": {"type": "number", "default": 5},
                "lease_ttl_sec": {"type": "integer", "default": 600},
                "frame_mode": FRAME_MODE_PROP,
                "env": {"type": "object", "description": "Optional runtime env overrides (e.g. {\"UA_FPS\":\"1\"})."},
                "checkpoint": {"type": "string", "description": "Optional saved disk_state checkpoint name to pre-inject (saves + shader cache + configs) before launch."},
                "freeze_on_think": {"type": "boolean", "default": False, "description": "If true, pause VM virtual clock (QMP stop) immediately after boot_wait so agent thinking consumes 0ms game time."},
                "diag_trace": {"type": "string", "enum": ["ld", "syscalls"], "description": "Optional early-crash diagnostic mode: 'ld' (glibc LD_DEBUG=libs,bindings) or 'syscalls' (strace -f on file/process/ioctl/mmap), surfaced in pm_session_inspect(kind='log')."},
                "strict_input": {"description": "Strict non-Xbox BUS_HOST controller test: pass true (uses profile non-Xbox persona) or explicit persona ('retrogame', 'muos', 'h700', 'rg40xxh'). Injects SDL mapping ONLY into PortMaster control.txt and unsets global SDL_GAMECONTROLLERCONFIG so launchers missing $sdl_controllerconfig fail immediately."},
                "path_on_worker": {"type": "boolean", "default": False, "description": "If true, `source_path` refers to an archive path already residing on the worker host."},
            },
            "required": ["launch_script"],
        },
    },
    {
        "name": "pm_session_step",
        "description": (
            "Send gamepad/trigger/stick/keyboard/mouse actions via direct <1ms QEMU virtio-serial (zero SSH!) "
            "with optional Bullet-Time VM pause (`freeze_on_think: true` via QMP stop/cont) and zero-SSH `telemetry: 'fast'` mode. "
            "Supports sequential actions AND millisecond simultaneous multi-finger timeline macros (`@<ms> <action>`, e.g. "
            "'@0 stick L 32000 0', '@150 tap A 220', '@280 tap R2 120', '@400 capture'). "
            "Standard actions: 'tap BTN [ms]', 'down BTN', 'up BTN', 'chord B1 B2 [ms]', "
            "'stick L|R x y [ms]', 'trigger L|R 0..255 [ms]', 'dpad x y [ms]', "
            "'key NAME [ms]', 'kdown NAME', 'kup NAME', 'mouse_move x y', 'mouse_click x y', "
            "'mouse_rclick [x y]', 'mouse_wheel delta', 'capture' (2x2 storyboard), 'wait_log REGEX [timeout_sec]', 'reset', 'sleep sec'."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "actions": {"type": "array", "items": {"type": "string"}},
                "frame_mode": FRAME_MODE_PROP,
                "freeze_on_think": {
                    "type": "boolean",
                    "default": False,
                    "description": "Bullet-Time mode: resume VM (QMP cont) for actions, capture frame, then immediately freeze VM (QMP stop) so game clock stands still while agent thinks.",
                },
                "telemetry": {
                    "type": "string",
                    "enum": ["full", "fast"],
                    "default": "full",
                    "description": "'fast' = 100% zero-SSH (~35ms host overhead: virtio-serial + VNC frame + host WAV RMS); 'full' = includes guest RAM/process/log_delta.",
                },
            },
            "required": ["session_id", "actions"],
        },
    },
    {
        "name": "pm_session_replay",
        "description": (
            "Deterministically replay a previously recorded session input trace (*.trace.json automatically saved on "
            "pm_session_close) over direct <1ms virtio-serial for repeatable A/B optimization diffs (pair with "
            "pm_session_close(baseline_report='latest')) or cross-profile QA (e.g. trace='rgvitapro-rocknix:latest'). "
            "Set sync_visual=True for cross-profile replays so each step waits for its recorded 64-bit frame dHash anchor "
            "before injecting buttons (prevents early inputs on slower CPUs like r36s-archr)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "trace": {
                    "type": "string",
                    "default": "latest",
                    "description": "Trace to replay: 'latest' (previous run of same launcher/profile), '<other_profile>:latest' (cross-profile replay), a prior session_id, or an explicit .trace.json path on the worker host.",
                },
                "frame_mode": FRAME_MODE_PROP,
                "freeze_on_think": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, freeze VM (QMP stop) immediately after replay finishes.",
                },
                "telemetry": {
                    "type": "string",
                    "enum": ["full", "fast"],
                    "default": "full",
                },
                "sync_visual": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, wait before each replayed step until the live frame's 64-bit dHash matches visual_anchor_dhash (ideal for cross-profile replay across different CPU speeds).",
                },
                "visual_timeout_sec": {
                    "type": "number",
                    "default": 12,
                    "description": "Maximum seconds to wait per visual dHash anchor when sync_visual=True.",
                },
                "visual_max_hamming": {
                    "type": "integer",
                    "default": 12,
                    "description": "Maximum 64-bit dHash Hamming distance (0..64, default 12) counted as a visual match.",
                },
                "repeat": {
                    "type": "integer",
                    "default": 1,
                    "description": "Repeat the trace N times (1..10). When repeat >= 3, samples guest VmRSS + estimated_uma_vram_mb per pass and runs OLS regression to detect slow MEMORY_LEAK_SLOPE_RISK (MB / 1000 frames).",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_session_checkpoint",
        "description": (
            "Save, load, list, or delete gameplay checkpoints. Tries instant QMP VM RAM+device snapshot (`savevm`/`loadvm`) first, "
            "and automatically falls back on VirGL sessions to persistent `disk_state` checkpoints (all exFAT saves, shader caches "
            "like `ua_progcache`, `shared_prefs`, and patched configs — reusable across future sessions via `pm_session_start(checkpoint=...)`)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "action": {"type": "string", "enum": ["save", "load", "list", "delete"], "default": "list"},
                "name": {"type": "string", "description": "Checkpoint name (required for save/load/delete), e.g. 'ninesols_village'."},
                "relaunch": {"type": "boolean", "default": True, "description": "On disk_state load, cleanly relaunch port into restored saves/cache."},
                "boot_wait_sec": {"type": "number", "default": 5},
                "frame_mode": FRAME_MODE_PROP,
            },
            "required": ["session_id", "action"],
        },
    },
    {
        "name": "pm_session_patch",
        "description": (
            "Hot-patch changed files (directory or .tar.gz overlay relative to the profile's ports directory) into an active "
            "session in <0.5s without re-uploading multi-GB assets. Follow with pm_session_relaunch to test immediately."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "source_path": {"type": "string", "description": "Local patch directory or .tar.gz overlay."},
            },
            "required": ["session_id", "source_path"],
        },
    },
    {
        "name": "pm_session_exec",
        "description": "Run a fast diagnostic shell command inside a live session guest VM without capturing a video frame.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "command": {"type": "string"},
            },
            "required": ["session_id", "command"],
        },
    },
    {
        "name": "pm_session_inspect",
        "description": (
            "Inspect a running handheld QEMU session without sending input: "
            "'ps' (RSS/CPU), 'maps' (.so/gl4es/unity), 'psi' (memory pressure), 'log' (/tmp/port.log + port log.txt + LD_DEBUG/strace), "
            "'audio' (ALSA status + live WAV RMS dBFS), 'video' (native resolution bbox + 300ms motion), "
            "'saves' (bind mounts + exFAT writes + $HOME leaks), 'input' (gptokeyb + evdev/uinput holders), "
            "'passes' (one-shot SIGUSR1 GLES FBO / Vulkan VkRenderPass breakdown with caller module+0xRVA), "
            "'hang' (per-thread wchan, guest gdb -batch bt, gdb.sock, and resolved .crash.json / box64 crash report)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "kind": {
                    "type": "string",
                    "enum": ["ps", "maps", "psi", "log", "audio", "video", "saves", "input", "passes", "hang"],
                    "default": "ps",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_decompile_target",
        "description": (
            "Local headless targeted decompilation, asset-archive inspection & search router for closed-source ports: "
            "takes a local `port_dir` and either an address/symbol ('libgame.so+0x42f10', 'libil2cpp.so+0x8b4210', "
            "'Assembly-CSharp.dll::Player.Update'), a streaming asset/payload inspector ('game.pck' Godot GDPC, "
            "'data.win' / 'game.droid' GameMaker IFF FORM, 'game.love' LÖVE ZIP, or 'box64:game.x86_64' Box64 AVX/syslib), "
            "OR a search selector ('[file::]str:<pattern>' "
            "for string + xref lookup, '[file::]xref:<symbol_or_hex>' for callers of glReadPixels / function RVAs). "
            "Native ELF targets also return exact PT_LOAD `file_offset_hex` and 16-byte `orig_bytes_hex` for verified "
            "binary patching. Set `patch_action` ('apply' | 'revert' | 'status') to transactionally patch native ELFs "
            "via host/patch-elf.py (verified orig_bytes_hex + .orig + patches.manifest.json) OR managed .NET DLLs via "
            "port-shims/mono-il-patcher (Mono.Cecil) without leaving MCP. Routes to r2/rizin + ghidra (`pdg`), `ilspycmd`, "
            "`Il2CppDumper`, `objdump`, or pure-Python streaming parsers."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port_dir": {"type": "string", "description": "Local path to unpacked port directory (or directly to the binary/DLL/archive)."},
                "target": {"type": "string", "description": "Target 'module+0xRVA', 'module@0xFileOffset', 'Assembly.dll::Type.Method', 'game.pck', 'data.win', 'game.love', 'box64:game.x86_64', '[file::]str:<pattern>', or '[file::]xref:<symbol_or_hex>'."},
                "max_lines": {"type": "integer", "default": 90, "description": "Maximum output lines (10..400, default 90)."},
                "patch_action": {
                    "type": "string",
                    "enum": ["inspect", "apply", "revert", "status"],
                    "default": "inspect",
                    "description": "Default 'inspect' decompiles/inspects. 'apply'/'revert'/'status' routes to host/patch-elf.py (ELF) or MonoIlPatcher (.dll).",
                },
                "patch_orig_hex": {"type": "string", "description": "Required for ELF apply: expected original bytes hex at target offset (verified before write)."},
                "patch_hex": {"type": "string", "description": "For ELF apply: replacement machine-code bytes hex."},
                "patch_asm": {"type": "string", "description": "For ELF apply: ARM64/ARM32/x86_64 assembly mnemonics compiled via rasm2 (alternative to patch_hex)."},
                "patch_arch": {"type": "string", "default": "arm64", "description": "Assembly arch for patch_asm ('arm64', 'armhf', 'x86_64')."},
                "patch_file_offset": {"type": "string", "description": "Optional explicit ELF file offset hex (auto-resolved from module+0xRVA via PT_LOAD if omitted)."},
                "patch_op": {"type": "string", "description": "For managed .dll apply via MonoIlPatcher: 'ret-void', 'ret-true', 'ret-false', 'ret-zero', 'ret-int:N', 'ret-float:F', or 'nop-call:Substr'."},
                "patch_params": {"type": "integer", "description": "Optional parameter count to disambiguate overloaded .NET methods."},
                "patch_reason": {"type": "string", "description": "Human-readable audit reason recorded in patches.manifest.json."},
                "patch_id": {"type": "string", "description": "Optional specific patch_id for ELF revert (defaults to LIFO last patch)."},
                "patch_revert_all": {"type": "boolean", "default": False, "description": "For ELF revert: restore original .orig binary completely."},
                "patch_allow_unaligned": {"type": "boolean", "default": False, "description": "Allow non-4-byte aligned ELF data patches."},
                "patch_dry_run": {"type": "boolean", "default": False, "description": "Preview ELF or .NET IL patch without modifying files."},
            },
            "required": ["port_dir", "target"],
        },
    },
    {
        "name": "pm_session_relaunch",
        "description": (
            "Exit the running port via the profile's EXIT_HOTKEY (e.g. SELECT+START or GUIDE+START), audit teardown "
            "(orphans/squashfs/$HOME leaks), and relaunch inside the SAME session and exFAT disk (preserving hot-patches, "
            "env overrides, and saves)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "boot_wait_sec": {"type": "number", "default": 5},
                "frame_mode": FRAME_MODE_PROP,
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_session_close",
        "description": (
            "Close an interactive handheld QEMU session: measure final live audio, test EXIT_HOTKEY exit, "
            "run teardown audit, validate captured guest GLES shaders via the profile's SHADER_VALIDATOR "
            "(malioc / glslangValidator), save a compact report JSON, optionally compute A/B regression_diff "
            "against baseline_report ('latest', previous session_id, or worker .json path), and destroy the VM "
            "so warm-poold automatically replenishes the slot."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "test_hotkey_exit": {"type": "boolean", "default": True},
                "baseline_report": {
                    "type": "string",
                    "description": "Optional baseline report for A/B regression_diff: 'latest' (previous run of same launcher/profile), a prior session_id, or an explicit .json path on the worker host.",
                },
            },
            "required": ["session_id"],
        },
    },
    {
        "name": "pm_test_port",
        "description": (
            "One-shot batch test on a warm handheld QEMU slot: deploy port, execute input_sequence, capture 3 PNGs "
            "(boot, ingame, after EXIT_HOTKEY exit), audio RMS, memory/OOM stats, GLES shader diagnostics, and "
            "optional verify_relaunch idempotency + save-leak check. Set `tcg_profile` ('rk3326-cache' or 'hotblocks') "
            "to run an ephemeral cold-slot QEMU TCG plugin profiling pass returning ASLR-resolved `module+0xRVA` hotspots."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "source_path": {"type": "string"},
                "port_disk": {"type": "string", "description": "Optional cached read-only exFAT port_disk name (supported when tcg_profile is set)."},
                "launch_script": {"type": "string"},
                "profile": PROFILE_PROP,
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "input_sequence": {"type": "array", "items": {"type": "string"}},
                "path_on_worker": {"type": "boolean", "default": False},
                "verify_relaunch": {
                    "type": "boolean",
                    "default": False,
                    "description": "If true, audit exFAT saves / $HOME leaks after first exit and perform a second launch + exit check to catch non-idempotent launch scripts.",
                },
                "tcg_profile": {
                    "type": "string",
                    "enum": ["rk3326-cache", "hotblocks"],
                    "description": "Run an ephemeral cold slot with QEMU libcache.so (256 KB L2 RK3326 model) or libhotblocks.so and resolve hotspots against /proc/<pid>/maps into module+0xRVA.",
                },
                "trace": {"type": "string", "description": "Optional recorded trace reference replayed during tcg_profile runs (e.g. 'latest')."},
                "override_res": {
                    "type": "string",
                    "description": "Optional cold-boot resolution override (e.g. '720x720' for 1:1 RG CubeXX/RGB30 or '720x480' for 3:2 RG34XX) on an ephemeral slot without touching warm-pool HugePages.",
                },
                "boot_wait_sec": {"type": "number", "default": 5},
                "run_sec": {"type": "number", "default": 4},
            },
            "required": ["launch_script"],
        },
    },
    {
        "name": "pm_bench_matrix",
        "description": (
            "High-level cross-profile compatibility matrix runner: runs static pm_lint_port once (for local directories), "
            "then sequentially executes start -> replay/actions -> optional relaunch -> close across a list of handheld "
            "profiles (e.g. ['r36s-archr', 'tsps-spruce', 'rgvitapro-rocknix']) respecting high-cores.lock, returning a "
            "compact per-profile compatibility table (FPS, p99, est HW FPS, peak UMA VRAM, ZRAM thrashing, risks)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "launch_script": {"type": "string", "description": "Launcher script filename, e.g. 'Corpse Party.sh'."},
                "preset": {
                    "type": "string",
                    "enum": ["all", "1gb-strict", "mid-high"],
                    "description": "Optional profile preset shorthand: 'all' (r36s-archr, h700-muos, tsps-spruce, rgvitapro-rocknix), '1gb-strict' (h700-muos zram=0 + r36s-archr), or 'mid-high' (tsps-spruce + rgvitapro-rocknix).",
                },
                "profiles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "default": ["r36s-archr", "h700-muos", "tsps-spruce", "rgvitapro-rocknix"],
                    "description": "Ordered list of 1..6 target profile IDs to test sequentially (overridden when preset is set).",
                },
                "source_path": {"type": "string", "description": "Local port directory or .tar.gz (uploaded once and reused across profiles)."},
                "port_disk": {"type": "string", "description": "Single cached port_disk name shared across profiles."},
                "port_disks": {
                    "type": "object",
                    "description": "Optional per-profile port_disk mapping, e.g. {\"r36s-archr\":\"elderfield-r36s\",\"tsps-spruce\":\"elderfield-tsps\"}.",
                },
                "trace": {
                    "type": "string",
                    "description": "Optional recorded trace reference to replay on every profile (e.g. 'latest' or 'rgvitapro-rocknix:latest').",
                },
                "actions": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Optional fallback action list executed if trace is omitted.",
                },
                "sync_visual": {
                    "type": "boolean",
                    "description": "Enable visual dHash anchor sync during trace replay (defaults to True when trace is set).",
                },
                "visual_timeout_sec": {"type": "number", "default": 12},
                "visual_max_hamming": {"type": "integer", "default": 12},
                "boot_wait_sec": {"type": "number", "default": 6},
                "mode": {"type": "string", "enum": ["accurate", "smoke"], "default": "accurate"},
                "env": {"type": "object", "description": "Optional runtime env overrides applied on all profiles."},
                "verify_relaunch": {"type": "boolean", "default": False, "description": "Run pm_session_relaunch before close on each profile."},
                "run_lint": {"type": "boolean", "default": True},
                "baseline_report": {"type": "string", "description": "Optional baseline_report passed to close on each profile (e.g. 'latest')."},
                "hw_ssh_target": {"type": "string", "description": "Optional physical handheld or ARM64 KVM SBC SSH target (e.g. 'root@192.168.1.50') appended as a hybrid hardware row via host/hw-ssh-run.sh --glstats + calibrate-slot.py --compare-hw."},
                "hw_cmd": {"type": "string", "description": "Optional launch command on hw_ssh_target (defaults to 'cd /storage/roms/ports && ./<launch_script>')."},
                "hw_compare_profile": {"type": "string", "description": "Optional VM profile ID from the matrix to compare against hw_ssh_target via --compare-hw (defaults to last VM profile)."},
                "hw_duration_sec": {"type": "integer", "default": 25, "description": "Duration in seconds for the hardware SSH capture (5..180, default 25)."},
                "path_on_worker": {"type": "boolean", "default": False},
            },
            "required": ["launch_script"],
        },
    },
]


