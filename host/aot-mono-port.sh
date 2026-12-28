#!/usr/bin/env bash
# Pre-AOT standalone Mono / FNA / MonoGame assemblies (*.dll / *.exe) to native ARM64 (*.dll.so)
# using PortMaster's mono-6.12.*.squashfs runtime — eliminates QEMU TCG SMC/JIT invalidations
# and saves ~40-80 MB RAM + faster boot on 1 GB zram=0 handhelds (h700-muos / r36s-archr).
#
# Usage:
#   ./host/aot-mono-port.sh <port_dir> [--profile h700-muos] [--aot-flags "--aot -O=all"]
#                           [--mono-squashfs /path/to/mono.squashfs] [--skip-existing] [--dry-run]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"

PORT_DIR=""
PROFILE="h700-muos"
AOT_FLAGS="--aot -O=all"
MONO_SQFS=""
SKIP_EXISTING=0
DRY_RUN=0

while (( $# > 0 )); do
  case "$1" in
    --profile) PROFILE="${2:?}"; shift 2 ;;
    --aot-flags) AOT_FLAGS="${2:?}"; shift 2 ;;
    --mono-squashfs) MONO_SQFS="${2:?}"; shift 2 ;;
    --skip-existing) SKIP_EXISTING=1; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help)
      echo "Usage: $0 <port_dir> [--profile h700-muos] [--aot-flags '--aot -O=all'] [--mono-squashfs path] [--skip-existing] [--dry-run]"
      exit 0
      ;;
    -*) echo "Unknown option: $1" >&2; exit 1 ;;
    *)
      if [[ -z "$PORT_DIR" ]]; then PORT_DIR="$1"; shift; else echo "Unexpected arg: $1" >&2; exit 1; fi
      ;;
  esac
done

if [[ -z "$PORT_DIR" || ! -d "$PORT_DIR" ]]; then
  echo "Error: valid <port_dir> is required" >&2
  exit 1
fi
PORT_DIR="$(cd "$PORT_DIR" && pwd)"

# Discover managed .NET PE assemblies (MZ header + PE\0\0 + CLI DataDirectory[14] RVA != 0)
MANAGED_JSON=$(python3 - "$PORT_DIR" "$SKIP_EXISTING" <<'PY'
import json, os, struct, sys
from pathlib import Path

root = Path(sys.argv[1])
skip_existing = sys.argv[2] == "1"

def is_managed_pe(p: Path) -> bool:
    try:
        with p.open("rb") as f:
            dos = f.read(64)
            if len(dos) < 64 or dos[:2] != b"MZ":
                return False
            pe_off = struct.unpack_from("<I", dos, 60)[0]
            if pe_off > 4096:
                return False
            f.seek(pe_off)
            pe = f.read(264)
            if len(pe) < 248 or pe[:4] != b"PE\x00\x00":
                return False
            opt_magic = struct.unpack_from("<H", pe, 24)[0]
            # DataDirectory[14] (CLR runtime header): offset +232 for PE32 (0x10b), +248 for PE32+ (0x20b)
            dd_off = 232 if opt_magic == 0x10B else (248 if opt_magic == 0x20B else -1)
            if dd_off < 0 or len(pe) < dd_off + 8:
                return False
            clr_rva, clr_sz = struct.unpack_from("<II", pe, dd_off)
            return clr_rva > 0 and clr_sz > 0
    except OSError:
        return False

found = []
skipped = []
for dp, dirnames, filenames in os.walk(root):
    dirnames[:] = sorted(d for d in dirnames if not d.startswith(".") and d not in ("__pycache__",))
    for fn in sorted(filenames):
        low = fn.lower()
        if not low.endswith((".dll", ".exe")):
            continue
        full = Path(dp) / fn
        if not is_managed_pe(full):
            continue
        rel = full.relative_to(root).as_posix()
        so_path = Path(str(full) + ".so")
        if skip_existing and so_path.is_file():
            skipped.append(rel)
        else:
            found.append(rel)
print(json.dumps({"port_dir": str(root), "assemblies": found, "skipped_existing": skipped}))
PY
)

ASM_COUNT=$(echo "$MANAGED_JSON" | jq -r '.assemblies | length')
if (( DRY_RUN == 1 || ASM_COUNT == 0 )); then
  echo "$MANAGED_JSON" | jq --arg prof "$PROFILE" --arg flags "$AOT_FLAGS" --argjson dry "$DRY_RUN" \
    '. + {ok: true, dry_run: ($dry == 1), profile: $prof, aot_flags: $flags, compiled: 0}'
  exit 0
fi

# Native ARM64 execution path if host itself is aarch64 and has mono
if [[ "$(uname -m)" == "aarch64" ]] && command -v mono >/dev/null 2>&1; then
  COMPILED=0
  FAILED=()
  while IFS= read -r rel; do
    full="$PORT_DIR/$rel"
    dir="$(dirname "$full")"
    # shellcheck disable=SC2086
    if MONO_PATH="$dir" mono $AOT_FLAGS "$full" >/dev/null 2>&1 && [[ -f "${full}.so" ]]; then
      COMPILED=$((COMPILED + 1))
    else
      FAILED+=("$rel")
    fi
  done < <(echo "$MANAGED_JSON" | jq -r '.assemblies[]')
  jq -cn --arg p "$PORT_DIR" --argjson c "$COMPILED" --argjson tot "$ASM_COUNT" \
    --arg f "${FAILED[*]:-}" \
    '{ok: ($c > 0), mode: "native-aarch64", port_dir: $p, total: $tot, compiled: $c, failed: ($f | split(" ") | map(select(length > 0)))}'
  exit 0
fi

