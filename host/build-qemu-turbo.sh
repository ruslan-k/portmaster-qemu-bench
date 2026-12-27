#!/usr/bin/env bash
# Build an optimized host-native (-O3 -march=native --enable-lto) qemu-system-aarch64 binary
# for PortMaster QEMU Bench with:
#   1. TB_JMP_CACHE_BITS 12 -> 14 (16,384 entries = 256 KB/vCPU, fits in Zen 4 1 MB L2)
#   2. CPU_TLB_DYN_MIN_BITS 6 -> 10, DEFAULT_BITS 8 -> 12 (cuts SoftMMU TLB thrashing)
#   3. Lazy glReadPixels in ui/egl-headless.c (skips per-frame readback when idle,
#      flushing on-demand for QMP screendump and active VNC clients)
#
# Output: ${PM_BENCH_DIR:-$HOME/pm-bench}/bin/qemu-system-aarch64 (auto-detected by host/start-slot.sh)
# Usage: ./host/build-qemu-turbo.sh [qemu_version=10.2.2] [march=native]
set -euo pipefail

QEMU_VER="${1:-10.2.2}"
MARCH="${2:-native}"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
WORK_DIR="$BENCH_DIR/work/qemu-build"
SRC_DIR="$WORK_DIR/qemu-${QEMU_VER}"
OUT_BIN="$BENCH_DIR/bin/qemu-system-aarch64"

mkdir -p "$WORK_DIR" "$BENCH_DIR/bin"
cd "$WORK_DIR"

if [[ ! -d "$SRC_DIR" ]]; then
  echo "[build-qemu-turbo] Downloading qemu-${QEMU_VER}.tar.xz..."
  curl -fL --retry 3 -o "qemu-${QEMU_VER}.tar.xz" "https://download.qemu.org/qemu-${QEMU_VER}.tar.xz"
  tar -xJf "qemu-${QEMU_VER}.tar.xz"
  rm -f "qemu-${QEMU_VER}.tar.xz"
fi

cd "$SRC_DIR"

python3 - <<'PY'
import re
from pathlib import Path

# 1. Enlarge per-vCPU TB jump cache (4096 -> 16384)
p = Path("accel/tcg/tb-jmp-cache.h")
s = p.read_text()
if "#define TB_JMP_CACHE_BITS 12" in s:
    p.write_text(s.replace("#define TB_JMP_CACHE_BITS 12", "#define TB_JMP_CACHE_BITS 14", 1))

# 2. Enlarge SoftMMU dynamic TLB floor & initial size
p = Path("accel/tcg/tlb-bounds.h")
s = p.read_text()
s = s.replace("#define CPU_TLB_DYN_MIN_BITS 6", "#define CPU_TLB_DYN_MIN_BITS 10", 1)
s = s.replace("#define CPU_TLB_DYN_DEFAULT_BITS 8", "#define CPU_TLB_DYN_DEFAULT_BITS 12", 1)
p.write_text(s)

# 3. Lazy glReadPixels in ui/egl-headless.c (skip readback unless VNC connected or qmp_screendump)
p = Path("ui/egl-headless.c")
s = p.read_text()
if "pm_egl_headless_sync_now" not in s:
    anchor_top = "static void egl_refresh(DisplayChangeListener *dcl)"
    inject_top = """int pm_vnc_active_clients = 0;
static egl_dpy *pm_active_edpy = NULL;

static void egl_do_readback(egl_dpy *edpy, uint32_t x, uint32_t y, uint32_t w, uint32_t h)
{
    if (!edpy || !edpy->guest_fb.texture || !edpy->ds) {
        return;
    }
    assert(surface_format(edpy->ds) == PIXMAN_x8r8g8b8);
    if (edpy->cursor_fb.texture) {
        egl_texture_blit(edpy->gls, &edpy->blit_fb, &edpy->guest_fb, !edpy->y_0_top);
        egl_texture_blend(edpy->gls, &edpy->blit_fb, &edpy->cursor_fb,
                          !edpy->y_0_top, edpy->pos_x, edpy->pos_y, 1.0, 1.0);
    } else {
        egl_fb_blit(&edpy->blit_fb, &edpy->guest_fb, edpy->y_0_top);
    }
    egl_fb_read(edpy->ds, &edpy->blit_fb);
    dpy_gfx_update(edpy->dcl.con, x, y, w, h);
}

void pm_egl_headless_sync_now(void)
{
    egl_dpy *edpy = pm_active_edpy;
    if (!edpy || !edpy->guest_fb.texture || !edpy->ds) {
        return;
    }
    eglMakeCurrent(qemu_egl_display, EGL_NO_SURFACE, EGL_NO_SURFACE, qemu_egl_rn_ctx);
    egl_do_readback(edpy, 0, 0, edpy->guest_fb.width, edpy->guest_fb.height);
}

""" + anchor_top
    assert anchor_top in s
    s = s.replace(anchor_top, inject_top, 1)

    s, n1 = re.subn(
        r"(static void egl_scanout_disable\(DisplayChangeListener \*dcl\)\s*\{\s*egl_dpy \*edpy = container_of\(dcl, egl_dpy, dcl\);\s*)",
        r"\1if (pm_active_edpy == edpy) { pm_active_edpy = NULL; }\n    ",
        s, count=1,
    )
    assert n1 == 1

    s, n2 = re.subn(
        r"static void egl_scanout_flush\(DisplayChangeListener \*dcl,\s*uint32_t x, uint32_t y,\s*uint32_t w, uint32_t h\)\s*\{.*?dpy_gfx_update\(edpy->dcl\.con, x, y, w, h\);\s*\}",
        """static void egl_scanout_flush(DisplayChangeListener *dcl,
                              uint32_t x, uint32_t y,
                              uint32_t w, uint32_t h)
{
    egl_dpy *edpy = container_of(dcl, egl_dpy, dcl);

    if (!edpy->guest_fb.texture || !edpy->ds) {
        return;
    }
    pm_active_edpy = edpy;
    if (pm_vnc_active_clients <= 0) {
        return;
    }
    egl_do_readback(edpy, x, y, w, h);
}""",
        s, count=1, flags=re.S,
    )
    assert n2 == 1
    p.write_text(s)

