#!/usr/bin/env bash
# Build drop-in MIT libpm_compat.so (GLIBC_2.17+ ARM64 / GLIBC_2.4+ armhf / native) for commercial ports
# Usage: build-compat-shim.sh [arch:aarch64|armhf|native] [out_path=./libpm_compat.so]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
SRC="$REPO_ROOT/port-shims/pm-compat-shim.c"
[[ ! -f "$SRC" && -f "$SCRIPT_DIR/pm-compat-shim.c" ]] && SRC="$SCRIPT_DIR/pm-compat-shim.c"

ARCH="${1:-aarch64}"
OUT="${2:-./libpm_compat.so}"

if [[ ! -f "$SRC" ]]; then
  echo "Missing shim source: $SRC" >&2
  exit 1
fi
mkdir -p "$(dirname "$OUT")"

ZIG_BIN="${ZIG:-$(command -v zig 2>/dev/null || echo /home/linuxbrew/.linuxbrew/bin/zig)}"

case "$ARCH" in
  aarch64)
    if [[ -x "$ZIG_BIN" ]]; then
      "$ZIG_BIN" cc -target aarch64-linux-gnu.2.28 -shared -fPIC -O2 -s -Wall -Wextra -Werror -Wl,-soname,libpm_compat.so "$SRC" -o "$OUT" -ldl -lpthread
    elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
      aarch64-linux-gnu-gcc -shared -fPIC -O2 -s -Wall -Wextra -Werror -Wl,-soname,libpm_compat.so "$SRC" -o "$OUT" -ldl -lpthread
    else
      echo "No ARM64 cross-compiler (zig or aarch64-linux-gnu-gcc) found" >&2
      exit 1
    fi
    ;;
  armhf)
    if [[ -x "$ZIG_BIN" ]]; then
      "$ZIG_BIN" cc -target arm-linux-gnueabihf.2.28 -shared -fPIC -O2 -s -Wall -Wextra -Werror -Wl,-soname,libpm_compat.so "$SRC" -o "$OUT" -ldl -lpthread
    elif command -v arm-linux-gnueabihf-gcc >/dev/null 2>&1; then
      arm-linux-gnueabihf-gcc -shared -fPIC -O2 -s -Wall -Wextra -Werror -Wl,-soname,libpm_compat.so "$SRC" -o "$OUT" -ldl -lpthread
    else
      echo "No armhf cross-compiler (zig or arm-linux-gnueabihf-gcc) found" >&2
      exit 1
    fi
    ;;
  native)
    gcc -shared -fPIC -O2 -s -Wall -Wextra -Werror -Wl,-soname,libpm_compat.so "$SRC" -o "$OUT" -ldl -lpthread
    ;;
  *)
    echo "Unsupported arch: $ARCH (use aarch64, armhf, or native)" >&2
    exit 1
    ;;
esac

ls -lh "$OUT"