# Worker-host QEMU ARM64 guest slot path via warm-pool SSH (uses mono-*.squashfs in /mnt/pm-runtimes)
if [[ ! -x "$BENCH_DIR/session-ctl.sh" ]]; then
  echo "Error: Neither native ARM64 mono nor $BENCH_DIR/session-ctl.sh available." >&2
  exit 1
fi

SLOT_DIR="/dev/shm/pm-${PROFILE}-slot-1"
if [[ ! -f "$SLOT_DIR/READY" ]]; then
  echo "Error: No READY warm slot found at $SLOT_DIR for profile=$PROFILE." >&2
  exit 1
fi
# shellcheck disable=SC1090
source "$BENCH_DIR/profiles/${PROFILE}/profile.env"
SSH_PORT=$((SSH_PORT_BASE + 1))
SSH_OPTS=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5 -p "$SSH_PORT")

# Wake slot briefly if QMP-paused
"$BENCH_DIR/analyze-media.py" qmp_cont "$SLOT_DIR/qmp.sock" >/dev/null 2>&1 || true
cleanup_aot() {
  ssh "${SSH_OPTS[@]}" root@127.0.0.1 "umount /tmp/pm-aot-mono 2>/dev/null || true; rm -rf /tmp/pm-aot-work /tmp/pm-aot-mono" 2>/dev/null || true
  "$BENCH_DIR/analyze-media.py" qmp_stop "$SLOT_DIR/qmp.sock" >/dev/null 2>&1 || true
}
trap cleanup_aot EXIT

# Pack ONLY managed assemblies (preserving directory structure) into guest /tmp/pm-aot-work
TMP_LIST=$(mktemp)
echo "$MANAGED_JSON" | jq -r '.assemblies[]' > "$TMP_LIST"
tar -C "$PORT_DIR" -czf - -T "$TMP_LIST" | ssh "${SSH_OPTS[@]}" root@127.0.0.1 "rm -rf /tmp/pm-aot-work && mkdir -p /tmp/pm-aot-work && tar -xzf - -C /tmp/pm-aot-work"
rm -f "$TMP_LIST"

if [[ -n "$MONO_SQFS" && -f "$MONO_SQFS" ]]; then
  cat "$MONO_SQFS" | ssh "${SSH_OPTS[@]}" root@127.0.0.1 "cat > /tmp/pm-aot-mono.squashfs"
fi

REMOTE_OUT=$(ssh "${SSH_OPTS[@]}" root@127.0.0.1 "
  set -e
  mkdir -p /tmp/pm-aot-mono /mnt/pm-runtimes
  SQFS='/tmp/pm-aot-mono.squashfs'
  if [ ! -f \"\$SQFS\" ]; then
    if ! mountpoint -q /mnt/pm-runtimes; then
      for dev in /dev/disk/by-id/virtio-PM_RUNTIMES /dev/vdc /dev/vdb; do
        [ -b \"\$dev\" ] && mount -o ro \"\$dev\" /mnt/pm-runtimes 2>/dev/null && break || true
      done
    fi
    SQFS=\$(ls /mnt/pm-runtimes/mono-*.squashfs /storage/roms/ports/PortMaster/libs/mono-*.squashfs 2>/dev/null | head -n 1 || true)
  fi
  if [ -z \"\$SQFS\" ] || [ ! -f \"\$SQFS\" ]; then
    echo 'ERR_NO_MONO_SQUASHFS'
    exit 2
  fi
  mount -o loop,ro \"\$SQFS\" /tmp/pm-aot-mono
  export PATH=\"/tmp/pm-aot-mono/bin:\$PATH\"
  export LD_LIBRARY_PATH=\"/tmp/pm-aot-mono/lib:\${LD_LIBRARY_PATH:-}\"
  export MONO_CFG_DIR=\"/tmp/pm-aot-mono/etc\"
  OK_CNT=0; FAIL_CNT=0
  for f in \$(find /tmp/pm-aot-work -type f \( -iname '*.dll' -o -iname '*.exe' \) | sort); do
    d=\$(dirname \"\$f\")
    if MONO_PATH=\"\$d:/tmp/pm-aot-mono/lib/mono/4.5\" mono ${AOT_FLAGS} \"\$f\" >/dev/null 2>&1 && [ -f \"\${f}.so\" ]; then
      OK_CNT=\$((OK_CNT + 1))
    else
      FAIL_CNT=\$((FAIL_CNT + 1))
    fi
  done
  echo \"AOT_DONE OK=\${OK_CNT} FAIL=\${FAIL_CNT}\"
")

if [[ "$REMOTE_OUT" == *"AOT_DONE"* ]]; then
  ssh "${SSH_OPTS[@]}" root@127.0.0.1 "cd /tmp/pm-aot-work && find . -name '*.so' -print0 | tar --null -T - -czf -" \
    | tar -xzf - -C "$PORT_DIR" 2>/dev/null || true
fi

OK_N=$(echo "$REMOTE_OUT" | sed -n 's/.*OK=\([0-9]*\).*/\1/p' | tail -n1)
FAIL_N=$(echo "$REMOTE_OUT" | sed -n 's/.*FAIL=\([0-9]*\).*/\1/p' | tail -n1)
jq -cn --arg p "$PORT_DIR" --arg prof "$PROFILE" --arg flags "$AOT_FLAGS" \
  --argjson c "${OK_N:-0}" --argjson f "${FAIL_N:-0}" --argjson tot "$ASM_COUNT" \
  '{ok: ($c > 0), mode: "qemu-guest-aarch64", profile: $prof, aot_flags: $flags, port_dir: $p, total: $tot, compiled: $c, failed_count: $f}'
