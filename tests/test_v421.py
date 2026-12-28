#!/usr/bin/env python3
"""Unit & end-to-end integration tests for v4.21.0 features:
- First-run xdelta3 patcher builder (`host/package-port.py --build-patcher`, PortMaster `patcher.txt` + `apply-patches.sh`)
- Quantified `PM_SMC_PENALTY_RATIO` in `calibrate-slot.py` -> `est_hw_fps_smc_adjusted` in `estimate_hw_fps()`
- In-place 4-bit IMA ADPCM `.wav` compression (`--wav-to-adpcm`) & MCP `pm_lint_port(optimize=..., build_patcher=...)`
- `leftover_bind_mounts` in `audit_teardown_json()` & single-source `MCP_SERVER_VERSION`
"""
import importlib.util
import json
import math
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, mcp

sys.path.insert(0, str(REPO_ROOT / "host"))
from analyzer import glstats as glstats_mod  # noqa: E402


def _load_mod(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


cal_mod = _load_mod("cal_v421", REPO_ROOT / "host/calibrate-slot.py")
opt_mod = _load_mod("opt_v421", REPO_ROOT / "host/optimize-port-assets.py")


def _make_rtr_false_port(root: Path, port_name: str = "commport", sh_name: str = "Comm Port.sh") -> Path:
    pdir = root / port_name
    (pdir / "licenses").mkdir(parents=True, exist_ok=True)
    (pdir / "licenses" / "LICENSE.txt").write_text("MIT\n", encoding="utf-8")
    sh = root / sh_name
    sh.write_text(
        "#!/bin/bash\n"
        "source $controlfolder/control.txt\n"
        "get_controls\n"
        'export SDL_GAMECONTROLLERCONFIG="$sdl_controllerconfig"\n'
        "pm_finish\n",
        encoding="utf-8",
    )
    os.chmod(sh, 0o755)
    (pdir / "port.json").write_text(
        json.dumps({
            "version": 3,
            "items": [sh_name, port_name],
            "attr": {
                "title": "Commercial Port",
                "rtr": False,
                "inst": "Copy Steam files into commport/.",
                "genres": ["action"],
                "arch": ["aarch64"],
            },
        }),
        encoding="utf-8",
    )
    return pdir


def _write_pcm16_wav(path: Path, seconds: float = 1.0, sr: int = 44100) -> None:
    n_frames = int(seconds * sr)
    frames = bytearray()
    for i in range(n_frames):
        s = int(12000 * math.sin(2.0 * math.pi * 440.0 * i / sr))
        frames.extend(struct.pack("<hh", s, s))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(bytes(frames))


class TestV421Features(unittest.TestCase):
    def test_v421_build_patcher_xdelta3_roundtrip_and_non_rtr_guard(self):
        if not shutil.which("xdelta3"):
            self.skipTest("xdelta3 not installed")
        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            stage = td_p / "stage"
            pdir = _make_rtr_false_port(stage)

            # Simulate an agent patching a commercial Assembly-CSharp.dll (with .orig backup) + unmodified data.win
            orig_dll = b"MZ" + b"ORIGINAL_COMMERCIAL_ASSEMBLY_DATA_" * 2048
            patched_dll = orig_dll[:4096] + b"PATCHED_STEAM_STUB_RET_FALSE_0000" + orig_dll[4096 + 33 :]
            (pdir / "Assembly-CSharp.dll.orig").write_bytes(orig_dll)
            (pdir / "Assembly-CSharp.dll").write_bytes(patched_dll)
            (pdir / "data.win").write_bytes(b"FORM" + b"\x00" * 64)

            out_zip = td_p / "commport.zip"
            # 1. Without exclude_commercial, unmodified data.win MUST still trigger NON_RTR_ASSET_LEAK_ERROR
            r_block = mcp.call_lint_port({
                "source_path": str(stage),
                "build_patcher": True,
                "output_zip": str(out_zip),
            })
            j_block = json.loads(r_block["content"][0]["text"])
            self.assertEqual(j_block["package"]["error_code"], "NON_RTR_ASSET_LEAK_ERROR")
            self.assertFalse(out_zip.exists())

            # 2. With build_patcher + exclude_commercial via MCP pm_lint_port: clean legal zip with xdelta3 patcher!
            r_ok = mcp.call_lint_port({
                "source_path": str(stage),
                "build_patcher": True,
                "exclude_commercial": True,
                "output_zip": str(out_zip),
            })
            j_ok = json.loads(r_ok["content"][0]["text"])
            pkg = j_ok["package"]
            self.assertTrue(pkg["ok"], pkg)
            self.assertTrue(pkg["patcher"]["generated"])
            self.assertEqual(len(pkg["patcher"]["deltas"]), 1)
            self.assertTrue(out_zip.is_file())

            with zipfile.ZipFile(out_zip, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("commport/patcher.txt", names)
                self.assertIn("commport/patches/apply-patches.sh", names)
                self.assertIn("commport/patches/checksums.sha256", names)
                self.assertIn("commport/patches/Assembly-CSharp.dll.xdelta", names)
                # Neither original nor modified commercial binaries leak into zip!
                self.assertNotIn("commport/Assembly-CSharp.dll", names)
                self.assertNotIn("commport/Assembly-CSharp.dll.orig", names)
                self.assertNotIn("commport/data.win", names)

            # 3. Live handheld first-run simulation: unpack zip, drop user's clean Steam DLL, run apply-patches.sh twice!
            handheld = td_p / "handheld_ports"
            handheld.mkdir()
            with zipfile.ZipFile(out_zip, "r") as zf:
                zf.extractall(handheld)
            hh_dir = handheld / "commport"
            (hh_dir / "Assembly-CSharp.dll").write_bytes(orig_dll)
            apply_sh = hh_dir / "patches" / "apply-patches.sh"
            os.chmod(apply_sh, 0o755)

            p1 = subprocess.run(["sh", str(apply_sh)], env={**os.environ, "GAMEDIR": str(hh_dir)}, capture_output=True, text=True, check=True)
            self.assertIn("Patched: Assembly-CSharp.dll", p1.stdout)
            self.assertEqual((hh_dir / "Assembly-CSharp.dll").read_bytes(), patched_dll)
            self.assertTrue((hh_dir / ".patched").is_file())

            # Second run must be idempotent ("Already patched")
            p2 = subprocess.run(["sh", str(apply_sh)], env={**os.environ, "GAMEDIR": str(hh_dir)}, capture_output=True, text=True, check=True)
            self.assertIn("Already patched: Assembly-CSharp.dll", p2.stdout)
            self.assertEqual((hh_dir / "Assembly-CSharp.dll").read_bytes(), patched_dll)

    def test_v421_wav_to_adpcm_in_place_and_mcp_optimize_revert(self):
        if not shutil.which("ffmpeg"):
            self.skipTest("ffmpeg not installed")
        with tempfile.TemporaryDirectory() as td:
            stage = Path(td) / "stage"
            pdir = _make_rtr_false_port(stage)
            wav_p = pdir / "audio_bgm.wav"
            _write_pcm16_wav(wav_p, seconds=1.0, sr=44100)
            orig_bytes = wav_p.read_bytes()
            self.assertEqual(opt_mod._read_wav_format_tag(wav_p), 1)  # PCM

            # Run in-place IMA ADPCM optimization via MCP pm_lint_port(optimize=...)
            r_opt = mcp.call_lint_port({
                "source_path": str(stage),
                "optimize": {"wav_to_adpcm": True, "min_wav_mb": 0.05},
            })
            j_opt = json.loads(r_opt["content"][0]["text"])
            self.assertTrue(j_opt["optimize"]["ok"], j_opt["optimize"])
            self.assertEqual(j_opt["optimize"]["modified_count"], 1)
            self.assertTrue(wav_p.is_file())
            self.assertEqual(opt_mod._read_wav_format_tag(wav_p), 0x0011)  # IMA ADPCM
            self.assertLess(wav_p.stat().st_size, len(orig_bytes) // 3)
            self.assertTrue((pdir / "audio_bgm.wav.orig").is_file())

            # Re-running skips already-ADPCM .wav
            r_again = mcp.call_lint_port({
                "source_path": str(stage),
                "optimize": {"wav_to_adpcm": True, "min_wav_mb": 0.05},
            })
            self.assertEqual(json.loads(r_again["content"][0]["text"])["optimize"]["modified_count"], 0)

            # Revert restores exact original PCM16 WAV
            r_rev = mcp.call_lint_port({
                "source_path": str(stage),
                "optimize": {"revert": True},
            })
            j_rev = json.loads(r_rev["content"][0]["text"])
            self.assertTrue(j_rev["optimize"]["ok"])
            self.assertEqual(wav_p.read_bytes(), orig_bytes)

    def test_v421_smc_penalty_ratio_and_adjusted_hw_fps_estimate(self):
        ratio = cal_mod.compute_smc_penalty_ratio({"smc_kops": 1200.0}, {"smc_kops": 150.0})
        self.assertEqual(ratio, 8.0)

        cal_txt = cal_mod.build_cal_env_text(
            profile="rgvitapro-rocknix",
            host_id="test-host",
            preset="game_engine",
            qemu_ram_mb=3248,
            little_cpu_max="max",
            big_cpu_max="max",
            uniform_cpu_max=None,
            sd_bps_read=22_000_000,
            sd_bps_write=21_000_000,
            sd_iops=2145,
            fidelity_ratio=0.378,
            verified=False,
            cpu_error_pct=62.0,
            ram_error_mb=0,
            fidelity_1t=0.578,
            fidelity_mt=0.378,
            smc_penalty_ratio=8.0,
        )
        self.assertIn('PM_SMC_PENALTY_RATIO="8.00"', cal_txt)

        est = glstats_mod.estimate_hw_fps(
            {"avg": 11.0, "last": 11.0},
            {
                "fidelity_ratio": 0.378,
                "fidelity_1t": 0.578,
                "fidelity_mt": 0.378,
                "hw_fps_scale_aot": 2.65,
                "hw_fps_scale_jit": 3.11,
                "smc_penalty_ratio": 8.0,
            },
            proc_cpu_pct=143.0,
            tcg_jit={"tcg_smc_jit_bias": True, "tb_invalidate_per_sec_gameplay": 106.7},
        )
        assert est
        self.assertTrue(est["tcg_smc_jit_bias"])
        adj = est.get("est_hw_fps_smc_adjusted")
        assert adj
        self.assertTrue(adj["estimated"])
        self.assertEqual(adj["smc_penalty_ratio"], 8.0)
        self.assertGreater(adj["low"], est["est_hw_fps_jit"])
        self.assertGreaterEqual(adj["high"], adj["low"])
        self.assertLessEqual(adj["high"], 60.0)

    def test_v421_teardown_bind_mounts_and_single_mcp_version(self):
        self.assertEqual(len(mcp.TOOLS), 16)
        self.assertEqual(mcp.MCP_SERVER_VERSION, "4.21.0")
        gr = (REPO_ROOT / "host/lib/guest_runtime.sh").read_text(encoding="utf-8")
        self.assertIn("leftover_bind_mounts", gr)
        self.assertIn("/proc/self/mountinfo", gr)
        core_sh = (REPO_ROOT / "host/lib/core.sh").read_text(encoding="utf-8")
        self.assertIn("PM_SMC_PENALTY_RATIO", core_sh)
        self.assertIn("smc_penalty_ratio", core_sh)


if __name__ == "__main__":
    unittest.main()
