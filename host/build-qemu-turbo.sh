#!/usr/bin/env bash
# Build an optimized host-native (-O3 -march=native --enable-lto, optional 2-stage --pgo & --bolt)
# qemu-system-aarch64 binary for PortMaster QEMU Bench with:
#   1. 2-way set-associative CPUJumpCache at TB_JMP_CACHE_BITS=14 (16,384 sets x 2 ways = 32,768
#      entries = 512 KB/vCPU, both ways in one 64B Zen 4 cache line — cuts helper_lookup_tb_ptr misses)
#   2. CPU_TLB_DYN_MIN_BITS 6 -> 10, DEFAULT_BITS 8 -> 12 (cuts SoftMMU TLB thrashing)
#   3. Lazy glReadPixels in ui/egl-headless.c (skips per-frame readback when idle,
#      flushing on-demand for QMP screendump and active VNC clients)
#   4. Runtime opt-in PM_FAST_FPU=1 (forces ARM FPCR.FZ|FZ16 flush-to-zero; default off = strict IEEE-754)
#   5. Optional --pgo: 2-stage Profile-Guided Optimization (-fprofile-generate -> live VM
#      training with pm-probe + optional real game port -> -fprofile-use) targeting hot
#      TCG C paths (helper_lookup_tb_ptr, tb_htable_lookup, softfloat, cputlb).
#   6. Optional --bolt: post-link LLVM BOLT (--reorder-blocks=ext-tsp --hugify) using hardware LBR.
#
# Output: ${PM_BENCH_DIR:-$HOME/pm-bench}/bin/qemu-system-aarch64 (auto-detected by host/start-slot.sh)
# Usage:
#   ./host/build-qemu-turbo.sh [qemu_version=10.2.2] [march=native]
#   ./host/build-qemu-turbo.sh --version 10.2.2 --march znver4 --pgo --bolt
#   ./host/build-qemu-turbo.sh --pgo --bolt --pgo-profile rgvitapro-rocknix --pgo-port-disk laika-rgvitapro --pgo-launch "Laika Aged Through Blood.sh"
set -euo pipefail

QEMU_VER="10.2.2"
MARCH="native"
ENABLE_PGO=0
ENABLE_BOLT=0
ENABLE_2WAY_JC=1
PGO_PROFILE=""
PGO_PORT_DISK=""
PGO_LAUNCH=""
PGO_TRAIN_SEC=40
KEEP_WORK=0

POS=()
while (( $# > 0 )); do
  case "$1" in
    --version)          QEMU_VER="${2:?}"; shift 2 ;;
    --march)            MARCH="${2:?}"; shift 2 ;;
    --pgo)              ENABLE_PGO=1; shift ;;
    --bolt)             ENABLE_BOLT=1; shift ;;
    --no-2way-jumpcache) ENABLE_2WAY_JC=0; shift ;;
    --pgo-profile)      PGO_PROFILE="${2:?}"; shift 2 ;;
    --pgo-port-disk)    PGO_PORT_DISK="${2:?}"; shift 2 ;;
    --pgo-launch)       PGO_LAUNCH="${2:?}"; shift 2 ;;
    --pgo-train-sec)    PGO_TRAIN_SEC="${2:?}"; shift 2 ;;
    --keep-work)        KEEP_WORK=1; shift ;;
    -h|--help)
      sed -n '2,20p' "$0"
      exit 0
      ;;
    *)
      POS+=("$1"); shift ;;
  esac
