"""GLES/Mali shader validation (`malioc` / `glslangValidator`) and runtime failed-shader dump collector."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def _extract_shader_stages(shader_dir: Path, tmp_dir: Path) -> list[tuple[str, Path]]:
    stages: list[tuple[str, Path]] = []
    if not shader_dir.is_dir():
        return stages
    for p in sorted(shader_dir.iterdir()):
        if not p.is_file():
            continue
        if p.suffix in (".vert", ".frag"):
            stages.append((p.name, p))
        elif p.suffix == ".shader_test":
            text = p.read_text(errors="replace")
            for header, ext in (("[vertex shader]", ".vert"), ("[fragment shader]", ".frag")):
                idx = text.find(header)
                if idx == -1:
                    continue
                body = text[idx + len(header):]
                next_sec = re.search(r"^\[[^\]]+\]", body, re.MULTILINE)
                if next_sec:
                    body = body[: next_sec.start()]
                body = body.strip()
                if not body:
                    continue
                out_path = tmp_dir / f"{p.stem}{ext}"
                out_path.write_text(body + "\n")
                stages.append((f"{p.name}:{ext[1:]}", out_path))
    return stages


def parse_malioc_json(raw_json: str, label: str, max_frag_cycles: float = 0.0) -> dict:
    """Parse `malioc --format json` output for cycle budget, 1080p fillrate bottleneck & stack spilling."""
    info = {
        "label": label,
        "longest_path_cycles": None,
        "shortest_path_cycles": None,
        "total_cycles": None,
        "has_stack_spilling": False,
        "fillrate_risk": False,
    }
    try:
        doc = json.loads(raw_json)
    except Exception:
        return info

    shaders = doc.get("shaders") or []
    for sh in shaders:
        variants = sh.get("variants") or [sh]
        for var in variants:
            perf = var.get("performance") or {}
            for key in ("longest_path_cycles", "shortest_path_cycles", "total_cycles"):
                val = perf.get(key)
                if isinstance(val, dict):
                    nums = [float(v) for v in val.get("cycle_count", []) if isinstance(v, (int, float))]
                    if nums:
                        val = max(nums)
                    else:
                        bound = val.get("total")
                        val = float(bound) if isinstance(bound, (int, float)) else None
                if isinstance(val, (int, float)):
                    cur = info[key]
                    info[key] = max(cur, float(val)) if cur is not None else float(val)

            props = var.get("properties") or []
            for prop in props:
                if prop.get("name") == "has_stack_spilling" and prop.get("value") is True:
                    info["has_stack_spilling"] = True
            if var.get("has_stack_spilling") is True:
                info["has_stack_spilling"] = True

    is_frag = label.endswith(".frag") or label.endswith(":frag")
    peak_cycles = max(
        [c for c in (info["longest_path_cycles"], info["total_cycles"]) if c is not None],
        default=0.0,
    )
    if is_frag and max_frag_cycles > 0 and peak_cycles > max_frag_cycles:
        info["fillrate_risk"] = True
    return info


def _collect_runtime_failed_shaders(shader_dir: Path) -> list[dict]:
    """Read pm-glstats cold-path failed_shader_*.err.txt / failed_program_*.err.txt dumps."""
    if not shader_dir.is_dir():
        return []
    out: list[dict] = []
    for err_file in sorted(shader_dir.glob("failed_*.err.txt"))[:20]:
        try:
            raw = err_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta_part, _, log_part = raw.partition("--- INFO LOG ---")
        entry: dict = {"file": err_file.name, "info_log": log_part.strip()[:1200]}
        for line in meta_part.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                entry[k.strip()] = v.strip()
        src_name = entry.get("source_file")
        if src_name:
            src_path = shader_dir / src_name
            if src_path.is_file():
                try:
                    entry["source_preview"] = src_path.read_text(encoding="utf-8", errors="replace")[:1600]
                except OSError:
                    pass
        out.append(entry)
    return out


def _find_shader_tool(name: str) -> str | None:
    hit = shutil.which(name)
    if hit:
        return hit
    for d in (
        Path.home() / ".local" / "bin",
        Path.home() / "r36s-bench" / "bin",
        Path.home() / "pm-bench" / "bin",
        Path("/usr/local/bin"),
    ):
        cand = d / name
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def analyze_shaders(
    shader_dir_str: str,
    validator_spec: str = "malioc:Mali-G31",
    max_frag_cycles: float = 0.0,
) -> dict:
    """Validate captured guest GLES shaders according to profile SHADER_VALIDATOR spec."""
    spec = (validator_spec or "none").strip()
    shader_dir = Path(shader_dir_str)
    runtime_failed = _collect_runtime_failed_shaders(shader_dir)
    rt_diag = [
        f"[runtime:{rf.get('kind', 'err')}:{rf.get('file')}] caller={rf.get('caller', '?')} | {rf.get('info_log', '').splitlines()[0] if rf.get('info_log') else 'compile/link failed'}"
        for rf in runtime_failed
    ]

    if spec.lower() == "none":
        return {
            "validator": "none",
            "validator_spec": spec,
            "target_core": "",
            "shaders_checked": 0,
            "shader_errors": len(runtime_failed),
            "runtime_failed_shaders": runtime_failed,
            "fillrate_bottleneck_1080p_risk": False,
            "heavy_fragment_shaders": [],
            "stack_spilling_shaders": [],
            "diagnostics": "\n".join(rt_diag[:20]),
        }

    if ":" in spec:
        kind, target = spec.split(":", 1)
    elif spec.lower().startswith("mali"):
        kind, target = "malioc", spec
    else:
        kind, target = spec.lower(), ""

    malioc = _find_shader_tool("malioc")
    glslang = _find_shader_tool("glslangValidator")

    if kind == "malioc" and malioc:
        validator = "malioc"
    elif kind in ("malioc", "glslang") and glslang:
        validator = "glslangValidator"
    else:
        return {
            "validator": "none",
            "validator_spec": spec,
            "target_core": target,
            "shaders_checked": 0,
            "shader_errors": len(runtime_failed),
            "runtime_failed_shaders": runtime_failed,
            "fillrate_bottleneck_1080p_risk": False,
            "heavy_fragment_shaders": [],
            "stack_spilling_shaders": [],
            "diagnostics": "\n".join(rt_diag[:20]),
        }

    errors = len(runtime_failed)
    checked = 0
    diag_lines: list[str] = list(rt_diag)
    heavy_frags: list[dict] = []
    spilling: list[str] = []
    with tempfile.TemporaryDirectory(prefix="pm-shdr-") as tmp:
        stages = _extract_shader_stages(shader_dir, Path(tmp))
        for label, spath in stages:
            if label.startswith("failed_shader_"):
                continue
            checked += 1
            if kind == "glslang" and target == "es":
                src_txt = spath.read_text(errors="replace")
                vm = re.search(r"^\s*#version\s+(\d+)(\s+\w+)?", src_txt, re.MULTILINE)
                if vm:
                    ver_num = int(vm.group(1))
                    profile_kw = (vm.group(2) or "").strip().lower()
                    if ver_num != 100 and profile_kw != "es":
                        errors += 1
                        diag_lines.append(f"[{label}] Non-ES #version {ver_num} {profile_kw} rejected in strict glslang:es mode")
                        continue
            if validator == "malioc":
                cmd = [malioc, "--core", target or "Mali-G31", "--format", "json", str(spath)]
            else:
                cmd = [glslang, str(spath)]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
            if res.returncode != 0:
                errors += 1
                msg = (res.stdout + "\n" + res.stderr).strip().splitlines()[:6]
                diag_lines.append(f"[{label}] " + " | ".join(msg))
            elif validator == "malioc":
                m_info = parse_malioc_json(res.stdout, label, max_frag_cycles=max_frag_cycles)
                if m_info["has_stack_spilling"]:
                    spilling.append(label)
                if m_info["fillrate_risk"]:
                    heavy_frags.append({
                        "shader": label,
                        "longest_path_cycles": m_info["longest_path_cycles"],
                        "total_cycles": m_info["total_cycles"],
                        "budget_cycles": max_frag_cycles,
                    })

    return {
        "validator": validator,
        "validator_spec": spec,
        "target_core": target,
        "shaders_checked": checked,
        "shader_errors": errors,
        "runtime_failed_shaders": runtime_failed,
        "fillrate_bottleneck_1080p_risk": len(heavy_frags) > 0,
        "heavy_fragment_shaders": heavy_frags[:15],
        "stack_spilling_shaders": spilling[:15],
        "diagnostics": "\n".join(diag_lines[:20]),
    }
