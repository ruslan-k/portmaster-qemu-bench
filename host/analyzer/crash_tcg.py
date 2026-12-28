"""Crash dumper RVA resolver, box64 crash log parser, and QEMU TCG plugin ASLR-to-RVA resolver."""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

_PROC_MAPS_RE = re.compile(
    r"^([0-9a-fA-F]+)-([0-9a-fA-F]+)\s+(\S+)\s+([0-9a-fA-F]+)\s+\S+\s+\d+\s*(.*)$"
)

_SYS_FRAME_PREFIXES = (
    "libc.so",
    "libpthread.so",
    "libdl.so",
    "libm.so",
    "libstdc++.so",
    "libgcc_s.so",
    "ld-linux",
    "linux-vdso",
    "pm-glstats",
    "[vdso]",
    "[jit/anon]",
    "anon+",
)


def _is_app_frame(rva_str: str) -> bool:
    if not rva_str or rva_str.startswith("0x") or "+" not in rva_str:
        return False
    mod = rva_str.split("+", 1)[0].lower()
    return not any(mod.startswith(p) for p in _SYS_FRAME_PREFIXES)


def _load_maps_segments(maps_text: str) -> tuple[list[tuple[int, int, int, str]], dict[str, int]]:
    segments: list[tuple[int, int, int, str]] = []
    base_by_path: dict[str, int] = {}
    for line in maps_text.splitlines():
        m = _PROC_MAPS_RE.match(line)
        if not m:
            continue
        start, end = int(m.group(1), 16), int(m.group(2), 16)
        perms, pgoff, pathname = m.group(3), int(m.group(4), 16), m.group(5).strip()
        if pathname and not pathname.startswith("["):
            base_by_path.setdefault(pathname, start - pgoff)
        if "x" in perms:
            segments.append((start, end, pgoff, pathname or "[jit/anon]"))
    return segments, base_by_path


def _resolve_addr_from_maps(
    addr: int,
    segments: list[tuple[int, int, int, str]],
    base_by_path: dict[str, int],
) -> str | None:
    if addr <= 0:
        return None
    for start, end, pgoff, pathname in segments:
        if start <= addr < end:
            mod_base = base_by_path.get(pathname, start - pgoff)
            rva = addr - mod_base
            mod_name = os.path.basename(pathname) if "/" in pathname else pathname
            return f"{mod_name}+0x{rva:x}"
    return None


def parse_box64_crash_log(log_text: str) -> dict | None:
    """Extract emulated x86_64 RIP/signal/backtrace from BOX64_SHOWSEGV=1 BOX64_SHOWBT=1 output."""
    if not log_text:
        return None
    m_sig = re.search(
        r"(SIGSEGV|SIGBUS|SIGILL|SIGFPE|SIGABRT)\s*@(0x[0-9a-fA-F]+)\s*\(([^)]+)\)(?:.*?x64pc=(0x[0-9a-fA-F]+))?",
        log_text,
    )
    m_x64 = re.search(r"x64pc=(0x[0-9a-fA-F]+)(?:\s*\(([^)]+)\))?", log_text)
    if not m_sig and not m_x64:
        return None
    out: dict = {}
    if m_sig:
        out["signal_name"] = m_sig.group(1)
        out["native_pc"] = m_sig.group(2)
        out["location"] = m_sig.group(3).strip()
        if m_sig.group(4):
            out["x64_rip"] = m_sig.group(4)
    if m_x64 and "x64_rip" not in out:
        out["x64_rip"] = m_x64.group(1)
        if m_x64.group(2):
            out["location"] = m_x64.group(2).strip()
    m_fault = re.search(r"addr=(0x[0-9a-fA-F]+)", log_text)
    if m_fault:
        out["fault_addr"] = m_fault.group(1)

    emul_bt: list[str] = []
    in_bt = False
    for line in log_text.splitlines():
        s = line.strip()
        if "EmulatedBT:" in s:
            in_bt = True
            rest = s.split("EmulatedBT:", 1)[1].strip()
            if rest:
                emul_bt.append(rest)
            continue
        if in_bt:
            if not s or s.startswith("NativeBT:") or s.startswith("RAX=") or s.startswith("Sigaction"):
                in_bt = False
                continue
            emul_bt.append(s)
            if len(emul_bt) >= 16:
                break
    if emul_bt:
        out["emulated_bt"] = emul_bt
    return out