done
(( ${#POS[@]} >= 1 )) && QEMU_VER="${POS[0]}"
(( ${#POS[@]} >= 2 )) && MARCH="${POS[1]}"

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
WORK_DIR="$BENCH_DIR/work/qemu-build"
SRC_DIR="$WORK_DIR/qemu-${QEMU_VER}"
PGO_DIR="$WORK_DIR/pgo-data"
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

ENABLE_2WAY_JC="$ENABLE_2WAY_JC" python3 - <<'PY'
import os
import re
from pathlib import Path

enable_2way = os.environ.get("ENABLE_2WAY_JC", "1") == "1"

# 1. Enlarge per-vCPU TB jump cache (4096 -> 16384 sets) + 2-way set-associative CPUJumpCache (32768 entries, 512 KB)
p = Path("accel/tcg/tb-jmp-cache.h")
s = p.read_text()
if "#define TB_JMP_CACHE_BITS 12" in s:
    s = s.replace("#define TB_JMP_CACHE_BITS 12", "#define TB_JMP_CACHE_BITS 14", 1)
if enable_2way and "TranslationBlock *tb2;" not in s:
    old_struct = """    struct {
        TranslationBlock *tb;
        vaddr pc;
    } array[TB_JMP_CACHE_SIZE];"""
    new_struct = """    struct {
        TranslationBlock *tb;
        vaddr pc;
        TranslationBlock *tb2;
        vaddr pc2;
    } array[TB_JMP_CACHE_SIZE];"""
    assert old_struct in s, "tb-jmp-cache.h struct layout changed"
    s = s.replace(old_struct, new_struct, 1)
p.write_text(s)

if enable_2way:
    # 1a. accel/tcg/cpu-exec.c: lock-free 2-way lookup & round-robin in-place insert (zero pointer migration)
    p = Path("accel/tcg/cpu-exec.c")
    s = p.read_text()
    if "pm_jc_insert(" not in s:
        old_lookup = """static inline TranslationBlock *tb_lookup(CPUState *cpu, TCGTBCPUState s)
{
    TranslationBlock *tb;
    CPUJumpCache *jc;
    uint32_t hash;

    /* we should never be trying to look up an INVALID tb */
    tcg_debug_assert(!(s.cflags & CF_INVALID));

    hash = tb_jmp_cache_hash_func(s.pc);
    jc = cpu->tb_jmp_cache;

    tb = qatomic_read(&jc->array[hash].tb);
    if (likely(tb &&
               jc->array[hash].pc == s.pc &&
               tb->cs_base == s.cs_base &&
               tb->flags == s.flags &&
               tb_cflags(tb) == s.cflags)) {
        goto hit;
    }

    tb = tb_htable_lookup(cpu, s);
    if (tb == NULL) {
        return NULL;
    }

    jc->array[hash].pc = s.pc;
    qatomic_set(&jc->array[hash].tb, tb);

hit:"""
        new_lookup = """static inline void pm_jc_insert(CPUJumpCache *jc, uint32_t h, vaddr pc, TranslationBlock *tb)
{
    static __thread uint32_t pm_jc_rr = 0;
    if (qatomic_read(&jc->array[h].tb) == NULL) {
        jc->array[h].pc = pc;
        qatomic_set(&jc->array[h].tb, tb);
    } else if (qatomic_read(&jc->array[h].tb2) == NULL) {
        jc->array[h].pc2 = pc;
        qatomic_set(&jc->array[h].tb2, tb);
    } else if ((pm_jc_rr++ & 1u) == 0u) {
        qatomic_set(&jc->array[h].tb, NULL);
        jc->array[h].pc = pc;
        qatomic_set(&jc->array[h].tb, tb);
    } else {
        qatomic_set(&jc->array[h].tb2, NULL);
        jc->array[h].pc2 = pc;
        qatomic_set(&jc->array[h].tb2, tb);
    }
}

static inline TranslationBlock *tb_lookup(CPUState *cpu, TCGTBCPUState s)
{
    TranslationBlock *tb;
    CPUJumpCache *jc;
    uint32_t hash;

    /* we should never be trying to look up an INVALID tb */
    tcg_debug_assert(!(s.cflags & CF_INVALID));

    hash = tb_jmp_cache_hash_func(s.pc);
    jc = cpu->tb_jmp_cache;

    tb = qatomic_read(&jc->array[hash].tb);
    if (likely(tb &&
               jc->array[hash].pc == s.pc &&
               tb->cs_base == s.cs_base &&
               tb->flags == s.flags &&
               tb_cflags(tb) == s.cflags)) {
        goto hit;
    }

    tb = qatomic_read(&jc->array[hash].tb2);
    if (likely(tb &&
               jc->array[hash].pc2 == s.pc &&
               tb->cs_base == s.cs_base &&
               tb->flags == s.flags &&
               tb_cflags(tb) == s.cflags)) {
        goto hit;
    }

    tb = tb_htable_lookup(cpu, s);
    if (tb == NULL) {
        return NULL;
    }

    pm_jc_insert(jc, hash, s.pc, tb);

hit:"""
        assert old_lookup in s, "cpu-exec.c tb_lookup block changed"
        s = s.replace(old_lookup, new_lookup, 1)

        old_gen = """                jc->array[h].pc = s.pc;
                qatomic_set(&jc->array[h].tb, tb);"""
        new_gen = """                pm_jc_insert(jc, h, s.pc, tb);"""
        assert old_gen in s, "cpu-exec.c tb_gen_code insert changed"
        s = s.replace(old_gen, new_gen, 1)
        p.write_text(s)

    # 1b. accel/tcg/tb-maint.c: invalidate both ways
    p = Path("accel/tcg/tb-maint.c")
    s = p.read_text()
    if "jc->array[h].tb2" not in s:
        old_inv = """            if (qatomic_read(&jc->array[h].tb) == tb) {
                qatomic_set(&jc->array[h].tb, NULL);
            }"""
        new_inv = """            if (qatomic_read(&jc->array[h].tb) == tb) {
                qatomic_set(&jc->array[h].tb, NULL);
            }
            if (qatomic_read(&jc->array[h].tb2) == tb) {
                qatomic_set(&jc->array[h].tb2, NULL);
            }"""
        assert old_inv in s, "tb-maint.c invalidation block changed"
        p.write_text(s.replace(old_inv, new_inv, 1))

    # 1c. accel/tcg/translate-all.c: flush both ways
    p = Path("accel/tcg/translate-all.c")
    s = p.read_text()
    if "jc->array[i].tb2" not in s:
        old_fl = """        qatomic_set(&jc->array[i].tb, NULL);"""
        new_fl = """        qatomic_set(&jc->array[i].tb, NULL);
        qatomic_set(&jc->array[i].tb2, NULL);"""
        assert old_fl in s, "translate-all.c flush block changed"
        p.write_text(s.replace(old_fl, new_fl, 1))

    # 1d. accel/tcg/cputlb.c: clear both ways on page invalidation
    p = Path("accel/tcg/cputlb.c")
    s = p.read_text()
    if "jc->array[i0 + i].tb2" not in s:
        old_cp = """        qatomic_set(&jc->array[i0 + i].tb, NULL);"""
        new_cp = """        qatomic_set(&jc->array[i0 + i].tb, NULL);
        qatomic_set(&jc->array[i0 + i].tb2, NULL);"""
        assert old_cp in s, "cputlb.c page-clear block changed"
        p.write_text(s.replace(old_cp, new_cp, 1))

# 1e. Optional runtime PM_FAST_FPU=1 (forces FPCR.FZ|FZ16 flush-to-zero; default OFF = strict IEEE-754)
p = Path("target/arm/vfp_fpscr.c")
if p.is_file():
    s = p.read_text()
    if "PM_FAST_FPU" not in s and "vfp_set_fpcr_to_host(env, val, mask);" in s:
        fpu_hook = """    {
        static int pm_fast_fpu = -1;
        uint32_t pm_host_val = val;
        uint32_t pm_host_mask = mask;
        if (unlikely(pm_fast_fpu < 0)) {
            const char *e = getenv("PM_FAST_FPU");
            pm_fast_fpu = (e && e[0] == '1') ? 1 : 0;
        }
        if (unlikely(pm_fast_fpu == 1)) {
            pm_host_val |= FPCR_FZ;
            pm_host_mask |= FPCR_FZ;
            if (cpu_isar_feature(any_fp16, cpu)) {
                pm_host_val |= FPCR_FZ16;
                pm_host_mask |= FPCR_FZ16;
            }
        }
        vfp_set_fpcr_to_host(env, pm_host_val, pm_host_mask);
    }"""
        p.write_text(s.replace("    vfp_set_fpcr_to_host(env, val, mask);", fpu_hook, 1))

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

if [[ -f "$SRC_DIR/contrib/plugins/hotblocks.c" ]]; then
  sed -i 's/limit = 20;/limit = 256;/' "$SRC_DIR/contrib/plugins/hotblocks.c"
fi

BASE_CFLAGS="-O3 -march=${MARCH} -mtune=${MARCH} -fno-plt -fno-semantic-interposition"
BASE_CXXFLAGS="-O3 -march=${MARCH} -mtune=${MARCH} -fno-plt"

configure_and_build() {
  local bdir="$1" extra_c="$2" extra_ld="$3"
  rm -rf "$bdir" && mkdir -p "$bdir"
  (
    cd "$bdir"
    CFLAGS="${BASE_CFLAGS}${extra_c:+ ${extra_c}}" \
    CXXFLAGS="${BASE_CXXFLAGS}${extra_c:+ ${extra_c}}" \
    LDFLAGS="${extra_ld}" \
    ../configure \
      --target-list=aarch64-softmmu \
      --disable-modules \
      --enable-plugins \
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
    ninja -j"$(nproc)" qemu-system-aarch64 contrib/plugins/libhotblocks.so contrib/plugins/libcache.so || ninja -j"$(nproc)" qemu-system-aarch64
  )
}

run_pgo_training() {
  local stage1_bin="$1"
  local prof="$PGO_PROFILE"
  if [[ -z "$prof" ]]; then
    for cand in rgvitapro-rocknix tsps-spruce r36s-archr; do
      if [[ -f "$BENCH_DIR/base/${cand}/sys-golden.qcow2" && -f "$BENCH_DIR/profiles/${cand}/profile.env" ]]; then
        prof="$cand"; break
      fi
    done
  fi
  if [[ -z "$prof" || ! -f "$BENCH_DIR/profiles/${prof}/profile.env" ]]; then
    echo "[build-qemu-turbo] ERROR: No golden VM profile found for --pgo training (pass --pgo-profile)" >&2
    exit 1
  fi
  # shellcheck disable=SC1090
  source "$BENCH_DIR/profiles/${prof}/profile.env"

  # Auto-pick a real cached port disk for Mono/Unity/VirGL training if not explicitly specified
  if [[ -z "$PGO_PORT_DISK" ]]; then
    if [[ "$prof" == "rgvitapro-rocknix" && -f "$BENCH_DIR/port-disks/laika-rgvitapro.qcow2" ]]; then
      PGO_PORT_DISK="laika-rgvitapro"
      PGO_LAUNCH="${PGO_LAUNCH:-Laika Aged Through Blood.sh}"
    elif [[ "$prof" == "tsps-spruce" && -f "$BENCH_DIR/port-disks/corpseparty-tsps.qcow2" ]]; then
      PGO_PORT_DISK="corpseparty-tsps"
      PGO_LAUNCH="${PGO_LAUNCH:-Corpse Party.sh}"
    fi
  fi

  local slot=8
  local workdir="/dev/shm/pm-${prof}-slot-${slot}"
  local ssh_port=$((SSH_PORT_BASE + slot))
  local ssh_opts=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5)

  echo "[build-qemu-turbo] PGO training on profile=${prof} (slot ${slot}, port_disk=${PGO_PORT_DISK:-none})..."
  PM_QEMU_BIN="$stage1_bin" PM_SKIP_CAL_ENV=1 "$BENCH_DIR/start-slot.sh" "$slot" accurate "$prof"

  local booted=0
  for _ in $(seq 1 120); do
    if ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "true" 2>/dev/null; then
      booted=1; break
    fi
    sleep 1
  done
  if (( booted == 0 )); then
    echo "[build-qemu-turbo] ERROR: PGO Stage-1 VM failed to boot within 120s" >&2
    [[ -f "$workdir/qemu.pid" ]] && kill "$(cat "$workdir/qemu.pid")" 2>/dev/null || true
    rm -rf "$workdir"
    exit 1
  fi

  if [[ -n "${GUEST_WAYLAND_DISPLAY:-}" ]]; then
    for _ in $(seq 1 30); do
      ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "test -S '${GUEST_XDG_RUNTIME_DIR}/${GUEST_WAYLAND_DISPLAY}'" 2>/dev/null && break
      sleep 1
    done
  fi
  local prep="${PROFILE_PREPARE_CMD:-true}"
  ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "${prep}; mkdir -p '${GUEST_PORTS_DIR}'" 2>/dev/null || true

  # 1. Run pm-probe-2.0 microbenchmarks (trains INT, NEON gvec, 32 MiB SoftMMU ptr_chase, indirect jump table, fp_phys softfloat)
  local probe_bin="$BENCH_DIR/pm-probe.aarch64"
  [[ ! -x "$probe_bin" ]] && probe_bin="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/pm-probe.aarch64"
  if [[ -x "$probe_bin" ]]; then
    echo "[build-qemu-turbo] PGO training step 1: pm-probe-2.0 inside guest..."
    scp -q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -P "$ssh_port" "$probe_bin" root@127.0.0.1:/tmp/pm-probe
    ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "chmod +x /tmp/pm-probe && /tmp/pm-probe --out /tmp/pgo-fp.json --ports-dir '${GUEST_PORTS_DIR}' --duration-ms 1200 --skip-io" >/dev/null 2>&1 || true
  fi

  # 2. Optional real game workload (trains helper_lookup_tb_ptr / tb_htable_lookup / VirGL / FMOD audio)
  if [[ -n "$PGO_PORT_DISK" && -n "$PGO_LAUNCH" && -f "$BENCH_DIR/port-disks/${PGO_PORT_DISK}.qcow2" ]]; then
    echo "[build-qemu-turbo] PGO training step 2: real game (${PGO_PORT_DISK} / ${PGO_LAUNCH}) for ${PGO_TRAIN_SEC}s..."
    qemu-img create -q -f qcow2 -b "$BENCH_DIR/port-disks/${PGO_PORT_DISK}.qcow2" -F qcow2 "$workdir/game.qcow2"
    "$BENCH_DIR/analyze-media.py" qmp_hotplug_scsi "$workdir/qmp.sock" "$workdir/game.qcow2" sdcard_io >/dev/null
    local roms_root roms_q launch_q ports_q
    roms_root="$(dirname "$GUEST_PORTS_DIR")"
    roms_q="$(printf '%q' "$roms_root")"
    ports_q="$(printf '%q' "$GUEST_PORTS_DIR")"
    launch_q="$(printf '%q' "$PGO_LAUNCH")"
    ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "
      for _ in \$(seq 1 30); do [ -b /dev/sda ] && break; sleep 0.1; done
      udevadm settle --timeout=3 2>/dev/null || sleep 0.3
      modprobe exfat 2>/dev/null || true
      systemctl stop storage-roms.mount 2>/dev/null || true
      for _ in 1 2 3; do umount -l ${roms_q} 2>/dev/null || break; done
      mkdir -p ${roms_q}
      mount -t exfat -o umask=000 /dev/sda ${roms_q}
      chmod +x ${ports_q}/${launch_q} 2>/dev/null || true
      export HOME='${GUEST_HOME}' XDG_RUNTIME_DIR='${GUEST_XDG_RUNTIME_DIR}' MESA_GLES_VERSION_OVERRIDE=3.1
      [[ -n '${GUEST_WAYLAND_DISPLAY:-}' ]] && export WAYLAND_DISPLAY='${GUEST_WAYLAND_DISPLAY:-}'
      for kv in ${PROFILE_ENV_VARS:-}; do [[ \"\$kv\" == *=* ]] && export \"\$kv\"; done
      cd ${ports_q}
      nohup ./${launch_q} >/tmp/pgo-game.log 2>&1 </dev/null &
      echo \$! > /tmp/pgo-game.pid
    " || true
    # Wait for load + send a few gamepad taps + grab one VNC frame so VNC/egl readback paths get profiled too
    local half=$(( PGO_TRAIN_SEC / 2 ))
    sleep "$half"
    if [[ -S "$workdir/vpad.sock" ]]; then
      local acts_b64
      acts_b64=$(printf 'tap A 150\nsleep 2\ntap A 150\nsleep 2\nstick L 28000 0\nsleep 1\nstick L 0 0\n' | base64 -w0)
      "$BENCH_DIR/analyze-media.py" vpad_run "$workdir/vpad.sock" "$workdir/qmp.sock" "$workdir" "$acts_b64" >/dev/null 2>&1 || true
    fi
    "$BENCH_DIR/analyze-media.py" qmp_shot "$workdir/qmp.sock" "$workdir/pgo_snap.png" >/dev/null 2>&1 || true
    sleep "$(( PGO_TRAIN_SEC - half ))"
    ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "pid=\$(cat /tmp/pgo-game.pid 2>/dev/null || echo 0); [[ \$pid -gt 0 ]] && kill -TERM \$pid 2>/dev/null || true" || true
    sleep 1
  fi

  # 3. Graceful QMP quit is REQUIRED so __gcov_exit() flushes all .gcda files!
  local qpid
  qpid=$(cat "$workdir/qemu.pid" 2>/dev/null || echo 0)
  echo "[build-qemu-turbo] Sending graceful QMP quit (PID ${qpid}) to flush .gcda profile counters..."
  python3 - "$workdir/qmp.sock" <<'PY' || true
import json, socket, sys
s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
s.settimeout(5.0)
s.connect(sys.argv[1])
f = s.makefile("rwb", buffering=0)
f.readline()
f.write(b'{"execute":"qmp_capabilities"}\n'); f.readline()
f.write(b'{"execute":"quit"}\n'); f.readline()
s.close()
PY
  for _ in $(seq 1 30); do
    [[ "$qpid" -gt 0 ]] && kill -0 "$qpid" 2>/dev/null || break
    sleep 0.5
  done
  if [[ "$qpid" -gt 0 ]] && kill -0 "$qpid" 2>/dev/null; then
    kill -TERM "$qpid" 2>/dev/null || true
    sleep 2
  fi
  rm -rf "$workdir"
}

BOLT_LDFLAGS=""
if (( ENABLE_BOLT == 1 )); then
  BOLT_LDFLAGS="-Wl,--emit-relocs"
fi

run_bolt_optimize() {
  local in_bin="$1" out_bolt="$2"
  if ! command -v llvm-bolt >/dev/null 2>&1 || ! command -v perf2bolt >/dev/null 2>&1 || ! command -v perf >/dev/null 2>&1; then
    echo "[build-qemu-turbo] WARNING: --bolt requested but llvm-bolt/perf2bolt/perf missing; skipping BOLT" >&2
    return 1
  fi
  local prof="$PGO_PROFILE"
  if [[ -z "$prof" ]]; then
    for cand in rgvitapro-rocknix tsps-spruce h700-muos r36s-archr; do
      if [[ -f "$BENCH_DIR/base/${cand}/sys-golden.qcow2" && -f "$BENCH_DIR/profiles/${cand}/profile.env" ]]; then
        prof="$cand"; break
      fi
    done
  fi
  [[ -n "$prof" && -f "$BENCH_DIR/profiles/${prof}/profile.env" ]] || return 1
  # shellcheck disable=SC1090
  source "$BENCH_DIR/profiles/${prof}/profile.env"

  local slot=9
  local workdir="/dev/shm/pm-${prof}-slot-${slot}"
  local ssh_port=$((SSH_PORT_BASE + slot))
  local ssh_opts=(-q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -o ConnectTimeout=5)
  local perf_data="$WORK_DIR/bolt-perf.data"
  local fdata="$WORK_DIR/bolt.fdata"
  rm -f "$perf_data" "$fdata"

  echo "[build-qemu-turbo] === Stage BOLT: Collecting AMD/Intel LBR perf profile on ${prof} (slot ${slot}) ==="
  PM_QEMU_BIN="$in_bin" PM_SKIP_CAL_ENV=1 "$BENCH_DIR/start-slot.sh" "$slot" accurate "$prof"
  local booted=0
  for _ in $(seq 1 90); do
    ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "true" 2>/dev/null && { booted=1; break; }
    sleep 1
  done
  local qpid
  qpid=$(cat "$workdir/qemu.pid" 2>/dev/null || echo 0)
  if (( booted == 0 || qpid <= 1 )); then
    [[ "$qpid" -gt 1 ]] && kill "$qpid" 2>/dev/null || true
    rm -rf "$workdir"
    return 1
  fi

  local probe_bin="$BENCH_DIR/pm-probe.aarch64"
  [[ ! -x "$probe_bin" ]] && probe_bin="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/pm-probe.aarch64"
  local perf_pid=0
  perf record -e cycles:u -j any,u -p "$qpid" -o "$perf_data" -- sleep 18 >/dev/null 2>&1 &
  perf_pid=$!
  if [[ -x "$probe_bin" ]]; then
    scp -q -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o BatchMode=yes -P "$ssh_port" "$probe_bin" root@127.0.0.1:/tmp/pm-probe 2>/dev/null || true
    ssh "${ssh_opts[@]}" -p "$ssh_port" root@127.0.0.1 "chmod +x /tmp/pm-probe && /tmp/pm-probe --out /tmp/bolt-fp.json --ports-dir '${GUEST_PORTS_DIR}' --duration-ms 1500 --skip-io" >/dev/null 2>&1 || true
  else
    sleep 15
  fi
  wait "$perf_pid" 2>/dev/null || true
  kill -TERM "$qpid" 2>/dev/null || true
  sleep 0.5
  rm -rf "$workdir"

  if [[ ! -s "$perf_data" ]]; then
    echo "[build-qemu-turbo] WARNING: BOLT perf.data empty; skipping BOLT" >&2
    return 1
  fi
  if perf2bolt --strict=0 -p "$perf_data" -o "$fdata" "$in_bin" 2>&1 && [[ -s "$fdata" ]]; then
    if llvm-bolt "$in_bin" -o "$out_bolt" -data="$fdata" \
         --reorder-blocks=ext-tsp --reorder-functions=hfsort --split-functions --split-all-cold --icf=all --use-gnu-stack --hugify 2>&1; then
      echo "[build-qemu-turbo] BOLT optimization succeeded: $out_bolt"
      return 0
    fi
  fi
  echo "[build-qemu-turbo] WARNING: perf2bolt/llvm-bolt failed; keeping non-BOLT PGO+LTO binary" >&2
  return 1
}

if (( ENABLE_PGO == 1 )); then
  rm -rf "$PGO_DIR" && mkdir -p "$PGO_DIR"
  echo "[build-qemu-turbo] === Stage 1/2: Building PGO-instrumented QEMU (${QEMU_VER}, march=${MARCH}, 2way_jc=${ENABLE_2WAY_JC}) ==="
  configure_and_build "$SRC_DIR/build-pgo-gen" "-fprofile-generate=${PGO_DIR} -fprofile-update=atomic" "-fprofile-generate=${PGO_DIR}"
  run_pgo_training "$SRC_DIR/build-pgo-gen/qemu-system-aarch64"

  GCDA_CNT=$(find "$PGO_DIR" -name '*.gcda' 2>/dev/null | wc -l)
  echo "[build-qemu-turbo] Collected ${GCDA_CNT} .gcda profile files in ${PGO_DIR}"
  if (( GCDA_CNT == 0 )); then
    echo "[build-qemu-turbo] ERROR: Zero .gcda files produced — aborting Stage 2" >&2
    exit 1
  fi

  echo "[build-qemu-turbo] === Stage 2/2: Building PGO+LTO optimized QEMU (${QEMU_VER}, march=${MARCH}, bolt=${ENABLE_BOLT}) ==="
  configure_and_build "$SRC_DIR/build-pgo-use" "-fprofile-use=${PGO_DIR} -fprofile-correction -Wno-error=missing-profile -Wno-error=coverage-mismatch" "-fprofile-use=${PGO_DIR}${BOLT_LDFLAGS:+ ${BOLT_LDFLAGS}}"
  BUILT_BIN="$SRC_DIR/build-pgo-use/qemu-system-aarch64"
else
  echo "[build-qemu-turbo] Building LTO host-native QEMU (${QEMU_VER}, march=${MARCH}, 2way_jc=${ENABLE_2WAY_JC}, bolt=${ENABLE_BOLT})..."
  configure_and_build "$SRC_DIR/build-turbo" "" "${BOLT_LDFLAGS}"
  BUILT_BIN="$SRC_DIR/build-turbo/qemu-system-aarch64"
fi

if (( ENABLE_BOLT == 1 )); then
  BOLT_BIN="${BUILT_BIN}.bolt"
  if run_bolt_optimize "$BUILT_BIN" "$BOLT_BIN" && [[ -x "$BOLT_BIN" ]]; then
    BUILT_BIN="$BOLT_BIN"
  fi
fi

# Atomic install avoids ETXTBSY when warm-pool slots are currently running the previous binary
cp -f "$BUILT_BIN" "${OUT_BIN}.new"
chmod +x "${OUT_BIN}.new"
mv -f "${OUT_BIN}.new" "$OUT_BIN"
PLUGIN_SRC_DIR="$(dirname "$BUILT_BIN")/contrib/plugins"
if [[ -d "$PLUGIN_SRC_DIR" ]]; then
  mkdir -p "$BENCH_DIR/lib/qemu-plugins"
  for _plg in libhotblocks.so libcache.so; do
    if [[ -f "$PLUGIN_SRC_DIR/$_plg" ]]; then
      cp -f "$PLUGIN_SRC_DIR/$_plg" "$BENCH_DIR/lib/qemu-plugins/${_plg}.new"
      chmod 755 "$BENCH_DIR/lib/qemu-plugins/${_plg}.new"
      mv -f "$BENCH_DIR/lib/qemu-plugins/${_plg}.new" "$BENCH_DIR/lib/qemu-plugins/${_plg}"
    fi
  done
fi
echo "[build-qemu-turbo] Installed: $OUT_BIN ($(du -h "$OUT_BIN" | awk '{print $1}'), PGO=${ENABLE_PGO})"
"$OUT_BIN" --version

if (( KEEP_WORK == 0 )); then
  rm -rf "$WORK_DIR"
fi
