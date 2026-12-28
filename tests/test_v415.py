import json
import os
import signal
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, analyze_media, decompile_target as decompile_target_mod, lint_port, mcp


def _build_synthetic_spirv(
    num_samples: int = 5,
    num_loops: int = 1,
    num_transcendentals: int = 3,
    with_discard: bool = True,
    relaxed_prec: bool = False,
) -> bytes:
    """Build a minimal valid little-endian binary SPIR-V stream for pure-Python analyzer testing."""
    words: list[int] = [
        0x07230203,  # Magic
        0x00010000,  # Version 1.0
        0,           # Generator
        64,          # Bound
        0,           # Schema
    ]

    def emit(opcode: int, *operands: int) -> None:
        wc = 1 + len(operands)
        words.append((wc << 16) | (opcode & 0xFFFF))
        words.extend(operands)

    def emit_str_inst(opcode: int, result_id: int, text: str) -> None:
        raw = text.encode("utf-8") + b"\x00"
        while len(raw) % 4 != 0:
            raw += b"\x00"
        str_words = list(struct.unpack(f"<{len(raw) // 4}I", raw))
        emit(opcode, result_id, *str_words)

    # OpExtInstImport %1 "GLSL.std.450" (opcode 11)
    emit_str_inst(11, 1, "GLSL.std.450")
    # Optional OpDecorate %10 RelaxedPrecision (opcode 71, decoration 0)
    if relaxed_prec:
        emit(71, 10, 0)
        emit(71, 11, 0)
    # OpFAdd (129) and OpFMul (133)
    emit(129, 2, 10, 3, 4)
    emit(133, 2, 11, 3, 4)
    # OpImageSampleImplicitLod (87)
    for idx in range(num_samples):
        emit(87, 2, 20 + idx, 5, 6)
    # OpLoopMerge (246)
    for _ in range(num_loops):
        emit(246, 30, 31, 0)
    # OpExtInst (12) using GLSL.std.450 Pow (26), Sin (13), Exp (27)
    glsl_ops = [26, 13, 27, 31, 14]
    for idx in range(num_transcendentals):
        emit(12, 2, 40 + idx, 1, glsl_ops[idx % len(glsl_ops)], 3)
    # OpKill (252)
    if with_discard:
        emit(252)

    return struct.pack(f"<{len(words)}I", *words)


