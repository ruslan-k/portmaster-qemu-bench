#!/usr/bin/env bash
# Build an offline PortMaster microSD probe package (PMProbe.zip) for handhelds without Wi-Fi (e.g. stock R36S).
# Unpack PMProbe.zip into /roms/ports/ (or /storage/roms/ports/), launch "PMProbe" from PortMaster,
# wait ~15-20s, and copy ports/pmprobe/fingerprint.json back into profiles/<device>/fingerprint.json.
#
# Usage: ./host/build-probe-port.sh [/tmp/PMProbe.zip] [--probe-bin /path/to/pm-probe.aarch64]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
PROBE_SRC="$REPO_ROOT/guest/pm-probe.c"
[[ ! -f "$PROBE_SRC" && -f "$SCRIPT_DIR/pm-probe.c" ]] && PROBE_SRC="$SCRIPT_DIR/pm-probe.c"

OUT_ZIP="${1:-/tmp/PMProbe.zip}"
PROBE_BIN=""
if [[ "${2:-}" == "--probe-bin" && -n "${3:-}" ]]; then
  PROBE_BIN="$3"
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT

mkdir -p "$WORK/pmprobe/bin" "$WORK/pmprobe/licenses"

if [[ -n "$PROBE_BIN" ]]; then
  cp "$PROBE_BIN" "$WORK/pmprobe/bin/pm-probe.aarch64"
elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
  aarch64-linux-gnu-gcc -static -O2 -Wall -Wextra -Werror "$PROBE_SRC" -o "$WORK/pmprobe/bin/pm-probe.aarch64" -lm
else
  echo "Error: aarch64-linux-gnu-gcc not found. Install gcc-aarch64-linux-gnu or pass --probe-bin <path>." >&2
  exit 1
fi
chmod +x "$WORK/pmprobe/bin/pm-probe.aarch64"

cat > "$WORK/PMProbe.sh" <<'EOF'
#!/bin/bash
XDG_DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}

if [ -d "/opt/system/Tools/PortMaster/" ]; then
  controlfolder="/opt/system/Tools/PortMaster"
elif [ -d "/opt/tools/PortMaster/" ]; then
  controlfolder="/opt/tools/PortMaster"
elif [ -d "$XDG_DATA_HOME/PortMaster/" ]; then
  controlfolder="$XDG_DATA_HOME/PortMaster"
else
  controlfolder="/roms/ports/PortMaster"
fi

# shellcheck disable=SC1091
source "$controlfolder/control.txt"
get_controls

GAMEDIR="/$directory/ports/pmprobe"
cd "$GAMEDIR" || exit 1
exec > "$GAMEDIR/log.txt" 2>&1

echo "[PMProbe] Measuring handheld hardware fingerprint (~15-20s)..."
GOV_BAK="/tmp/pm_gov_backup.$$"
rm -f "$GOV_BAK"
restore_gov() {
  if [ -f "$GOV_BAK" ]; then
    while IFS="|" read -r gp gv; do
      [ -w "$gp" ] && [ -n "$gv" ] && echo "$gv" > "$gp" 2>/dev/null || true
    done < "$GOV_BAK"
    rm -f "$GOV_BAK"
  fi
}
trap restore_gov EXIT INT TERM
for gp in /sys/devices/system/cpu/cpufreq/policy*/scaling_governor /sys/devices/system/cpu/cpu*/cpufreq/scaling_governor; do
  if [ -w "$gp" ]; then
    cur="$(cat "$gp" 2>/dev/null || true)"
    [ -n "$cur" ] && printf '%s|%s\n' "$gp" "$cur" >> "$GOV_BAK"
    echo performance > "$gp" 2>/dev/null || true
  fi
done
"$GAMEDIR/bin/pm-probe.aarch64" \
  --out "$GAMEDIR/fingerprint.json" \
  --ports-dir "/$directory/ports" \
  --duration-ms 800
RC=$?
restore_gov
echo "[PMProbe] Finished (rc=$RC). Output: $GAMEDIR/fingerprint.json"
pm_finish
exit $RC
EOF
chmod +x "$WORK/PMProbe.sh"

cat > "$WORK/pmprobe/port.json" <<'EOF'
{
  "version": 3,
  "name": "pmprobe.zip",
  "items": [
    "PMProbe.sh",
    "pmprobe/"
  ],
  "items_opt": [],
  "attr": {
    "title": "PMProbe Hardware Fingerprinter",
    "porter": ["portmaster-qemu-bench"],
    "desc": "Measures CPU clusters, idle RAM/ZRAM, microSD speed, ABI, and input hardware to generate fingerprint.json for QEMU virtual bench auto-calibration.",
    "inst": "Launch from PortMaster, wait ~15-20 seconds, then copy pmprobe/fingerprint.json to your bench repository.",
    "genres": ["utility"],
    "runtime": null,
    "arch": ["aarch64"]
  }
}
EOF

cat > "$WORK/pmprobe/licenses/LICENSE.txt" <<'EOF'
MIT License — part of portmaster-qemu-bench.
EOF

mkdir -p "$(dirname "$OUT_ZIP")"
rm -f "$OUT_ZIP"
(cd "$WORK" && zip -r -9 "$OUT_ZIP" PMProbe.sh pmprobe/) >/dev/null
echo "[build-probe-port] Created offline probe package: $OUT_ZIP"
ls -lh "$OUT_ZIP"