def parse_crash_report(crash_json_path: str, log_path: str = "") -> dict | None:
    """Resolve raw PC/LR/backtrace hex addresses in pm-glstats .crash.json via paired .crash.maps."""
    p = Path(crash_json_path)
    if not p.is_file():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None

    maps_path = Path(str(p).replace(".crash.json", ".crash.maps"))
    segments: list[tuple[int, int, int, str]] = []
    base_by_path: dict[str, int] = {}
    if maps_path.is_file():
        segments, base_by_path = _load_maps_segments(maps_path.read_text(encoding="utf-8", errors="replace"))

    def _resolve_hex(hex_str: str) -> str:
        if not isinstance(hex_str, str) or not hex_str:
            return "0x0"
        try:
            addr = int(hex_str, 16)
        except ValueError:
            return hex_str
        if addr == 0:
            return "0x0"
        hit = _resolve_addr_from_maps(addr, segments, base_by_path)
        return hit if hit else hex_str

    sig_names = {4: "SIGILL", 6: "SIGABRT", 7: "SIGBUS", 8: "SIGFPE", 11: "SIGSEGV"}
    sig_num = int(data.get("signal") or 0)
    data["signal_name"] = sig_names.get(sig_num, f"SIG{sig_num}")
    data["pc_rva"] = _resolve_hex(str(data.get("pc") or "0x0"))
    data["lr_rva"] = _resolve_hex(str(data.get("lr") or "0x0"))
    data["backtrace_rva"] = [_resolve_hex(str(x)) for x in (data.get("backtrace_pcs") or [])]

    # Pinpoint first user/application frame below libc/libpthread signal trampolines (Mono/box64 SIGABRT)
    first_app = None
    for cand in [data["pc_rva"], data["lr_rva"], *data["backtrace_rva"]]:
        if _is_app_frame(cand):
            first_app = cand
            break
    if first_app:
        data["first_app_frame_rva"] = first_app

    if log_path and os.path.isfile(log_path):
        b64 = parse_box64_crash_log(Path(log_path).read_text(encoding="utf-8", errors="replace"))
        if b64:
            data["box64_emulated_crash"] = b64
    return data


def parse_crash_dir(crash_dir: str, log_path: str = "") -> dict | None:
    d = Path(crash_dir)
    if d.is_dir():
        files = sorted(d.glob("*.crash.json"), key=lambda x: x.stat().st_mtime, reverse=True)
        for f in files:
            rep = parse_crash_report(str(f), log_path=log_path)
            if rep:
                return rep
    if log_path and os.path.isfile(log_path):
        b64 = parse_box64_crash_log(Path(log_path).read_text(encoding="utf-8", errors="replace"))
        if b64:
            return {
                "signal_name": b64.get("signal_name", "SIGSEGV"),
                "box64_emulated_crash": b64,
            }
    return None