class TestV415Features(unittest.TestCase):
    def test_v415_oom_dmesg_zram0_threshold_and_preframe_vram_flush(self):
        dmesg = (
            "[  120.112233] Out of memory: Killed process 1842 (GameBin) "
            "total-vm:1048576kB, anon-rss:768000kB, file-rss:12288kB, shmem-rss:4096kB, UID:0\n"
            "[  120.115000] oom_reaper: reaped process 1842 (GameBin), now anon-rss:0kB\n"
        )
        oom = analyze_media.parse_oom_dmesg(dmesg)
        self.assertIsNotNone(oom)
        self.assertTrue(oom["oom_killed"])
        self.assertEqual(oom["count"], 1)
        self.assertEqual(oom["victims"][0]["pid"], 1842)
        self.assertEqual(oom["victims"][0]["comm"], "GameBin")
        self.assertEqual(oom["victims"][0]["anon_rss_mb"], 750.0)
        self.assertIsNone(analyze_media.parse_oom_dmesg("[  1.0] Linux version 6.1\n"))

        # zram=0 strict UMA threshold vs zram=512 (same 110 MB avail, 360 MB VRAM on 968 MB RAM)
        raw_stats = json.dumps({
            "pid": 4242, "comm": "HeavyGame", "frames": 60, "draws_avg": 200, "draws_max": 250,
            "fbo_avg": 4, "fbo_max": 6, "vram_b": 360 * 1048576, "vram_peak_b": 360 * 1048576,
            "tex_b": 300 * 1048576, "buf_b": 40 * 1048576, "rb_b": 20 * 1048576, "ts": 1000,
        })
        gs_zram0 = analyze_media.parse_glstats(
            raw_stats, mem_avail_mb=130.0, uma_vram_tax_mb=0.0, device_ram_mb=968.0,
            mali_core="Mali-G31", zram_mb=0, cma_mb=64,
        )
        self.assertTrue(gs_zram0["uma_oom_risk"])
        self.assertTrue(any("UMA_OOM_RISK" in w for w in gs_zram0.get("warnings", [])))

        # Pre-frame +32 MiB VRAM flush in compiled pm-glstats.so (survives _exit before frame 1!)
        with tempfile.TemporaryDirectory() as td:
            so_path = Path(td) / "pm-glstats.so"
            drv_so = Path(td) / "libGLESv2.so.2"
            app_bin = Path(td) / "app_oom"
            stats_dir = Path(td) / "stats"
            stats_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest/pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            stub_c = Path(td) / "stub.c"
            stub_c.write_text(
                "void glBindTexture(unsigned t, unsigned id) { (void)t; (void)id; }\n"
                "void glTexImage2D(unsigned t, int l, int i, int w, int h, int b, unsigned f, unsigned ty, const void *d) "
                "{ (void)t;(void)l;(void)i;(void)w;(void)h;(void)b;(void)f;(void)ty;(void)d; }\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(stub_c), "-o", str(drv_so)], check=True)
            app_c = Path(td) / "app.c"
            app_c.write_text(
                "#include <unistd.h>\n"
                "extern void glBindTexture(unsigned, unsigned);\n"
                "extern void glTexImage2D(unsigned, int, int, int, int, int, unsigned, unsigned, const void *);\n"
                "int main(void) {\n"
                "  glBindTexture(0x0DE1, 7);\n"
                "  glTexImage2D(0x0DE1, 0, 0x1908, 4096, 4096, 0, 0x1908, 0x1401, 0);\n"
                "  _exit(0);\n"  # Simulates SIGKILL before frame 1 (no destructor, no eglSwapBuffers!)
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(
                ["gcc", str(app_c), str(drv_so), f"-Wl,-rpath,{td}", "-o", str(app_bin)],
                check=True,
            )
            env = {**os.environ, "LD_PRELOAD": str(so_path), "PM_GLSTATS_DIR": str(stats_dir)}
            subprocess.run([str(app_bin)], env=env, check=True)
            stat_files = list(stats_dir.glob("stats.*.json"))
            self.assertEqual(len(stat_files), 1, "Pre-frame +32 MiB VRAM flush should write stats before _exit")
            data = json.loads(stat_files[0].read_text(encoding="utf-8"))
            self.assertEqual(data["frames"], 0)
            self.assertGreaterEqual(data["uma_vram_peak_mb"], 64.0)

    def test_v415_spirv_binary_analyzer_and_pass_shader_dump(self):
        heavy_spv = _build_synthetic_spirv(num_samples=5, num_loops=1, num_transcendentals=3, with_discard=True, relaxed_prec=False)
        res = analyze_media.analyze_spirv_bytes(heavy_spv, "pass_prog_1_9_sh2.frag", "Mali-G31")
        self.assertIsNotNone(res)
        self.assertEqual(res["tex_samples"], 5)
        self.assertEqual(res["loops"], 1)
        self.assertEqual(res["transcendentals"], 3)
        self.assertTrue(res["has_discard"])
        self.assertTrue(res["heavy_risk"])
        self.assertEqual(res["fp16_ratio"], 0.0)

        light_spv = _build_synthetic_spirv(num_samples=1, num_loops=0, num_transcendentals=0, with_discard=False, relaxed_prec=True)
        res_light = analyze_media.analyze_spirv_bytes(light_spv, "simple.frag", "Mali-G31")
        self.assertIsNotNone(res_light)
        self.assertFalse(res_light["heavy_risk"])
        self.assertGreater(res_light["fp16_ratio"], 0.0)

        # Verify GLSL ES 1.00 / 3.00 -> 310 es adaptation for glslangValidator SPIR-V pass
        from analyzer.shaders import _prepare_spirv_frag_source
        self.assertIn("#version 310 es", _prepare_spirv_frag_source("#version 300 es\nprecision highp float;\n"))
        es1 = _prepare_spirv_frag_source("#version 100\nvarying vec2 uv; uniform sampler2D t; void main(){ gl_FragColor = texture2D(t, uv); }\n")
        self.assertIn("#version 310 es", es1)
        self.assertIn("texture(t, uv)", es1)
        self.assertIn("_pm_gl_FragColor", es1)

        hints = analyze_media.build_remediation_hints(
            shaders={
                "mali_heavy_shader_risk": True,
                "spirv_heavy_shaders": [res],
            }
        )
        codes = [h["code"] for h in hints]
        self.assertIn("MALI_HEAVY_SHADER_RISK", codes)

        # Verify compiled pm-glstats.so dumps active pass shaders during SIGUSR1 passes capture
        with tempfile.TemporaryDirectory() as td:
            so_path = Path(td) / "pm-glstats.so"
            drv_so = Path(td) / "libGLESv2.so.2"
            app_bin = Path(td) / "app_pass"
            stats_dir = Path(td) / "stats"
            sh_dir = Path(td) / "shaders"
            stats_dir.mkdir()
            sh_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest/pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            stub_c = Path(td) / "stub_pass.c"
            stub_c.write_text(
                "unsigned glCreateShader(unsigned t) { return t == 0x8B30 ? 12u : 11u; }\n"
                "void glShaderSource(unsigned s, int c, const char *const *str, const int *len) { (void)s;(void)c;(void)str;(void)len; }\n"
                "void glAttachShader(unsigned p, unsigned s) { (void)p;(void)s; }\n"
                "void glUseProgram(unsigned p) { (void)p; }\n"
                "void glViewport(int x, int y, int w, int h) { (void)x;(void)y;(void)w;(void)h; }\n"
                "void glDrawArrays(unsigned m, int f, int c) { (void)m;(void)f;(void)c; }\n"
                "unsigned eglSwapBuffers(void *d, void *s) { (void)d;(void)s; return 1u; }\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(stub_c), "-o", str(drv_so)], check=True)
            app_c = Path(td) / "app_pass.c"
            app_c.write_text(
                "#include <signal.h>\n"
                "#include <unistd.h>\n"
                "extern unsigned glCreateShader(unsigned);\n"
                "extern void glShaderSource(unsigned, int, const char *const *, const int *);\n"
                "extern void glAttachShader(unsigned, unsigned);\n"
                "extern void glUseProgram(unsigned);\n"
                "extern void glViewport(int, int, int, int);\n"
                "extern void glDrawArrays(unsigned, int, int);\n"
                "extern unsigned eglSwapBuffers(void *, void *);\n"
                "int main(void) {\n"
                "  const char *fs_src = \"#version 300 es\\nprecision highp float; out vec4 c; void main(){ c = vec4(1.0); }\\n\";\n"
                "  unsigned fs = glCreateShader(0x8B30);\n"
                "  glShaderSource(fs, 1, &fs_src, 0);\n"
                "  glAttachShader(9u, fs);\n"
                "  glUseProgram(9u);\n"
                "  glViewport(0, 0, 640, 480);\n"
                "  eglSwapBuffers((void*)1, (void*)1);\n"
                "  kill(getpid(), SIGUSR1);\n"
                "  eglSwapBuffers((void*)1, (void*)1);\n"
                "  glDrawArrays(4, 0, 3);\n"
                "  eglSwapBuffers((void*)1, (void*)1);\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", str(app_c), str(drv_so), f"-Wl,-rpath,{td}", "-o", str(app_bin)], check=True)
            env = {
                **os.environ,
                "LD_PRELOAD": str(so_path),
                "PM_GLSTATS_DIR": str(stats_dir),
                "MESA_SHADER_CAPTURE_PATH": str(sh_dir),
            }
            subprocess.run([str(app_bin)], env=env, check=True)
            dumped = list(sh_dir.glob("pass_prog_*_9_sh12.frag"))
            self.assertEqual(len(dumped), 1, f"Expected pass_prog_*_9_sh12.frag in {list(sh_dir.iterdir())}")
            self.assertIn("precision highp float", dumped[0].read_text(encoding="utf-8"))

    def test_v415_decompile_target_file_offset_and_orig_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "patchme.c"
            elf = Path(td) / "patchme"
            src.write_text(
                "__attribute__((noinline)) int pm_patch_target(int x) { return (x * 7) ^ 0x1357; }\n"
                "int main(void) { return pm_patch_target(3) & 0xff; }\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-O1", str(src), "-o", str(elf)], check=True)
            nm = subprocess.run(["nm", str(elf)], capture_output=True, text=True, check=True)
            rva_hex = None
            for line in nm.stdout.splitlines():
                parts = line.split()
                if len(parts) == 3 and parts[2] == "pm_patch_target":
                    rva_hex = f"0x{parts[0].lstrip('0') or '0'}"
                    break
            self.assertIsNotNone(rva_hex)
            res = decompile_target_mod.decompile_target(td, f"patchme+{rva_hex}", max_lines=30)
            self.assertTrue(res.get("ok"), res)
            self.assertIn("file_offset_hex", res)
            self.assertIn("orig_bytes_hex", res)
            foff = int(res["file_offset_hex"], 16)
            actual_bytes = elf.read_bytes()[foff : foff + 16].hex()
            self.assertEqual(res["orig_bytes_hex"], actual_bytes)

    def test_v415_muos_lint_and_deterministic_autofix(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "testport"
            (pdir / "Data").mkdir(parents=True)
            (pdir / "licenses").mkdir()
            (pdir / "licenses/LICENSE").write_text("MIT\n", encoding="utf-8")
            (pdir / "Data/Sprites.PNG").write_bytes(b"PNGDATA")

            sh = root / "Test Port.sh"
            sh_content = (
                "#!/bin/bash\r\n"
                "source $controlfolder/control.txt\r\n"
                "get_controls\r\n"
                'export SDL_GAMECONTROLLERCONFIG="$sdl_controllerconfig"\r\n'
                "systemctl stop sway\r\n"
                "pactl set-sink-volume 0 80%\r\n"
                "export SDL_AUDIODRIVER=pulseaudio\r\n"
                "export SDL_VIDEODRIVER=wayland\r\n"
                "command -v busctl >/dev/null && busctl list || true\r\n"
                "pm_finish\r\n"
            )
            sh.write_bytes(b"\xef\xbb\xbf" + sh_content.encode("utf-8"))
            (pdir / "test.gptk").write_bytes(b"\xef\xbb\xbfa = space\r\n")
            (pdir / "port.json").write_text(
                json.dumps({"version": 3, "items": ["Test Port.sh", "testport"], "attr": {"title": "Test"}}),
                encoding="utf-8",
            )

            rep_before = lint_port.lint_port_dir(str(root), profile="h700-muos")
            self.assertFalse(rep_before["ok"])
            self.assertEqual(rep_before["max_glibc_limit"], "2.36")
            muos_warns = [w for w in rep_before["warnings"] if "MUOS_NON_PORTABLE_LAUNCHER" in w]
            self.assertGreaterEqual(len(muos_warns), 4, muos_warns)
            self.assertFalse(any("busctl" in w for w in muos_warns), "Guarded busctl must not warn")

            mismatches = [{"requested": "Data/sprites.png", "actual": "Data/Sprites.PNG"}]
            af_dry = lint_port.autofix_port_dir(str(root), dry_run=True, case_mismatches=mismatches)
            self.assertTrue(af_dry["ok"])
            self.assertTrue(af_dry["dry_run"])
            self.assertEqual(af_dry["applied_count"], 0)
            self.assertEqual(af_dry["planned_count"], 3)
            self.assertTrue((pdir / "Data/Sprites.PNG").exists())

            af_apply = lint_port.autofix_port_dir(str(root), dry_run=False, case_mismatches=mismatches)
            self.assertTrue(af_apply["ok"])
            self.assertFalse(af_apply["dry_run"])
            self.assertEqual(af_apply["applied_count"], 3)
            self.assertTrue((pdir / "Data/sprites.png").exists())
            self.assertFalse(sh.read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertNotIn(b"\r\n", sh.read_bytes())

            rep_after = lint_port.lint_port_dir(str(root), profile="h700-muos")
            self.assertFalse(any("BOM" in e or "CRLF" in e for e in rep_after["errors"]))

    def test_v415_mcp_matrix_presets_autofix_schema_and_version(self):
        self.assertEqual(len(mcp.TOOLS), 16, "Keep MCP tool surface consolidated at 16 tools")
        by_name = {t["name"]: t for t in mcp.TOOLS}
        lint_props = by_name["pm_lint_port"]["inputSchema"]["properties"]
        self.assertIn("autofix", lint_props)
        self.assertIn("dry_run", lint_props)
        self.assertIn("case_mismatches", lint_props)

        mat_props = by_name["pm_bench_matrix"]["inputSchema"]["properties"]
        self.assertEqual(mat_props["preset"]["enum"], ["all", "1gb-strict", "mid-high"])
        self.assertEqual(mcp.MATRIX_PRESETS["1gb-strict"], ["h700-muos", "r36s-archr"])
        self.assertIn("h700-muos", mcp.MATRIX_PRESETS["all"])

        oom_row = mcp.summarize_matrix_row(
            "h700-muos",
            {"session_id": "h700-muos:s1-abc", "port_running": True, "warm_hit": True},
            None,
            {"session_id": "h700-muos:s1-abc", "hotkey_exit_ok": True, "shader_errors": 0, "guest_oom_killed": {"oom_killed": True, "count": 1}},
        )
        self.assertFalse(oom_row["ok"])
        self.assertTrue(oom_row.get("guest_oom_killed"))

        mcp_src = (REPO_ROOT / "mcp/portmaster_bench_mcp.py").read_text(encoding="utf-8")
        self.assertRegex(mcp.MCP_SERVER_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(x) for x in mcp.MCP_SERVER_VERSION.split(".")), (4, 15, 0))

    def test_v415_hugepages_and_runtimes_cache_scripts(self):
        tune_txt = (REPO_ROOT / "host/tune-host-zen4.sh").read_text(encoding="utf-8")
        self.assertIn('HUGEPAGES="${1:-3072}"', tune_txt)

        mk_rt = REPO_ROOT / "host/make-runtimes-disk.sh"
        self.assertTrue(mk_rt.is_file())
        self.assertTrue(os.access(mk_rt, os.X_OK))

        start_txt = (REPO_ROOT / "host/start-slot.sh").read_text(encoding="utf-8")
        self.assertIn("PM_RUNTIMES", start_txt)
        self.assertIn("readonly=on", start_txt)

        grt_txt = (REPO_ROOT / "host/lib/guest_runtime.sh").read_text(encoding="utf-8")
        self.assertIn("/mnt/pm-runtimes", grt_txt)
        self.assertIn("*.squashfs", grt_txt)


if __name__ == "__main__":
    unittest.main()