# 4. Sync on-demand inside qmp_screendump
p = Path("ui/ui-qmp-cmds.c")
s = p.read_text()
if "pm_egl_headless_sync_now" not in s:
    target = "    qemu_console_co_wait_update(con);"
    repl = (
        "    extern void __attribute__((weak)) pm_egl_headless_sync_now(void);\n"
        "    qemu_console_co_wait_update(con);\n"
        "    if (pm_egl_headless_sync_now) { pm_egl_headless_sync_now(); }"
    )
    assert target in s
    s = s.replace(target, repl, 1)
    p.write_text(s)

# 5. Track active VNC clients for live vnc.sock capture
p = Path("ui/vnc.c")
s = p.read_text()
if "pm_vnc_active_clients" not in s:
    t1 = "    bool first_client = QTAILQ_EMPTY(&vd->clients);"
    r1 = (
        "    extern int __attribute__((weak)) pm_vnc_active_clients;\n"
        "    extern void __attribute__((weak)) pm_egl_headless_sync_now(void);\n"
        "    bool first_client = QTAILQ_EMPTY(&vd->clients);\n"
        "    if (&pm_vnc_active_clients) { pm_vnc_active_clients++; }\n"
        "    if (first_client && pm_egl_headless_sync_now) { pm_egl_headless_sync_now(); }"
    )
    assert t1 in s
    s = s.replace(t1, r1, 1)

    t2 = "    QTAILQ_REMOVE(&vs->vd->clients, vs, next);"
    r2 = (
        "    extern int __attribute__((weak)) pm_vnc_active_clients;\n"
        "    QTAILQ_REMOVE(&vs->vd->clients, vs, next);\n"
        "    if (&pm_vnc_active_clients && pm_vnc_active_clients > 0) { pm_vnc_active_clients--; }"
    )
    assert t2 in s
    s = s.replace(t2, r2, 1)
    p.write_text(s)
PY

BUILD_DIR="$SRC_DIR/build-turbo"
rm -rf "$BUILD_DIR" && mkdir -p "$BUILD_DIR" && cd "$BUILD_DIR"

CFLAGS="-O3 -march=${MARCH} -mtune=${MARCH} -fno-plt -fno-semantic-interposition" \
CXXFLAGS="-O3 -march=${MARCH} -mtune=${MARCH} -fno-plt" \
../configure \
  --target-list=aarch64-softmmu \
  --disable-modules \
  --enable-lto \
  --enable-opengl \
  --enable-virglrenderer \
  --enable-slirp \
  --enable-vnc \
  --enable-vnc-jpeg \
  --enable-png \
  --enable-fdt=system \
  --enable-linux-io-uring \
  --enable-cap-ng \
  --enable-attr \
  --enable-zstd \
  --disable-docs \
  --disable-guest-agent \
  --disable-debug-info \
  --disable-qom-cast-debug \
  --disable-werror \
  --enable-trace-backends=nop \
  --disable-gtk --disable-sdl --disable-spice --disable-curses --disable-brlapi --disable-xen --disable-vhost-user

ninja -j"$(nproc)" qemu-system-aarch64
cp -f qemu-system-aarch64 "$OUT_BIN"
chmod +x "$OUT_BIN"
echo "[build-qemu-turbo] Installed: $OUT_BIN ($(du -h "$OUT_BIN" | awk '{print $1}'))"
"$OUT_BIN" --version
