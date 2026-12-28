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

class TestProfilesConsistency(unittest.TestCase):
    def test_all_profiles_have_required_fields_and_unique_ssh_ports(self):
        env_files = sorted(
            list((REPO_ROOT / "profiles").glob("*/profile.env"))
            + list((REPO_ROOT / "profiles" / "templates").glob("*.env"))
        )
        self.assertGreaterEqual(len(env_files), 6)
        ports = {}
        for f in env_files:
            txt = f.read_text()
            for key in ("PROFILE_ID", "MAX_GLIBC_VER", "QEMU_CPU", "QEMU_SMP", "QEMU_RAM_MB", "SHADER_VALIDATOR", "EXIT_HOTKEY", "SSH_PORT_BASE"):
                self.assertRegex(txt, re.compile(rf"^{key}=", re.MULTILINE), f"{f.name} missing {key}")
            m = re.search(r'^SSH_PORT_BASE="(\d+)"', txt, re.MULTILINE)
            self.assertIsNotNone(m, f"{f.name} invalid SSH_PORT_BASE")
            port = int(m.group(1))
            self.assertNotIn(port, ports, f"Duplicate SSH_PORT_BASE {port} in {f} and {ports.get(port)}")
            ports[port] = f


class TestCalibrationAndProbe(unittest.TestCase):
    def test_composite_score_presets_and_damped_secant(self):
        cluster = {"int_mops": 400.0, "neon_mops": 200.0, "mem_mbps": 1000.0}
        self.assertEqual(calibrate_slot.compute_composite_score(cluster, "balanced"), 460.0)
        self.assertEqual(calibrate_slot.compute_composite_score(cluster, "vector_heavy"), 410.0)
        self.assertEqual(calibrate_slot.compute_composite_score(cluster, "logic_heavy"), 460.0)

        # Host faster than device -> sub-frame 4000 us quota, fidelity 1.0
        q0, fid = calibrate_slot.initial_quota_us(target_score=300.0, unthrottled_score=600.0)
        self.assertEqual(q0, 2000)
        self.assertEqual(fid, 1.0)

        # Host slower than device -> unthrottled (None -> 'max'), fidelity < 1.0
        q_slow, fid_slow = calibrate_slot.initial_quota_us(target_score=1000.0, unthrottled_score=700.0)
        self.assertIsNone(q_slow)
        self.assertAlmostEqual(fid_slow, 0.7, places=2)

        # Damped secant moves toward target without overshoot
        q1 = calibrate_slot.next_damped_quota_us(1000, target_score=300.0, measured_score=360.0)
        self.assertLess(q1, 1000)
        self.assertGreater(q1, 750)

    def test_amdahl_harmonic_prevents_l3_false_throttling_and_supports_v2(self):
        # Real TSPS vs unthrottled Ryzen TCG: fast L3 mem_mbps (2.25x) + int_mops (2.04x), slow neon_mops (0.175x)
        tsps_hw = {"int_mops": 1135.28, "neon_mops": 2181.16, "mem_mbps": 2226.98}
        tsps_vm = {"int_mops": 2310.43, "neon_mops": 381.95, "mem_mbps": 5000.0}
        ratio, sub = calibrate_slot.compute_amdahl_ratio(tsps_hw, tsps_vm, "game_engine")
        self.assertLessEqual(ratio, 1.03, "Slow TCG NEON must prevent false throttling despite fast host L3 mem_mbps")
        self.assertGreater(ratio, 0.85)
        self.assertAlmostEqual(sub["neon"], 0.175, places=2)
        q, fid = calibrate_slot.initial_quota_us(1.0, ratio)
        self.assertIsNone(q, "Unthrottled VM below 1.0 Amdahl ratio must keep cpu.max = max")
        self.assertAlmostEqual(fid, ratio, places=2)

        # v2 6-subsystem fingerprint auto-detection
        hw_v2 = {**tsps_hw, "ptr_chase_mops": 12.0, "indirect_mops": 90.0, "fp_phys_mops": 1200.0}
        vm_v2 = {**tsps_vm, "ptr_chase_mops": 6.0, "indirect_mops": 45.0, "fp_phys_mops": 600.0}
        ratio_v2, sub_v2 = calibrate_slot.compute_amdahl_ratio(hw_v2, vm_v2, "game_engine")
        self.assertIn("ptr_chase", sub_v2)
        self.assertIn("indirect", sub_v2)
        self.assertIn("fp_phys", sub_v2)
        self.assertLess(ratio_v2, 0.65)

    def test_estimate_hw_fps_projection_and_gpu_caution(self):
        fps = {"samples": 20, "avg": 20.0, "min": 16.0, "p1_low": 16.0, "max": 24.0, "last": 21.0}
        cal = {"fidelity_ratio": 0.79, "hw_fps_scale_aot": 1.27, "hw_fps_scale_jit": 1.62}
        est = analyze_media.estimate_hw_fps(fps, cal, display_refresh=60, mali_core="Mali-G57")
        self.assertIsNotNone(est)
        self.assertEqual(est["est_hw_fps_aot"], 25.4)
        self.assertEqual(est["est_hw_fps_jit"], 32.4)
        self.assertFalse(est["gpu_fillrate_caution"])

        # High VM FPS caps cleanly at display refresh and flags heavy fragment shaders
        est_cap = analyze_media.estimate_hw_fps(
            {"avg": 58.0, "last": 59.0},
            {"fidelity_ratio": 0.40},
            display_refresh=60,
            mali_core="Mali-G52",
            shader_validation={"fillrate_bottleneck_1080p_risk": True},
        )
        self.assertEqual(est_cap["est_hw_fps_aot"], 60.0)
        self.assertEqual(est_cap["est_hw_fps_jit"], 60.0)
        self.assertTrue(est_cap["gpu_fillrate_caution"])

    def test_auto_qemu_ram_calculation(self):
        # 1024M probe VM had 780M free (244M guest OS overhead); real handheld has 820M free, 200M UMA tax
        ram = calibrate_slot.compute_qemu_ram_mb(
            probe_ram_mb=1024, guest_avail_idle_mb=780, target_avail_idle_mb=820, uma_vram_tax_mb=200
        )
        # 244 + (820 - 200) = 864 -> rounded to 16 MiB boundary
        self.assertEqual(ram, 864)

    def test_dry_run_calibrate_generates_cal_env(self):
        import os

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            target_fp = {
                "schema_version": 1,
                "abi": {"max_glibc": "2.40"},
                "cpu_clusters": [{"index": 0, "cpus": [0, 1, 2, 3], "capacity": 1024, "int_mops": 200.0, "neon_mops": 150.0, "mem_mbps": 500.0}],
                "memory": {"mem_total_mb": 980, "mem_avail_idle_mb": 720, "zram_mb": 512},
                "storage_ports": {"ok": True, "seq_read_bps": 32000000, "seq_write_bps": 16000000, "rand_4k_iops": 1400},
                "display": {"width": 640, "height": 480, "refresh_hz": 60},
            }
            guest_fp = {
                "schema_version": 1,
                "abi": {"max_glibc": "2.40"},
                "cpu_clusters": [{"index": 0, "cpus": [0, 1, 2, 3], "capacity": 1024, "int_mops": 400.0, "neon_mops": 300.0, "mem_mbps": 1000.0}],
                "memory": {"mem_total_mb": 768, "mem_avail_idle_mb": 540, "zram_mb": 1024},
                "storage_ports": {"ok": True, "seq_read_bps": 35000000, "seq_write_bps": 18000000, "rand_4k_iops": 1500},
            }
            fp_path = t / "target.json"
            g_path = t / "guest.json"
            fp_path.write_text(json.dumps(target_fp))
            g_path.write_text(json.dumps(guest_fp))

            old_cache = os.environ.get("PM_CAL_CACHE_DIR")
            os.environ["PM_CAL_CACHE_DIR"] = str(t / "cache")
            try:
                rep = calibrate_slot.calibrate_profile(
                    profile="r36s-archr",
                    fingerprint_path=fp_path,
                    preset="balanced",
                    verify=True,
                    dry_run_guest=g_path,
                )
                self.assertTrue(rep["ok"])
                self.assertEqual(rep["uniform_cpu_max"], "2000 4000")
                self.assertEqual(rep["calibration_fidelity"], 1.0)
                self.assertFalse(rep["recommend_hardware_ssh"])
                cal_file = Path(rep["cal_env_path"])
                self.assertTrue(cal_file.is_file())
                txt = cal_file.read_text()
                self.assertIn('UNIFORM_VCPU_CPU_MAX="2000 4000"', txt)
                self.assertIn('PM_CPU_FIDELITY="1.000"', txt)
                self.assertIn('SD_BPS_READ="32000000"', txt)
            finally:
                if old_cache is None:
                    os.environ.pop("PM_CAL_CACHE_DIR", None)
                else:
                    os.environ["PM_CAL_CACHE_DIR"] = old_cache

    def test_hardware_ssh_frontend_restore_safety(self):
        cap = (REPO_ROOT / "host" / "capture-fingerprint.sh").read_text()
        hw = (REPO_ROOT / "host" / "hw-ssh-run.sh").read_text()
        tpl = (REPO_ROOT / "profiles" / "templates" / "rgvitapro-hardware-ssh.env").read_text()

        for name, txt in (("capture-fingerprint.sh", cap), ("hw-ssh-run.sh", hw)):
            self.assertIn("essway", txt, f"{name} must auto-detect ROCKNIX essway.service")
            self.assertIn("trap restore_frontend EXIT INT TERM", txt, f"{name} must install host-side restore trap")
            self.assertIn("systemctl is-active --quiet", txt, f"{name} must verify frontend is active after restore")
            self.assertIsNone(
                re.search(r"^\s*[^#\n]*\bpkill\b[^\n]*-f\b", txt, re.MULTILINE),
                f"{name} must not use self-killing pkill -f over SSH",
            )

        self.assertIn('GUEST_LAUNCHER_SVC="essway"', tpl)
        self.assertIn("PROFILE_RESTORE_CMD=", tpl)

        # Verify committed physical fingerprints have valid schema and non-empty CPU clusters
        for prof in ("rgvitapro-rocknix", "tsps-spruce"):
            fp_file = REPO_ROOT / "profiles" / prof / "fingerprint.json"
            self.assertTrue(fp_file.is_file(), f"Missing {fp_file}")
            fp = json.loads(fp_file.read_text())
            self.assertEqual(fp["schema_version"], 1)
            self.assertGreaterEqual(len(fp["cpu_clusters"]), 1)
            self.assertGreater(fp["cpu_clusters"][0]["composite_score"], 100.0)
            self.assertTrue(fp["storage_ports"]["ok"])

    def test_profile_spec_hash_invalidates_calibration_cache(self):
        base_env = {
            "QEMU_CPU": "cortex-a72",
            "QEMU_SMP": "8",
            "QEMU_RAM_MB": "3328",
            "KERNEL_APPEND": "root=/dev/vda2 rw",
            "QEMU_VIRGL_BLOB": "0",
        }
        h_base = calibrate_slot.profile_spec_hash(base_env)
        h_cpu = calibrate_slot.profile_spec_hash({**base_env, "QEMU_CPU": "cortex-a76"})
        h_kpti = calibrate_slot.profile_spec_hash({**base_env, "KERNEL_APPEND": "root=/dev/vda2 rw mitigations=off"})
        h_blob = calibrate_slot.profile_spec_hash({**base_env, "QEMU_VIRGL_BLOB": "1"})
        self.assertEqual(len({h_base, h_cpu, h_kpti, h_blob}), 4)

        # Fingerprint content change also invalidates the hash
        with tempfile.TemporaryDirectory() as tmp:
            fp1 = Path(tmp) / "fp1.json"
            fp2 = Path(tmp) / "fp2.json"
            fp1.write_text('{"a":1}')
            fp2.write_text('{"a":2}')
            self.assertNotEqual(
                calibrate_slot.profile_spec_hash(base_env, fp1),
                calibrate_slot.profile_spec_hash(base_env, fp2),
            )

    def test_glstats_parse_uma_oom_risk_and_fbo_caution(self):
        # Mix compositor (weston) + actual game process; compositor must be ignored
        raw = "\n".join([
            json.dumps({
                "pid": 100, "comm": "weston", "frames": 500, "draw_calls_total": 1000,
                "draw_calls_avg": 2.0, "draw_calls_max": 4, "recent_draw_calls_avg": 2.0, "recent_draw_calls_max": 4,
                "fbo_switches_avg": 0.0, "fbo_switches_max": 0, "recent_fbo_switches_avg": 0.0, "recent_fbo_switches_max": 0,
                "uma_vram_mb": 16.0, "uma_vram_peak_mb": 16.0, "tex_mb": 16.0, "buf_mb": 0.0, "rb_mb": 0.0,
            }),
            json.dumps({
                "pid": 200, "comm": "Game.arm64", "frames": 120, "draw_calls_total": 72000,
                "draw_calls_avg": 600.0, "draw_calls_max": 850, "recent_draw_calls_avg": 620.0, "recent_draw_calls_max": 850,
                "fbo_switches_avg": 14.5, "fbo_switches_max": 18, "recent_fbo_switches_avg": 15.0, "recent_fbo_switches_max": 18,
                "uma_vram_mb": 420.0, "uma_vram_peak_mb": 460.0, "tex_mb": 380.0, "buf_mb": 30.0, "rb_mb": 10.0,
            }),
        ])
        # On 1 GB device (guest MemAvailable=160 MB, static tax=250 MB): 160 + 250 - 460 = -50 MB -> UMA_OOM_RISK!
        gs = analyze_media.parse_glstats(raw, mem_avail_mb=160.0, uma_vram_tax_mb=250.0, device_ram_mb=1024.0, prefer_recent=True)
        self.assertIsNotNone(gs)
        self.assertEqual(gs["process"], "Game.arm64")
        self.assertEqual(gs["draw_calls_avg"], 620.0)
        self.assertEqual(gs["fbo_switches_avg"], 15.0)
        self.assertTrue(gs["uma_oom_risk"])
        self.assertIn("UMA_OOM_RISK", gs["uma_oom_warning"])

        # Same game on 4 GB device (guest MemAvailable=2200 MB, tax=700 MB) -> no OOM risk
        gs_4g = analyze_media.parse_glstats(raw, mem_avail_mb=2200.0, uma_vram_tax_mb=700.0, device_ram_mb=4096.0, prefer_recent=False)
        self.assertFalse(gs_4g["uma_oom_risk"])
        self.assertEqual(gs_4g["draw_calls_avg"], 600.0)

        # Wired into estimate_hw_fps: triggers gpu_fillrate_caution for high FBO switches + Mali-G31 draw calls
        est = analyze_media.estimate_hw_fps(
            {"avg": 59.0, "last": 59.0},
            {"fidelity_ratio": 1.0},
            display_refresh=60,
            mali_core="Mali-G31",
            gl_stats=gs,
        )
        self.assertTrue(est["gpu_fillrate_caution"])
        self.assertTrue(est["uma_oom_risk"])
        self.assertIn("FBO switches", est["note"])
        self.assertIn("draw-call", est["note"])

    def test_qmp_jit_parser_and_io_streaming_risk(self):
        sample_jit = (
            "Accelerator settings:\n"
            "Translation buffer state:\n"
            "gen code size       349343107/2147155968\n"
            "TB count            660504\n"
            "Statistics:\n"
            "TB flush count      0\n"
            "TB invalidate count 13608\n"
            "TLB full flushes    0\n"
            "TLB partial flushes 91695\n"
            "TLB elided flushes  521744\n"
        )
        base = {"tb_count": 400000, "tb_flush_count": 0, "tb_invalidate_count": 10000, "tlb_full_flushes": 0}
        jit = analyze_media.parse_qmp_jit_info(sample_jit, base)
        self.assertAlmostEqual(jit["code_gen_used_mb"], 333.2, places=1)
        self.assertEqual(jit["tb_invalidate_count"], 13608)
        self.assertEqual(jit["tb_invalidate_count_delta"], 3608)
        self.assertEqual(jit["tb_flush_count_delta"], 0)

        # Safe block-layer streaming vs microSD streaming risk
        io_ok = analyze_media.analyze_io_streaming(read_bytes_delta=4 * 1048576, read_ios_delta=200, dt_sec=10.0, sd_bps_read=22_300_000, sd_iops=1738)
        self.assertIsNotNone(io_ok)
        self.assertFalse(io_ok["sdcard_streaming_risk"])

        io_bad = analyze_media.analyze_io_streaming(read_bytes_delta=250 * 1048576, read_ios_delta=25000, dt_sec=10.0, sd_bps_read=22_300_000, sd_iops=1738)
        self.assertTrue(io_bad["sdcard_streaming_risk"])
        self.assertIn("SDCARD_STREAMING_RISK", io_bad["warning"])

        # Too short window returns None (avoids burst noise)
        self.assertIsNone(analyze_media.analyze_io_streaming(1048576, 100, 0.2, 22_300_000, 1738))

        # TCG_TB_PRESSURE (>= 85% full) and gameplay SMC invalidation rate
        hot_jit = (
            "gen code size       470000000/536870912\n"
            "TB count            880000\n"
            "TB flush count      0\n"
            "TB invalidate count 60000\n"
            "TLB full flushes    0\n"
        )
        g_base = {"ts_epoch": 1000.0, "tb_invalidate_count": 59500}
        jit2 = analyze_media.parse_qmp_jit_info(hot_jit, base, gameplay_baseline=g_base, now_epoch=1025.0)
        self.assertTrue(jit2["tb_pressure_risk"])
        self.assertIn("TCG_TB_PRESSURE", jit2["warning"])
        self.assertEqual(jit2["tb_invalidate_gameplay_delta"], 500)
        self.assertAlmostEqual(jit2["tb_invalidate_per_sec_gameplay"], 20.0, places=1)

        # Remediation hints map active flags cleanly
        hints = analyze_media.build_remediation_hints(
            gl_stats={"desktop_tex_compression_risk": True, "uma_oom_risk": True, "enoent_case_mismatches": [{"requested": "A", "actual": "a"}]},
            io_streaming=io_bad,
            tcg_jit=jit2,
        )
        codes = {h["code"] for h in hints}
        self.assertTrue({"MALI_DESKTOP_TEX_RISK", "UMA_OOM_RISK", "CASE_MISMATCH_ENOENT", "SDCARD_STREAMING_RISK", "TCG_TB_PRESSURE"} <= codes)

    def test_lint_port_catches_sys_drivers_rpath_and_home_leak(self):
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "mygame"
            (pdir / "libs").mkdir(parents=True)
            (pdir / "licenses").mkdir(parents=True)
            (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n")
            (pdir / "libs" / "libEGL.so.1").write_bytes(b"fake-egl")
            (pdir / "port.json").write_text(json.dumps({
                "version": 3, "items": ["My Game.sh", "mygame"],
                "attr": {"title": "My Game", "arch": ["aarch64"]},
            }))
            (root / "My Game.sh").write_text(
                "#!/bin/bash\n"
                "source /opt/inttools/control.txt\n"
                "get_controls\n"
                "mkdir -p \"$HOME/.config/mygame\"\n"
                "pm_finish\n"
            )
            if shutil.which("gcc") and shutil.which("readelf"):
                csrc = root / "dummy.c"
                csrc.write_text("int f(void){return 0;}\n")
                subprocess.run(
                    ["gcc", "-shared", "-fPIC", "-Wl,-rpath,/home/dev/build", str(csrc), "-o", str(pdir / "libs" / "libfoo.so")],
                    check=True,
                )
                csrc.unlink()
            res = lint_port.lint_port_dir(str(root))
            self.assertFalse(res["ok"])
            self.assertIn("Forbidden system GPU/display library", "\n".join(res["errors"]))
            warns = "\n".join(res["warnings"])
            self.assertIn("potential save leak", warns)
            if shutil.which("gcc") and shutil.which("readelf"):
                self.assertIn("hardcoded build-host RPATH", warns)

    def test_compare_vm_vs_hw_uma_and_fps(self):
        vm_close = {
            "profile": "rgvitapro-rocknix",
            "fps_summary": {"avg": 13.0},
            "gl_stats": {"estimated_uma_vram_peak_mb": 294.0, "draw_calls_avg": 124.0, "fbo_switches_avg": 17.0},
        }
        hw_tel = {
            "fps_avg": 38.0,
            "hardware_gl_stats": {"uma_vram_peak_mb": 300.0, "draw_calls_avg": 124.0, "fbo_switches_avg": 17.0},
            "meminfo_peak_used": {"real_ram_drop_mb": 560.0, "real_cma_drop_mb": 120.0},
        }
        rep = calibrate_slot.compare_vm_vs_hw(vm_close, hw_tel, vm_cpu_ram_mb=320.0)
        self.assertTrue(rep["ok"])
        self.assertAlmostEqual(rep["uma_memory_comparison"]["hw_inferred_gpu_uma_mb"], 360.0, places=1)
        self.assertAlmostEqual(rep["uma_memory_comparison"]["mali_vram_overhead_multiplier"], 1.2, places=2)
        self.assertAlmostEqual(rep["fps_comparison"]["measured_hw_vm_fps_ratio"], 2.92, places=2)

    def test_templates_include_v46_defaults(self):
        for tpl_name in ("rg40xxh-rocknix.env", "a133p-crossmix.env", "rk3566-rocknix.env", "sm8250-rocknix.env"):
            txt = (REPO_ROOT / "profiles" / "templates" / tpl_name).read_text()
            self.assertIn("mitigations=off", txt, f"{tpl_name} missing mitigations=off")
            self.assertIn("UMA_VRAM_TAX_MB=", txt, f"{tpl_name} missing UMA_VRAM_TAX_MB")
            self.assertIn("QEMU_TB_SIZE_MB=", txt, f"{tpl_name} missing QEMU_TB_SIZE_MB")
            self.assertTrue(
                'QEMU_VIRGL_BLOB="1"' in txt or 'QEMU_VIRGL_VENUS="1"' in txt,
                f"{tpl_name} missing VirGL blob/venus zero-copy",
            )
        r36s_txt = (REPO_ROOT / "profiles" / "r36s-archr" / "profile.env").read_text()
        self.assertIn('QEMU_TB_SIZE_MB="1024"', r36s_txt)
        for prof_name in ("r36s-archr", "rgvitapro-rocknix", "tsps-spruce"):
            ptxt = (REPO_ROOT / "profiles" / prof_name / "profile.env").read_text()
            self.assertIn('PM_MALI_STRICT="1"', ptxt, f"{prof_name} missing PM_MALI_STRICT=1 default")

    def test_glstats_v49_desktop_gl_viewport_and_vulkan(self):
        # 1) Desktop GL active + clipped 1280x720 viewport on 640x480 screen + masked compressed formats
        raw_clip = json.dumps({
            "pid": 201, "comm": "broken_port", "frames": 60,
            "draw_calls_total": 1200, "draw_calls_avg": 20.0, "draw_calls_max": 30,
            "fbo_switches_avg": 1.0, "fbo_switches_max": 2,
            "desktop_gl_context": True, "desktop_gl_api_calls": 1, "desktop_gl_rejected": 0,
            "gl_version": "4.5 (Compatibility Profile) Mesa 25.0.7",
            "mali_strict": True, "mali_masked_exts": 7, "mali_masked_comp_fmts": 12,
            "surface_w": 640, "surface_h": 480, "fbo0_vp": [0, 0, 1280, 720],
            "uma_vram_mb": 40.0, "uma_vram_peak_mb": 50.0,
        })
        gs_clip = analyze_media.parse_glstats(raw_clip, mem_avail_mb=400.0, mali_core="Mali-G31")
        self.assertTrue(gs_clip["desktop_gl_context_risk"])
        self.assertTrue(gs_clip["viewport_clip_risk"])
        self.assertFalse(gs_clip["viewport_unscaled_risk"])
        self.assertEqual(gs_clip["mali_masked_comp_fmts"], 12)
        hints = analyze_media.build_remediation_hints(gl_stats=gs_clip)
        hint_codes = {h["code"] for h in hints}
        self.assertIn("DESKTOP_GL_CONTEXT_RISK", hint_codes)
        self.assertIn("VIEWPORT_CLIP_RISK", hint_codes)

        # 2) Strict-mode early abort on eglBindAPI(EGL_OPENGL_API) (frames == 0)
        raw_abort = json.dumps({
            "pid": 202, "comm": "gl_abort", "frames": 0,
            "desktop_gl_context": False, "desktop_gl_api_calls": 1, "desktop_gl_rejected": 1,
            "mali_strict": True,
        })
        gs_abort = analyze_media.parse_glstats(raw_abort, mali_core="Mali-G57")
        self.assertIsNotNone(gs_abort)
        self.assertTrue(gs_abort["desktop_gl_context_risk"])

        # 3) Benign Desktop GL probe followed by successful GLES fallback + centered 4:3 pillarbox -> zero risks!
        raw_ok = json.dumps({
            "pid": 203, "comm": "good_port", "frames": 180,
            "draw_calls_total": 3600, "draw_calls_avg": 20.0,
            "desktop_gl_context": False, "desktop_gl_api_calls": 1, "desktop_gl_rejected": 1,
            "gl_version": "OpenGL ES 3.1 Mesa 25.0.7",
            "mali_strict": True, "surface_w": 1280, "surface_h": 720, "fbo0_vp": [160, 0, 960, 720],
        })
        gs_ok = analyze_media.parse_glstats(raw_ok, mem_avail_mb=600.0, mali_core="Mali-G57")
        self.assertFalse(gs_ok["desktop_gl_context_risk"])
        self.assertFalse(gs_ok["viewport_clip_risk"])
        self.assertFalse(gs_ok["viewport_unscaled_risk"])

        # 4) Unscaled corner viewport (640x480 inside 1280x720)
        raw_unscaled = json.dumps({
            "pid": 204, "comm": "tiny_vp", "frames": 90,
            "draw_calls_total": 900, "draw_calls_avg": 10.0,
            "surface_w": 1280, "surface_h": 720, "fbo0_vp": [0, 0, 640, 480],
        })
        gs_un = analyze_media.parse_glstats(raw_unscaled, mali_core="Mali-G57")
        self.assertFalse(gs_un["viewport_clip_risk"])
        self.assertTrue(gs_un["viewport_unscaled_risk"])
        self.assertIn("VIEWPORT_UNSCALED_RISK", {h["code"] for h in analyze_media.build_remediation_hints(gl_stats=gs_un)})

        # 5) Vulkan telemetry + fallback FPS derivation
        raw_vk = json.dumps({
            "pid": 205, "comm": "godot4_vk", "frames": 240,
            "draw_calls_total": 48000, "draw_calls_avg": 200.0, "draw_calls_max": 260,
            "vk_active": True, "vk_frames": 240, "vk_vram_mb": 180.0, "vk_vram_peak_mb": 220.0,
            "uma_vram_mb": 180.0, "uma_vram_peak_mb": 220.0,
            "vk_fps_samples": 120, "vk_fps_avg": 58.4, "vk_fps_min": 49.0,
            "vk_fps_p1_low": 51.2, "vk_fps_max": 60.5, "vk_fps_last": 59.1,
            "vk_frametime_avg_ms": 17.12, "vk_frametime_p99_ms": 19.53,
        })
        gs_vk = analyze_media.parse_glstats(raw_vk, mem_avail_mb=2000.0, uma_vram_tax_mb=700.0, device_ram_mb=4096.0, mali_core="Mali-G52")
        self.assertTrue(gs_vk["vk_active"])
        self.assertEqual(gs_vk["vk_vram_peak_mb"], 220.0)
        vk_fps = analyze_media.fps_from_glstats_vk(gs_vk)
        self.assertEqual(vk_fps["source"], "pm_glstats_vk")
        self.assertAlmostEqual(vk_fps["avg"], 58.4, places=1)
        self.assertAlmostEqual(vk_fps["frametime_p99_ms"], 19.53, places=2)

    def test_vk_overlay_csv_and_diff_session_reports(self):
        csv_raw = (
            "fps,frame_timing,submit,draw\n"
            "55.2,18115,4,310\n"
            "59.8,16722,4,320\n"
            "60.1,16638,4,300\n"
        )
        vk_hud = analyze_media.parse_vk_overlay_csv(csv_raw)
        self.assertEqual(vk_hud["source"], "vk_mesa_overlay")
        self.assertEqual(vk_hud["samples"], 3)
        self.assertAlmostEqual(vk_hud["avg"], 58.4, places=1)
        self.assertAlmostEqual(vk_hud["frametime_p99_ms"], 18.11, places=1)
        self.assertAlmostEqual(vk_hud["draw_calls_avg"], 310.0, places=1)

        base_rep = {
            "session_id": "tsps-spruce:s1-aaaa1111", "profile": "tsps-spruce",
            "fps_summary": {"avg": 28.0, "p1_low": 18.0, "frametime_p99_ms": 55.5},
            "gl_stats": {
                "draw_calls_avg": 520.0, "fbo_switches_avg": 18.0, "estimated_uma_vram_peak_mb": 420.0,
                "uma_oom_risk": True, "pipeline_stall_risk": True,
            },
            "shader_errors": 2,
            "audio_summary": {"dropout_events": 4, "audio_underrun_warning": True},
        }
        cur_rep = {
            "session_id": "tsps-spruce:s1-bbbb2222", "profile": "tsps-spruce",
            "fps_summary": {"avg": 45.0, "p1_low": 36.0, "frametime_p99_ms": 26.0},
            "gl_stats": {
                "draw_calls_avg": 260.0, "fbo_switches_avg": 4.0, "estimated_uma_vram_peak_mb": 210.0,
                "uma_oom_risk": False, "pipeline_stall_risk": False,
            },
            "shader_errors": 0,
            "audio_summary": {"dropout_events": 0, "audio_underrun_warning": False},
        }
        diff = analyze_media.diff_session_reports(base_rep, cur_rep)
        self.assertEqual(diff["verdict"], "improved")
        self.assertAlmostEqual(diff["fps_delta_pct"], 60.7, places=1)
        self.assertAlmostEqual(diff["p99_delta_ms"], -29.5, places=1)
        self.assertAlmostEqual(diff["uma_vram_delta_mb"], -210.0, places=1)
        self.assertIn("UMA_OOM_RISK", diff["resolved_risks"])
        self.assertIn("AUDIO_XRUN_DROPOUTS", diff["resolved_risks"])
        self.assertEqual(diff["new_risks"], [])

    def test_lint_port_gptokeyb_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pdir = root / "myport"
            (pdir / "licenses").mkdir(parents=True)
            (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n")
            (pdir / "controls.gptk").write_text("start = enter\n")
            (pdir / "port.json").write_text(json.dumps({
                "version": 3, "items": ["My Port.sh", "myport"],
                "attr": {"title": "My Port", "arch": ["aarch64"]},
            }))
            # Bad script: missing '&', case-mismatched -c Controls.gptk, >15-byte procname, .sh target
            (root / "My Port.sh").write_text(
                "#!/bin/bash\n"
                "source /opt/inttools/control.txt\n"
                "get_controls\n"
                "BINARY=\"WelcomeToElderfieldLong\"\n"
                "$GPTOKEYB \"$BINARY\" -c \"$GAMEDIR/Controls.gptk\"\n"
                "$GPTOKEYB2 \"wrapper.sh\" -c \"./missing.gptk\" &\n"
                "pm_finish\n"
            )
            res = lint_port.lint_port_dir(str(root))
            self.assertFalse(res["ok"])
            errs = "\n".join(res["errors"])
            warns = "\n".join(res["warnings"])
            self.assertIn("missing trailing '&'", errs)
            self.assertIn("case mismatch on ext4", errs)
            self.assertIn("target file not found", errs)
            self.assertIn("exceeds Linux 15-byte", warns)
            self.assertIn("targets shell script 'wrapper.sh'", warns)

            # Good script: multiline continuation with '&', exact case .gptk, short binary name, dynamic var skipped
            (root / "My Port.sh").write_text(
                "#!/bin/bash\n"
                "source /opt/inttools/control.txt\n"
                "get_controls\n"
                "$GPTOKEYB \"gmloader\" \\\n"
                "  -c \"$GAMEDIR/controls.gptk\" &\n"
                "$GPTOKEYB \"runner\" -c \"./$ANALOGSTICKS.gptk\" &\n"
                "pm_finish\n"
            )
            res2 = lint_port.lint_port_dir(str(root))
            self.assertTrue(res2["ok"], f"Unexpected errors: {res2['errors']}")
            self.assertFalse(any("gptokeyb" in w.lower() for w in res2["warnings"]), f"Unexpected warnings: {res2['warnings']}")

    def test_v410_magenta_audio_noise_multipid_merge_and_lint_sd_needed(self):
        import random
        import subprocess
        from PIL import Image

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            # 1) Magenta Unity fallback shader detector
            ok_img = t / "ok.png"
            Image.new("RGB", (160, 120), (30, 80, 140)).save(ok_img)
            v_ok = analyze_media.analyze_frames(str(ok_img), expected_w=160, expected_h=120)
            self.assertFalse(v_ok["magenta_shader_fallback_risk"])

            bad_im = Image.new("RGB", (160, 120), (30, 80, 140))
            for y in range(20, 50):
                for x in range(20, 60):
                    bad_im.putpixel((x, y), (255, 0, 255))
            bad_img = t / "magenta.png"
            bad_im.save(bad_img)
            v_bad = analyze_media.analyze_frames(str(bad_img), expected_w=160, expected_h=120)
            self.assertTrue(v_bad["magenta_shader_fallback_risk"])
            self.assertGreater(v_bad["magenta_pixel_ratio"], 0.05)
            hints = analyze_media.build_remediation_hints(video=v_bad)
            self.assertIn("MAGENTA_SHADER_FALLBACK_RISK", {h["code"] for h in hints})

            # 2) Full-scale static/clipping noise detector in WAV
            noise_wav = t / "noise.wav"
            rng = random.Random(42)
            pcm = bytearray()
            for _ in range(44100):
                s = 32767 if rng.random() > 0.5 else -32768
                pcm.extend(struct.pack("<hh", s, s))
            with wave.open(str(noise_wav), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(44100)
                wf.writeframes(bytes(pcm))
            aud = analyze_media.analyze_wav_live(str(noise_wav), tail_sec=1.0)
            self.assertTrue(aud["audio_static_noise_warning"])
            self.assertGreater(aud["clip_ratio"], 0.9)
            self.assertIn("AUDIO_STATIC_NOISE_RISK", {h["code"] for h in analyze_media.build_remediation_hints(audio=aud)})

            # 3) Multi-PID merge: splash renders frames, main binary aborts on Desktop GL + catches case mismatch
            raw_multi = "\n".join([
                json.dumps({"pid": 10, "comm": "splash", "frames": 8, "draw_calls_total": 16, "draw_calls_avg": 2.0}),
                json.dumps({
                    "pid": 11, "comm": "gamebin", "frames": 0,
                    "desktop_gl_rejected": 1, "desktop_gl_context": False,
                    "enoent_case_mismatches": [{"requested": "Data/UI.png", "actual": "data/ui.png", "count": 2}],
                }),
            ])
            gs = analyze_media.parse_glstats(raw_multi, mali_core="Mali-G57")
            self.assertTrue(gs["desktop_gl_context_risk"])
            self.assertEqual(len(gs["enoent_case_mismatches"]), 1)

            # 4) lint_port dual-SD hardcoded path + unresolved DT_NEEDED audit
            root = t / "pkg"
            pdir = root / "mygame"
            (pdir / "libs").mkdir(parents=True)
            (pdir / "licenses").mkdir(parents=True)
            (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n")
            (pdir / "port.json").write_text(json.dumps({
                "version": 3, "items": ["My Game.sh", "mygame"],
                "attr": {"title": "My Game", "arch": ["aarch64"]},
            }))
            (root / "My Game.sh").write_text(
                "#!/bin/bash\n"
                "if [ -d '/roms/ports/PortMaster' ]; then controlfolder='/roms/ports/PortMaster'; fi\n"
                "source $controlfolder/control.txt\n"
                "get_controls\n"
                "cp /storage/roms/ports/mygame/save.dat /tmp/\n"
                "pm_finish\n"
            )
            if shutil.which("gcc") and shutil.which("readelf"):
                (t / "dep.c").write_text("int dep_fn(void){return 42;}\n")
                (t / "app.c").write_text("extern int dep_fn(void); int main(void){return dep_fn();}\n")
                dep_so = t / "libmissing_niche.so.9"
                subprocess.run(["gcc", "-shared", "-fPIC", "-Wl,-soname,libmissing_niche.so.9", str(t / "dep.c"), "-o", str(dep_so)], check=True)
                subprocess.run(["gcc", str(t / "app.c"), str(dep_so), "-o", str(pdir / "gamebin")], check=True)
            lres = lint_port.lint_port_dir(str(root))
            warns = "\n".join(lres["warnings"])
            self.assertIn("hardcoded path '/storage/roms/ports/'", warns)
            self.assertNotIn("/roms/ports/PortMaster", warns)
            if shutil.which("gcc") and shutil.which("readelf"):
                self.assertIn("unresolved DT_NEEDED 'libmissing_niche.so.9'", warns)

    def test_v411_lint_exfat_bundled_sdl2_and_controller_config(self):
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
            (pdir / "libs" / "libSDL2-2.0.so.0").write_bytes(b"fake-sdl2")
            (pdir / "save_12:30.dat").write_text("save\n")
            (pdir / "bad_dot.").write_text("dot\n")
            (root / "My Game.sh").write_text(
                "#!/bin/bash\n"
                "source /opt/inttools/control.txt\n"
                "get_controls\n"
                "pm_finish\n"
            )
            res = lint_port.lint_port_dir(str(root))
            self.assertFalse(res["ok"])
            errs = "\n".join(res["errors"])
            warns = "\n".join(res["warnings"])
            self.assertIn("save_12:30.dat", errs)
            self.assertIn("bad_dot.", errs)
            self.assertIn("BUNDLED_SDL2_ROTATION_RISK", warns)
            self.assertIn("SDL_GAMECONTROLLERCONFIG_MISSING", warns)

            # Removing illegal filenames + exporting SDL_GAMECONTROLLERCONFIG clears those checks
            (pdir / "save_12:30.dat").unlink()
            (pdir / "bad_dot.").unlink()
            (root / "My Game.sh").write_text(
                "#!/bin/bash\n"
                "source /opt/inttools/control.txt\n"
                "get_controls\n"
                "export SDL_GAMECONTROLLERCONFIG=\"$sdl_controllerconfig\"\n"
                "pm_finish\n"
            )
            res2 = lint_port.lint_port_dir(str(root))
            self.assertTrue(res2["ok"], f"Unexpected errors: {res2['errors']}")
            self.assertNotIn("SDL_GAMECONTROLLERCONFIG_MISSING", "\n".join(res2["warnings"]))

    def test_v412_zram_thrash_dhash_vpad_sticks_and_matrix_summary(self):
        from PIL import Image, ImageDraw

        # 1) ZRAM thrashing detector + remediation + regression_diff
        self.assertIsNone(analyze_media.analyze_zram_thrashing(100, 100, 0.4))
        z_ok = analyze_media.analyze_zram_thrashing(15, 30, 5.0, psi_mem_some_avg10=0.4, zram_used_mb=80.0)
        self.assertIsNotNone(z_ok)
        self.assertFalse(z_ok["zram_thrash_risk"])

        z_bad = analyze_media.analyze_zram_thrashing(1000, 1500, 5.0, psi_mem_some_avg10=12.4, zram_used_mb=320.0)
        self.assertTrue(z_bad["zram_thrash_risk"])
        self.assertIn("ZRAM_THRASH_RISK", z_bad["warning"])
        self.assertIn("ZRAM_THRASH_RISK", {h["code"] for h in analyze_media.build_remediation_hints(zram_thrash=z_bad)})
        diff = analyze_media.diff_session_reports(
            {"session_id": "s1", "zram_thrashing": z_bad},
            {"session_id": "s2", "zram_thrashing": z_ok},
        )
        self.assertIn("ZRAM_THRASH_RISK", diff["resolved_risks"])

        # 2) Resolution-independent 64-bit dHash across 1080p vs 480p frames
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            im_hd = Image.new("RGB", (1920, 1080), (15, 25, 45))
            d_hd = ImageDraw.Draw(im_hd)
            d_hd.rectangle([160, 120, 900, 960], fill=(230, 180, 60))
            d_hd.ellipse([1100, 200, 1760, 860], fill=(60, 200, 120))
            p_hd = t / "hd.png"
            im_hd.save(p_hd)

            im_sd = im_hd.resize((640, 480), Image.Resampling.BILINEAR)
            p_sd = t / "sd.png"
            im_sd.save(p_sd)

            im_other = Image.new("RGB", (640, 480), (240, 240, 240))
            ImageDraw.Draw(im_other).rectangle([0, 0, 320, 480], fill=(10, 10, 10))
            p_other = t / "other.png"
            im_other.save(p_other)

            h_hd = analyze_media.compute_frame_dhash(str(p_hd))
            h_sd = analyze_media.compute_frame_dhash(str(p_sd))
            h_other = analyze_media.compute_frame_dhash(str(p_other))
            p_black = t / "black.png"
            Image.new("RGB", (640, 480), (0, 0, 0)).save(p_black)
            self.assertIsNone(analyze_media.compute_frame_dhash(str(p_black)))
            self.assertEqual(len(h_hd), 16)
            self.assertLessEqual(analyze_media.dhash_hamming(h_hd, h_sd), 4)
            self.assertGreaterEqual(analyze_media.dhash_hamming(h_hd, h_other), 16)

        # 3) VPAD_STICKS wired in all profiles, templates & image builders
        for f in (
            list((REPO_ROOT / "profiles").glob("*/profile.env"))
            + [p for p in (REPO_ROOT / "profiles" / "templates").glob("*.env") if "hardware-ssh" not in p.name]
        ):
            self.assertIn("VPAD_STICKS=", f.read_text(), f"{f} missing VPAD_STICKS")
        for b in (REPO_ROOT / "profiles").glob("*/build-image.sh"):
            self.assertIn("Environment=VPAD_STICKS=", b.read_text(), f"{b} missing Environment=VPAD_STICKS=")

        # 4) pm_bench_matrix row summarizer
        row_ok = mcp.summarize_matrix_row(
            "tsps-spruce",
            {"session_id": "tsps-spruce:s1-aaaa1111", "warm_hit": True, "port_running": True},
            {"visual_sync": {"enabled": True, "matched": 2, "timeouts": 0, "waited_ms": 420.0}},
            {
                "session_id": "tsps-spruce:s1-aaaa1111",
                "hotkey_exit_ok": True,
                "fps_summary": {"avg": 58.2, "p1_low": 49.0, "frametime_p99_ms": 20.4},
                "gl_stats": {"draw_calls_avg": 110.0, "fbo_switches_avg": 2.0, "estimated_uma_vram_peak_mb": 140.0},
                "estimated_hw_fps": {"est_hw_fps_aot": 60.0, "est_hw_fps_jit": 60.0},
                "zram_thrashing": z_ok,
                "audio_summary": {"has_audible_signal": True, "audio_underrun_warning": False},
                "shader_errors": 0,
                "remediation_hints": [],
            },
            relaunch_data={"port_running": True},
        )
        self.assertTrue(row_ok["ok"])
        self.assertTrue(row_ok["relaunch_ok"])
        self.assertFalse(row_ok["zram_thrash_risk"])
        self.assertEqual(row_ok["visual_sync"]["matched"], 2)

        row_bad = mcp.summarize_matrix_row(
            "r36s-archr",
            {"session_id": "r36s-archr:s1-bbbb2222", "warm_hit": True, "port_running": True},
            None,
            {
                "session_id": "r36s-archr:s1-bbbb2222",
                "hotkey_exit_ok": True,
                "zram_thrashing": z_bad,
                "shader_errors": 0,
                "remediation_hints": [{"code": "UMA_OOM_RISK"}, {"code": "ZRAM_THRASH_RISK"}],
            },
        )
        self.assertFalse(row_bad["ok"])
        self.assertTrue(row_bad["zram_thrash_risk"])
        self.assertIn("ZRAM_THRASH_RISK", row_bad["risks"])


if __name__ == '__main__':
    unittest.main()
