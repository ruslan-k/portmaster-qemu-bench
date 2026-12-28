#!/usr/bin/env python3
"""Unit & integration tests for v4.20.0 features:
- pm-probe-2.2 (SMC micro-benchmark + cpufreq governor/MHz) & performance-governor capture scripts
- TCG_SMC_JIT_BIAS detector in parse_qmp_jit_info / estimate_hw_fps / build_remediation_hints & host/aot-mono-port.sh
- MCP tool consolidation (16 tools): pm_lint_port(package_zip=...) & pm_decompile_target(patch_action=apply|status|revert)
- Transactional asset optimizer host/optimize-port-assets.py (.love conf.lua, PNG downscale, --revert)
- Golden corpus free ALSA/input_fds live assertions & CI MonoIlPatcher dotnet build
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, decompile_target, mcp

sys.path.insert(0, str(REPO_ROOT / "host"))
from analyzer import glstats as glstats_mod  # noqa: E402


def _make_clean_port(root: Path, port_name: str = "myport", sh_name: str = "My Port.sh", rtr: bool = False) -> Path:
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
                "title": "My Port",
                "rtr": rtr,
                "inst": "Copy data." if not rtr else "",
                "genres": ["action"],
                "arch": ["aarch64"],
            },
        }),
        encoding="utf-8",
    )
    return pdir


def _make_minimal_managed_pe(path: Path) -> None:
    """Create a synthetic PE32+ file with valid MZ, PE\\0\\0, OptionalHeader=0x20b, and non-zero CLR DataDirectory[14]."""
    buf = bytearray(512)
    buf[0:2] = b"MZ"
    struct.pack_into("<I", buf, 60, 0x80)  # e_lfanew = 128
    buf[0x80:0x84] = b"PE\x00\x00"
    struct.pack_into("<H", buf, 0x80 + 24, 0x20B)  # PE32+
    # DataDirectory[14] (CLR runtime header) at PE+248
    struct.pack_into("<II", buf, 0x80 + 248, 0x2008, 0x48)
    path.write_bytes(bytes(buf))


class TestV420Features(unittest.TestCase):
    def test_v420_pm_probe_v22_smc_and_governor_capture_scripts(self):
        with tempfile.TemporaryDirectory() as td:
            bin_p = Path(td) / "pm-probe"
            out_j = Path(td) / "fp.json"
            subprocess.run(
                ["gcc", "-O2", "-Wall", "-Wextra", "-Werror", str(REPO_ROOT / "guest/pm-probe.c"), "-o", str(bin_p), "-lm"],
                check=True,
                capture_output=True,
            )
            subprocess.run(
                [str(bin_p), "--out", str(out_j), "--ports-dir", td, "--duration-ms", "50", "--skip-io"],
                check=True,
                timeout=20,
            )
            fp = json.loads(out_j.read_text(encoding="utf-8"))
            self.assertEqual(fp["probe_version"], "pm-probe-2.2")
            c0 = fp["cpu_clusters"][0]
            self.assertIn("smc_kops", c0)
            self.assertGreaterEqual(c0["smc_kops"], 0.0)
            self.assertIn("scaling_governor", c0)
            self.assertIn("scaling_cur_freq_mhz", c0)

        cap_sh = (REPO_ROOT / "host/capture-fingerprint.sh").read_text(encoding="utf-8")
        prb_sh = (REPO_ROOT / "host/build-probe-port.sh").read_text(encoding="utf-8")
        for txt in (cap_sh, prb_sh):
            self.assertIn("scaling_governor", txt)
            self.assertIn("echo performance", txt)
            self.assertIn("pm_gov_backup", txt)

    def test_v420_tcg_smc_jit_bias_and_aot_mono_helper(self):
        raw_jit = (
            "gen code size       553200000/2047700000\n"
            "TB count            1037549\n"
            "TB flush count      0\n"
            "TB invalidate count 53351\n"
            "TLB full flushes    0\n"
            "TLB partial flushes 100\n"
            "TLB elided flushes  500\n"
        )
        g_base = {"ts_epoch": 1000.0, "tb_invalidate_count": 34443}
        jit = glstats_mod.parse_qmp_jit_info(raw_jit, gameplay_baseline=g_base, now_epoch=1177.2)
        self.assertTrue(jit["tcg_smc_jit_bias"])
        self.assertGreater(jit["tb_invalidate_per_sec_gameplay"], 100.0)
        self.assertIn("TCG_SMC_JIT_BIAS", jit["smc_bias_warning"])

        est = glstats_mod.estimate_hw_fps(
            {"avg": 11.0, "last": 11.0},
            {"fidelity_ratio": 0.378, "fidelity_1t": 0.578, "fidelity_mt": 0.378, "hw_fps_scale_aot": 2.65, "hw_fps_scale_jit": 3.11},
            proc_cpu_pct=143.0,
            tcg_jit=jit,
        )
        assert est
        self.assertTrue(est["tcg_smc_jit_bias"])
        self.assertIn("TCG_SMC_JIT_BIAS", est["note"])

        hints = glstats_mod.build_remediation_hints(tcg_jit=jit)
        codes = {h["code"]: h["action"] for h in hints}
        self.assertIn("TCG_SMC_JIT_BIAS", codes)
        self.assertIn("aot-mono-port.sh", codes["TCG_SMC_JIT_BIAS"])

        # Test host/aot-mono-port.sh --dry-run discovery of managed PE vs unmanaged files
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            _make_minimal_managed_pe(pdir / "Game.dll")
            (pdir / "native_unmanaged.dll").write_bytes(b"\x7fELF" + b"\x00" * 128)
            proc = subprocess.run(
                [str(REPO_ROOT / "host/aot-mono-port.sh"), str(pdir), "--dry-run"],
                capture_output=True, text=True, check=True,
            )
            res = json.loads(proc.stdout)
            self.assertTrue(res["ok"])
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["assemblies"], ["Game.dll"])

    def test_v420_mcp_package_and_transactional_patch_routing(self):
        self.assertEqual(len(mcp.TOOLS), 16)
        mcp_src = (REPO_ROOT / "mcp/portmaster_bench_mcp.py").read_text(encoding="utf-8")
        self.assertRegex(mcp.MCP_SERVER_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(x) for x in mcp.MCP_SERVER_VERSION.split(".")), (4, 20, 0))

        with tempfile.TemporaryDirectory() as td:
            td_p = Path(td)
            stage = td_p / "stage"
            pdir = _make_clean_port(stage, rtr=False)
            (pdir / "data.win").write_bytes(b"FORM" + b"\x00" * 32)
            (pdir / "optimize.manifest.json").write_text("{}\n", encoding="utf-8")
            out_zip = td_p / "release.zip"

            # 1. pm_lint_port with package_zip blocks non-RTR asset leak
            r_leak = mcp.call_lint_port({"source_path": str(stage), "package_zip": True, "output_zip": str(out_zip)})
            j_leak = json.loads(r_leak["content"][0]["text"])
            self.assertEqual(j_leak["package"]["error_code"], "NON_RTR_ASSET_LEAK_ERROR")
            self.assertFalse(out_zip.exists())

            # Remove leaked asset -> succeeds and strips optimize.manifest.json
            (pdir / "data.win").unlink()
            r_ok = mcp.call_lint_port({"source_path": str(stage), "package_zip": True, "output_zip": str(out_zip)})
            j_ok = json.loads(r_ok["content"][0]["text"])
            self.assertTrue(j_ok["package"]["ok"])
            self.assertTrue(out_zip.is_file())
            with zipfile.ZipFile(out_zip, "r") as zf:
                self.assertNotIn("myport/optimize.manifest.json", zf.namelist())

            # 2. pm_decompile_target transactional native ELF patch (apply -> status -> revert)
            elf_c = td_p / "dummy.c"
            elf_bin = pdir / "dummy_elf"
            elf_c.write_text("int main(void) { return 0; }\n", encoding="utf-8")
            subprocess.run(["gcc", "-O2", str(elf_c), "-o", str(elf_bin)], check=True)
            raw_before = elf_bin.read_bytes()
            # Pick a 4-byte aligned offset inside the binary
            off = 0x100
            orig_4 = raw_before[off : off + 4].hex()
            new_4 = "90909090" if orig_4 != "90909090" else "90909091"

            r_apply = mcp.call_decompile_target({
                "port_dir": str(stage),
                "target": f"dummy_elf@{hex(off)}",
                "patch_action": "apply",
                "patch_orig_hex": orig_4,
                "patch_hex": new_4,
                "patch_reason": "test mcp patch",
            })
            j_apply = json.loads(r_apply["content"][0]["text"])
            self.assertTrue(j_apply["ok"], j_apply)
            self.assertEqual(j_apply["backend"], "patch-elf")
            self.assertEqual(elf_bin.read_bytes()[off : off + 4].hex(), new_4)

            r_stat = mcp.call_decompile_target({
                "port_dir": str(stage),
                "target": "dummy_elf",
                "patch_action": "status",
            })
            j_stat = json.loads(r_stat["content"][0]["text"])
            self.assertTrue(j_stat["ok"])
            self.assertEqual(j_stat["active_count"], 1)
            self.assertTrue(j_stat["has_backup_orig"])

            r_rev = mcp.call_decompile_target({
                "port_dir": str(stage),
                "target": "dummy_elf",
                "patch_action": "revert",
            })
            j_rev = json.loads(r_rev["content"][0]["text"])
            self.assertTrue(j_rev["ok"])
            self.assertEqual(elf_bin.read_bytes(), raw_before)

            # 3. Managed .NET status routing
            dll_p = pdir / "Assembly-CSharp.dll"
            _make_minimal_managed_pe(dll_p)
            r_mstat = mcp.call_decompile_target({
                "port_dir": str(stage),
                "target": "Assembly-CSharp.dll::Game.Steam.Init",
                "patch_action": "status",
            })
            j_mstat = json.loads(r_mstat["content"][0]["text"])
            self.assertTrue(j_mstat["ok"])
            self.assertEqual(j_mstat["backend"], "mono-il-patcher")
            self.assertFalse(j_mstat["has_backup_orig"])

    def test_v420_optimize_port_assets_transactional_and_revert(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            love_p = root / "game.love"
            with zipfile.ZipFile(love_p, "w") as zf:
                zf.writestr("main.lua", b"\x1bLJ\x01\x04dummy")
                zf.writestr(
                    "conf.lua",
                    "function love.conf(t)\n  t.window.width = 1920\n  t.window.height = 1080\n  t.window.resizable = false\nend\n",
                )
            big_png = root / "atlas_big.png"
            Image.new("RGBA", (512, 256), (10, 20, 30, 255)).save(big_png)
            shot_png = root / "screenshot.png"
            Image.new("RGB", (640, 480), (40, 50, 60)).save(shot_png)

            proc = subprocess.run(
                [
                    sys.executable, str(REPO_ROOT / "host/optimize-port-assets.py"),
                    str(root), "--fix-love", "--downscale-tex", "256",
                ],
                capture_output=True, text=True, check=True,
            )
            res = json.loads(proc.stdout)
            self.assertTrue(res["ok"])
            self.assertEqual(res["modified_count"], 2)
            self.assertIn("LOVE_LUAJIT_BYTECODE_RISK", "\n".join(res["warnings"]))

            with zipfile.ZipFile(love_p, "r") as zf:
                conf_after = zf.read("conf.lua").decode("utf-8")
            self.assertIn("t.window.width = 1280", conf_after)
            self.assertIn("t.window.height = 720", conf_after)
            self.assertIn("t.window.resizable = true", conf_after)
            with Image.open(big_png) as im:
                self.assertEqual(im.size, (256, 128))
            with Image.open(shot_png) as im:
                self.assertEqual(im.size, (640, 480))  # PortMaster screenshot untouched!

            # Transactional revert restores both .love and atlas_big.png completely
            proc_rev = subprocess.run(
                [sys.executable, str(REPO_ROOT / "host/optimize-port-assets.py"), str(root), "--revert"],
                capture_output=True, text=True, check=True,
            )
            rev = json.loads(proc_rev.stdout)
            self.assertTrue(rev["ok"])
            self.assertEqual(rev["reverted_count"], 2)
            with zipfile.ZipFile(love_p, "r") as zf:
                conf_restored = zf.read("conf.lua").decode("utf-8")
            self.assertIn("t.window.width = 1920", conf_restored)
            self.assertIn("t.window.resizable = false", conf_restored)
            with Image.open(big_png) as im:
                self.assertEqual(im.size, (512, 256))

    def test_v420_corpus_alsa_assertions_and_ci_dotnet_build(self):
        bc = (REPO_ROOT / "host/build-golden-corpus.sh").read_text(encoding="utf-8")
        rc = (REPO_ROOT / "host/run-golden-corpus.sh").read_text(encoding="utf-8")
        ci = (REPO_ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
        self.assertIn('dlsym(RTLD_DEFAULT, "snd_pcm_open")', bc)
        self.assertIn('fn_pcm_open(&pcm, "hw:0,0", 0, 0)', bc)
        self.assertIn("alsa_small_period_risk", rc)
        self.assertIn("input_fds_open", rc)
        self.assertIn("actions/setup-dotnet@v4", ci)
        self.assertIn("dotnet build port-shims/mono-il-patcher/MonoIlPatcher.csproj", ci)


if __name__ == "__main__":
    unittest.main()
