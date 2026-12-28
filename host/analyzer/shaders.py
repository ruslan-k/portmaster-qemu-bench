"""GLES/Mali shader validation (`malioc` / `glslangValidator`) and runtime failed-shader dump collector."""
from __future__ import annotations

import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
from pathlib import Path

# Official Khronos SPIR-V opcodes & GLSL.std.450 extended instruction IDs for Mali TBDR cost analysis
_SPV_MAGIC = 0x07230203
_SPV_OP_EXT_INST_IMPORT = 11
_SPV_OP_EXT_INST = 12
_SPV_OP_ENTRY_POINT = 15
_SPV_OP_DECORATE = 71
_SPV_OP_MEMBER_DECORATE = 72
_SPV_DECORATION_RELAXED_PRECISION = 0
_SPV_OP_LOOP_MERGE = 246
_SPV_OP_KILL = 252
_SPV_OP_DEMOTE = 238

_SPV_EXEC_MODELS = {
    0: "vertex",
    1: "tess_control",
    2: "tess_eval",
    3: "geometry",
    4: "fragment",
    5: "compute",
    6: "kernel",
}

_SPV_IMAGE_SAMPLE_OPS = frozenset({87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97})
_SPV_FLOAT_ALU_OPS = frozenset({127, 129, 131, 133, 136, 139, 141, 142, 143, 144, 145, 146, 148})
_GLSL_STD450_HEAVY_OPS = frozenset({13, 14, 15, 16, 17, 18, 19, 20, 21, 25, 26, 27, 28, 29, 30, 31, 32})