def parse_tcg_plugin_log(log_path: str, maps_path: str, max_items: int = 15) -> dict:
    """Resolve raw QEMU TCG plugin (`libcache.so` / `libhotblocks.so`) softmmu addresses to module+0xRVA.

    Filters out Linux kernel (>= 0xffff000000000000) and non-game background process addresses using the
    captured `/proc/<game_pid>/maps`, yielding `module+0xRVA` hotspots ready for `pm_decompile_target`.
    """
    lp = Path(log_path)
    mp = Path(maps_path)
    if not lp.is_file():
        return {"ok": False, "error": f"TCG plugin log not found: {log_path}"}
    log_text = lp.read_text(encoding="utf-8", errors="replace")
    maps_text = mp.read_text(encoding="utf-8", errors="replace") if mp.is_file() else ""
    segments, base_by_path = _load_maps_segments(maps_text)

    is_cache = (
        "miss rate" in log_text.lower()
        or "dmiss rate" in log_text.lower()
        or "l2 misses" in log_text.lower()
        or "data misses" in log_text.lower()
    )
    plugin_kind = "cache" if is_cache else "hotblocks"
    summary: dict = {}

    if is_cache:
        # Format A: key-value summary lines
        for pat, key in (
            (r"Data accesses:\s*(\d+)", "d_accesses"),
            (r"Data misses:\s*(\d+)", "d_misses"),
            (r"Data miss rate:\s*([\d.]+)%", "d_miss_rate_pct"),
            (r"Instruction accesses:\s*(\d+)", "i_accesses"),
            (r"Instruction misses:\s*(\d+)", "i_misses"),
            (r"Instruction miss rate:\s*([\d.]+)%", "i_miss_rate_pct"),
            (r"L2 accesses:\s*(\d+)", "l2_accesses"),
            (r"L2 misses:\s*(\d+)", "l2_misses"),
            (r"L2 miss rate:\s*([\d.]+)%", "l2_miss_rate_pct"),
        ):
            m = re.search(pat, log_text, re.IGNORECASE)
            if m:
                val = m.group(1)
                summary[key] = float(val) if "." in val else int(val)

        # Format B: upstream QEMU 10.x tabular "sum  <d_acc> <d_miss> <d_rate>% <i_acc> <i_miss> <i_rate>% [<l2_acc> <l2_miss> <l2_rate>%]"
        if not summary:
            m_sum = re.search(
                r"^(?:sum|0)\s+(\d+)\s+(\d+)\s+([\d.]+)%\s+(\d+)\s+(\d+)\s+([\d.]+)%(?:\s+(\d+)\s+(\d+)\s+([\d.]+)%)?",
                log_text,
                re.MULTILINE,
            )
            if m_sum:
                summary["d_accesses"] = int(m_sum.group(1))
                summary["d_misses"] = int(m_sum.group(2))
                summary["d_miss_rate_pct"] = round(float(m_sum.group(3)), 4)
                summary["i_accesses"] = int(m_sum.group(4))
                summary["i_misses"] = int(m_sum.group(5))
                summary["i_miss_rate_pct"] = round(float(m_sum.group(6)), 4)
                if m_sum.group(7):
                    summary["l2_accesses"] = int(m_sum.group(7))
                    summary["l2_misses"] = int(m_sum.group(8))
                    summary["l2_miss_rate_pct"] = round(float(m_sum.group(9)), 4)

    raw_rows: list[dict] = []
    filtered_non_game = 0
    cache_section = "data_misses"

    for line in log_text.splitlines():
        s = line.strip()
        if not s:
            continue
        low = s.lower()
        if low.startswith("address, data misses"):
            cache_section = "data_misses"
            continue
        if low.startswith("address, fetch misses"):
            cache_section = "fetch_misses"
            continue
        if low.startswith("address, l2 misses"):
            cache_section = "l2_misses"
            continue

        # libhotblocks format: "0x0000ffff81234560, 1, 18, 450120"
        m_hb = re.match(r"^(?:0x)?([0-9a-fA-F]{6,16})\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)", s)
        if m_hb:
            addr = int(m_hb.group(1), 16)
            tcount, icount, execs = int(m_hb.group(2)), int(m_hb.group(3)), int(m_hb.group(4))
            rva = None if addr >= 0xFFFF000000000000 else _resolve_addr_from_maps(addr, segments, base_by_path)
            if not rva:
                filtered_non_game += 1
                continue
            raw_rows.append({
                "rva": rva,
                "raw_pc": hex(addr),
                "exec_count": execs,
                "insns": icount,
                "trans_count": tcount,
                "weight": execs * max(1, icount),
            })
            continue

        # Upstream QEMU 10.x libcache CSV: "0x0000ffff40022010 [(sym)], 14200, ldr x0, [x1, #8]"
        m_cc_csv = re.match(r"^0x([0-9a-fA-F]{6,16})(?:\s*\([^)]*\))?\s*,\s*(\d+)\s*,\s*(.*)$", s)
        if m_cc_csv:
            addr = int(m_cc_csv.group(1), 16)
            misses = int(m_cc_csv.group(2))
            insn = m_cc_csv.group(3).strip()[:120]
            rva = None if addr >= 0xFFFF000000000000 else _resolve_addr_from_maps(addr, segments, base_by_path)
            if not rva:
                filtered_non_game += 1
                continue
            raw_rows.append({
                "rva": rva,
                "raw_pc": hex(addr),
                "section": cache_section,
                "misses": misses,
                "instruction": insn,
                "weight": misses,
            })
            continue

        # Legacy libcache format: "0x0000ffff40022010 (dcache miss) 14200"
        m_cc = re.match(r"^0x([0-9a-fA-F]{6,16})\b(.*)$", s)
        if m_cc:
            addr = int(m_cc.group(1), 16)
            rest = m_cc.group(2)
            nums = [int(x) for x in re.findall(r"\b(\d+)\b", rest)]
            misses = nums[-1] if nums else 0
            rva = None if addr >= 0xFFFF000000000000 else _resolve_addr_from_maps(addr, segments, base_by_path)
            if not rva:
                filtered_non_game += 1
                continue
            raw_rows.append({
                "rva": rva,
                "raw_pc": hex(addr),
                "misses": misses,
                "detail": rest.strip()[:120],
                "weight": misses,
            })

    raw_rows.sort(key=lambda r: r.get("weight", 0), reverse=True)
    top = [{k: v for k, v in row.items() if k != "weight"} for row in raw_rows[:max(1, int(max_items))]]
    return {
        "ok": True,
        "plugin": plugin_kind,
        "summary": summary,
        "resolved_hotspots": len(raw_rows),
        "filtered_non_game_count": filtered_non_game,
        "top_rvas": top,
    }


