#!/usr/bin/env python3
"""Unit & native C integration tests for v4.17.0 features:
- Drop-in MIT libpm_compat.so shim (PM_SHIM_NO_GLFINISH, PM_SHIM_FAST_OFFLINE, PM_SHIM_ICASE_OPEN)
- Mono.Cecil IL patcher CLI template (port-shims/mono-il-patcher/)
- Cyclic replay (repeat=N) & OLS linear regression MEMORY_LEAK_SLOPE_RISK detector
- Hybrid hw_ssh_target in pm_bench_matrix & host/run-golden-corpus.sh
- QEMU Turbo 2-way CPUJumpCache / TB_JMP_CACHE_BITS=14, --bolt & PM_FAST_FPU patches
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, analyze_media, mcp


class TestV417Features(unittest.TestCase):
    def test_v417_compat_shim_glfinish_offline_and_icase_open(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            shim_so = td_p / "libpm_compat.so"
            gl_so = td_p / "libGLESv2.so.2"
            app_bin = td_p / "shim_test"
            gamedir = td_p / "gamedir"
            (gamedir / "assets").mkdir(parents=True)
            (gamedir / "Data").mkdir(parents=True)
            (gamedir / "assets" / "sprite.png").write_text("SPRITE_OK", encoding="utf-8")
            (gamedir / "Data" / "config.ini").write_text("CFG_OK", encoding="utf-8")

            subprocess.run(
                [str(REPO_ROOT / "host/build-compat-shim.sh"), "native", str(shim_so)],
                check=True,
                capture_output=True,
            )
            self.assertTrue(shim_so.is_file())
            re_out = subprocess.run(["readelf", "-sW", str(shim_so)], capture_output=True, text=True, check=True)
            self.assertNotIn("_Unwind", re_out.stdout)

            gl_stub = td_p / "gl_stub.c"
            gl_stub.write_text(
                "#include <stdio.h>\n"
                "int g_finish_calls = 0;\n"
                "int g_flush_calls = 0;\n"
                "void glFinish(void) { g_finish_calls++; }\n"
                "void glFlush(void) { g_flush_calls++; }\n"
                "int pm_get_finish(void) { return g_finish_calls; }\n"
                "int pm_get_flush(void) { return g_flush_calls; }\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(gl_stub), "-o", str(gl_so)], check=True)

            app_c = td_p / "shim_test.c"
            app_c.write_text(
                "#include <arpa/inet.h>\n"
                "#include <errno.h>\n"
                "#include <fcntl.h>\n"
                "#include <netdb.h>\n"
                "#include <stdio.h>\n"
                "#include <string.h>\n"
                "#include <sys/socket.h>\n"
                "#include <unistd.h>\n"
                "extern void glFinish(void);\n"
                "extern int pm_get_finish(void);\n"
                "extern int pm_get_flush(void);\n"
                "int main(int argc, char **argv) {\n"
                "  (void)argc;\n"
                "  const char *gd = argv[1];\n"
                "  glFinish();\n"
                "  struct addrinfo *res = NULL;\n"
                "  int gai_ext = getaddrinfo(\"blocked.example.invalid\", \"443\", NULL, &res);\n"
                "  if (res) freeaddrinfo(res);\n"
                "  res = NULL;\n"
                "  int gai_lo = getaddrinfo(\"127.0.0.1\", \"80\", NULL, &res);\n"
                "  if (res) freeaddrinfo(res);\n"
                "  int fd_sock = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0);\n"
                "  struct sockaddr_in sin = {0};\n"
                "  sin.sin_family = AF_INET; sin.sin_port = htons(443);\n"
                "  inet_pton(AF_INET, \"192.0.2.1\", &sin.sin_addr);\n"
                "  errno = 0;\n"
                "  int conn_rc = connect(fd_sock, (struct sockaddr *)&sin, sizeof(sin));\n"
                "  int conn_err = errno;\n"
                "  close(fd_sock);\n"
                "  char p1[512], p2[512], b1[32] = {0}, b2[32] = {0};\n"
                "  snprintf(p1, sizeof(p1), \"%s/Assets/Sprite.PNG\", gd);\n"
                "  snprintf(p2, sizeof(p2), \"%s/data/Config.INI\", gd);\n"
                "  int f1 = open(p1, O_RDONLY);\n"
                "  if (f1 >= 0) { if (read(f1, b1, sizeof(b1) - 1) < 0) b1[0] = 0; close(f1); }\n"
                "  FILE *f2 = fopen(p2, \"r\");\n"
                "  if (f2) { if (!fgets(b2, sizeof(b2), f2)) b2[0] = 0; fclose(f2); }\n"
                "  printf(\"{\\\"fin\\\":%d,\\\"flu\\\":%d,\\\"gai_ext\\\":%d,\\\"gai_lo\\\":%d,\\\"conn_rc\\\":%d,\\\"conn_unreach\\\":%d,\\\"b1\\\":\\\"%s\\\",\\\"b2\\\":\\\"%s\\\"}\\n\",\n"
                "         pm_get_finish(), pm_get_flush(), gai_ext == EAI_NONAME, gai_lo == 0,\n"
                "         conn_rc, conn_err == ENETUNREACH, b1, b2);\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", str(app_c), str(gl_so), f"-Wl,-rpath,{td}", "-o", str(app_bin)], check=True)

            # 1. All 3 shim modes active (glFinish -> noop)
            env1 = {
                **os.environ,
                "LD_PRELOAD": str(shim_so),
                "PM_SHIM_NO_GLFINISH": "1",
                "PM_SHIM_FAST_OFFLINE": "1",
                "PM_SHIM_ICASE_OPEN": "1",
                "PM_SHIM_GAMEDIR": str(gamedir),
            }
            out1 = json.loads(subprocess.run([str(app_bin), str(gamedir)], env=env1, capture_output=True, text=True, check=True).stdout)
            self.assertEqual(out1["fin"], 0)
            self.assertEqual(out1["flu"], 0)
            self.assertEqual(out1["gai_ext"], 1)
            self.assertEqual(out1["gai_lo"], 1)
            self.assertEqual(out1["conn_rc"], -1)
            self.assertEqual(out1["conn_unreach"], 1)
            self.assertEqual(out1["b1"], "SPRITE_OK")
            self.assertEqual(out1["b2"], "CFG_OK")

            # 2. PM_SHIM_NO_GLFINISH=flush routes glFinish -> glFlush
            env2 = {**os.environ, "LD_PRELOAD": str(shim_so), "PM_SHIM_NO_GLFINISH": "flush"}
            out2 = json.loads(subprocess.run([str(app_bin), str(gamedir)], env=env2, capture_output=True, text=True, check=True).stdout)
            self.assertEqual(out2["fin"], 0)
            self.assertEqual(out2["flu"], 1)

    def test_v417_memory_leak_slope_detector(self):
        # Sustained linear leak: +10 MB/1000 frames after pass 0 warm-up
        leaking = [
            {"frames": 100, "rss_mb": 120.0, "vram_mb": 60.0},
            {"frames": 1100, "rss_mb": 145.0, "vram_mb": 65.0},
            {"frames": 2100, "rss_mb": 152.0, "vram_mb": 70.0},
            {"frames": 3100, "rss_mb": 159.0, "vram_mb": 75.0},
            {"frames": 4100, "rss_mb": 166.0, "vram_mb": 80.0},
        ]
        res = analyze_media.analyze_memory_leak_slope(leaking)
        self.assertIsNotNone(res)
        self.assertTrue(res["memory_leak_slope_risk"])
        self.assertAlmostEqual(res["rss_slope_mb_per_1k"], 7.0, places=1)
        self.assertAlmostEqual(res["vram_slope_mb_per_1k"], 5.0, places=1)
        self.assertAlmostEqual(res["total_slope_mb_per_1k"], 12.0, places=1)
        self.assertGreaterEqual(res["r_squared"], 0.99)

        hints = analyze_media.build_remediation_hints(leak_slope=res)
        self.assertIn("MEMORY_LEAK_SLOPE_RISK", [h["code"] for h in hints])

        # Warm-up jump on pass 0 followed by flat plateau must NOT false-positive
        warmup_only = [
            {"frames": 100, "rss_mb": 90.0, "vram_mb": 40.0},
            {"frames": 1100, "rss_mb": 150.0, "vram_mb": 80.0},
            {"frames": 2100, "rss_mb": 150.5, "vram_mb": 80.0},
            {"frames": 3100, "rss_mb": 149.8, "vram_mb": 80.2},
            {"frames": 4100, "rss_mb": 150.1, "vram_mb": 80.0},
        ]
        res_ok = analyze_media.analyze_memory_leak_slope(warmup_only)
        self.assertIsNotNone(res_ok)
        self.assertFalse(res_ok["memory_leak_slope_risk"])
        self.assertIsNone(analyze_media.analyze_memory_leak_slope(leaking[:2]))

    def test_v417_mono_il_patcher_hybrid_matrix_and_golden_corpus(self):
        csproj = REPO_ROOT / "port-shims/mono-il-patcher/MonoIlPatcher.csproj"
        prog = REPO_ROOT / "port-shims/mono-il-patcher/Program.cs"
        self.assertTrue(csproj.is_file())
        self.assertTrue(prog.is_file())
        self.assertIn("Mono.Cecil", csproj.read_text(encoding="utf-8"))
        prog_txt = prog.read_text(encoding="utf-8")
        for tok in ("--revert", "--dry-run", "nop-call:", "ret-false"):
            self.assertIn(tok, prog_txt)

        # Consolidated 16 tools + v4.17.0 schema checks
        self.assertEqual(len(mcp.TOOLS), 16)
        by_name = {t["name"]: t for t in mcp.TOOLS}
        self.assertIn("repeat", by_name["pm_session_replay"]["inputSchema"]["properties"])
        mat_props = by_name["pm_bench_matrix"]["inputSchema"]["properties"]
        for k in ("hw_ssh_target", "hw_cmd", "hw_compare_profile", "hw_duration_sec"):
            self.assertIn(k, mat_props)
        self.assertRegex(mcp.MCP_SERVER_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(x) for x in mcp.MCP_SERVER_VERSION.split(".")), (4, 17, 0))

        corpus = REPO_ROOT / "host/run-golden-corpus.sh"
        self.assertTrue(corpus.is_file())
        self.assertTrue(os.access(corpus, os.X_OK))
        ctext = corpus.read_text(encoding="utf-8")
        for tok in ("gles_spirv", "offline_shim", "westonpack", "override_res_720x720"):
            self.assertIn(tok, ctext)
        bcorpus = REPO_ROOT / "host/build-golden-corpus.sh"
        self.assertTrue(bcorpus.is_file())
        self.assertTrue(os.access(bcorpus, os.X_OK))

        # Verify weston_pkg_0.2.squashfs compositor (wp_weston / xwayland) is filtered in parse_glstats
        raw_gl = "\n".join([
            json.dumps({"comm": "wp_weston", "frames": 300, "draw_calls_total": 1200, "draw_calls_avg": 4.0}),
            json.dumps({"comm": "Xwayland", "frames": 200, "draw_calls_total": 400, "draw_calls_avg": 2.0}),
            json.dumps({"comm": "corpus_weston", "frames": 90, "draw_calls_total": 180, "draw_calls_avg": 2.0}),
        ])
        parsed = analyze_media.parse_glstats(raw_gl)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["process"], "corpus_weston")
        self.assertEqual(parsed["frames"], 90)

        mk_rt = (REPO_ROOT / "host/make-runtimes-disk.sh").read_text(encoding="utf-8")
        self.assertIn("mv -f", mk_rt)

        qt = (REPO_ROOT / "host/build-qemu-turbo.sh").read_text(encoding="utf-8")
        for tok in ("TranslationBlock *tb2;", "pm_jc_insert", "PM_FAST_FPU", "--bolt", "llvm-bolt"):
            self.assertIn(tok, qt)


if __name__ == "__main__":
    unittest.main()