def analyze_spirv_bytes(spv_bytes: bytes, label: str, target_core: str = "Mali-G31") -> dict:
    """Lightweight pure-Python binary SPIR-V static analyzer estimating Mali TBDR shader cost without malioc."""
    out = {
        "shader": label,
        "valid_spirv": False,
        "tex_samples": 0,
        "loops": 0,
        "transcendentals": 0,
        "has_discard": False,
        "fp16_ops": 0,
        "fp32_ops": 0,
        "fp16_ratio": 0.0,
        "est_mali_cost": 0.0,
        "heavy_risk": False,
        "reasons": [],
    }
    if len(spv_bytes) < 20 or (len(spv_bytes) % 4) != 0:
        return out
    magic = struct.unpack_from("<I", spv_bytes, 0)[0]
    endian = "<" if magic == _SPV_MAGIC else (">" if struct.unpack_from(">I", spv_bytes, 0)[0] == _SPV_MAGIC else "")
    if not endian:
        return out

    nwords = len(spv_bytes) // 4
    words = struct.unpack(f"{endian}{nwords}I", spv_bytes)
    out["valid_spirv"] = True

    # Pass 1: collect OpEntryPoint execution model, GLSL.std.450 import IDs & RelaxedPrecision decorations
    exec_model = ""
    glsl_ext_ids: set[int] = set()
    relaxed_ids: set[int] = set()
    insts: list[tuple[int, int, int]] = []
    idx = 5
    while idx < nwords:
        w0 = words[idx]
        wcnt = w0 >> 16
        op = w0 & 0xFFFF
        if wcnt <= 0 or idx + wcnt > nwords:
            break
        insts.append((op, idx, wcnt))
        if op == _SPV_OP_ENTRY_POINT and wcnt >= 3:
            em = _SPV_EXEC_MODELS.get(words[idx + 1], "")
            if em == "fragment" or not exec_model:
                exec_model = em
        elif op == _SPV_OP_EXT_INST_IMPORT and wcnt >= 3:
            res_id = words[idx + 1]
            raw_str = struct.pack(f"{endian}{wcnt - 2}I", *words[idx + 2 : idx + wcnt])
            name = raw_str.split(b"\x00", 1)[0].decode("ascii", errors="ignore")
            if name == "GLSL.std.450":
                glsl_ext_ids.add(res_id)
        elif op == _SPV_OP_DECORATE and wcnt >= 3:
            if words[idx + 2] == _SPV_DECORATION_RELAXED_PRECISION:
                relaxed_ids.add(words[idx + 1])
        idx += wcnt

    # Pass 2: count Mali-sensitive operations
    tex_samples = 0
    loops = 0
    transcendentals = 0
    has_discard = False
    fp16_ops = 0
    fp32_ops = 0

    for op, pos, wcnt in insts:
        if op in _SPV_IMAGE_SAMPLE_OPS:
            tex_samples += 1
        elif op == _SPV_OP_LOOP_MERGE:
            loops += 1
        elif op in (_SPV_OP_KILL, _SPV_OP_DEMOTE):
            has_discard = True
        elif op == _SPV_OP_EXT_INST and wcnt >= 5:
            if words[pos + 3] in glsl_ext_ids and words[pos + 4] in _GLSL_STD450_HEAVY_OPS:
                transcendentals += 1
                res_id = words[pos + 2]
                if res_id in relaxed_ids:
                    fp16_ops += 1
                else:
                    fp32_ops += 1
        elif op in _SPV_FLOAT_ALU_OPS and wcnt >= 3:
            res_id = words[pos + 2]
            if res_id in relaxed_ids:
                fp16_ops += 1
            else:
                fp32_ops += 1

    tot_fp = fp16_ops + fp32_ops
    fp16_ratio = round(fp16_ops / tot_fp, 3) if tot_fp > 0 else 0.0
    cost = round(
        tex_samples * 4.0
        + transcendentals * 4.0
        + loops * 12.0
        + (fp32_ops * 1.0 + fp16_ops * 0.5) * 0.5
        + (6.0 if has_discard else 0.0),
        1,
    )
    is_frag = (exec_model == "fragment") or label.endswith(".frag") or label.endswith(":frag")
    cost_budget = 36.0 if "G31" in (target_core or "") else 48.0
    reasons: list[str] = []
    if is_frag:
        if tex_samples >= 8:
            reasons.append(f"high_tex_samples({tex_samples})")
        if loops >= 2 or (loops >= 1 and tex_samples >= 3):
            reasons.append(f"frag_loop(loops={loops},tex={tex_samples})")
        if transcendentals >= 6:
            reasons.append(f"heavy_transcendentals({transcendentals})")
        if has_discard and (tex_samples >= 4 or loops >= 1 or cost >= 24.0):
            reasons.append("discard_disables_early_z")
        if fp32_ops >= 24 and fp16_ratio < 0.25:
            reasons.append(f"highp_fp32_dominant(fp16={int(fp16_ratio * 100)}%)")
        if cost >= cost_budget and not reasons:
            reasons.append(f"cost({cost})>=budget({cost_budget})")

    out.update({
        "execution_model": exec_model or ("fragment" if is_frag else "unknown"),
        "tex_samples": tex_samples,
        "loops": loops,
        "transcendentals": transcendentals,
        "has_discard": has_discard,
        "fp16_ops": fp16_ops,
        "fp32_ops": fp32_ops,
        "fp16_ratio": fp16_ratio,
        "est_mali_cost": cost,
        "heavy_risk": bool(reasons),
        "reasons": reasons,
    })
    return out


def _extract_shader_stages(shader_dir: Path, tmp_dir: Path) -> list[tuple[str, Path]]:
    stages: list[tuple[str, Path]] = []
    if not shader_dir.is_dir():
        return stages
    for p in sorted(shader_dir.iterdir()):
        if not p.is_file():
            continue
        if p.suffix in (".vert", ".frag", ".spv"):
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


