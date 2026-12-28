#!/usr/bin/env python3
import base64
import json
import math
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, analyze_media, calibrate_slot, decompile_target, lint_port, mcp

class TestGuestCAndDecomp(unittest.TestCase):
    def test_compile_and_run_pm_probe_native(self):
        import subprocess

        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as tmp:
            bin_path = Path(tmp) / "pm-probe"
            subprocess.run(
                ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", str(REPO_ROOT / "guest" / "pm-probe.c"), "-o", str(bin_path), "-lm"],
                check=True,
            )
            out_json = Path(tmp) / "fp.json"
            subprocess.run(
                [str(bin_path), "--out", str(out_json), "--ports-dir", tmp, "--duration-ms", "50", "--io-mb", "1", "--rand-ops", "32"],
                check=True,
                timeout=20,
            )
            data = json.loads(out_json.read_text())
            self.assertEqual(data["schema_version"], 1)
            self.assertRegex(data["probe_version"], r"^pm-probe-2\.[12]$")
            self.assertGreaterEqual(len(data["cpu_clusters"]), 1)
            c0 = data["cpu_clusters"][0]
            self.assertGreater(c0["composite_score"], 0.0)
            self.assertGreater(c0["ptr_chase_mops"], 0.0)
            self.assertGreater(c0["indirect_mops"], 0.0)
            self.assertGreater(c0["fp_phys_mops"], 0.0)
            self.assertGreater(c0["game_score"], 0.0)
            self.assertGreater(data["memory"]["mem_total_mb"], 0)
            self.assertIn("cma_total_mb", data["memory"])
            self.assertIn("cma_free_mb", data["memory"])
            self.assertGreaterEqual(data["memory"]["cma_total_mb"], 0)
            self.assertGreaterEqual(data["memory"]["cma_free_mb"], 0)
            self.assertTrue(data["storage_ports"]["ok"])
            self.assertGreater(data["storage_ports"]["seq_read_bps"], 0.0)

    def test_compile_and_run_pm_glstats_preload(self):
        import os
        import subprocess

        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            so_path = t / "pm-glstats.so"
            mock_gl = t / "libmockgl.so"
            driver = t / "driver"
            out_dir = t / "out"
            out_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest" / "pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            # Minimal mock EGL/GLES library + app using direct calls, eglGetProcAddress, Mali traps & ENOENT cases
            ports_dir = t / "ports"
            (ports_dir / "mygame" / "audio").mkdir(parents=True)
            (ports_dir / "mygame" / "audio" / "hit.wav").write_bytes(b"RIFF")

            (t / "mockgl.c").write_text(
                "#include <stddef.h>\n"
                "#include <stdint.h>\n"
                "#include <string.h>\n"
                "unsigned int eglSwapBuffers(void *d, void *s) { (void)d; (void)s; return 1; }\n"
                "void glDrawArrays(unsigned int m, int f, int c) { (void)m; (void)f; (void)c; }\n"
                "void glDrawElements(unsigned int m, int c, unsigned int t, const void *i) { (void)m; (void)c; (void)t; (void)i; }\n"
                "void glBindFramebuffer(unsigned int t, unsigned int fb) { (void)t; (void)fb; }\n"
                "void glBindTexture(unsigned int t, unsigned int id) { (void)t; (void)id; }\n"
                "void glBindBuffer(unsigned int t, unsigned int id) { (void)t; (void)id; }\n"
                "void glTexImage2D(unsigned int t, int l, int ifmt, int w, int h, int b, unsigned int f, unsigned int ty, const void *p) { (void)t;(void)l;(void)ifmt;(void)w;(void)h;(void)b;(void)f;(void)ty;(void)p; }\n"
                "void glCompressedTexImage2D(unsigned int t, int l, unsigned int ifmt, int w, int h, int b, int sz, const void *p) { (void)t;(void)l;(void)ifmt;(void)w;(void)h;(void)b;(void)sz;(void)p; }\n"
                "void glBufferData(unsigned int t, ptrdiff_t sz, const void *d, unsigned int u) { (void)t;(void)sz;(void)d;(void)u; }\n"
                "void glDeleteTextures(int n, const unsigned int *ids) { (void)n; (void)ids; }\n"
                "void glReadPixels(int x, int y, int w, int h, unsigned int f, unsigned int ty, void *p) { (void)x;(void)y;(void)w;(void)h;(void)f;(void)ty;(void)p; }\n"
                "void glFinish(void) {}\n"
                "void glCompileShader(unsigned int s) { (void)s; }\n"
                "void glLinkProgram(unsigned int p) { (void)p; }\n"
                "void (*eglGetProcAddress(const char *name))(void) {\n"
                "  if (strcmp(name, \"glDrawElements\") == 0) return (void(*)(void))glDrawElements;\n"
                "  if (strcmp(name, \"glReadPixels\") == 0) return (void(*)(void))glReadPixels;\n"
                "  if (strcmp(name, \"glCompileShader\") == 0) return (void(*)(void))glCompileShader;\n"
                "  return NULL;\n"
                "}\n"
            )
            (t / "driver.c").write_text(
                "#include <dlfcn.h>\n"
                "#include <fcntl.h>\n"
                "#include <stddef.h>\n"
                "#include <stdio.h>\n"
                "#include <unistd.h>\n"
                "extern unsigned int eglSwapBuffers(void *, void *);\n"
                "extern void (*eglGetProcAddress(const char *))(void);\n"
                "extern void glDrawArrays(unsigned int, int, int);\n"
                "extern void glBindFramebuffer(unsigned int, unsigned int);\n"
                "extern void glBindTexture(unsigned int, unsigned int);\n"
                "extern void glBindBuffer(unsigned int, unsigned int);\n"
                "extern void glTexImage2D(unsigned int, int, int, int, int, int, unsigned int, unsigned int, const void *);\n"
                "extern void glCompressedTexImage2D(unsigned int, int, unsigned int, int, int, int, int, const void *);\n"
                "extern void glBufferData(unsigned int, ptrdiff_t, const void *, unsigned int);\n"
                "extern void glDeleteTextures(int, const unsigned int *);\n"
                "extern void glFinish(void);\n"
                "extern void glLinkProgram(unsigned int);\n"
                "int main(int argc, char **argv) {\n"
                "  (void)argc;\n"
                "  void (*draw_el)(unsigned int, int, unsigned int, const void *) = (void(*)(unsigned int, int, unsigned int, const void *))eglGetProcAddress(\"glDrawElements\");\n"
                "  void (*read_px)(int, int, int, int, unsigned int, unsigned int, void *) = (void(*)(int, int, int, int, unsigned int, unsigned int, void *))eglGetProcAddress(\"glReadPixels\");\n"
                "  void (*comp_sh)(unsigned int) = (void(*)(unsigned int))eglGetProcAddress(\"glCompileShader\");\n"
                "  glBindTexture(0x0DE1, 1); glTexImage2D(0x0DE1, 0, 0x8058, 1024, 1024, 0, 0x1908, 0x1401, NULL); /* 4 MB */\n"
                "  glBindTexture(0x0DE1, 2); glTexImage2D(0x0DE1, 0, 0x8058, 1024, 1024, 0, 0x1908, 0x1401, NULL); /* 4 MB */\n"
                "  glBindTexture(0x0DE1, 3); glCompressedTexImage2D(0x0DE1, 0, 0x8E8C, 16384, 512, 0, 1048576, NULL); /* BC7 + >8192px, 1 MB */\n"
                "  glBindBuffer(0x8892, 10); glBufferData(0x8892, 2 * 1024 * 1024, NULL, 0); /* 2 MB */\n"
                "  comp_sh(1); glLinkProgram(1);\n"
                "  /* Trigger Windows->Linux ext4 case mismatch & ENOENT spam under ports dir */\n"
                "  char p1[512], p2[512];\n"
                "  snprintf(p1, sizeof(p1), \"%s/mygame/Audio/Hit.wav\", argv[1]);\n"
                "  snprintf(p2, sizeof(p2), \"%s/mygame/missing.dat\", argv[1]);\n"
                "  FILE *f0 = fopen(p1, \"rb\"); if (f0) fclose(f0);\n"
                "  for (int k = 0; k < 25; k++) { int fd = open(p2, O_RDONLY); if (fd >= 0) close(fd); }\n"
                "  for (int f = 0; f < 125; f++) {\n"
                "    glBindFramebuffer(0x8D40, 1);\n"
                "    glDrawArrays(4, 0, 6);\n"
                "    draw_el(4, 36, 0x1403, NULL);\n"
                "    glBindFramebuffer(0x8D40, 0);\n"
                "    draw_el(4, 6, 0x1403, NULL);\n"
                "    if (f == 0) { read_px(0, 0, 4, 4, 0x1908, 0x1401, NULL); glFinish(); }\n"
                "    if (f >= 120) { comp_sh((unsigned int)f); glLinkProgram((unsigned int)f); }\n"
                "    eglSwapBuffers(NULL, NULL);\n"
                "  }\n"
                "  unsigned int del = 2; glDeleteTextures(1, &del); /* drops live VRAM 11 -> 7 MB, peak stays 11 MB */\n"
                "  return 0;\n"
                "}\n"
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(t / "mockgl.c"), "-o", str(mock_gl)], check=True)
            subprocess.run(
                ["gcc", str(t / "driver.c"), str(mock_gl), f"-Wl,-rpath,{t}", "-ldl", "-o", str(driver)],
                check=True,
            )
            env = {
                **os.environ,
                "LD_PRELOAD": str(so_path),
                "PM_GLSTATS_DIR": str(out_dir),
                "PM_GLSTATS_PORTS_DIR": str(ports_dir),
            }
            subprocess.run([str(driver), str(ports_dir)], env=env, check=True, timeout=10)
            files = list(out_dir.glob("stats.*.json"))
            self.assertEqual(len(files), 1)
            raw_json = files[0].read_text()
            data = json.loads(raw_json)
            self.assertEqual(data["frames"], 125)
            self.assertAlmostEqual(data["draw_calls_avg"], 3.0, places=1)
            self.assertAlmostEqual(data["fbo_switches_avg"], 2.0, places=1)
            self.assertAlmostEqual(data["uma_vram_peak_mb"], 11.0, places=1)
            self.assertAlmostEqual(data["uma_vram_mb"], 7.0, places=1)
            self.assertEqual(data["max_tex_dim"], 16384)
            self.assertEqual(data["desktop_tex_bptc"], 1)
            self.assertEqual(data["readpixels_total"], 1)
            self.assertEqual(data["glfinish_total"], 1)
            self.assertEqual(data["late_shader_compiles"], 5)
            self.assertEqual(data["late_program_links"], 5)
            self.assertEqual(len(data["enoent_case_mismatches"]), 1)
            self.assertEqual(data["enoent_case_mismatches"][0]["requested"], "mygame/Audio/Hit.wav")
            self.assertEqual(data["enoent_case_mismatches"][0]["actual"], "mygame/audio/hit.wav")
            self.assertEqual(len(data["enoent_spam"]), 1)
            self.assertEqual(data["enoent_spam"][0]["count"], 25)

            # Verify analyze_media.parse_glstats raises all Mali + ext4 risk flags
            parsed = analyze_media.parse_glstats(raw_json, mem_avail_mb=400.0, uma_vram_tax_mb=200.0, device_ram_mb=1024.0, prefer_recent=False, mali_core="Mali-G52")
            self.assertTrue(parsed["desktop_tex_compression_risk"])
            self.assertTrue(parsed["tex_size_limit_risk"])
            self.assertTrue(parsed["pipeline_stall_risk"])
            self.assertTrue(parsed["late_shader_stutter_risk"])
            self.assertTrue(any("MALI_DESKTOP_TEX_RISK" in w for w in parsed["warnings"]))
            self.assertTrue(any("MALI_TEX_SIZE_RISK" in w for w in parsed["warnings"]))
            self.assertTrue(any("CASE_MISMATCH_ENOENT" in w for w in parsed["warnings"]))
            self.assertTrue(any("ENOENT_POLL_SPAM" in w for w in parsed["warnings"]))

    def test_pm_glstats_mali_strict_masking(self):
        import os
        import subprocess

        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            so_path = t / "pm-glstats.so"
            mock_gl = t / "libmockext.so"
            driver = t / "extdriver"
            out_dir = t / "out"
            out_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest" / "pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            (t / "mockext.c").write_text(
                "#include <stddef.h>\n"
                "static const char *EXTS[] = {\n"
                "  \"GL_OES_rgb8_rgba8\", \"GL_EXT_texture_compression_s3tc\",\n"
                "  \"GL_EXT_texture_compression_bptc\", \"GL_KHR_texture_compression_astc_ldr\",\n"
                "  \"GL_EXT_texture_compression_rgtc\"\n"
                "};\n"
                "static const int CFMTS[] = { 0x9274, 0x83F0, 0x8DBB, 0x93B0, 0x8E8C };\n"
                "const unsigned char *glGetString(unsigned int name) {\n"
                "  if (name == 0x1F03) return (const unsigned char *)\"GL_OES_rgb8_rgba8 GL_EXT_texture_compression_s3tc GL_EXT_texture_compression_bptc GL_KHR_texture_compression_astc_ldr GL_EXT_texture_compression_rgtc\";\n"
                "  return (const unsigned char *)\"OpenGL ES 3.1 Mesa 25.0.7\";\n"
                "}\n"
                "const unsigned char *glGetStringi(unsigned int name, unsigned int idx) {\n"
                "  if (name == 0x1F03 && idx < 5) return (const unsigned char *)EXTS[idx];\n"
                "  return NULL;\n"
                "}\n"
                "void glGetIntegerv(unsigned int pname, int *data) {\n"
                "  if (pname == 0x821D) *data = 5;\n"
                "  else if (pname == 0x0D33) *data = 16384;\n"
                "  else if (pname == 0x86A2) *data = 5;\n"
                "  else if (pname == 0x86A3) { for (int i = 0; i < 5; i++) data[i] = CFMTS[i]; }\n"
                "}\n"
                "void glViewport(int x, int y, int w, int h) { (void)x; (void)y; (void)w; (void)h; }\n"
                "void glDrawArrays(unsigned int m, int f, int c) { (void)m; (void)f; (void)c; }\n"
                "unsigned int eglBindAPI(unsigned int api) { (void)api; return 1; }\n"
                "unsigned int eglQuerySurface(void *d, void *s, int attr, int *val) {\n"
                "  (void)d; (void)s;\n"
                "  if (attr == 0x3057) *val = 640;\n"
                "  else if (attr == 0x3056) *val = 480;\n"
                "  return 1;\n"
                "}\n"
                "unsigned int eglSwapBuffers(void *d, void *s) { (void)d; (void)s; return 1; }\n"
            )
            (t / "extdriver.c").write_text(
                "#include <stdio.h>\n"
                "#include <stdlib.h>\n"
                "#include <string.h>\n"
                "extern const unsigned char *glGetString(unsigned int);\n"
                "extern const unsigned char *glGetStringi(unsigned int, unsigned int);\n"
                "extern void glGetIntegerv(unsigned int, int *);\n"
                "extern void glViewport(int, int, int, int);\n"
                "extern void glDrawArrays(unsigned int, int, int);\n"
                "extern unsigned int eglBindAPI(unsigned int);\n"
                "extern unsigned int eglSwapBuffers(void *, void *);\n"
                "int main(void) {\n"
                "  unsigned int ok_gl = eglBindAPI(0x30A2);\n"
                "  unsigned int ok_gles = eglBindAPI(0x30A0);\n"
                "  const char *exts = (const char *)glGetString(0x1F03);\n"
                "  int n = 0, max_tex = 0, n_cfmt = 0;\n"
                "  glGetIntegerv(0x821D, &n);\n"
                "  glGetIntegerv(0x0D33, &max_tex);\n"
                "  glGetIntegerv(0x86A2, &n_cfmt);\n"
                "  int *cf = (int *)calloc((size_t)(n_cfmt > 0 ? n_cfmt : 1), sizeof(int));\n"
                "  glGetIntegerv(0x86A3, cf);\n"
                "  printf(\"API_GL=%u API_GLES=%u\\nEXTS=%s\\nN=%d\\nMAX=%d\\nNCFMT=%d\\n\", ok_gl, ok_gles, exts, n, max_tex, n_cfmt);\n"
                "  for (int i = 0; i < n_cfmt; i++) printf(\"CF%d=0x%X\\n\", i, cf[i]);\n"
                "  free(cf);\n"
                "  for (int i = 0; i < n; i++) printf(\"I%d=%s\\n\", i, (const char *)glGetStringi(0x1F03, (unsigned int)i));\n"
                "  glViewport(0, 0, 1280, 720);\n"
                "  glDrawArrays(4, 0, 3);\n"
                "  eglSwapBuffers((void *)0x1, (void *)0x2);\n"
                "  return 0;\n"
                "}\n"
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(t / "mockext.c"), "-o", str(mock_gl)], check=True)
            subprocess.run(["gcc", str(t / "extdriver.c"), str(mock_gl), f"-Wl,-rpath,{t}", "-o", str(driver)], check=True)
            env = {
                **os.environ,
                "LD_PRELOAD": str(so_path),
                "PM_GLSTATS_DIR": str(out_dir),
                "PM_MALI_STRICT": "1",
                "PM_MALI_MAX_TEX_DIM": "8192",
            }
            out = subprocess.run([str(driver)], env=env, check=True, capture_output=True, text=True, timeout=10).stdout
            self.assertIn("API_GL=0 API_GLES=1\n", out)
            self.assertIn("N=2\n", out)
            self.assertIn("MAX=8192\n", out)
            self.assertIn("NCFMT=2\n", out)
            self.assertIn("CF0=0x9274\n", out)
            self.assertIn("CF1=0x93B0\n", out)
            self.assertIn("GL_KHR_texture_compression_astc_ldr", out)
            self.assertNotIn("s3tc", out.lower())
            self.assertNotIn("bptc", out.lower())
            self.assertNotIn("rgtc", out.lower())
            stats = json.loads(next(out_dir.glob("stats.*.json")).read_text())
            self.assertTrue(stats["mali_strict"])
            self.assertEqual(stats["mali_masked_exts"], 3)
            self.assertEqual(stats["mali_masked_comp_fmts"], 3)
            self.assertEqual(stats["desktop_gl_rejected"], 1)
            self.assertFalse(stats["desktop_gl_context"])
            self.assertEqual(stats["surface_w"], 640)
            self.assertEqual(stats["surface_h"], 480)
            self.assertEqual(stats["fbo0_vp"], [0, 0, 1280, 720])

    def test_v410_vulkan_mali_strict_renderpass_and_mapped_vram(self):
        import os
        import subprocess

        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            so_path = t / "pm-glstats.so"
            mock_vk = t / "libvulkan.so.1"
            driver = t / "vkdriver"
            out_dir = t / "out"
            out_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest" / "pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            (t / "mockvk.c").write_text(
                "#include <stdint.h>\n"
                "#include <string.h>\n"
                "typedef struct { uint32_t f[55]; } Feats;\n"
                "typedef struct { uint32_t sType; void *pNext; Feats features; } Feats2;\n"
                "typedef struct { uint32_t d1, d2, d3, dc, al, pad[6]; uint64_t gran; } Lims;\n"
                "typedef struct { uint32_t a,b,c,d,e; char name[256]; uint8_t uuid[16]; Lims limits; } Props;\n"
                "typedef struct { uint32_t sType; void *pNext; Props properties; } Props2;\n"
                "typedef struct { uint32_t lin, opt, buf; } FmtProps;\n"
                "typedef struct { uint32_t sType; const void *pNext; uint64_t size; uint32_t mti; } AllocInfo;\n"
                "typedef struct { uint32_t sType; const void *pNext; uint32_t fl, it, fmt, w, h, d; } ImgInfo;\n"
                "void vkGetPhysicalDeviceFeatures(void *pd, Feats *f) { (void)pd; memset(f, 0, sizeof(*f)); f->f[20]=1; f->f[21]=1; f->f[22]=1; }\n"
                "void vkGetPhysicalDeviceFeatures2(void *pd, Feats2 *f) { vkGetPhysicalDeviceFeatures(pd, &f->features); }\n"
                "void vkGetPhysicalDeviceProperties(void *pd, Props *p) { (void)pd; memset(p, 0, sizeof(*p)); p->limits.d2 = 16384; p->limits.dc = 16384; }\n"
                "void vkGetPhysicalDeviceProperties2(void *pd, Props2 *p) { vkGetPhysicalDeviceProperties(pd, &p->properties); }\n"
                "void vkGetPhysicalDeviceFormatProperties(void *pd, uint32_t fmt, FmtProps *fp) { (void)pd; (void)fmt; fp->lin=1; fp->opt=7; fp->buf=1; }\n"
                "int32_t vkCreateImage(void *d, const ImgInfo *ci, const void *a, uint64_t *im) { (void)d; (void)ci; (void)a; *im=99; return 0; }\n"
                "static uint64_t g_mem_id = 100;\n"
                "int32_t vkAllocateMemory(void *d, const AllocInfo *ai, const void *a, uint64_t *m) { (void)d; (void)ai; (void)a; *m=++g_mem_id; return 0; }\n"
                "void vkFreeMemory(void *d, uint64_t m, const void *a) { (void)d; (void)m; (void)a; }\n"
                "int32_t vkMapMemory(void *d, uint64_t m, uint64_t o, uint64_t s, uint32_t f, void **p) { (void)d;(void)m;(void)o;(void)s;(void)f; *p=(void*)0x1000; return 0; }\n"
                "void vkUnmapMemory(void *d, uint64_t m) { (void)d; (void)m; }\n"
                "void vkCmdBeginRenderPass(void *cb, const void *r, uint32_t c) { (void)cb;(void)r;(void)c; }\n"
                "void vkCmdBeginRendering(void *cb, const void *r) { (void)cb;(void)r; }\n"
                "void vkCmdDraw(void *cb, uint32_t a, uint32_t b, uint32_t c, uint32_t d) { (void)cb;(void)a;(void)b;(void)c;(void)d; }\n"
                "int32_t vkQueuePresentKHR(void *q, const void *pi) { (void)q;(void)pi; return 0; }\n"
            )
            (t / "vkdriver.c").write_text(
                "#include <stdio.h>\n"
                "#include <stdint.h>\n"
                "#include <unistd.h>\n"
                "typedef struct { uint32_t f[55]; } Feats;\n"
                "typedef struct { uint32_t sType; void *pNext; Feats features; } Feats2;\n"
                "typedef struct { uint32_t d1, d2, d3, dc, al, pad[6]; uint64_t gran; } Lims;\n"
                "typedef struct { uint32_t a,b,c,d,e; char name[256]; uint8_t uuid[16]; Lims limits; } Props;\n"
                "typedef struct { uint32_t sType; void *pNext; Props properties; } Props2;\n"
                "typedef struct { uint32_t lin, opt, buf; } FmtProps;\n"
                "typedef struct { uint32_t sType; const void *pNext; uint64_t size; uint32_t mti; } AllocInfo;\n"
                "typedef struct { uint32_t sType; const void *pNext; uint32_t fl, it, fmt, w, h, d; } ImgInfo;\n"
                "extern void vkGetPhysicalDeviceFeatures(void*, Feats*);\n"
                "extern void vkGetPhysicalDeviceFeatures2(void*, Feats2*);\n"
                "extern void vkGetPhysicalDeviceProperties(void*, Props*);\n"
                "extern void vkGetPhysicalDeviceProperties2(void*, Props2*);\n"
                "extern void vkGetPhysicalDeviceFormatProperties(void*, uint32_t, FmtProps*);\n"
                "extern int32_t vkCreateImage(void*, const ImgInfo*, const void*, uint64_t*);\n"
                "extern int32_t vkAllocateMemory(void*, const AllocInfo*, const void*, uint64_t*);\n"
                "extern int32_t vkMapMemory(void*, uint64_t, uint64_t, uint64_t, uint32_t, void**);\n"
                "extern void vkCmdBeginRenderPass(void*, const void*, uint32_t);\n"
                "extern void vkCmdBeginRendering(void*, const void*);\n"
                "extern void vkCmdDraw(void*, uint32_t, uint32_t, uint32_t, uint32_t);\n"
                "extern int32_t vkQueuePresentKHR(void*, const void*);\n"
                "int main(void) {\n"
                "  Feats f; Feats2 f2 = {0}; Props p; Props2 p2 = {0}; FmtProps fp_bc, fp_astc;\n"
                "  vkGetPhysicalDeviceFeatures(NULL, &f);\n"
                "  vkGetPhysicalDeviceFeatures2(NULL, &f2);\n"
                "  vkGetPhysicalDeviceProperties(NULL, &p);\n"
                "  vkGetPhysicalDeviceProperties2(NULL, &p2);\n"
                "  vkGetPhysicalDeviceFormatProperties(NULL, 137, &fp_bc);\n"
                "  vkGetPhysicalDeviceFormatProperties(NULL, 157, &fp_astc);\n"
                "  printf(\"BC=%u BC2=%u ASTC=%u DIM2D=%u DIM2D2=%u FP_BC=%u FP_ASTC=%u\\n\",\n"
                "    f.f[22], f2.features.f[22], f.f[21], p.limits.d2, p2.properties.limits.d2, fp_bc.opt, fp_astc.opt);\n"
                "  ImgInfo ci = {0, NULL, 0, 1, 137, 9000, 512, 1}; uint64_t img = 0;\n"
                "  vkCreateImage(NULL, &ci, NULL, &img);\n"
                "  AllocInfo a_dev = {0, NULL, 10ULL*1048576ULL, 0}, a_map = {0, NULL, 4ULL*1048576ULL, 1};\n"
                "  uint64_t m_dev = 0, m_map = 0; void *ptr = NULL;\n"
                "  vkAllocateMemory(NULL, &a_dev, NULL, &m_dev);\n"
                "  vkAllocateMemory(NULL, &a_map, NULL, &m_map);\n"
                "  vkMapMemory(NULL, m_map, 0, 4ULL*1048576ULL, 0, &ptr);\n"
                "  for (int i = 0; i < 3; i++) {\n"
                "    vkCmdBeginRenderPass(NULL, NULL, 0);\n"
                "    vkCmdBeginRendering(NULL, NULL);\n"
                "    vkCmdDraw(NULL, 3, 1, 0, 0);\n"
                "    vkQueuePresentKHR(NULL, NULL);\n"
                "    usleep(5000);\n"
                "  }\n"
                "  return 0;\n"
                "}\n"
            )
            subprocess.run(["gcc", "-shared", "-fPIC", "-Wl,-soname,libvulkan.so.1", str(t / "mockvk.c"), "-o", str(mock_vk)], check=True)
            subprocess.run(["gcc", str(t / "vkdriver.c"), str(mock_vk), f"-Wl,-rpath,{t}", "-o", str(driver)], check=True)
            env = {
                **os.environ,
                "LD_PRELOAD": str(so_path),
                "PM_GLSTATS_DIR": str(out_dir),
                "PM_MALI_STRICT": "1",
                "PM_MALI_MAX_TEX_DIM": "8192",
            }
            out = subprocess.run([str(driver)], env=env, check=True, capture_output=True, text=True, timeout=10).stdout
            self.assertIn("BC=0 BC2=0 ASTC=1 DIM2D=8192 DIM2D2=8192 FP_BC=0 FP_ASTC=7\n", out)
            stats = json.loads(next(out_dir.glob("stats.*.json")).read_text())
            self.assertTrue(stats["vk_active"])
            self.assertEqual(stats["vk_frames"], 3)
            self.assertGreaterEqual(stats["mali_vk_bc_masked"], 3)
            self.assertEqual(stats["desktop_tex_s3tc"], 1)
            self.assertEqual(stats["max_tex_dim"], 9000)
            self.assertAlmostEqual(stats["fbo_switches_avg"], 2.0, places=1)
            self.assertAlmostEqual(stats["vk_vram_mb"], 10.0, places=1)
            self.assertAlmostEqual(stats["vk_vram_mapped_mb"], 4.0, places=1)
            self.assertAlmostEqual(stats["vk_vram_total_mb"], 14.0, places=1)
            self.assertAlmostEqual(stats["uma_vram_mb"], 10.0, places=1)

    def test_v411_vulkan_dual_src_image_format_pso_and_runtime_exfat(self):
        import os
        import subprocess

        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            so_path = t / "pm-glstats.so"
            mock_vk = t / "libvulkan.so.1"
            driver = t / "vkdriver411"
            out_dir = t / "out"
            ports_dir = t / "ports"
            (ports_dir / "mygame").mkdir(parents=True)
            out_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest" / "pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            (t / "mockvk411.c").write_text(
                "#include <stdint.h>\n"
                "#include <string.h>\n"
                "typedef struct { uint32_t f[55]; } Feats;\n"
                "typedef struct { uint32_t sType; void *pNext; Feats features; } Feats2;\n"
                "typedef struct { uint32_t sType; const void *pNext; uint32_t fmt, ty, til, usg, flg; } ImgFmtInfo2;\n"
                "void vkGetPhysicalDeviceFeatures(void *pd, Feats *f) { (void)pd; memset(f, 0, sizeof(*f)); f->f[7]=1; f->f[21]=1; f->f[22]=1; }\n"
                "void vkGetPhysicalDeviceFeatures2(void *pd, Feats2 *f) { vkGetPhysicalDeviceFeatures(pd, &f->features); }\n"
                "int32_t vkGetPhysicalDeviceImageFormatProperties(void *pd, uint32_t fmt, uint32_t ty, uint32_t til, uint32_t u, uint32_t fl, void *p) { (void)pd;(void)fmt;(void)ty;(void)til;(void)u;(void)fl;(void)p; return 0; }\n"
                "int32_t vkGetPhysicalDeviceImageFormatProperties2(void *pd, const ImgFmtInfo2 *i, void *p) { (void)pd;(void)i;(void)p; return 0; }\n"
                "int32_t vkCreateGraphicsPipelines(void *d, uint64_t c, uint32_t n, const void *ci, const void *a, uint64_t *p) { (void)d;(void)c;(void)n;(void)ci;(void)a;(void)p; return 0; }\n"
                "int32_t vkCreateComputePipelines(void *d, uint64_t c, uint32_t n, const void *ci, const void *a, uint64_t *p) { (void)d;(void)c;(void)n;(void)ci;(void)a;(void)p; return 0; }\n"
                "int32_t vkQueuePresentKHR(void *q, const void *pi) { (void)q;(void)pi; return 0; }\n"
            )
            (t / "vkdriver411.c").write_text(
                "#include <fcntl.h>\n"
                "#include <stdio.h>\n"
                "#include <stdint.h>\n"
                "#include <unistd.h>\n"
                "typedef struct { uint32_t f[55]; } Feats;\n"
                "typedef struct { uint32_t sType; void *pNext; Feats features; } Feats2;\n"
                "typedef struct { uint32_t sType; const void *pNext; uint32_t fmt, ty, til, usg, flg; } ImgFmtInfo2;\n"
                "extern void vkGetPhysicalDeviceFeatures(void*, Feats*);\n"
                "extern void vkGetPhysicalDeviceFeatures2(void*, Feats2*);\n"
                "extern int32_t vkGetPhysicalDeviceImageFormatProperties(void*, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, void*);\n"
                "extern int32_t vkGetPhysicalDeviceImageFormatProperties2(void*, const ImgFmtInfo2*, void*);\n"
                "extern int32_t vkCreateGraphicsPipelines(void*, uint64_t, uint32_t, const void*, const void*, uint64_t*);\n"
                "extern int32_t vkCreateComputePipelines(void*, uint64_t, uint32_t, const void*, const void*, uint64_t*);\n"
                "extern int32_t vkQueuePresentKHR(void*, const void*);\n"
                "int main(int argc, char **argv) {\n"
                "  (void)argc;\n"
                "  Feats f; Feats2 f2 = {0};\n"
                "  vkGetPhysicalDeviceFeatures(NULL, &f);\n"
                "  vkGetPhysicalDeviceFeatures2(NULL, &f2);\n"
                "  int32_t r_bc1 = vkGetPhysicalDeviceImageFormatProperties(NULL, 137, 1, 0, 1, 0, NULL);\n"
                "  int32_t r_astc1 = vkGetPhysicalDeviceImageFormatProperties(NULL, 157, 1, 0, 1, 0, NULL);\n"
                "  ImgFmtInfo2 i_bc = {0, NULL, 145, 1, 0, 1, 0}, i_astc = {0, NULL, 157, 1, 0, 1, 0};\n"
                "  int32_t r_bc2 = vkGetPhysicalDeviceImageFormatProperties2(NULL, &i_bc, NULL);\n"
                "  int32_t r_astc2 = vkGetPhysicalDeviceImageFormatProperties2(NULL, &i_astc, NULL);\n"
                "  printf(\"DUAL=%u DUAL2=%u BC=%u R_BC1=%d R_ASTC1=%d R_BC2=%d R_ASTC2=%d\\n\",\n"
                "         f.f[7], f2.features.f[7], f.f[22], r_bc1, r_astc1, r_bc2, r_astc2);\n"
                "  for (int k = 0; k < 122; k++) vkQueuePresentKHR(NULL, NULL);\n"
                "  uint64_t psos[4] = {0};\n"
                "  vkCreateGraphicsPipelines(NULL, 0, 4, NULL, NULL, psos);\n"
                "  vkCreateComputePipelines(NULL, 0, 2, NULL, NULL, psos);\n"
                "  char symp[512], badp[512];\n"
                "  snprintf(symp, sizeof(symp), \"%s/mygame/link_bad\", argv[1]);\n"
                "  snprintf(badp, sizeof(badp), \"%s/mygame/save_12:30.dat\", argv[1]);\n"
                "  if (symlink(\"target\", symp) == 0) unlink(symp);\n"
                "  int fd = open(badp, O_CREAT | O_WRONLY, 0644); if (fd >= 0) { close(fd); unlink(badp); }\n"
                "  return 0;\n"
                "}\n"
            )
            subprocess.run(["gcc", "-shared", "-fPIC", "-Wl,-soname,libvulkan.so.1", str(t / "mockvk411.c"), "-o", str(mock_vk)], check=True)
            subprocess.run(["gcc", str(t / "vkdriver411.c"), str(mock_vk), f"-Wl,-rpath,{t}", "-o", str(driver)], check=True)
            env = {
                **os.environ,
                "LD_PRELOAD": str(so_path),
                "PM_GLSTATS_DIR": str(out_dir),
                "PM_GLSTATS_PORTS_DIR": str(ports_dir),
                "PM_MALI_STRICT": "1",
            }
            out = subprocess.run([str(driver), str(ports_dir)], env=env, check=True, capture_output=True, text=True, timeout=10).stdout
            self.assertIn("DUAL=0 DUAL2=0 BC=0 R_BC1=-11 R_ASTC1=0 R_BC2=-11 R_ASTC2=0\n", out)
            raw_json = next(out_dir.glob("stats.*.json")).read_text()
            stats = json.loads(raw_json)
            self.assertEqual(stats["vk_pipelines_total"], 6)
            self.assertEqual(stats["vk_late_pipelines"], 6)
            self.assertEqual(stats["exfat_symlinks"], 1)
            self.assertEqual(stats["exfat_bad_names"], 1)
            self.assertIn("mygame/", stats.get("exfat_sample", ""))

            parsed = analyze_media.parse_glstats(raw_json, mali_core="Mali-G52")
            self.assertTrue(parsed["late_shader_stutter_risk"])
            self.assertTrue(parsed["exfat_compat_risk"])
            self.assertTrue(any("Vulkan PSOs" in w for w in parsed["warnings"]))
            self.assertTrue(any("EXFAT_COMPAT_RISK" in w for w in parsed["warnings"]))
            hints = analyze_media.build_remediation_hints(gl_stats=parsed)
            codes = {h["code"] for h in hints}
            self.assertIn("EXFAT_COMPAT_RISK", codes)
            self.assertIn("LATE_SHADER_STUTTER_RISK", codes)
            self.assertIn("EXFAT_COMPAT_RISK", analyze_media._extract_report_risks({"gl_stats": parsed}))

    def test_v413_flight_recorder_sigusr1_passes_and_crash_dumper(self):
        import os
        import subprocess

        if not shutil.which("gcc"):
            self.skipTest("gcc not installed")
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            so_path = t / "pm-glstats.so"
            mock_gl = t / "libmockpass.so"
            driver = t / "passdriver"
            crasher = t / "crasher"
            out_dir = t / "out"
            crash_dir = t / "crash_out"
            out_dir.mkdir()
            crash_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest" / "pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            (t / "mockpass.c").write_text(
                "unsigned int eglSwapBuffers(void *d, void *s) { (void)d; (void)s; return 1; }\n"
                "void glViewport(int x, int y, int w, int h) { (void)x;(void)y;(void)w;(void)h; }\n"
                "void glBindFramebuffer(unsigned int t, unsigned int fb) { (void)t;(void)fb; }\n"
                "void glClear(unsigned int m) { (void)m; }\n"
                "void glUseProgram(unsigned int p) { (void)p; }\n"
                "void glDrawArrays(unsigned int m, int f, int c) { (void)m;(void)f;(void)c; }\n"
                "void glReadPixels(int x, int y, int w, int h, unsigned int f, unsigned int ty, void *p) { (void)x;(void)y;(void)w;(void)h;(void)f;(void)ty;(void)p; }\n"
            )
            (t / "passdriver.c").write_text(
                "#include <dlfcn.h>\n"
                "#include <signal.h>\n"
                "#include <stddef.h>\n"
                "extern unsigned int eglSwapBuffers(void*, void*);\n"
                "extern void glViewport(int, int, int, int);\n"
                "extern void glBindFramebuffer(unsigned int, unsigned int);\n"
                "extern void glClear(unsigned int);\n"
                "extern void glUseProgram(unsigned int);\n"
                "extern void glDrawArrays(unsigned int, int, int);\n"
                "extern void glReadPixels(int, int, int, int, unsigned int, unsigned int, void*);\n"
                "int main(void) {\n"
                "  (void)dlopen(\"libmissing_v413_probe.so\", RTLD_NOW);\n"
                "  glViewport(0, 0, 1280, 720);\n"
                "  glDrawArrays(4, 0, 3);\n"
                "  eglSwapBuffers(NULL, NULL);\n"
                "  raise(SIGUSR1);\n"
                "  eglSwapBuffers(NULL, NULL); /* arms capture for next frame */\n"
                "  glBindFramebuffer(0x8D40, 4);\n"
                "  glClear(0x4000);\n"
                "  glUseProgram(7);\n"
                "  glDrawArrays(4, 0, 6);\n"
                "  glDrawArrays(4, 0, 6);\n"
                "  glReadPixels(0, 0, 4, 4, 0x1908, 0x1401, NULL);\n"
                "  glBindFramebuffer(0x8D40, 0);\n"
                "  glUseProgram(9);\n"
                "  glDrawArrays(4, 0, 3);\n"
                "  eglSwapBuffers(NULL, NULL); /* dumps stats.<pid>.passes.json */\n"
                "  return 0;\n"
                "}\n"
            )
            (t / "crasher.c").write_text(
                "#include <signal.h>\n"
                "__attribute__((noinline)) static void boom_fn(void) {\n"
                "  volatile int *p = (volatile int *)0;\n"
                "  *p = 42;\n"
                "}\n"
                "int main(void) { boom_fn(); return 0; }\n"
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(t / "mockpass.c"), "-o", str(mock_gl)], check=True)
            subprocess.run(["gcc", str(t / "passdriver.c"), str(mock_gl), f"-Wl,-rpath,{t}", "-ldl", "-o", str(driver)], check=True)
            subprocess.run(["gcc", "-O0", str(t / "crasher.c"), "-o", str(crasher)], check=True)

            env = {**os.environ, "LD_PRELOAD": str(so_path), "PM_GLSTATS_DIR": str(out_dir)}
            subprocess.run([str(driver)], env=env, check=True, timeout=10)

            stats_file = next(
                p for p in out_dir.glob("stats.*.json")
                if not p.name.endswith((".passes.json", ".crash.json"))
            )
            stats_raw = stats_file.read_text()
            stats = json.loads(stats_raw)
            fr = stats.get("flight_recorder") or []
            kinds = {e["kind"] for e in fr}
            self.assertIn("PIPE_STALL", kinds)
            self.assertIn("DLOPEN_NULL", kinds)
            stall_ev = next(e for e in fr if e["kind"] == "PIPE_STALL")
            self.assertIn("passdriver+0x", stall_ev["caller"])
            parsed = analyze_media.parse_glstats(stats_raw, mali_core="Mali-G52")
            self.assertTrue(len(parsed.get("flight_recorder") or []) >= 2)

            passes_files = list(out_dir.glob("stats.*.passes.json"))
            self.assertEqual(len(passes_files), 1)
            pdata = json.loads(passes_files[0].read_text())
            self.assertEqual(pdata["pass_count"], 2)
            self.assertEqual(pdata["passes"][0]["target"], "0x4")
            self.assertEqual(pdata["passes"][0]["draws"], 2)
            self.assertEqual(pdata["passes"][0]["clears"], 1)
            self.assertEqual(pdata["passes"][0]["stalls"], 1)
            self.assertEqual(pdata["passes"][0]["program"], 7)
            self.assertIn("passdriver+0x", pdata["passes"][0]["caller"])

            # Verify signal-safe crash dumper + offline RVA resolver
            cenv = {**os.environ, "LD_PRELOAD": str(so_path), "PM_GLSTATS_DIR": str(crash_dir)}
            cproc = subprocess.run([str(crasher)], env=cenv, timeout=10)
            self.assertNotEqual(cproc.returncode, 0)
            crep = analyze_media.parse_crash_dir(str(crash_dir))
            self.assertIsNotNone(crep)
            self.assertEqual(crep["signal_name"], "SIGSEGV")
            self.assertIn("crasher+0x", crep["pc_rva"])

    def test_v413_decompile_target_verneed_bom_and_vpad_sdl_mapping(self):
        import subprocess
        from decompile_target import decompile_target

        # 1) Pure-Python ELF64 VERNEED symbol attribution + GLIBCXX + UTF-8 BOM audit
        def _make_elf64_verneed(glibc_ver: bytes, sym_name: bytes, glibcxx_ver: bytes) -> bytes:
            strs = [b"", b"libc.so.6", glibc_ver, sym_name, b"libstdc++.so.6", glibcxx_ver]
            offsets = {}
            dynstr = bytearray()
            for s in strs:
                offsets[s] = len(dynstr)
                dynstr.extend(s + b"\x00")
            while len(dynstr) % 8:
                dynstr.append(0)
            dynsym = struct.pack("<IBBHQQ", 0, 0, 0, 0, 0, 0) + struct.pack("<IBBHQQ", offsets[sym_name], 0x12, 0, 0, 0, 0)
            versym = struct.pack("<HH", 0, 2) + b"\x00\x00\x00\x00"
            vn1 = struct.pack("<HHIII", 1, 1, offsets[b"libc.so.6"], 16, 32)
            vna1 = struct.pack("<IHHII", 0, 0, 2, offsets[glibc_ver], 0)
            vn2 = struct.pack("<HHIII", 1, 1, offsets[b"libstdc++.so.6"], 16, 0)
            vna2 = struct.pack("<IHHII", 0, 0, 3, offsets[glibcxx_ver], 0)
            verneed = vn1 + vna1 + vn2 + vna2
            ehdr_sz = 64
            off_dynstr = ehdr_sz
            off_dynsym = off_dynstr + len(dynstr)
            off_versym = off_dynsym + len(dynsym)
            off_verneed = off_versym + len(versym)
            off_shdr = off_verneed + len(verneed)

            def sh64(st: int, off: int, sz: int, link: int = 0, info: int = 0, entsz: int = 0) -> bytes:
                return struct.pack("<IIQQQQIIQQ", 0, st, 0, 0, off, sz, link, info, 8, entsz)

            shdrs = (
                sh64(0, 0, 0)
                + sh64(3, off_dynstr, len(dynstr))
                + sh64(11, off_dynsym, len(dynsym), link=1, entsz=24)
                + sh64(0x6FFFFFFF, off_versym, 4, link=2, entsz=2)
                + sh64(0x6FFFFFFE, off_verneed, len(verneed), link=1, info=2)
            )
            e_ident = b"\x7fELF" + bytes([2, 1, 1]) + b"\x00" * 9
            ehdr = e_ident + struct.pack("<HHIQQQIHHHHHH", 3, 183, 1, 0, 0, off_shdr, 0, ehdr_sz, 0, 0, 64, 5, 0)
            return ehdr + bytes(dynstr) + dynsym + versym + verneed + shdrs

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "mygame"
            (pdir / "libs").mkdir(parents=True)
            (pdir / "licenses").mkdir(parents=True)
            (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n")
            (pdir / "port.json").write_text(json.dumps({
                "version": 3, "items": ["My Game.sh", "mygame"],
                "attr": {"title": "My Game", "arch": ["aarch64"]},
            }))
            (pdir / "gamebin").write_bytes(_make_elf64_verneed(b"GLIBC_2.38", b"__isoc23_strtol", b"GLIBCXX_3.4.32"))
            (root / "My Game.sh").write_bytes(b"\xef\xbb\xbf#!/bin/bash\nsource /opt/inttools/control.txt\nget_controls\nexport SDL_GAMECONTROLLERCONFIG=\"$sdl_controllerconfig\"\npm_finish\n")
            (pdir / "ctrl.gptk").write_bytes(b"\xef\xbb\xbfa = z\n")
            res = lint_port.lint_port_dir(str(root), max_glibc="2.31")
            self.assertFalse(res["ok"])
            self.assertIn("UTF-8 BOM before shebang", "\n".join(res["errors"]))
            warns = "\n".join(res["warnings"])
            self.assertIn("__isoc23_strtol", warns)
            self.assertIn("GLIBCXX_3.4.32", warns)
            self.assertIn("UTF-8 BOM detected", warns)

            # Bundling libstdc++.so.6 clears the GLIBCXX warning
            (pdir / "libs" / "libstdc++.so.6").write_bytes(b"stub")
            res2 = lint_port.lint_port_dir(str(root), max_glibc="2.31")
            self.assertNotIn("GLIBCXX_3.4.32", "\n".join(res2["warnings"]))

            # 2) pm_decompile_target on a compiled native ELF + invalid target guard
            if shutil.which("gcc"):
                (root / "calc.c").write_text("int my_hot_calc(int a, int b) { return a * 3 + b; }\nint main(void) { return my_hot_calc(2, 5); }\n")
                bin_p = pdir / "calc"
                subprocess.run(["gcc", "-O1", str(root / "calc.c"), "-o", str(bin_p)], check=True)
                nm = subprocess.run(["nm", str(bin_p)], capture_output=True, text=True)
                addr_hex = None
                for ln in nm.stdout.splitlines():
                    parts = ln.split()
                    if len(parts) >= 3 and parts[2] == "my_hot_calc":
                        addr_hex = "0x" + parts[0].lstrip("0")
                        break
                if addr_hex:
                    dec = decompile_target(str(root), f"calc+{addr_hex} (my_hot_calc)", max_lines=60)
                    self.assertTrue(dec["ok"], f"Decompile failed: {dec}")
                    self.assertTrue(len(dec.get("code", "")) > 10)
            bad_dec = decompile_target(str(root), "bad_target_format")
            self.assertFalse(bad_dec["ok"])

            # 3) pm-vpad --print-sdl-guid and --print-sdl-mapping (0-stick H700 & 2-stick R36S)
            if shutil.which("gcc"):
                vpad_bin = root / "pm-vpad"
                subprocess.run(
                    ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", str(REPO_ROOT / "guest" / "pm-vpad.c"), "-o", str(vpad_bin)],
                    check=True,
                )
                out_h700 = subprocess.check_output(
                    [str(vpad_bin), "--print-sdl-mapping"],
                    env={"VPAD_PERSONA": "h700"}, text=True,
                ).strip().splitlines()
                self.assertEqual(len(out_h700), 2)
                self.assertTrue(out_h700[0].startswith("19000000010000000100000000010000,deeplay-keys,"))
                self.assertNotIn("leftx:", out_h700[0])
                self.assertNotIn("rightx:", out_h700[0])
                guid_r36s = subprocess.check_output(
                    [str(vpad_bin), "--print-sdl-guid"],
                    env={"VPAD_PERSONA": "r36s"}, text=True,
                ).strip()
                self.assertEqual(guid_r36s, "190000004b4800000011000000010000")



if __name__ == '__main__':
    unittest.main()
