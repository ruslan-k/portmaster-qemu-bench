#!/usr/bin/env python3
"""Unit & native C integration tests for v4.18.0 features:
- Expanded libpm_compat.so modes (PM_SHIM_FAST_EXIT_MS, PM_SHIM_SWAP_INTERVAL, PM_SHIM_CLAMP_STATFS32)
- Streaming Godot .pck (GDPC) & GameMaker IFF (data.win / game.droid) inspectors in linter & decompile_target
- Multi-arch ldconfig libpm_glstats.so registration, warm-poold stale-cal warning, CI port-shims builds
- Golden regression corpus #5 (vulkan_venus_strict) & #6 (armhf_weston_or_gles)
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, decompile_target, lint_port, mcp

sys.path.insert(0, str(REPO_ROOT / "mcp"))
from linter import asset_inspect  # noqa: E402


def _make_synthetic_godot_pck(path: Path, maj: int = 4, minor: int = 3, patch: int = 0) -> None:
    """Build a minimal valid Godot 4 GDPC v2 .pck containing a GST2 BC7 texture + desktop-only .import."""
    # GST2 header (44 bytes): magic(4) ver(4) w(4) h(4) flags(4) limit(4) res(12) data_fmt=0(4) img_fmt=22(BPTC_RGBA)(4)
    gst2_blob = struct.pack("<4sIIIIIIIII", b"GST2", 1, 512, 512, 0, 0, 0, 0, 0, 0) + struct.pack("<I", 22)
    imp_blob = (
        b"[params]\n"
        b"vram_compression/import_s3tc_bptc=true\n"
        b"vram_compression/import_etc2_astc=false\n"
    )
    entries = [
        (b"res://.godot/imported/hero.png-abc.ctex", gst2_blob),
        (b"res://sprites/hero.png.import", imp_blob),
        (b"res://scripts/player.gd", b"extends Node2D\n"),
    ]
    # Header: 20B base + 12B (flags, file_base) + 64B reserved + 4B file_count = 100B
    dir_buf = bytearray()
    payload_buf = bytearray()
    # First compute directory size so we know exact file_base
    dir_sz = 0
    for ep, _ in entries:
        dir_sz += 4 + len(ep) + 36  # plen + path + off(8)+sz(8)+md5(16)+flags(4)
    file_base = 100 + dir_sz
    cur_off = 0
    for ep, blob in entries:
        dir_buf += struct.pack("<I", len(ep)) + ep
        dir_buf += struct.pack("<QQ16sI", cur_off, len(blob), b"\x00" * 16, 0)
        payload_buf += blob
        cur_off += len(blob)

    hdr = struct.pack("<4sIIII", b"GDPC", 2, maj, minor, patch)
    hdr += struct.pack("<IQ", 0, file_base)
    hdr += b"\x00" * 64
    hdr += struct.pack("<I", len(entries))
    path.write_bytes(hdr + bytes(dir_buf) + bytes(payload_buf))


def _make_synthetic_gamemaker_iff(path: Path, tex_w: int = 16384, tex_h: int = 4096, fake_wav_mb: int = 110) -> None:
    """Build a minimal valid GameMaker IFF FORM archive (GEN8, CODE, TXTR, AUDO) for streaming seek() audit."""
    chunks_out = bytearray()

    def add_chunk(cid: bytes, body: bytes) -> None:
        chunks_out.extend(struct.pack("<4sI", cid, len(body)))
        chunks_out.extend(body)

    # GEN8: 72 bytes (bytecode_ver=17, default window 640x360 at offset +60..+68)
    gen8 = bytearray(72)
    gen8[1] = 17
    struct.pack_into("<II", gen8, 60, 640, 360)
    add_chunk(b"GEN8", bytes(gen8))

    # CODE: 3 GML scripts -> VM build
    add_chunk(b"CODE", struct.pack("<I", 3) + b"\x00" * 12)

    # TXTR: 2 pages — page 0 is PNG 16384x4096, page 1 is GM QOI ("2zoq") 2048x2048
    # Absolute file offset where TXTR body starts: 8 (FORM) + len(chunks_out) + 8 (TXTR hdr)
    txtr_body_abs = 8 + len(chunks_out) + 8
    # Layout inside TXTR body:
    # +0: count=2 (4B), ptr0 (4B), ptr1 (4B) => 12B
    # +12: entry0 = [scaled=1, gen_mips=0, blob_ptr0] (12B)
    # +24: entry1 = [scaled=1, gen_mips=0, blob_ptr1] (12B)
    # +36: png_hdr (24B)
    # +60: qoi_hdr (12B)
    png_hdr = b"\x89PNG\r\n\x1a\n" + struct.pack(">I4sII", 13, b"IHDR", tex_w, tex_h)
    qoi_hdr = struct.pack("<4sHH4s", b"2zoq", 2048, 2048, b"\x00\x00\x00\x00")
    txtr = bytearray()
    txtr += struct.pack("<III", 2, txtr_body_abs + 12, txtr_body_abs + 24)
    txtr += struct.pack("<III", 1, 0, txtr_body_abs + 36)
    txtr += struct.pack("<III", 1, 0, txtr_body_abs + 60)
    txtr += png_hdr + qoi_hdr
    add_chunk(b"TXTR", bytes(txtr))

    # AUDO: 1 RIFF WAV entry declaring fake_wav_mb size in its header (without allocating 110 MB on disk)
    audo_body_abs = 8 + len(chunks_out) + 8
    audo = bytearray()
    audo += struct.pack("<II", 1, audo_body_abs + 8)
    audo += struct.pack("<I4s", fake_wav_mb * 1024 * 1024, b"RIFF")
    add_chunk(b"AUDO", bytes(audo))

    path.write_bytes(struct.pack("<4sI", b"FORM", len(chunks_out)) + bytes(chunks_out))


class TestV418Features(unittest.TestCase):
    def test_v418_compat_shim_fast_exit_swap_interval_and_statfs32(self):
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            shim_so = td_p / "libpm_compat.so"
            egl_so = td_p / "libEGL.so.1"
            app_bin = td_p / "shim_v418_test"
            exit_bin = td_p / "shim_exit_test"

            subprocess.run(
                [str(REPO_ROOT / "host/build-compat-shim.sh"), "native", str(shim_so)],
                check=True,
                capture_output=True,
            )
            self.assertTrue(shim_so.is_file())
            re_out = subprocess.run(["readelf", "-sW", str(shim_so)], capture_output=True, text=True, check=True)
            self.assertNotIn("_Unwind", re_out.stdout)

            egl_stub = td_p / "egl_stub.c"
            egl_stub.write_text(
                "#include <stdint.h>\n"
                "int g_last_interval = -1;\n"
                "unsigned int eglSwapInterval(void *dpy, int32_t interval) {\n"
                "  (void)dpy; g_last_interval = (int)interval; return 1u;\n"
                "}\n"
                "int pm_get_interval(void) { return g_last_interval; }\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(egl_stub), "-o", str(egl_so)], check=True)

            app_c = td_p / "shim_v418_test.c"
            app_c.write_text(
                "#define _GNU_SOURCE\n"
                "#include <dlfcn.h>\n"
                "#include <stdint.h>\n"
                "#include <stdio.h>\n"
                "#include <sys/statfs.h>\n"
                "#include <sys/statvfs.h>\n"
                "extern unsigned int eglSwapInterval(void *, int32_t);\n"
                "extern int pm_get_interval(void);\n"
                "int main(void) {\n"
                "  eglSwapInterval(NULL, 2);\n"
                "  int iv1 = pm_get_interval();\n"
                "  unsigned int (*fn)(void *, int32_t) = dlsym(RTLD_DEFAULT, \"eglSwapInterval\");\n"
                "  if (fn) fn(NULL, 0);\n"
                "  int iv2 = pm_get_interval();\n"
                "  struct statfs sf; struct statvfs sv;\n"
                "  statfs(\"/\", &sf); statvfs(\"/\", &sv);\n"
                "  uint64_t b1 = (uint64_t)sf.f_bavail * (uint64_t)(sf.f_bsize > 0 ? sf.f_bsize : 4096);\n"
                "  uint64_t b2 = (uint64_t)sv.f_bavail * (uint64_t)(sv.f_frsize > 0 ? sv.f_frsize : sv.f_bsize);\n"
                "  int inv = (sf.f_bavail <= sf.f_bfree && sf.f_bfree <= sf.f_blocks && sv.f_bavail <= sv.f_bfree && sv.f_bfree <= sv.f_blocks);\n"
                "  printf(\"{\\\"iv1\\\":%d,\\\"iv2\\\":%d,\\\"b1\\\":%llu,\\\"b2\\\":%llu,\\\"inv\\\":%d}\\n\",\n"
                "         iv1, iv2, (unsigned long long)b1, (unsigned long long)b2, inv);\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", str(app_c), str(egl_so), f"-Wl,-rpath,{td}", "-o", str(app_bin), "-ldl"], check=True)

            env1 = {
                **os.environ,
                "LD_PRELOAD": str(shim_so),
                "PM_SHIM_SWAP_INTERVAL": "1",
                "PM_SHIM_CLAMP_STATFS32": "1",
            }
            out = json.loads(subprocess.run([str(app_bin)], env=env1, capture_output=True, text=True, check=True).stdout)
            self.assertEqual(out["iv1"], 1)
            self.assertEqual(out["iv2"], 1)
            self.assertLessEqual(out["b1"], 2147483647)
            self.assertLessEqual(out["b2"], 2147483647)
            self.assertEqual(out["inv"], 1)

            # Test PM_SHIM_FAST_EXIT_MS watchdog breaking an atexit() deadlock cleanly with exact exit code 42
            exit_c = td_p / "shim_exit_test.c"
            exit_c.write_text(
                "#include <stdlib.h>\n"
                "#include <unistd.h>\n"
                "static void hang_atexit(void) { sleep(10); }\n"
                "int main(void) { atexit(hang_atexit); exit(42); }\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", str(exit_c), "-o", str(exit_bin)], check=True)
            env2 = {**os.environ, "LD_PRELOAD": str(shim_so), "PM_SHIM_FAST_EXIT_MS": "120"}
            t0 = time.monotonic()
            proc = subprocess.run([str(exit_bin)], env=env2, timeout=5, check=False)
            dt = time.monotonic() - t0
            self.assertEqual(proc.returncode, 42)
            self.assertLess(dt, 1.5)

    def test_v418_godot_pck_and_gamemaker_iff_inspectors(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "myport"
            (pdir / "licenses").mkdir(parents=True)
            (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n", encoding="utf-8")
            (root / "My Port.sh").write_text(
                "#!/bin/bash\n"
                "source $controlfolder/control.txt\n"
                "get_controls\n"
                "export SDL_GAMECONTROLLERCONFIG=\"$sdl_controllerconfig\"\n"
                "mount $controlfolder/libs/frt_3.5.2.squashfs /tmp/frt\n"
                "pm_finish\n",
                encoding="utf-8",
            )
            (pdir / "port.json").write_text(
                json.dumps({
                    "version": 3,
                    "items": ["My Port.sh", "myport"],
                    "attr": {"title": "My Port", "runtime": "frt_3.5.2.squashfs", "arch": ["aarch64"]},
                }),
                encoding="utf-8",
            )

            pck_path = pdir / "game.pck"
            _make_synthetic_godot_pck(pck_path, maj=4, minor=3, patch=0)
            pck_res = asset_inspect.inspect_godot_pck(pck_path)
            self.assertTrue(pck_res["ok"])
            self.assertEqual(pck_res["engine_version"], "4.3.0")
            self.assertTrue(pck_res["godot_desktop_tex_risk"])
            self.assertGreaterEqual(pck_res["desktop_compressed_textures"], 2)

            # Routed through pm_decompile_target
            dec_pck = decompile_target.decompile_target(str(root), "game.pck")
            self.assertTrue(dec_pck["ok"])
            self.assertEqual(dec_pck["backend"], "godot-pck")
            self.assertEqual(dec_pck["engine_version"], "4.3.0")

            gm_path = pdir / "data.win"
            _make_synthetic_gamemaker_iff(gm_path, tex_w=16384, tex_h=4096, fake_wav_mb=110)
            gm_res = asset_inspect.inspect_gamemaker_iff(gm_path, max_tex_limit=8192, wav_oom_warn_mb=80.0)
            self.assertTrue(gm_res["ok"])
            self.assertEqual(gm_res["build_type"], "VM")
            self.assertEqual(gm_res["default_resolution"], "640x360")
            self.assertEqual(gm_res["txtr"]["max_tex_dim"], 16384)
            self.assertTrue(gm_res["txtr"]["mali_tex_size_risk"])
            self.assertGreaterEqual(gm_res["audo"]["wav_total_mb"], 100.0)
            self.assertTrue(gm_res["audo"]["uma_oom_risk"])

            dec_gm = decompile_target.decompile_target(str(root), "data.win")
            self.assertTrue(dec_gm["ok"])
            self.assertEqual(dec_gm["backend"], "gamemaker-iff")
            self.assertEqual(dec_gm["txtr"]["max_tex_dim"], 16384)

            # Full lint_port_dir flags all 4 new engine-asset warnings automatically
            lres = lint_port.lint_port_dir(str(root), profile="h700-muos")
            w_joined = "\n".join(lres["warnings"])
            for code in (
                "GODOT_RUNTIME_MISMATCH",
                "GODOT_DESKTOP_TEX_RISK",
                "GAMEMAKER_TEX_SIZE_RISK",
                "GAMEMAKER_AUDO_OOM_RISK",
            ):
                self.assertIn(code, w_joined)

    def test_v418_ldconfig_multiarch_ci_warmpoold_and_corpus_scripts(self):
        self.assertEqual(len(mcp.TOOLS), 16)
        mcp_src = (REPO_ROOT / "mcp/portmaster_bench_mcp.py").read_text(encoding="utf-8")
        self.assertRegex(mcp.MCP_SERVER_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(x) for x in mcp.MCP_SERVER_VERSION.split(".")), (4, 18, 0))

        gr = (REPO_ROOT / "host/lib/guest_runtime.sh").read_text(encoding="utf-8")
        for tok in ("-Wl,-soname,libpm_glstats.so", "zz-pm-glstats.conf", "ldconfig", 'PM_GLSTATS_LD_SPEC="libpm_glstats.so"'):
            self.assertIn(tok, gr)

        glc = (REPO_ROOT / "guest/pm-glstats.c").read_text(encoding="utf-8")
        self.assertIn('strstr(lp, "pm_glstats")', glc)

        wp = (REPO_ROOT / "host/warm-poold.sh").read_text(encoding="utf-8")
        self.assertIn("No calibration overlay for current QEMU/host", wp)

        ci = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        for tok in ("port-shims/pm-compat-shim.c", "libpm_compat-arm64.so", "libpm_compat-armhf.so", "-D_TIME_BITS=64"):
            self.assertIn(tok, ci)

        rc = (REPO_ROOT / "host/run-golden-corpus.sh").read_text(encoding="utf-8")
        for tok in ("vulkan_venus_strict", "armhf_weston_or_gles", "VK_BC_MASKED=1", "STATFS32_OK=1"):
            self.assertIn(tok, rc)
        bc = (REPO_ROOT / "host/build-golden-corpus.sh").read_text(encoding="utf-8")
        for tok in ("corpus-vulkan.tar.gz", "corpus-armhf.tar.gz", "westonwrap32.sh"):
            self.assertIn(tok, bc)


if __name__ == "__main__":
    unittest.main()
