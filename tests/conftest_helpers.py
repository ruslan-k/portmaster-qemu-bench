"""Shared test helpers and dynamic loaders for PortMaster QEMU Bench test modules."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "mcp") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "mcp"))

import decompile_target  # noqa: E402,F401
import lint_port  # noqa: E402,F401
import portmaster_bench_mcp as mcp  # noqa: E402,F401


def _load_script(name: str, rel_path: str):
    spec = importlib.util.spec_from_file_location(name, REPO_ROOT / rel_path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


analyze_media = _load_script("analyze_media", "host/analyze-media.py")
calibrate_slot = _load_script("calibrate_slot", "host/calibrate-slot.py")
