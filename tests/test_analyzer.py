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



if __name__ == '__main__':
    unittest.main()
