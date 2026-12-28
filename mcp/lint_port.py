#!/usr/bin/env python3
"""Fast pre-flight PortMaster package linter (modular facade over mcp/linter/)."""
import json
import re
import sys
from pathlib import Path

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

from linter.autofix import _safe_resolve_under, autofix_port_dir  # noqa: E402,F401
from linter.elf_abi import (  # noqa: E402,F401
    _fmt_ver,
    _parse_ver_tuple,
    inspect_elf_verneed,
    parse_elf_symbol_versions,
    read_png_jpeg_dims,
    resolve_profile_max_glibc,
)
from linter.scripts_meta import (  # noqa: E402,F401
    _CFW_BASE_SYSTEM_LIBS_RE,
    _HARDCODED_SD_PATH_RE,
    _PORTMASTER_VALID_GENRES,
    _PORTMASTER_VALID_REQS,
    _audit_gptokeyb_script,
    _audit_hardcoded_sd_paths,
    _audit_muos_portability,
    _audit_portmaster_pr_metadata,
    _find_case_insensitive_rel,
    _join_sh_continuations,
    _strip_sh_comment,
    lint_port_dir,
)

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print(json.dumps({"ok": False, "errors": ["Usage: lint_port.py <port_dir> [max_glibc_or_profile]"]}))
        sys.exit(1)
    arg2 = sys.argv[2] if len(sys.argv) >= 3 else None
    if arg2 and re.match(r"^\d+\.\d+", arg2):
        res = lint_port_dir(sys.argv[1], max_glibc=arg2)
    else:
        res = lint_port_dir(sys.argv[1], profile=arg2)
    print(json.dumps(res, ensure_ascii=False, indent=2))
