#!/usr/bin/env python3
"""Unit & native C integration tests for v4.16.0 features:
- Offline SLIRP isolation (restrict=on) & NET_CALL_ATTEMPT Flight Recorder hooks (getaddrinfo / connect)
- Direct Vulkan vkCreateShaderModule binary SPIR-V capture & OpEntryPoint-aware analyze_spirv_bytes()
- Transactional verified ELF binary patcher (host/patch-elf.py) with rasm2 assembly & LIFO --revert
- PortMaster PR release metadata linter (_audit_portmaster_pr_metadata) & matrix recommend_attr_reqs()
- Cold-boot override_res (720x720 / 720x480), warm-pool boot.sig lazy auto-rotation, and official runtimes manifest
"""
import hashlib
import importlib.util
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from conftest_helpers import REPO_ROOT, analyze_media, lint_port, mcp


def _load_patch_elf():
    spec = importlib.util.spec_from_file_location("patch_elf", REPO_ROOT / "host/patch-elf.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _build_spv_with_stage(exec_model: int, num_samples: int = 5, num_loops: int = 1, with_discard: bool = True) -> bytes:
    """Build a valid binary SPIR-V module with explicit OpEntryPoint execution model (0=Vertex, 4=Fragment)."""
    words: list[int] = [0x07230203, 0x00010000, 0, 64, 0]

    def emit(op: int, *ops: int) -> None:
        words.append(((1 + len(ops)) << 16) | (op & 0xFFFF))
        words.extend(ops)

    def str_words(text: str) -> list[int]:
        raw = text.encode("utf-8") + b"\x00"
        while len(raw) % 4 != 0:
            raw += b"\x00"
        return list(struct.unpack(f"<{len(raw) // 4}I", raw))

    # OpExtInstImport %1 "GLSL.std.450"
    emit(11, 1, *str_words("GLSL.std.450"))
    # OpEntryPoint <exec_model> %2 "main"
    emit(15, exec_model, 2, *str_words("main"))
    for i in range(num_samples):
        emit(87, 3, 20 + i, 5, 6)
    for _ in range(num_loops):
        emit(246, 30, 31, 0)
    for i, op_id in enumerate((26, 13, 27)):
        emit(12, 3, 40 + i, 1, op_id, 5)
    if with_discard:
        emit(252)
    return struct.pack(f"<{len(words)}I", *words)


class TestV416Features(unittest.TestCase):
    def test_v416_offline_restrict_and_net_call_attempt_hook(self):
        start_txt = (REPO_ROOT / "host/start-slot.sh").read_text(encoding="utf-8")
        self.assertIn("restrict=on", start_txt)
        self.assertIn("PM_ALLOW_NET", start_txt)

        with tempfile.TemporaryDirectory() as td:
            so_path = Path(td) / "pm-glstats.so"
            app_bin = Path(td) / "net_probe"
            stats_dir = Path(td) / "stats"
            stats_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest/pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            app_c = Path(td) / "net_probe.c"
            app_c.write_text(
                "#include <arpa/inet.h>\n"
                "#include <fcntl.h>\n"
                "#include <netdb.h>\n"
                "#include <sys/socket.h>\n"
                "#include <unistd.h>\n"
                "int main(void) {\n"
                "  struct addrinfo *res = NULL;\n"
                "  /* Loopback must be ignored */\n"
                "  if (getaddrinfo(\"127.0.0.1\", \"80\", NULL, &res) == 0 && res) freeaddrinfo(res);\n"
                "  /* External DNS attempt (recorded) */\n"
                "  res = NULL;\n"
                "  if (getaddrinfo(\"telemetry.example.invalid\", \"443\", NULL, &res) == 0 && res) freeaddrinfo(res);\n"
                "  /* Non-blocking external IPv4 connect attempt (recorded) */\n"
                "  int fd = socket(AF_INET, SOCK_STREAM | SOCK_NONBLOCK, 0);\n"
                "  if (fd >= 0) {\n"
                "    struct sockaddr_in sin = {0};\n"
                "    sin.sin_family = AF_INET;\n"
                "    sin.sin_port = htons(443);\n"
                "    inet_pton(AF_INET, \"192.0.2.1\", &sin.sin_addr);\n"
                "    (void)connect(fd, (struct sockaddr *)&sin, sizeof(sin));\n"
                "    close(fd);\n"
                "  }\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-O1", str(app_c), "-o", str(app_bin)], check=True)
            env = {**os.environ, "LD_PRELOAD": str(so_path), "PM_GLSTATS_DIR": str(stats_dir)}
            subprocess.run([str(app_bin)], env=env, check=True)

            sfiles = list(stats_dir.glob("stats.*.json"))
            self.assertEqual(len(sfiles), 1)
            raw = sfiles[0].read_text(encoding="utf-8")
            doc = json.loads(raw)
            self.assertEqual(doc["net_call_attempts"], 2)
            fr = doc.get("flight_recorder") or []
            net_ev = [e for e in fr if e.get("kind") == "NET_CALL_ATTEMPT"]
            self.assertEqual(len(net_ev), 2, fr)
            self.assertTrue(any("telemetry.example.invalid" in e.get("detail", "") for e in net_ev))
            self.assertTrue(any("192.0.2.1:443" in e.get("detail", "") for e in net_ev))

            parsed = analyze_media.parse_glstats(raw, mali_core="Mali-G31")
            self.assertIsNotNone(parsed)
            self.assertTrue(parsed["net_call_offline_risk"])
            self.assertEqual(parsed["net_call_attempts"], 2)
            hints = analyze_media.build_remediation_hints(gl_stats=parsed)
            self.assertIn("NET_CALL_OFFLINE_RISK", [h["code"] for h in hints])

    def test_v416_vk_create_shader_module_direct_spirv_analysis(self):
        frag_spv = _build_spv_with_stage(exec_model=4, num_samples=5, num_loops=1, with_discard=True)
        vert_spv = _build_spv_with_stage(exec_model=0, num_samples=5, num_loops=1, with_discard=False)

        with tempfile.TemporaryDirectory() as td:
            so_path = Path(td) / "pm-glstats.so"
            vk_so = Path(td) / "libvulkan.so.1"
            app_bin = Path(td) / "vk_spv_app"
            stats_dir = Path(td) / "stats"
            sh_dir = Path(td) / "shaders"
            stats_dir.mkdir()
            sh_dir.mkdir()

            subprocess.run(
                ["gcc", "-shared", "-fPIC", "-O2", "-Wall", "-Wextra", "-Werror",
                 str(REPO_ROOT / "guest/pm-glstats.c"), "-o", str(so_path), "-ldl", "-lpthread"],
                check=True,
            )
            vk_stub = Path(td) / "vk_stub.c"
            vk_stub.write_text(
                "#include <stdint.h>\n"
                "int32_t vkCreateShaderModule(void *dev, const void *ci, const void *alloc, uint64_t *out) {\n"
                "  (void)dev; (void)ci; (void)alloc; if (out) *out = 0x1234ULL; return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", "-shared", "-fPIC", str(vk_stub), "-o", str(vk_so)], check=True)

            frag_arr = ", ".join(str(b) for b in frag_spv)
            vert_arr = ", ".join(str(b) for b in vert_spv)
            app_c = Path(td) / "vk_spv_app.c"
            app_c.write_text(
                "#include <stddef.h>\n"
                "#include <stdint.h>\n"
                "typedef struct { uint32_t sType; const void *pNext; uint32_t flags; size_t codeSize; const uint32_t *pCode; } CI;\n"
                "extern int32_t vkCreateShaderModule(void *, const CI *, const void *, uint64_t *);\n"
                f"static const uint8_t kFrag[] __attribute__((aligned(4))) = {{ {frag_arr} }};\n"
                f"static const uint8_t kVert[] __attribute__((aligned(4))) = {{ {vert_arr} }};\n"
                "int main(void) {\n"
                "  uint64_t m = 0;\n"
                "  CI c1 = {16, 0, 0, sizeof(kFrag), (const uint32_t *)kFrag};\n"
                "  CI c2 = {16, 0, 0, sizeof(kVert), (const uint32_t *)kVert};\n"
                "  vkCreateShaderModule((void*)1, &c1, 0, &m);\n"
                "  vkCreateShaderModule((void*)1, &c1, 0, &m); /* duplicate -> deduped */\n"
                "  vkCreateShaderModule((void*)1, &c2, 0, &m);\n"
                "  return 0;\n"
                "}\n",
                encoding="utf-8",
            )
            subprocess.run(["gcc", str(app_c), str(vk_so), f"-Wl,-rpath,{td}", "-o", str(app_bin)], check=True)
            env = {
                **os.environ,
                "LD_PRELOAD": str(so_path),
                "PM_GLSTATS_DIR": str(stats_dir),
                "MESA_SHADER_CAPTURE_PATH": str(sh_dir),
            }
            subprocess.run([str(app_bin)], env=env, check=True)

            spv_files = sorted(sh_dir.glob("vk_mod_*.spv"))
            self.assertEqual(len(spv_files), 2, f"Expected 2 deduplicated .spv dumps, got {spv_files}")

            sh_res = analyze_media.analyze_shaders(str(sh_dir), "malioc:Mali-G52")
            self.assertEqual(sh_res["spirv_analyzed_count"], 2)
            self.assertTrue(sh_res["mali_heavy_shader_risk"])
            self.assertEqual(len(sh_res["spirv_heavy_shaders"]), 1, "Only Fragment SPIR-V should be flagged heavy, not Vertex")
            self.assertEqual(sh_res["spirv_heavy_shaders"][0]["execution_model"], "fragment")

    def test_v416_transactional_patch_elf_apply_rasm2_and_revert(self):
        patch_elf = _load_patch_elf()
        with tempfile.TemporaryDirectory() as td:
            elf = Path(td) / "dummy_arm64.elf"
            # Minimal valid ELF64 header + 64 bytes of aligned ARM64 instructions at offset 0x40
            blob = bytearray(b"\x7fELF" + b"\x02\x01\x01" + b"\x00" * 57)
            orig_insns = bytes.fromhex("e0030091c0035fd6")  # mov x0, sp; ret
            blob.extend(orig_insns)
            blob.extend(b"\x00" * 32)
            elf.write_bytes(bytes(blob))
            sha_orig = hashlib.sha256(elf.read_bytes()).hexdigest()
            manifest = Path(td) / "patches.manifest.json"

            # Reject unaligned ARM64 offset
            bad_align = patch_elf.apply_elf_patch(str(elf), "0x42", "0091", patch_hex="1f2003d5", arch="arm64")
            self.assertFalse(bad_align["ok"])

            # Reject mismatched expected bytes
            bad_exp = patch_elf.apply_elf_patch(str(elf), "0x40", "deadbeef", patch_hex="1f2003d5", arch="arm64")
            self.assertFalse(bad_exp["ok"])

            # Dry run leaves file untouched
            dry = patch_elf.apply_elf_patch(
                str(elf), "0x40", "e0030091", patch_hex="1f2003d5", arch="arm64", dry_run=True, manifest_path=str(manifest)
            )
            self.assertTrue(dry["ok"])
            self.assertTrue(dry["dry_run"])
            self.assertEqual(hashlib.sha256(elf.read_bytes()).hexdigest(), sha_orig)
            self.assertFalse(manifest.exists())

            # Real apply (via rasm2 if installed, else explicit ARM64 NOP hex)
            use_asm = "nop" if patch_elf._find_rasm2() else None
            applied = patch_elf.apply_elf_patch(
                str(elf), "0x40", "e0030091",
                asm=use_asm,
                patch_hex=None if use_asm else "1f2003d5",
                arch="arm64",
                manifest_path=str(manifest),
                note="nop test",
            )
            self.assertTrue(applied["ok"], applied)
            self.assertEqual(applied["patch"]["new_bytes_hex"], "1f2003d5")
            self.assertTrue(Path(str(elf) + ".orig").is_file())
            self.assertEqual(elf.read_bytes()[0x40:0x44], bytes.fromhex("1f2003d5"))

            # Re-applying same expect fails cleanly (double-patch guard)
            dup = patch_elf.apply_elf_patch(
                str(elf), "0x40", "e0030091", patch_hex="1f2003d5", arch="arm64", manifest_path=str(manifest)
            )
            self.assertFalse(dup["ok"])

            # Clean LIFO revert restores exact original SHA256
            rev = patch_elf.revert_elf_patches(str(manifest))
            self.assertTrue(rev["ok"], rev)
            self.assertEqual(len(rev["reverted_ids"]), 1)
            self.assertEqual(hashlib.sha256(elf.read_bytes()).hexdigest(), sha_orig)

    def test_v416_portmaster_pr_metadata_lint_and_recommended_attr_reqs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "myport"
            (pdir / "licenses").mkdir(parents=True)
            (pdir / "licenses/LICENSE").write_text("MIT\n", encoding="utf-8")
            (root / "My Port.sh").write_text(
                "#!/bin/bash\nsource $controlfolder/control.txt\nget_controls\n"
                'export SDL_GAMECONTROLLERCONFIG="$sdl_controllerconfig"\npm_finish\n',
                encoding="utf-8",
            )
            (pdir / "port.json").write_text(
                json.dumps({
                    "version": 3,
                    "items": ["My Port.sh", "myport"],
                    "attr": {
                        "title": "My Port",
                        "genres": ["action", "invalid-genre-xyz"],
                        "reqs": ["!lowres", "unknown_flag"],
                        "rtr": False,
                        "inst": "",
                    },
                }),
                encoding="utf-8",
            )
            (pdir / "gameinfo.xml").write_text(
                "<gameList><game><path>./My Port.sh</path><image>./myport/screenshot.png</image>"
                "<desc>Hack & Slash</desc></game></gameList>\n",
                encoding="utf-8",
            )
            Image.new("RGB", (64, 64), (10, 20, 30)).save(pdir / "cover.png")

            rep = lint_port.lint_port_dir(str(root), profile="h700-muos")
            pr_warns = [w for w in rep["warnings"] if "PORTMASTER_PR_METADATA" in w]
            self.assertGreaterEqual(len(pr_warns), 5, pr_warns)

        # recommend_attr_reqs from matrix rows
        recs = mcp.recommend_attr_reqs([
            {"profile": "h700-muos", "guest_oom_killed": True, "risks": ["GUEST_OOM_KILLED"]},
            {"profile": "r36s-archr", "risks": ["VIEWPORT_CLIP_RISK"]},
            {"profile": "rgvitapro-rocknix", "risks": []},
        ])
        self.assertEqual(recs, ["power", "!lowres"])
        self.assertEqual(mcp.recommend_attr_reqs([{"profile": "h700-muos", "risks": []}]), [])

    def test_v416_override_res_boot_sig_runtimes_manifest_and_mcp_modular_split(self):
        self.assertEqual(len(mcp.TOOLS), 16)
        self.assertEqual(mcp.validate_override_res("720x720"), "720x720")
        self.assertEqual(mcp.validate_override_res("720x480"), "720x480")
        self.assertEqual(mcp.validate_override_res(""), "")
        with self.assertRaises(ValueError):
            mcp.validate_override_res("100x100")
        with self.assertRaises(ValueError):
            mcp.validate_override_res("720x720;id")

        test_port_props = next(t for t in mcp.TOOLS if t["name"] == "pm_test_port")["inputSchema"]["properties"]
        self.assertIn("override_res", test_port_props)
        mcp_src = (REPO_ROOT / "mcp/portmaster_bench_mcp.py").read_text(encoding="utf-8")
        self.assertRegex(mcp.MCP_SERVER_VERSION, r"^\d+\.\d+\.\d+$")
        self.assertGreaterEqual(tuple(int(x) for x in mcp.MCP_SERVER_VERSION.split(".")), (4, 16, 0))

        # Modular mcp/ package layout & sizes
        for rel in (
            "mcp/linter/elf_abi.py", "mcp/linter/scripts_meta.py", "mcp/linter/autofix.py",
            "mcp/server/transport.py", "mcp/server/schemas.py", "mcp/server/matrix.py", "mcp/server/handlers.py",
        ):
            p = REPO_ROOT / rel
            self.assertTrue(p.is_file(), f"Missing modular file {rel}")
            self.assertLess(p.stat().st_size, 40 * 1024, f"{rel} should stay compact (<40 KB)")

        # Official runtimes manifest + CLI --list-runtimes
        man = json.loads((REPO_ROOT / "host/runtimes-manifest.json").read_text(encoding="utf-8"))
        self.assertIn("popular", man["runtimes"])
        self.assertIn("weston_pkg_0.2.squashfs", man["runtimes"]["popular"]["includes"])
        ls_out = subprocess.run(
            [str(REPO_ROOT / "host/make-runtimes-disk.sh"), "--list-runtimes"],
            capture_output=True, text=True, check=True,
        )
        self.assertIn("popular", ls_out.stdout)

        # boot.sig & PM_OVERRIDE_RES wiring
        self.assertIn("compute_slot_boot_sig", (REPO_ROOT / "host/lib/core.sh").read_text(encoding="utf-8"))
        self.assertIn("boot.sig", (REPO_ROOT / "host/warm-poold.sh").read_text(encoding="utf-8"))
        self.assertIn("PM_OVERRIDE_RES", (REPO_ROOT / "host/start-slot.sh").read_text(encoding="utf-8"))
        self.assertIn("cmd_session_test_res", (REPO_ROOT / "host/lib/trace_replay.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
