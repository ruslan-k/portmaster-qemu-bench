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

class TestMcpSchemaAndValidation(unittest.TestCase):
    def test_all_tools_use_device_agnostic_pm_prefix(self):
        names = [t["name"] for t in mcp.TOOLS]
        self.assertEqual(len(names), 16)
        self.assertIn("pm_calibrate_profile", names)
        self.assertIn("pm_session_replay", names)
        self.assertIn("pm_bench_matrix", names)
        self.assertIn("pm_decompile_target", names)
        self.assertNotIn("pm_inspect_frame_passes", names)
        self.assertNotIn("pm_debug_hang", names)
        inspect_kinds = next(t for t in mcp.TOOLS if t["name"] == "pm_session_inspect")["inputSchema"]["properties"]["kind"]["enum"]
        self.assertIn("passes", inspect_kinds)
        self.assertIn("hang", inspect_kinds)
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



if __name__ == '__main__':
    unittest.main()