def _prepare_spirv_frag_source(src_txt: str) -> str:
    """Adapt GLSL ES 1.00 / 3.00 fragment shaders to #version 310 es for glslangValidator SPIR-V complexity analysis."""
    m = re.search(r"^\s*#version\s+(\d+)(\s+\w+)?", src_txt, re.MULTILINE)
    if m:
        ver_num = int(m.group(1))
        prof = (m.group(2) or "").strip().lower()
        if prof == "es" and ver_num == 300:
            return re.sub(r"^(\s*#version\s+)300(\s+es\b)", r"\g<1>310\2", src_txt, count=1, flags=re.MULTILINE)
        if ver_num == 100:
            out = re.sub(r"^\s*#version\s+100\b[^\n]*", "#version 310 es", src_txt, count=1, flags=re.MULTILINE)
            out = re.sub(r"\bvarying\b", "in", out)
            out = re.sub(r"\btexture2D\s*\(", "texture(", out)
            out = re.sub(r"\btextureCube\s*\(", "texture(", out)
            if "gl_FragColor" in out:
                out = re.sub(r"(#version\s+310\s+es\s*\n)", r"\1out vec4 _pm_gl_FragColor;\n", out, count=1)
                out = re.sub(r"\bgl_FragColor\b", "_pm_gl_FragColor", out)
            return out
        return src_txt
    # No #version directive -> implicit GLSL ES 1.00
    out = "#version 310 es\nprecision mediump float;\n" + src_txt
    out = re.sub(r"\bvarying\b", "in", out)
    out = re.sub(r"\btexture2D\s*\(", "texture(", out)
    if "gl_FragColor" in out:
        out = out.replace("#version 310 es\n", "#version 310 es\nout vec4 _pm_gl_FragColor;\n", 1)
        out = re.sub(r"\bgl_FragColor\b", "_pm_gl_FragColor", out)
    return out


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
        validator = "spirv-only"

    errors = len(runtime_failed)
    checked = 0
    diag_lines: list[str] = list(rt_diag)
    heavy_frags: list[dict] = []
    spilling: list[str] = []
    spirv_heavy: list[dict] = []
    spirv_analyzed = 0
    with tempfile.TemporaryDirectory(prefix="pm-shdr-") as tmp:
        tmp_p = Path(tmp)
        stages = _extract_shader_stages(shader_dir, tmp_p)
        for label, spath in stages:
            if label.startswith("failed_shader_"):
                continue
            if spath.suffix == ".spv":
                checked += 1
                spv_info = analyze_spirv_bytes(spath.read_bytes(), label, target_core=target)
                if spv_info["valid_spirv"]:
                    spirv_analyzed += 1
                    if spv_info["heavy_risk"]:
                        spirv_heavy.append({
                            "shader": label,
                            "execution_model": spv_info.get("execution_model", "fragment"),
                            "tex_samples": spv_info["tex_samples"],
                            "loops": spv_info["loops"],
                            "transcendentals": spv_info["transcendentals"],
                            "has_discard": spv_info["has_discard"],
                            "fp16_ratio": spv_info["fp16_ratio"],
                            "est_mali_cost": spv_info["est_mali_cost"],
                            "reasons": spv_info["reasons"],
                        })
                continue
            if validator == "spirv-only":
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
            elif validator == "glslangValidator" and (label.endswith(".frag") or label.endswith(":frag")):
                spv_out = tmp_p / f"spv_{checked}.spv"
                spv_src = tmp_p / f"spv_{checked}.frag"
                try:
                    spv_src.write_text(_prepare_spirv_frag_source(spath.read_text(errors="replace")), encoding="utf-8")
                except OSError:
                    spv_src = spath
                spv_ok = False
                for gflag in ("-G", "-V"):
                    spv_res = subprocess.run(
                        [glslang, gflag, "--auto-map-bindings", "--auto-map-locations", "-o", str(spv_out), str(spv_src)],
                        capture_output=True, text=True, timeout=15,
                    )
                    if spv_res.returncode == 0 and spv_out.is_file():
                        spv_ok = True
                        break
                if spv_ok:
                    spv_info = analyze_spirv_bytes(spv_out.read_bytes(), label, target_core=target)
                    if spv_info["valid_spirv"]:
                        spirv_analyzed += 1
                        if spv_info["heavy_risk"]:
                            spirv_heavy.append({
                                "shader": label,
                                "tex_samples": spv_info["tex_samples"],
                                "loops": spv_info["loops"],
                                "transcendentals": spv_info["transcendentals"],
                                "has_discard": spv_info["has_discard"],
                                "fp16_ratio": spv_info["fp16_ratio"],
                                "est_mali_cost": spv_info["est_mali_cost"],
                                "reasons": spv_info["reasons"],
                            })

    return {
        "validator": "none" if (validator == "spirv-only" and spirv_analyzed == 0) else validator,
        "validator_spec": spec,
        "target_core": target,
        "shaders_checked": checked,
        "shader_errors": errors,
        "runtime_failed_shaders": runtime_failed,
        "fillrate_bottleneck_1080p_risk": len(heavy_frags) > 0,
        "heavy_fragment_shaders": heavy_frags[:15],
        "stack_spilling_shaders": spilling[:15],
        "spirv_analyzed_count": spirv_analyzed,
        "mali_heavy_shader_risk": len(spirv_heavy) > 0,
        "spirv_heavy_shaders": spirv_heavy[:15],
        "diagnostics": "\n".join(diag_lines[:20]),
    }
