#!/usr/bin/env python3
"""Unit & native C integration tests for v4.14.0 features:
- Failed GLSL shader dumping (glShaderSource / glCompileShader / glLinkProgram -> .err.txt + SHADER_ERR)
- Crash report first_app_frame_rva (Mono/box64 SIGABRT unwinding) & BOX64_SHOWSEGV/SHOWBT parser
- QEMU TCG plugin ASLR-to-RVA resolver (libhotblocks.so + libcache.so)
- decompile_target.py str:<pattern> & xref:<symbol> search selectors
- New hardware profiles & fingerprints (r36s-archr RK3326 v2, h700-muos, rg40xxh-rocknix) + pm-vpad personas
- pm-probe-2.1 FBIOGET_VSCREENINFO display detection & make-port-disk.sh exFAT case-collision check
- Consolidated 16-tool MCP schema + strict_input & tcg_profile params
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, analyze_media, decompile_target, mcp


class TestV414Features(unittest.TestCase):
    def test_v414_mcp_consolidation_strict_input_and_tcg_profile(self):
        names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(names), 16)
        start_props = next(t for t in mcp.TOOLS if t["name"] == "pm_session_start")["inputSchema"]["properties"]
        self.assertIn("strict_input", start_props)
        test_props = next(t for t in mcp.TOOLS if t["name"] == "pm_test_port")["inputSchema"]["properties"]
        self.assertIn("tcg_profile", test_props)
        self.assertEqual(test_props["tcg_profile"]["enum"], ["rk3326-cache", "hotblocks"])
        inspect_kinds = next(t for t in mcp.TOOLS if t["name"] == "pm_session_inspect")["inputSchema"]["properties"]["kind"]["enum"]
        self.assertIn("passes", inspect_kinds)
        self.assertIn("hang", inspect_kinds)

    def test_v414_failed_shader_dump_and_analyze_shaders(self):
        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            so_path = td_p / "pm-glstats.so"
            subprocess.check_call([
                gcc, "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                str(REPO_ROOT / "guest" / "pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread",
            ])

            fake_gl_src = td_p / "fake_gl.c"
            fake_gl_src.write_text(r"""
#include <string.h>
#include <stdio.h>
typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef int GLsizei;
typedef char GLchar;
static GLuint g_next = 1;
GLuint glCreateShader(GLenum type) { (void)type; return g_next++; }
void glShaderSource(GLuint s, GLsizei c, const GLchar *const *str, const GLint *len) { (void)s;(void)c;(void)str;(void)len; }
void glCompileShader(GLuint s) { (void)s; }
void glGetShaderiv(GLuint s, GLenum pname, GLint *params) { (void)s; if (pname == 0x8B81 && params) *params = 0; }
void glGetShaderInfoLog(GLuint s, GLsizei maxLen, GLsizei *len, GLchar *buf) {
    (void)s;
    const char *msg = "0:2(1): error: #version 120 is not supported in OpenGL ES\n";
    int n = snprintf(buf, (size_t)maxLen, "%s", msg);
    if (len) *len = n;
}
void glDeleteShader(GLuint s) { (void)s; }
void glDrawArrays(GLenum m, GLint f, GLsizei c) { (void)m;(void)f;(void)c; }
unsigned int eglSwapBuffers(void *d, void *s) { (void)d;(void)s; return 1; }
""", encoding="utf-8")
            fake_gl_so = td_p / "libfakegl.so"
            subprocess.check_call([gcc, "-shared", "-fPIC", "-O2", str(fake_gl_src), "-o", str(fake_gl_so)])

            app_src = td_p / "shader_app.c"
            app_src.write_text(r"""
typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef int GLsizei;
typedef char GLchar;
extern GLuint glCreateShader(GLenum);
extern void glShaderSource(GLuint, GLsizei, const GLchar *const *, const GLint *);
extern void glCompileShader(GLuint);
extern void glDeleteShader(GLuint);
extern void glDrawArrays(GLenum, GLint, GLsizei);
extern unsigned int eglSwapBuffers(void *, void *);
int main(void) {
    const char *bad_frag = "#version 120\nvoid main() { gl_FragColor = vec4(1.0); }\n";
    GLuint sh = glCreateShader(0x8B30);
    glShaderSource(sh, 1, &bad_frag, 0);
    glCompileShader(sh);
    glDrawArrays(4, 0, 3);
    eglSwapBuffers((void *)1, (void *)1);
    glDeleteShader(sh);
    return 0;
}
""", encoding="utf-8")
            app_bin = td_p / "shader_app"
            subprocess.check_call([
                gcc, "-O2", str(app_src), "-L", str(td_p), "-Wl,-rpath," + str(td_p),
                "-lfakegl", "-o", str(app_bin),
            ])

            stats_dir = td_p / "glstats"
            sh_dir = td_p / "shaders"
            stats_dir.mkdir()
            sh_dir.mkdir()
            env = dict(os.environ)
            env["LD_PRELOAD"] = str(so_path)
            env["PM_GLSTATS_DIR"] = str(stats_dir)
            env["MESA_SHADER_CAPTURE_PATH"] = str(sh_dir)
            env["PM_DISABLE_CRASH_TRAP"] = "1"
            subprocess.check_call([str(app_bin)], env=env)

            # Verify dumped failed shader + InfoLog
            err_files = list(sh_dir.glob("failed_shader_*.err.txt"))
            frag_files = list(sh_dir.glob("failed_shader_*.frag"))
            self.assertEqual(len(err_files), 1)
            self.assertEqual(len(frag_files), 1)
            self.assertIn("#version 120", frag_files[0].read_text(encoding="utf-8"))

            # Verify stats.json recorded shader_compile_errors & Flight Recorder SHADER_ERR
            stat_files = [p for p in stats_dir.glob("stats.*.json") if not p.name.endswith((".passes.json", ".crash.json"))]
            self.assertEqual(len(stat_files), 1)
            parsed = analyze_media.parse_glstats(stat_files[0].read_text(encoding="utf-8"))
            self.assertEqual(parsed["shader_compile_errors"], 1)
            fr_kinds = {ev["kind"] for ev in parsed.get("flight_recorder", [])}
            self.assertIn("SHADER_ERR", fr_kinds)

            # Verify analyze_shaders surfaces runtime failures even with validator='none'
            sh_rep = analyze_media.analyze_shaders(str(sh_dir), validator_spec="none")
            self.assertEqual(sh_rep["shader_errors"], 1)
            self.assertEqual(len(sh_rep["runtime_failed_shaders"]), 1)
            rf = sh_rep["runtime_failed_shaders"][0]
            self.assertEqual(rf["stage"], "frag")
            self.assertIn("#version 120 is not supported", rf["info_log"])
            self.assertIn("gl_FragColor", rf["source_preview"])

            # Verify remediation hints emit SHADER_COMPILE_ERRORS
            hints = analyze_media.build_remediation_hints(parsed, None, None, None, sh_rep)
            self.assertIn("SHADER_COMPILE_ERRORS", {h["code"] for h in hints})

    def test_v414_crash_first_app_frame_and_box64_log(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            crash_json = td_p / "stats.777.crash.json"
            crash_maps = td_p / "stats.777.crash.maps"
            port_log = td_p / "port.log"

            crash_maps.write_text(
                "0000aaaa00000000-0000aaaa00100000 r-xp 00000000 08:01 100 /mnt/ports/mygame/mygame\n"
                "0000ffff80000000-0000ffff80200000 r-xp 00000000 08:01 200 /usr/lib/libc.so.6\n"
                "0000ffff90000000-0000ffff90100000 r-xp 00000000 08:01 300 /mnt/ports/mygame/libengine.so\n",
                encoding="utf-8",
            )
            crash_json.write_text(json.dumps({
                "pid": 777,
                "comm": "mygame",
                "signal": 6,
                "si_code": 0,
                "fault_addr": "0x0",
                "pc": "0x0000ffff80042100",
                "lr": "0x0000ffff80041900",
                "backtrace_pcs": [
                    "0x0000ffff80042100",
                    "0x0000ffff90012340",
                    "0x0000aaaa00004560",
                ],
                "flight_tail": [],
            }), encoding="utf-8")
            port_log.write_text(
                "Error: PltResolver\n"
                "777|SIGSEGV @0x7f123400 (/mnt/ports/mygame/game.x86_64(UpdateEnemy+0x24)) (x64pc=0x00412345/game.x86_64, rsp=0x7fff00), for accessing 0x0 (code=1/prot=0), db=0x0, addr=0x0\n"
                "EmulatedBT:\n"
                "  0x00412345 (game.x86_64+0x12345)\n"
                "  0x00409900 (game.x86_64+0x9900)\n"
                "NativeBT:\n"
                "  box64+0x100\n",
                encoding="utf-8",
            )

            rep = analyze_media.parse_crash_report(str(crash_json), str(port_log))
            self.assertIsNotNone(rep)
            self.assertEqual(rep["signal_name"], "SIGABRT")
            self.assertEqual(rep["pc_rva"], "libc.so.6+0x42100")
            self.assertEqual(rep["first_app_frame_rva"], "libengine.so+0x12340")
            self.assertIn("box64_emulated_crash", rep)
            b64 = rep["box64_emulated_crash"]
            self.assertEqual(b64["x64_rip"], "0x00412345")
            self.assertEqual(b64["fault_addr"], "0x0")
            self.assertEqual(len(b64["emulated_bt"]), 2)

    def test_v414_tcg_plugin_aslr_resolver(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            maps_p = td_p / "game.maps"
            maps_p.write_text(
                "0000aaaa10000000-0000aaaa10200000 r-xp 00000000 08:01 11 /storage/roms/ports/game/game_bin\n"
                "0000ffff40000000-0000ffff40400000 r-xp 00000000 08:01 22 /storage/roms/ports/game/liblogic.so\n",
                encoding="utf-8",
            )

            hb_log = td_p / "tcg-hotblocks.log"
            hb_log.write_text(
                "collected 3 entries in the hash table\n"
                "pc, tcount, icount, ecount\n"
                "0xffff800010001234, 1, 20, 999999\n"
                "0x0000ffff4001a200, 1, 14, 500000\n"
                "0x0000aaaa10008040, 1, 30, 100000\n"
                "0x0000bbbb99990000, 1, 10, 400000\n",
                encoding="utf-8",
            )
            res_hb = analyze_media.parse_tcg_plugin_log(str(hb_log), str(maps_p), 10)
            self.assertTrue(res_hb["ok"])
            self.assertEqual(res_hb["plugin"], "hotblocks")
            self.assertEqual(res_hb["filtered_non_game_count"], 2)
            self.assertEqual(len(res_hb["top_rvas"]), 2)
            self.assertEqual(res_hb["top_rvas"][0]["rva"], "liblogic.so+0x1a200")
            self.assertEqual(res_hb["top_rvas"][1]["rva"], "game_bin+0x8040")

            cc_log = td_p / "tcg-cache.log"
            cc_log.write_text(
                "core #0:\n"
                "Data accesses: 1200000\n"
                "Data misses: 48000\n"
                "Data miss rate: 4.00%\n"
                "L2 accesses: 90000\n"
                "L2 misses: 18000\n"
                "L2 miss rate: 20.00%\n"
                "0xffff800000123456 (kernel) 99999\n"
                "0x0000ffff40022010 (dcache miss) 14200\n",
                encoding="utf-8",
            )
            res_cc = analyze_media.parse_tcg_plugin_log(str(cc_log), str(maps_p), 10)
            self.assertTrue(res_cc["ok"])
            self.assertEqual(res_cc["plugin"], "cache")
            self.assertEqual(res_cc["summary"]["l2_miss_rate_pct"], 20.0)
            self.assertEqual(res_cc["filtered_non_game_count"], 1)
            self.assertEqual(res_cc["top_rvas"][0]["rva"], "liblogic.so+0x22010")
            self.assertEqual(res_cc["top_rvas"][0]["misses"], 14200)

            # Upstream QEMU 10.x tabular summary + CSV section format
            cc_v10 = td_p / "tcg-cache-v10.log"
            cc_v10.write_text(
                "core #, data accesses, data misses, dmiss rate, insn accesses, insn misses, imiss rate, l2 accesses, l2 misses, l2 miss rate\n"
                "sum     4800000        192000         4.0000%   9600000        48000          0.5000%   240000         36000          15.0000%\n\n"
                "address, data misses, instruction\n"
                "0x0000ffff40022010, 14200, ldr x0, [x1, #8]\n\n"
                "address, L2 misses, instruction\n"
                "0x0000aaaa10008040, 9100, str x2, [x3, #16]\n",
                encoding="utf-8",
            )
            res_v10 = analyze_media.parse_tcg_plugin_log(str(cc_v10), str(maps_p), 10)
            self.assertTrue(res_v10["ok"])
            self.assertEqual(res_v10["plugin"], "cache")
            self.assertEqual(res_v10["summary"]["l2_miss_rate_pct"], 15.0)
            self.assertEqual(res_v10["top_rvas"][0]["rva"], "liblogic.so+0x22010")
            self.assertEqual(res_v10["top_rvas"][0]["misses"], 14200)
            self.assertEqual(res_v10["top_rvas"][0]["section"], "data_misses")
            self.assertEqual(res_v10["top_rvas"][1]["section"], "l2_misses")

    def test_v414_decompile_target_str_and_xref(self):
        gcc = shutil.which("gcc")
        if not gcc:
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            src = td_p / "sample.c"
            src.write_text(
                '#include <stdio.h>\n'
                '__attribute__((noinline)) void check_res(void) { puts("PORTMASTER_SECRET_RES_1920x1080"); }\n'
                'int main(void) { check_res(); return 0; }\n',
                encoding="utf-8",
            )
            bin_p = td_p / "sample_bin"
            subprocess.check_call([gcc, "-O1", str(src), "-o", str(bin_p)])

            res_str = decompile_target.decompile_target(str(td_p), "sample_bin::str:PORTMASTER_SECRET_RES_1920x1080")
            self.assertTrue(res_str["ok"])
            self.assertEqual(res_str["mode"], "str")
            self.assertGreaterEqual(res_str["match_count"], 1)

            if decompile_target._find_tool("r2") or decompile_target._find_tool("rizin"):
                res_xr = decompile_target.decompile_target(str(td_p), "sample_bin::xref:puts")
                self.assertTrue(res_xr["ok"])
                self.assertEqual(res_xr["mode"], "xref")
                self.assertGreaterEqual(res_xr["match_count"], 1)

    def test_v414_new_profiles_fingerprints_and_vpad_personas(self):
        # 1. Committed RK3326 v2 fingerprint for r36s-archr
        r36s_fp = json.loads((REPO_ROOT / "profiles" / "r36s-archr" / "fingerprint.json").read_text(encoding="utf-8"))
        self.assertEqual(r36s_fp["device_tree_model"], "BatleXP G350")
        self.assertGreater(r36s_fp["cpu_clusters"][0]["game_score"], 200.0)
        self.assertEqual(r36s_fp["memory"]["cma_total_mb"], 32)

        # 2. Full h700-muos profile (with corrected 640x480 display, zero ZRAM, muOS-Input-Source)
        h700_dir = REPO_ROOT / "profiles" / "h700-muos"
        self.assertTrue((h700_dir / "profile.env").is_file())
        self.assertTrue((h700_dir / "build-image.sh").is_file())
        h700_fp = json.loads((h700_dir / "fingerprint.json").read_text(encoding="utf-8"))
        self.assertEqual(h700_fp["device_tree_model"], "sun50iw9")
        self.assertEqual(h700_fp["display"]["width"], 640)
        self.assertEqual(h700_fp["display"]["height"], 480)
        self.assertEqual(h700_fp["memory"]["zram_mb"], 0)
        self.assertEqual(h700_fp["gamepad"]["name"], "muOS-Input-Source")

        # 3. Template rg40xxh-rocknix + fingerprint
        self.assertTrue((REPO_ROOT / "profiles" / "templates" / "rg40xxh-rocknix.env").is_file())
        rg40_fp = json.loads((REPO_ROOT / "profiles" / "templates" / "rg40xxh-rocknix.fingerprint.json").read_text(encoding="utf-8"))
        self.assertEqual(rg40_fp["gamepad"]["name"], "H700 Gamepad")
        self.assertEqual(rg40_fp["gamepad"]["product"], "0x14df")

        # 4. pm-vpad personas: muos, rg40xxh, updated retrogame (0x1101)
        gcc = shutil.which("gcc")
        if gcc:
            with tempfile.TemporaryDirectory() as td:
                vp = Path(td) / "pm-vpad"
                subprocess.check_call([gcc, "-O2", "-Wall", "-Wextra", "-Werror", str(REPO_ROOT / "guest" / "pm-vpad.c"), "-o", str(vp)])
                out_muos = subprocess.check_output([str(vp), "--print-sdl-mapping"], env={"VPAD_PERSONA": "muos"}, text=True)
                self.assertIn(",muOS-Input-Source,", out_muos)
                self.assertIn("leftx:a0", out_muos)
                out_rg40 = subprocess.check_output([str(vp), "--print-sdl-mapping"], env={"VPAD_PERSONA": "rg40xxh"}, text=True)
                self.assertIn("4b480000df140000", out_rg40)
                self.assertIn(",H700 Gamepad,", out_rg40)
                out_ret = subprocess.check_output([str(vp), "--print-sdl-mapping"], env={"VPAD_PERSONA": "retrogame"}, text=True)
                self.assertIn("4b48000001110000", out_ret)

    def test_v414_pm_probe_v21_and_make_port_disk_case_audit(self):
        probe_src = (REPO_ROOT / "guest" / "pm-probe.c").read_text(encoding="utf-8")
        self.assertIn("FBIOGET_VSCREENINFO", probe_src)
        self.assertIn("/mnt/sdcard/ROMS/Ports", probe_src)
        self.assertRegex(probe_src, r"pm-probe-2\.[12]")

        mkdisk_src = (REPO_ROOT / "host" / "make-port-disk.sh").read_text(encoding="utf-8")
        self.assertIn("exFAT case-folding collision", mkdisk_src)


if __name__ == "__main__":
    unittest.main()
