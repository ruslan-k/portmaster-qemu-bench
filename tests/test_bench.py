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


analyze_media = _load_analyze_media()


class TestMcpSchemaAndValidation(unittest.TestCase):
    def test_all_tools_use_device_agnostic_pm_prefix(self):
        names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(names), 12)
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
        res = analyze_media.parse_gallium_hud_fps(raw)
        self.assertIsNotNone(res)
        self.assertEqual(res["samples"], 6)
        self.assertEqual(res["min"], 45.2)
        self.assertEqual(res["p1_low"], 45.2)
        self.assertEqual(res["last"], 59.9)
        self.assertGreater(res["avg"], 55.0)
        self.assertIsNone(analyze_media.parse_gallium_hud_fps("0.0\n\n"))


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


if __name__ == "__main__":
    unittest.main()