_OOM_KILLED_RE = re.compile(
    r"Out of memory:\s*Killed process\s+(\d+)\s*\(([^)]+)\)(?:.*?total-vm:(\d+)kB)?(?:.*?anon-rss:(\d+)kB)?(?:.*?file-rss:(\d+)kB)?(?:.*?shmem-rss:(\d+)kB)?",
    re.IGNORECASE,
)


def parse_oom_dmesg(dmesg_text: str) -> dict | None:
    """Parse Linux guest dmesg for OOM-killer SIGKILL victims (crucial for zram=0 profiles like h700-muos)."""
    if not dmesg_text:
        return None
    victims: list[dict] = []
    oom_mentions = 0
    for line in dmesg_text.splitlines():
        s = line.strip()
        if not s:
            continue
        m = _OOM_KILLED_RE.search(s)
        if m:
            entry: dict = {
                "pid": int(m.group(1)),
                "comm": m.group(2).strip(),
                "line": s[:240],
            }
            if m.group(3):
                entry["total_vm_mb"] = round(int(m.group(3)) / 1024.0, 1)
            if m.group(4):
                entry["anon_rss_mb"] = round(int(m.group(4)) / 1024.0, 1)
            if m.group(5):
                entry["file_rss_mb"] = round(int(m.group(5)) / 1024.0, 1)
            if m.group(6):
                entry["shmem_rss_mb"] = round(int(m.group(6)) / 1024.0, 1)
            victims.append(entry)
            oom_mentions += 1
        elif "oom-kill:" in s.lower() or "out of memory:" in s.lower():
            oom_mentions += 1
    if oom_mentions == 0 and not victims:
        return None
    return {
        "oom_killed": True,
        "count": len(victims) if victims else oom_mentions,
        "victims": victims[-8:],
    }

