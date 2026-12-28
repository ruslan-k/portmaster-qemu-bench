#!/usr/bin/env python3
"""Unit tests for PortMaster QEMU Bench (MCP server, static linter, media/shader analyzer, and profiles).

Compatible with both `python3 -m unittest discover -s tests -v` and `pytest -v tests/`.
"""
import base64
import importlib.util
import json
import math
import re
import shutil
import struct
import sys
import tempfile
import unittest
import wave
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "mcp"))

import lint_port  # noqa: E402
import portmaster_bench_mcp as mcp  # noqa: E402


def _load_analyze_media():
    spec = importlib.util.spec_from_file_location("analyze_media", REPO_ROOT / "host" / "analyze-media.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _load_calibrate_slot():
    spec = importlib.util.spec_from_file_location("calibrate_slot", REPO_ROOT / "host" / "calibrate-slot.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


analyze_media = _load_analyze_media()
calibrate_slot = _load_calibrate_slot()


class TestMcpSchemaAndValidation(unittest.TestCase):
    def test_all_tools_use_device_agnostic_pm_prefix(self):
        names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(names), 18)
        self.assertIn("pm_calibrate_profile", names)
        self.assertIn("pm_session_replay", names)
        self.assertIn("pm_bench_matrix", names)
        self.assertIn("pm_inspect_frame_passes", names)
        self.assertIn("pm_debug_hang", names)
        self.assertIn("pm_decompile_target", names)
        for name in names:
            self.assertTrue(name.startswith("pm_"), f"Tool must use pm_ prefix: {name}")
            self.assertNotIn("r36s", name.lower(), f"Tool name leaks r36s: {name}")

    def test_no_path_on_bazzite_anywhere_in_schema(self):
        schema_dump = json.dumps(mcp.TOOLS)
        self.assertNotIn("path_on_bazzite", schema_dump)
        start_props = next(t for t in mcp.TOOLS if t["name"] == "pm_session_start")["inputSchema"]["properties"]
        batch_props = next(t for t in mcp.TOOLS if t["name"] == "pm_test_port")["inputSchema"]["properties"]
        self.assertIn("path_on_worker", start_props)
        self.assertIn("path_on_worker", batch_props)

    def test_validate_steps_sequential_and_timeline(self):
        valid = [
            "sleep 1.5",
            "tap A 120",
            "chord GUIDE START 250",
            "@0 stick L 32000 0",
            "@150 tap A 220",
            "@280 trigger R 255 120",
            "@450 capture",
            "wait_log LoadedScene 45",
            "key ENTER 100",
            "mouse_click 320 240",
            "reset",
        ]
        joined = mcp.validate_steps(valid)
        self.assertIn("@0 stick L 32000 0", joined)
        self.assertIn("chord GUIDE START 250", joined)

        for bad in ("tap A; rm -rf /", "$(whoami)", "sleep -5", "unknown_cmd 123"):
            with self.assertRaises(ValueError, msg=f"Should reject: {bad}"):
                mcp.validate_steps([bad])

    def test_encode_env_overrides(self):
        b64 = mcp.encode_env_overrides({"UA_FPS": "1", "SDL_VIDEODRIVER": "kmsdrm"})
        decoded = base64.b64decode(b64).decode("utf-8")
        self.assertIn("export UA_FPS=1", decoded)
        self.assertIn("export SDL_VIDEODRIVER=kmsdrm", decoded)
        with self.assertRaises(ValueError):
            mcp.encode_env_overrides({"BAD;KEY": "1"})

    def test_validate_profile_and_frame_mode(self):
        self.assertEqual(mcp.validate_profile("rgvitapro-rocknix"), "rgvitapro-rocknix")
        self.assertEqual(mcp.validate_frame_mode("strip"), "strip")
        with self.assertRaises(ValueError):
            mcp.validate_profile("../etc/passwd")
        with self.assertRaises(ValueError):
            mcp.validate_frame_mode("bmp")


class TestLintPort(unittest.TestCase):
    def _make_valid_port(self, root: Path) -> None:
        pdir = root / "mygame"
        (pdir / "licenses").mkdir(parents=True)
        (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n")
        (root / "My Game.sh").write_text(
            "#!/bin/bash\n"
            "source /opt/inttools/control.txt\n"
            "get_controls\n"
            "pm_finish\n"
        )
        (pdir / "port.json").write_text(json.dumps({"version": 3, "items": ["My Game.sh", "mygame"], "attr": {"title": "My Game"}}))
        (pdir / "gameinfo.xml").write_text("<gameList><game><path>./My Game.sh</path><image>./mygame/cover.png</image></game></gameList>")

    def test_valid_port_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_valid_port(root)
            res = lint_port.lint_port_dir(str(root))
            self.assertTrue(res["ok"], f"Unexpected lint errors: {res['errors']}")

    def test_detects_crlf_symlink_and_missing_pm_finish(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_valid_port(root)
            (root / "My Game.sh").write_bytes(b"#!/bin/bash\r\necho hi\r\n")
            (root / "mygame" / "badlink").symlink_to("port.json")
            res = lint_port.lint_port_dir(str(root))
            self.assertFalse(res["ok"])
            joined = "\n".join(res["errors"])
            self.assertIn("CRLF", joined)
            self.assertIn("Symlink", joined)
            self.assertIn("pm_finish", joined)

    def test_detects_case_collision_and_runtime_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_valid_port(root)
            (root / "mygame" / "Assets").mkdir()
            (root / "mygame" / "assets").mkdir()
            (root / "mygame" / "Assets" / "Shader.frag").write_text("a\n")
            (root / "mygame" / "assets" / "shader.frag").write_text("b\n")
            (root / "mygame" / "port.json").write_text(json.dumps({
                "version": 3,
                "items": ["My Game.sh", "mygame"],
                "attr": {"title": "My Game", "runtime": ["weston_pkg_0.2.squashfs", "dotnet-8.0.12.squashfs"]},
            }))
            res = lint_port.lint_port_dir(str(root))
            self.assertFalse(res["ok"])
            self.assertIn("Case-insensitive collision", "\n".join(res["errors"]))
            warns = "\n".join(res["warnings"])
            self.assertIn("weston_pkg_0.2.squashfs", warns)
            self.assertIn("dotnet-8.0.12.squashfs", warns)

            # Adding runtime mount references clears runtime warnings
            (root / "My Game.sh").write_text(
                "#!/bin/bash\n"
                "source /opt/inttools/control.txt\n"
                "get_controls\n"
                "weston_runtime=\"$controlfolder/libs/weston_pkg_0.2.squashfs\"\n"
                "dotnet_runtime=\"$controlfolder/libs/dotnet-8.0.12.squashfs\"\n"
                "pm_finish\n"
            )
            shutil.rmtree(root / "mygame" / "assets")
            res2 = lint_port.lint_port_dir(str(root))
            self.assertTrue(res2["ok"], f"Unexpected errors: {res2['errors']}")
            self.assertNotIn("attr.runtime", "\n".join(res2["warnings"]))

    def test_parse_elf_glibc_versions(self):
        sample = (
            "  0x0010:   Name: GLIBC_2.17  Flags: none  Version: 2\n"
            "  0x0020:   Name: GLIBC_2.38  Flags: none  Version: 3\n"
            "  0x0030:   Name: GLIBCXX_3.4.30  Flags: none  Version: 4\n"
        )
        g, gx = lint_port.parse_elf_symbol_versions(sample)
        self.assertEqual(g, (2, 38))
        self.assertEqual(gx, (3, 4, 30))

    def test_resolve_profile_max_glibc(self):
        self.assertEqual(lint_port.resolve_profile_max_glibc("r36s-archr"), "2.40")
        self.assertEqual(lint_port.resolve_profile_max_glibc("rgvitapro-rocknix"), "2.38")
        self.assertEqual(lint_port.resolve_profile_max_glibc("a133p-crossmix"), "2.33")
        self.assertEqual(lint_port.resolve_profile_max_glibc("tsp-crossmix"), "2.33")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_valid_port(root)
            res = lint_port.lint_port_dir(str(root), profile="r36s-archr")
            self.assertEqual(res["target_profile"], "r36s-archr")
            self.assertEqual(res["max_glibc_limit"], "2.40")


class TestAnalyzeMedia(unittest.TestCase):
    def _write_wav(self, path: Path, freq_hz: float, amp: float, duration_s: float = 1.0) -> None:
        sr = 44100
        n = int(sr * duration_s)
        with wave.open(str(path), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(2)
            wf.setframerate(sr)
            frames = bytearray()
            for i in range(n):
                val = int(amp * 32767 * math.sin(2.0 * math.pi * freq_hz * i / sr)) if amp > 0 else 0
                frames.extend(struct.pack("<hh", val, val))
            wf.writeframes(bytes(frames))

    def test_audio_silent_vs_audible(self):
        with tempfile.TemporaryDirectory() as tmp:
            silent_wav = Path(tmp) / "silent.wav"
            tone_wav = Path(tmp) / "tone.wav"
            self._write_wav(silent_wav, 440.0, 0.0, 1.0)
            self._write_wav(tone_wav, 440.0, 0.25, 1.0)

            r_silent = analyze_media.analyze_wav_live(str(silent_wav), 1.0)
            r_tone = analyze_media.analyze_wav_live(str(tone_wav), 1.0)
            self.assertFalse(r_silent["has_audible_signal"])
            self.assertEqual(r_silent["dropout_events"], 0)
            self.assertFalse(r_silent["audio_underrun_warning"])
            self.assertTrue(r_tone["has_audible_signal"])
            self.assertEqual(r_tone["dropout_events"], 0)
            self.assertFalse(r_tone["audio_underrun_warning"])
            self.assertGreater(r_tone["tail_rms_dbfs"], -20.0)

    def test_audio_dropout_xrun_detection(self):
        sr = 44100
        n = sr  # 1.0 sec stereo
        # Inject three 8 ms zero-dropouts at 200ms, 500ms, 800ms inside continuous 440 Hz tone
        drop_ranges = [(int(0.2 * sr), int(0.208 * sr)), (int(0.5 * sr), int(0.508 * sr)), (int(0.8 * sr), int(0.808 * sr))]
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "stutter.wav"
            with wave.open(str(p), "wb") as wf:
                wf.setnchannels(2)
                wf.setsampwidth(2)
                wf.setframerate(sr)
                frames = bytearray()
                for i in range(n):
                    in_drop = any(a <= i < b for a, b in drop_ranges)
                    val = 0 if in_drop else int(0.25 * 32767 * math.sin(2.0 * math.pi * 440.0 * i / sr))
                    frames.extend(struct.pack("<hh", val, val))
                wf.writeframes(bytes(frames))
            res = analyze_media.analyze_wav_live(str(p), 1.0)
            self.assertTrue(res["has_audible_signal"])
            self.assertEqual(res["dropout_events"], 3)
            self.assertGreaterEqual(res["dropout_total_ms"], 18)
            self.assertTrue(res["audio_underrun_warning"])

    def test_video_motion_and_strip(self):
        from PIL import Image, ImageDraw

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            img1 = Image.new("RGB", (640, 480), (10, 10, 10))
            ImageDraw.Draw(img1).rectangle([20, 20, 620, 460], fill=(40, 120, 200))
            img2 = img1.copy()
            ImageDraw.Draw(img2).rectangle([100, 100, 300, 300], fill=(220, 80, 60))
            p1, p2, strip = t / "a.png", t / "b.png", t / "strip.jpg"
            img1.save(p1)
            img2.save(p2)

            vid = analyze_media.analyze_frames(str(p1), str(p2), 640, 480)
            self.assertTrue(vid["resolution_ok"])
            self.assertGreater(vid["mean_luma"], 20.0)
            self.assertGreater(vid["frame_motion_pct_300ms"], 5.0)
            self.assertIsNone(vid["viewport_warning"])

            st = analyze_media.make_strip(str(strip), [str(p1), str(p2)])
            self.assertTrue(strip.is_file())
            self.assertEqual(st["tiles"], 2)

    def test_shader_validator_specs(self):
        with tempfile.TemporaryDirectory() as tmp:
            sdir = Path(tmp)
            # Valid GLES 3.00 fragment shader
            (sdir / "ok.frag").write_text(
                "#version 300 es\n"
                "precision mediump float;\n"
                "out vec4 fragColor;\n"
                "void main() { fragColor = vec4(1.0); }\n"
            )
            res_none = analyze_media.analyze_shaders(str(sdir), "none")
            self.assertEqual(res_none["validator"], "none")
            self.assertEqual(res_none["shader_errors"], 0)

            if shutil.which("glslangValidator"):
                res_ok = analyze_media.analyze_shaders(str(sdir), "glslang:es")
                self.assertEqual(res_ok["shaders_checked"], 1)
                self.assertEqual(res_ok["shader_errors"], 0)

                # Non-ES desktop shader must fail strict glslang:es mode (PowerVR guard)
                (sdir / "desktop.frag").write_text(
                    "#version 330 core\n"
                    "out vec4 fragColor;\n"
                    "void main() { fragColor = vec4(1.0); }\n"
                )
                res_bad = analyze_media.analyze_shaders(str(sdir), "glslang:es")
                self.assertEqual(res_bad["shaders_checked"], 2)
                self.assertGreaterEqual(res_bad["shader_errors"], 1)

    def test_malioc_json_fillrate_and_stack_spilling(self):
        sample_heavy = json.dumps({
            "shaders": [{
                "variants": [{
                    "performance": {
                        "longest_path_cycles": {"cycle_count": [24.5, 11.2, 8.0]},
                        "shortest_path_cycles": {"cycle_count": [6.0, 2.0, 1.0]},
                        "total_cycles": {"cycle_count": [24.5, 11.2, 8.0]},
                    },
                    "properties": [
                        {"name": "has_stack_spilling", "value": True},
                    ],
                }]
            }]
        })
        heavy = analyze_media.parse_malioc_json(sample_heavy, "bloom.frag", max_frag_cycles=18.0)
        self.assertEqual(heavy["longest_path_cycles"], 24.5)
        self.assertTrue(heavy["has_stack_spilling"])
        self.assertTrue(heavy["fillrate_risk"])

        # Same cycle count on a vertex shader should NOT trigger fragment 1080p fillrate risk
        vert = analyze_media.parse_malioc_json(sample_heavy, "mesh.vert", max_frag_cycles=18.0)
        self.assertFalse(vert["fillrate_risk"])

        sample_light = json.dumps({
            "shaders": [{
                "variants": [{
                    "performance": {"longest_path_cycles": {"cycle_count": [9.0, 4.0]}},
                    "properties": [{"name": "has_stack_spilling", "value": False}],
                }]
            }]
        })
        light = analyze_media.parse_malioc_json(sample_light, "sprite.frag", max_frag_cycles=18.0)
        self.assertFalse(light["fillrate_risk"])
        self.assertFalse(light["has_stack_spilling"])

    def test_parse_gallium_hud_fps(self):
        raw = "0.0\n59.8\n60.1\n58.4\n45.2\n60.0\n59.9\n"
        raw_dc = "0\n620\n640\n680\n710\n650\n660\n"
        raw_ft = "16.7\n16.6\n17.1\n22.1\n16.7\n16.8\n"
        res = analyze_media.parse_gallium_hud_fps(raw, raw_draw_calls=raw_dc, raw_frametime_ms=raw_ft)
        self.assertIsNotNone(res)
        self.assertEqual(res["samples"], 6)
        self.assertEqual(res["min"], 45.2)
        self.assertEqual(res["p1_low"], 45.2)
        self.assertEqual(res["last"], 59.9)
        self.assertGreater(res["avg"], 55.0)
        self.assertEqual(res["draw_calls_max"], 710.0)
        self.assertGreater(res["draw_calls_avg"], 650.0)
        self.assertAlmostEqual(res["frametime_p99_ms"], 22.1, places=1)
        self.assertLess(res["frametime_avg_ms"], 18.5)
        self.assertIsNone(analyze_media.parse_gallium_hud_fps("0.0\n\n"))

        # High draw-calls on Mali-G31 triggers gpu_fillrate_caution even at 60 FPS ("fake 60 FPS" guard)
        est = analyze_media.estimate_hw_fps(res, {"fidelity_ratio": 1.0}, display_refresh=60, mali_core="Mali-G31")
        self.assertTrue(est["gpu_fillrate_caution"])
        self.assertIn("draw-call", est["note"])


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
            self.assertEqual(data["probe_version"], "pm-probe-2.0")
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
        for tpl_name in ("h700-muos.env", "a133p-crossmix.env", "rk3566-rocknix.env", "sm8250-rocknix.env"):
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


if __name__ == "__main__":
    unittest.main()
