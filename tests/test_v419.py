#!/usr/bin/env python3
"""Unit & native C integration tests for v4.19.0 features:
- 1:1 4-core R36S / H700 pinning, subsystem-weighted AOT/JIT FPS scaling, and thread-aware estimate_hw_fps()
- Zero-header ALSA PCM hooks (ALSA_HARDCODED_HW_RISK, ALSA_SMALL_PERIOD_RISK) & INPUT_DEVICE_UNOPENED_RISK
- Streaming LÖVE .love (LuaJIT bytecode & conf.lua) and Box64/Box86 x86_64 ELF (sys libs & AVX2) inspectors
- Safe PortMaster-New release packager (host/package-port.py) with NON_RTR_ASSET_LEAK_ERROR & README table generator
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, decompile_target, lint_port, mcp

sys.path.insert(0, str(REPO_ROOT / "mcp"))
sys.path.insert(0, str(REPO_ROOT / "host"))
from analyzer import glstats as glstats_mod  # noqa: E402
from linter import asset_inspect  # noqa: E402


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cal_mod = _load_module("calibrate_slot_v419", REPO_ROOT / "host/calibrate-slot.py")
pkg_mod = _load_module("package_port_v419", REPO_ROOT / "host/package-port.py")


def _make_minimal_port(root: Path, port_name: str = "myport", sh_name: str = "My Port.sh",
                       rtr: bool = False, extra_sh: str = "", runtime: str | None = None) -> Path:
    pdir = root / port_name
    (pdir / "licenses").mkdir(parents=True, exist_ok=True)
    (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n", encoding="utf-8")
    sh = root / sh_name
    sh.write_text(
        "#!/bin/bash\n"
        "source $controlfolder/control.txt\n"
        "get_controls\n"
        'export SDL_GAMECONTROLLERCONFIG="$sdl_controllerconfig"\n'
        f"{extra_sh}\n"
        "pm_finish\n",
        encoding="utf-8",
    )
    os.chmod(sh, 0o755)
    attr = {
        "title": "My Port",
        "rtr": rtr,
        "inst": "Copy game files into gamedata/." if not rtr else "",
        "genres": ["action"],
        "arch": ["aarch64"],
    }
    if runtime:
        attr["runtime"] = runtime
    (pdir / "port.json").write_text(
        json.dumps({"version": 3, "items": [sh_name, port_name], "attr": attr}),
        encoding="utf-8",
    )
    return pdir


class TestV419Features(unittest.TestCase):
    def test_v419_1to1_4core_profiles_and_thread_aware_fps(self):
        for prof in ("r36s-archr", "h700-muos"):
            p_txt = (REPO_ROOT / "profiles" / prof / "profile.env").read_text(encoding="utf-8")
            self.assertIn('HOST_CORES_PER_SLOT="4"', p_txt)
            self.assertIn('HOST_CORE_OFFSET="4"', p_txt)
            self.assertIn('MAX_SLOTS_ACCURATE="1"', p_txt)

        # Direct subsystem-weighted scaling (no legacy 1.28x double JIT penalty)
        sub = {"int_mops": 1.0, "ptr_chase": 0.90, "indirect": 0.72, "fp_phys": 1.0, "vec_mops": 1.0}
        aot_s, jit_s = cal_mod.derive_hw_fps_scales(0.95, sub)
        self.assertLessEqual(aot_s, 1.15)
        self.assertGreaterEqual(jit_s, aot_s)
        self.assertLess(jit_s, 1.45)

        cal_txt = cal_mod.build_cal_env_text(
            profile="r36s-archr",
            host_id="test-host",
            preset="game_engine",
            qemu_ram_mb=960,
            little_cpu_max=None,
            big_cpu_max=None,
            uniform_cpu_max="3200 4000",
            sd_bps_read=45_000_000,
            sd_bps_write=20_000_000,
            sd_iops=1200,
            fidelity_ratio=0.92,
            verified=True,
            cpu_error_pct=3.1,
            ram_error_mb=8,
            subsystem_ratios=sub,
            fidelity_1t=0.96,
            fidelity_mt=0.68,
        )
        self.assertIn('PM_CPU_FIDELITY_1T="0.960"', cal_txt)
        self.assertIn('PM_CPU_FIDELITY_MT="0.680"', cal_txt)

        # Thread-aware estimate_hw_fps interpolates between fidelity_1t (1-thread) and fidelity_mt (4-thread)
        cal_dict = {
            "fidelity_ratio": 0.85,
            "fidelity_1t": 0.96,
            "fidelity_mt": 0.56,
            "hw_fps_scale_aot": 1.18,
            "hw_fps_scale_jit": 1.32,
        }
        est_1t = glstats_mod.estimate_hw_fps({"avg": 25.0, "last": 25.0}, cal_dict, proc_cpu_pct=95.0)
        est_4t = glstats_mod.estimate_hw_fps({"avg": 25.0, "last": 25.0}, cal_dict, proc_cpu_pct=380.0)
        assert est_1t and est_4t
        self.assertGreater(est_1t["fidelity_ratio"], 0.90)
        self.assertLess(est_4t["fidelity_ratio"], 0.65)
        self.assertEqual(est_1t["effective_threads"], 1.0)
        self.assertEqual(est_4t["effective_threads"], 3.8)
        self.assertGreater(est_4t["est_hw_fps_aot"], est_1t["est_hw_fps_aot"])

    def test_v419_alsa_preload_hooks_and_input_fd_detector(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            glstats_so = td_p / "libpm_glstats.so"
            alsa_so = td_p / "libasound.so.2"
            app_bin = td_p / "alsa_test_app"

            subprocess.run(
                [
                    "gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                    str(REPO_ROOT / "guest/pm-glstats.c"),
                    "-o", str(glstats_so), "-ldl", "-lpthread",
                ],
                check=True,
                capture_output=True,
            )

            alsa_stub = td_p / "alsa_stub.c"
            alsa_stub.write_text(
                "typedef void snd_pcm_t;\n"
                "typedef void snd_pcm_hw_params_t;\n"
                "typedef unsigned long snd_pcm_uframes_t;\n"
                "int snd_pcm_open(snd_pcm_t **p, const char *name, int stream, int mode) {\n"
                "  (void)name; (void)stream; (void)mode; if (p) *p = (void*)0x1234; return 0;\n"
                "}\n"
                "int snd_pcm_hw_params_set_period_size(snd_pcm_t *p, snd_pcm_hw_params_t *hp, snd_pcm_uframes_t val, int dir) {\n"
                "  (void)p; (void)hp; (void)val; (void)dir; return 0;\n"
                "}\n"
                "int snd_pcm_hw_params_set_period_size_near(snd_pcm_t *p, snd_pcm_hw_params_t *hp, snd_pcm_uframes_t *val, int *dir) {\n"
                "  (void)p; (void)hp; (void)dir; if (val && *val > 128) *val = 128; return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(alsa_stub), "-o", str(alsa_so)], check=True)

            app_c = td_p / "alsa_test_app.c"
            app_c.write_text(
                "extern int snd_pcm_open(void **, const char *, int, int);\n"
                "extern int snd_pcm_hw_params_set_period_size(void *, void *, unsigned long, int);\n"
                "extern int snd_pcm_hw_params_set_period_size_near(void *, void *, unsigned long *, int *);\n"
                "int main(void) {\n"
                "  void *pcm = 0;\n"
                "  snd_pcm_open(&pcm, \"hw:0,0\", 0, 0);\n"
                "  unsigned long per = 512; int dir = 0;\n"
                "  snd_pcm_hw_params_set_period_size_near(pcm, (void*)0x5678, &per, &dir);\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", str(app_c), str(alsa_so), f"-Wl,-rpath,{td}", "-o", str(app_bin)], check=True)

            stats_dir = td_p / "glstats"
            stats_dir.mkdir()
            env = {
                **os.environ,
                "LD_PRELOAD": str(glstats_so),
                "PM_GLSTATS_DIR": str(stats_dir),
            }
            subprocess.run([str(app_bin)], env=env, check=True)
            json_files = list(stats_dir.glob("stats.*.json"))
            self.assertTrue(json_files, f"Expected stats.<pid>.json in {stats_dir}")

            raw_jsonl = "\n".join(p.read_text(encoding="utf-8") for p in json_files)
            parsed = glstats_mod.parse_glstats(raw_jsonl, mali_core="Mali-G31")
            assert parsed
            self.assertGreaterEqual(parsed["alsa_hardcoded_hw"], 1)
            self.assertEqual(parsed["alsa_open_name"], "hw:0,0")
            self.assertEqual(parsed["alsa_min_period_frames"], 128)
            self.assertTrue(parsed["alsa_hardcoded_hw_risk"])
            self.assertTrue(parsed["alsa_small_period_risk"])
            w_str = "\n".join(parsed["warnings"])
            self.assertIn("ALSA_HARDCODED_HW_RISK", w_str)
            self.assertIn("ALSA_SMALL_PERIOD_RISK", w_str)

            # Verify Flight Recorder embedded inside stats.<pid>.json captured ALSA events
            raw_obj = json.loads(json_files[0].read_text(encoding="utf-8"))
            kinds = {ev.get("kind") for ev in raw_obj.get("flight_recorder", [])}
            self.assertIn("ALSA_HARDCODED_HW", kinds)
            self.assertIn("ALSA_SMALL_PERIOD", kinds)

            # Verify INPUT_DEVICE_UNOPENED_RISK when game renders >=30 frames with 0 open /dev/input or /dev/tty FDs
            synth_line = json.dumps({"pid": 999, "comm": "gamebin", "frames": 120, "draw_calls_total": 400})
            p_in = glstats_mod.parse_glstats(synth_line, input_fds_open=0)
            assert p_in
            self.assertTrue(p_in["input_device_unopened_risk"])
            self.assertEqual(p_in["input_fds_open"], 0)
            self.assertIn("INPUT_DEVICE_UNOPENED_RISK", "\n".join(p_in["warnings"]))

            hints = glstats_mod.build_remediation_hints(gl_stats={**parsed, "input_device_unopened_risk": True})
            hint_codes = {h["code"] for h in hints}
            self.assertTrue({"ALSA_HARDCODED_HW_RISK", "ALSA_SMALL_PERIOD_RISK", "INPUT_DEVICE_UNOPENED_RISK"} <= hint_codes)

    def test_v419_love_archive_and_box64_elf_inspectors(self):
        with tempfile.TemporaryDirectory() as td:
            # 1. LÖVE .love archive inspector (LuaJIT 2.0 bytecode + 1920x1080 non-resizable conf.lua)
            love_root = Path(td) / "love_port"
            pdir = _make_minimal_port(
                love_root,
                port_name="mylove",
                sh_name="My Love.sh",
                rtr=True,
                extra_sh="mount $controlfolder/libs/love_11.5.squashfs /tmp/love",
                runtime="love_11.5.squashfs",
            )
            love_zip = pdir / "game.love"
            with zipfile.ZipFile(love_zip, "w") as zf:
                # LuaJIT 2.0 (ver=1) with FFI flag (0x04)
                zf.writestr("main.lua", b"\x1bLJ\x01\x04\x00dummy_bytecode")
                zf.writestr(
                    "conf.lua",
                    "function love.conf(t)\n  t.window.width = 1920\n  t.window.height = 1080\n  t.window.resizable = false\nend\n",
                )

            linfo = asset_inspect.inspect_love_archive(love_zip, declared_runtimes=["love_11.5.squashfs"])
            self.assertTrue(linfo["ok"])
            self.assertTrue(linfo["love_luajit_bytecode_risk"])
            self.assertTrue(linfo["love_desktop_window_risk"])
            self.assertIn("LuaJIT 2.0", linfo["luajit_runtime_note"])

            dec_love = decompile_target.decompile_target(str(love_root), "game.love")
            self.assertTrue(dec_love["ok"])
            self.assertEqual(dec_love["backend"], "love-zip")

            lint_love = lint_port.lint_port_dir(str(love_root))
            self.assertTrue(lint_love["ok"], f"Unexpected lint errors: {lint_love['errors']}")
            w_love = "\n".join(lint_love["warnings"])
            self.assertIn("LOVE_LUAJIT_BYTECODE_RISK", w_love)
            self.assertIn("LOVE_DESKTOP_WINDOW_RISK", w_love)
            self.assertIn("love_archive_audit", lint_love)

            # 2. Box64 x86_64 ELF inspector (bundled x86_64 libSDL2 + AVX2 instruction detection)
            box_root = Path(td) / "box_port"
            bpdir = _make_minimal_port(
                box_root,
                port_name="mybox",
                sh_name="My Box.sh",
                rtr=False,
                extra_sh="box64 ./game_avx2.x86_64",
            )
            (bpdir / "libs.x64").mkdir()
            sdl_c = Path(td) / "sdl_stub.c"
            sdl_c.write_text("int SDL_Init(unsigned int f) { return (int)f; }\n", encoding="utf-8")
            subprocess.run(["gcc", "-shared", "-fPIC", str(sdl_c), "-o", str(bpdir / "libs.x64/libSDL2-2.0.so.0")], check=True)

            avx_c = Path(td) / "avx_game.c"
            avx_c.write_text(
                "#include <immintrin.h>\n"
                "int __attribute__((noinline)) add_avx2(int *a, int *b) {\n"
                "  __m256i va = _mm256_loadu_si256((const __m256i*)a);\n"
                "  __m256i vb = _mm256_loadu_si256((const __m256i*)b);\n"
                "  __m256i vc = _mm256_add_epi32(va, vb);\n"
                "  _mm256_storeu_si256((__m256i*)a, vc);\n"
                "  return a[0];\n"
                "}\n"
                "int main(void) { int a[8]={1}, b[8]={2}; return add_avx2(a, b); }\n",
                encoding="utf-8",
            )
            avx_bin = bpdir / "game_avx2.x86_64"
            subprocess.run(["gcc", "-O2", "-mavx2", str(avx_c), "-o", str(avx_bin)], check=True)

            binfo = asset_inspect.inspect_box64_elf(avx_bin)
            self.assertTrue(binfo["ok"])
            self.assertEqual(binfo["arch"], "x86_64")
            self.assertTrue(binfo["avx_instruction_risk"])
            self.assertGreater(binfo["avx2_hits"], 0)

            dec_box = decompile_target.decompile_target(str(box_root), "box64:game_avx2.x86_64")
            self.assertTrue(dec_box["ok"])
            self.assertEqual(dec_box["backend"], "box64-elf")
            self.assertTrue(dec_box["avx_instruction_risk"])

            lint_box = lint_port.lint_port_dir(str(box_root))
            self.assertTrue(lint_box["ok"], f"Box64 port should not fail x86 ELF check: {lint_box['errors']}")
            w_box = "\n".join(lint_box["warnings"])
            self.assertIn("BOX64_EMULATED_SYS_LIB_RISK", w_box)
            self.assertIn("BOX64_AVX_INSTRUCTION_RISK", w_box)
            self.assertIn("box64_elf_audit", lint_box)

            # 3. Native ARM port (no box64 in launcher) shipping x86_64 ELF MUST still error!
            arm_root = Path(td) / "arm_port"
            apdir = _make_minimal_port(arm_root, port_name="myarm", sh_name="My Arm.sh", rtr=True, extra_sh="./game_avx2.x86_64")
            (apdir / "game_avx2.x86_64").write_bytes(avx_bin.read_bytes())
            lint_arm = lint_port.lint_port_dir(str(arm_root))
            self.assertFalse(lint_arm["ok"])
            self.assertIn("x86/x86_64 ELF binary shipped inside ARM port", "\n".join(lint_arm["errors"]))

    def test_v419_safe_release_packager_and_readme_compat(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            stage = td_p / "stage_port"
            pdir = _make_minimal_port(stage, port_name="testgame", sh_name="Test Game.sh", rtr=False)
            # Plant scratch files AND commercial non-RTR assets
            (pdir / "game.orig").write_text("backup\n", encoding="utf-8")
            (pdir / "patches.manifest.json").write_text("{}\n", encoding="utf-8")
            (pdir / "run.trace.json").write_text("{}\n", encoding="utf-8")
            (pdir / "data.win").write_bytes(b"FORM" + b"\x00" * 32)
            (pdir / "Assembly-CSharp.dll").write_bytes(b"MZ" + b"\x00" * 32)

            out_zip = td_p / "testgame.zip"
            proc_fail = subprocess.run(
                [sys.executable, str(REPO_ROOT / "host/package-port.py"), str(stage), "-o", str(out_zip)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_fail.returncode, 2)
            fail_json = json.loads(proc_fail.stdout)
            self.assertFalse(fail_json["ok"])
            self.assertEqual(fail_json["error_code"], "NON_RTR_ASSET_LEAK_ERROR")
            self.assertEqual(len(fail_json["leaked_assets"]), 2)
            self.assertFalse(out_zip.exists())

            # Remove commercial assets, keep scratch files -> packaging succeeds and strips scratch artifacts
            (pdir / "data.win").unlink()
            (pdir / "Assembly-CSharp.dll").unlink()
            matrix_json = td_p / "matrix.json"
            matrix_json.write_text(
                json.dumps({
                    "matrix": [
                        {
                            "profile": "r36s-archr",
                            "device": "R36S (Arch-R)",
                            "fps_avg": 58.2,
                            "fps_p1_low": 49.0,
                            "est_hw_fps_aot": 60.0,
                            "est_hw_fps_jit": 60.0,
                            "uma_vram_peak_mb": 142.0,
                            "ok": True,
                            "risks": [],
                        },
                        {
                            "profile": "h700-muos",
                            "device": "RG40XX H (muOS)",
                            "fps_avg": 60.0,
                            "fps_p1_low": 55.5,
                            "est_hw_fps_aot": 60.0,
                            "est_hw_fps_jit": 60.0,
                            "uma_vram_peak_mb": 138.0,
                            "ok": True,
                            "risks": [],
                        },
                    ],
                    "recommended_attr_reqs": ["64bit", "opengl"],
                }),
                encoding="utf-8",
            )
            proc_ok = subprocess.run(
                [
                    sys.executable, str(REPO_ROOT / "host/package-port.py"),
                    str(stage), "-o", str(out_zip),
                    "--matrix-report", str(matrix_json),
                    "--update-readme",
                ],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            ok_json = json.loads(proc_ok.stdout)
            self.assertTrue(ok_json["ok"])
            self.assertTrue(out_zip.is_file())
            self.assertIn("testgame/game.orig", ok_json["excluded_scratch_files"])
            self.assertIn("testgame/patches.manifest.json", ok_json["excluded_scratch_files"])

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("Test Game.sh", names)
                self.assertIn("testgame/port.json", names)
                self.assertIn("testgame/README.md", names)
                self.assertNotIn("testgame/game.orig", names)
                self.assertNotIn("testgame/patches.manifest.json", names)
                self.assertNotIn("testgame/run.trace.json", names)
                # Executable bit preserved on launcher .sh
                sh_mode = zf.getinfo("Test Game.sh").external_attr >> 16
                self.assertTrue(bool(sh_mode & 0o111))

            readme_txt = (pdir / "README.md").read_text(encoding="utf-8")
            self.assertIn("<!-- pm-bench-compat-start -->", readme_txt)
            self.assertIn("`r36s-archr`", readme_txt)
            self.assertIn("`h700-muos`", readme_txt)
            self.assertIn("64bit, opengl", readme_txt)

            # Verify MCP version bump & invariant 16 tools
            self.assertEqual(len(mcp.TOOLS), 16)
            mcp_src = (REPO_ROOT / "mcp/portmaster_bench_mcp.py").read_text(encoding="utf-8")
            self.assertRegex(mcp.MCP_SERVER_VERSION, r"^\d+\.\d+\.\d+$")
            self.assertGreaterEqual(tuple(int(x) for x in mcp.MCP_SERVER_VERSION.split(".")), (4, 19, 0))


if __name__ == "__main__":
    unittest.main()
