/*
 * pm-glstats-trace.h — Lightweight cold-path Flight Recorder (caller module+0xRVA),
 * SIGUSR1 one-shot FBO/VkRenderPass inspector, and async-signal-safe Crash Dumper.
 *
 * Included directly by guest/pm-glstats.c to preserve single-file compilation across
 * x86_64, aarch64, and armhf (including Ubuntu 24.04 t64 ABI) with GLIBC_2.17+ compatibility.
 */
#ifndef PM_GLSTATS_TRACE_H
#define PM_GLSTATS_TRACE_H

#include <elf.h>
#include <inttypes.h>
#include <signal.h>
#include <stdbool.h>
#include <sys/syscall.h>
#include <ucontext.h>

#if UINTPTR_MAX > 0xffffffffU
typedef Elf64_Ehdr pm_trace_ehdr_t;
#else
typedef Elf32_Ehdr pm_trace_ehdr_t;
#endif

#define PM_FR_CAP     256U
#define PM_MAX_PASSES 64U

typedef struct {
    uint64_t seq;
    uint64_t mono_us;
    uint32_t frame_no;
    int32_t  tid;
    char     kind[24];
    char     caller[96];
    char     detail[128];
} pm_fr_entry_t;

typedef struct {
    uint32_t pass_idx;
    char     api[8];
    uint64_t target_id;
    int32_t  width;
    int32_t  height;
    uint32_t internal_format;
    uint32_t draw_calls;
    uint32_t clears;
    uint32_t mid_stalls;
    uint32_t last_program;
    char     first_caller[96];
} pm_pass_entry_t;

static char g_trace_base[512];
static char g_trace_comm[64];
static int  g_trace_inited = 0;

static pm_fr_entry_t g_fr_ring[PM_FR_CAP];
static uint64_t g_fr_seq = 0;
static uint32_t g_fr_cat_stall = 0;
static uint32_t g_fr_cat_tex   = 0;
static uint32_t g_fr_cat_dgl   = 0;
static uint32_t g_fr_cat_exfat = 0;
static uint32_t g_fr_cat_dl    = 0;

static volatile sig_atomic_t g_sigusr1_armed = 0;
static int g_pass_capture_active = 0;
static uint32_t g_pass_count = 0;
static pm_pass_entry_t g_passes[PM_MAX_PASSES];
static pthread_mutex_t g_pass_lock = PTHREAD_MUTEX_INITIALIZER;
static void (*g_pass_dump_prog_cb)(uint32_t program) = NULL;
static volatile int g_in_crash_handler = 0;

static __thread int32_t tl_trace_tid = 0;
static __thread int     tl_in_rva = 0;

static inline int32_t pm_trace_tid(void) {
    if (__builtin_expect(tl_trace_tid == 0, 0)) {
        tl_trace_tid = (int32_t)syscall(SYS_gettid);
    }
    return tl_trace_tid;
}

static inline uint64_t pm_trace_mono_us(void) {
    struct timespec ts;
    if (clock_gettime(CLOCK_MONOTONIC, &ts) != 0) return 0;
    return (uint64_t)ts.tv_sec * 1000000ULL + (uint64_t)(ts.tv_nsec / 1000L);
}

static void pm_trace_scopy(char *dst, size_t cap, const char *src) {
    if (!cap) return;
    if (!src) { dst[0] = '\0'; return; }
    size_t n = 0;
    while (src[n] && n + 1U < cap) {
        dst[n] = src[n];
        n++;
    }
    dst[n] = '\0';
}

static void pm_trace_sanitize_json(char *s) {
    if (!s) return;
    for (size_t i = 0; s[i]; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c == '"' || c == '\\' || c < 0x20U || c >= 0x7fU) {
            s[i] = '\'';
        }
    }
}

static void pm_trace_safe_write(int fd, const void *buf, size_t len) {
    const char *p = (const char *)buf;
    while (len > 0) {
        ssize_t r = write(fd, p, len);
        if (r <= 0) {
            if (r < 0 && errno == EINTR) continue;
            break;
        }
        p += (size_t)r;
        len -= (size_t)r;
    }
}

static void pm_trace_safe_puts(int fd, const char *s) {
    if (!s) return;
    size_t n = 0;
    while (s[n]) n++;
    pm_trace_safe_write(fd, s, n);
}

static void pm_trace_safe_put_hex(int fd, uintptr_t val) {
    char buf[2 + sizeof(uintptr_t) * 2];
    buf[0] = '0';
    buf[1] = 'x';
    size_t digits = sizeof(uintptr_t) * 2;
    for (size_t i = 0; i < digits; i++) {
        unsigned nib = (unsigned)((val >> ((digits - 1U - i) * 4U)) & 0xfU);
        buf[2 + i] = (char)(nib < 10U ? ('0' + nib) : ('a' + (nib - 10U)));
    }
    pm_trace_safe_write(fd, buf, 2 + digits);
}

static void pm_trace_safe_put_u64(int fd, uint64_t val) {
    char buf[24];
    size_t i = sizeof(buf);
    if (val == 0) {
        pm_trace_safe_write(fd, "0", 1);
        return;
    }
    while (val > 0 && i > 0) {
        buf[--i] = (char)('0' + (val % 10U));
        val /= 10U;
    }
    pm_trace_safe_write(fd, &buf[i], sizeof(buf) - i);
}

static void pm_resolve_rva(const void *ret_addr, char *out, size_t out_cap) {
    if (!out || out_cap == 0) return;
    if (!ret_addr || tl_in_rva) {
        pm_trace_scopy(out, out_cap, "unknown+0x0");
        return;
    }
    tl_in_rva = 1;
    uintptr_t pc = (uintptr_t)ret_addr;
#if defined(__arm__)
    pc &= ~(uintptr_t)1U;
#endif
    Dl_info info;
    if (dladdr((const void *)pc, &info) && info.dli_fname && info.dli_fbase) {
        const char *base_name = strrchr(info.dli_fname, '/');
        base_name = base_name ? (base_name + 1) : info.dli_fname;
        uintptr_t fbase = (uintptr_t)info.dli_fbase;
        uintptr_t rva = pc - fbase;
        const pm_trace_ehdr_t *eh = (const pm_trace_ehdr_t *)info.dli_fbase;
        if (memcmp(eh->e_ident, ELFMAG, SELFMAG) == 0 && eh->e_type == ET_EXEC) {
            rva = pc;
        }
        if (info.dli_sname && info.dli_sname[0]) {
            snprintf(out, out_cap, "%s+0x%" PRIxPTR " (%s)", base_name, rva, info.dli_sname);
        } else {
            snprintf(out, out_cap, "%s+0x%" PRIxPTR, base_name, rva);
        }
    } else {
        snprintf(out, out_cap, "anon+0x%" PRIxPTR, pc);
    }
    pm_trace_sanitize_json(out);
    tl_in_rva = 0;
}

static void pm_fr_record(uint32_t frame_no, const char *kind,
                         const void *ret_addr, const char *fmt, ...)
    __attribute__((format(printf, 4, 5)));

static void pm_fr_record(uint32_t frame_no, const char *kind,
                         const void *ret_addr, const char *fmt, ...) {
    int saved_errno = errno;
    uint64_t seq = __atomic_fetch_add(&g_fr_seq, 1ULL, __ATOMIC_RELAXED);
    pm_fr_entry_t *e = &g_fr_ring[seq & (PM_FR_CAP - 1U)];

    e->seq = seq + 1ULL;
    e->mono_us = pm_trace_mono_us();
    e->frame_no = frame_no;
    e->tid = pm_trace_tid();
    pm_trace_scopy(e->kind, sizeof(e->kind), kind);
    pm_resolve_rva(ret_addr, e->caller, sizeof(e->caller));

    if (fmt && fmt[0]) {
        va_list ap;
        va_start(ap, fmt);
        vsnprintf(e->detail, sizeof(e->detail), fmt, ap);
        va_end(ap);
    } else {
        e->detail[0] = '\0';
    }
    pm_trace_sanitize_json(e->detail);
    errno = saved_errno;
}

static size_t pm_fr_snapshot(pm_fr_entry_t *dst, size_t max_items) {
    uint64_t total = __atomic_load_n(&g_fr_seq, __ATOMIC_ACQUIRE);
    if (total == 0 || max_items == 0) return 0;
    uint64_t count = total < PM_FR_CAP ? total : PM_FR_CAP;
    if (count > max_items) count = max_items;
    uint64_t start = total - count;
    for (uint64_t i = 0; i < count; i++) {
        dst[i] = g_fr_ring[(start + i) & (PM_FR_CAP - 1U)];
    }
    return (size_t)count;
}

/* ---- SIGUSR1 One-Shot Frame Pass Inspector ---- */

static void pm_sigusr1_handler(int sig) {
    (void)sig;
    g_sigusr1_armed = 1;
}

static inline bool pm_pass_capture_active(void) {
    return __builtin_expect(__atomic_load_n(&g_pass_capture_active, __ATOMIC_RELAXED) != 0, 0);
}

static void pm_pass_begin_locked(const char *api, uint64_t target_id,
                                 int32_t w, int32_t h, uint32_t fmt, const void *ret_addr) {
    if (g_pass_count > 0 &&
        g_passes[g_pass_count - 1U].target_id == target_id &&
        strcmp(g_passes[g_pass_count - 1U].api, api) == 0) {
        if (w > 0 && g_passes[g_pass_count - 1U].width == 0) {
            g_passes[g_pass_count - 1U].width = w;
            g_passes[g_pass_count - 1U].height = h;
        }
        return;
    }
    if (g_pass_count >= PM_MAX_PASSES) return;
    pm_pass_entry_t *p = &g_passes[g_pass_count];
    memset(p, 0, sizeof(*p));
    p->pass_idx = g_pass_count++;
    pm_trace_scopy(p->api, sizeof(p->api), api);
    p->target_id = target_id;
    p->width = w;
    p->height = h;
    p->internal_format = fmt;
    pm_resolve_rva(ret_addr, p->first_caller, sizeof(p->first_caller));
}

static void pm_pass_begin(const char *api, uint64_t target_id,
                          int32_t w, int32_t h, uint32_t fmt, const void *ret_addr) {
    if (!pm_pass_capture_active()) return;
    pthread_mutex_lock(&g_pass_lock);
    if (g_pass_capture_active) pm_pass_begin_locked(api, target_id, w, h, fmt, ret_addr);
    pthread_mutex_unlock(&g_pass_lock);
}

static void pm_pass_record_draw(const char *api, uint64_t fbo_hint, int32_t w, int32_t h,
                                uint32_t program_id, const void *ret_addr) {
    if (!pm_pass_capture_active()) return;
    pthread_mutex_lock(&g_pass_lock);
    if (g_pass_capture_active) {
        if (g_pass_count == 0) {
            pm_pass_begin_locked(api, fbo_hint, w, h, 0, ret_addr);
        }
        pm_pass_entry_t *p = &g_passes[g_pass_count - 1U];
        p->draw_calls++;
        if (w > 0 && p->width == 0) { p->width = w; p->height = h; }
        if (program_id != 0) p->last_program = program_id;
        if (p->first_caller[0] == '\0') pm_resolve_rva(ret_addr, p->first_caller, sizeof(p->first_caller));
    }
    pthread_mutex_unlock(&g_pass_lock);
}

static void pm_pass_record_clear(void) {
    if (!pm_pass_capture_active()) return;
    pthread_mutex_lock(&g_pass_lock);
    if (g_pass_capture_active && g_pass_count > 0) g_passes[g_pass_count - 1U].clears++;
    pthread_mutex_unlock(&g_pass_lock);
}

static void pm_pass_record_stall(const void *ret_addr) {
    if (!pm_pass_capture_active()) return;
    pthread_mutex_lock(&g_pass_lock);
    if (g_pass_capture_active) {
        if (g_pass_count == 0) pm_pass_begin_locked("GLES", 0, 0, 0, 0, ret_addr);
        g_passes[g_pass_count - 1U].mid_stalls++;
    }
    pthread_mutex_unlock(&g_pass_lock);
}

static void pm_dump_passes_json_locked(uint32_t frame_no) {
    if (g_trace_base[0] == '\0') return;
    char tmp_path[560], dst_path[560];
    snprintf(tmp_path, sizeof(tmp_path), "%s.passes.tmp", g_trace_base);
    snprintf(dst_path, sizeof(dst_path), "%s.passes.json", g_trace_base);

    int fd = (int)syscall(SYS_openat, AT_FDCWD, tmp_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) return;
    FILE *fp = fdopen(fd, "w");
    if (!fp) { close(fd); return; }

    fprintf(fp, "{\n  \"pid\": %d,\n  \"comm\": \"%s\",\n  \"captured_frame\": %u,\n  \"pass_count\": %u,\n  \"passes\": [\n",
            (int)getpid(), g_trace_comm[0] ? g_trace_comm : "unknown", frame_no, g_pass_count);
    for (uint32_t i = 0; i < g_pass_count; i++) {
        const pm_pass_entry_t *p = &g_passes[i];
        if (p->last_program != 0 && g_pass_dump_prog_cb) {
            g_pass_dump_prog_cb(p->last_program);
        }
        fprintf(fp,
                "    {\"idx\": %u, \"api\": \"%s\", \"target\": \"0x%" PRIx64 "\", "
                "\"size\": \"%dx%d\", \"format\": \"0x%x\", \"draws\": %u, "
                "\"clears\": %u, \"stalls\": %u, \"program\": %u, \"caller\": \"%s\"}%s\n",
                p->pass_idx, p->api, p->target_id, p->width, p->height,
                p->internal_format, p->draw_calls, p->clears, p->mid_stalls,
                p->last_program, p->first_caller, (i + 1U < g_pass_count) ? "," : "");
    }
    fprintf(fp, "  ]\n}\n");
    fclose(fp);
    (void)rename(tmp_path, dst_path);
}

static void pm_pass_on_present(uint32_t frame_no) {
    if (__builtin_expect(__atomic_load_n(&g_pass_capture_active, __ATOMIC_RELAXED) != 0, 0)) {
        pthread_mutex_lock(&g_pass_lock);
        if (g_pass_capture_active) {
            pm_dump_passes_json_locked(frame_no);
            __atomic_store_n(&g_pass_capture_active, 0, __ATOMIC_RELEASE);
            g_pass_count = 0;
        }
        pthread_mutex_unlock(&g_pass_lock);
        return;
    }
    if (__builtin_expect(g_sigusr1_armed != 0, 0)) {
        pthread_mutex_lock(&g_pass_lock);
        if (g_sigusr1_armed) {
            g_sigusr1_armed = 0;
            g_pass_count = 0;
            __atomic_store_n(&g_pass_capture_active, 1, __ATOMIC_RELEASE);
        }
        pthread_mutex_unlock(&g_pass_lock);
    }
}

/* ---- Async-Signal-Safe Post-Mortem Crash Dumper (SA_SIGINFO) ---- */

struct _Unwind_Context;
typedef int (*pm_unwind_trace_fn)(struct _Unwind_Context *, void *);
typedef int (*pm_unwind_bt_fn)(pm_unwind_trace_fn, void *);
typedef uintptr_t (*pm_unwind_getip_fn)(struct _Unwind_Context *);

static pm_unwind_bt_fn    g_unwind_bt    = NULL;
static pm_unwind_getip_fn g_unwind_getip = NULL;

typedef struct {
    uintptr_t pcs[24];
    size_t    count;
} pm_bt_state_t;

static int pm_unwind_cb(struct _Unwind_Context *ctx, void *arg) {
    pm_bt_state_t *st = (pm_bt_state_t *)arg;
    if (!g_unwind_getip) return 5; /* _URC_END_OF_STACK */
    uintptr_t ip = g_unwind_getip(ctx);
    if (ip != 0) {
#if defined(__arm__)
        ip &= ~(uintptr_t)1U;
#endif
        if (st->count < 24U) {
            st->pcs[st->count++] = ip;
        } else {
            return 5;
        }
    }
    return 0; /* _URC_NO_REASON */
}

static void pm_write_crash_json_fd(int fd, int sig, const siginfo_t *si,
                                   uintptr_t pc, uintptr_t lr, const pm_bt_state_t *bt) {
    pm_trace_safe_puts(fd, "{\"pid\":");
    pm_trace_safe_put_u64(fd, (uint64_t)(unsigned)getpid());
    pm_trace_safe_puts(fd, ",\"comm\":\"");
    pm_trace_safe_puts(fd, g_trace_comm[0] ? g_trace_comm : "unknown");
    pm_trace_safe_puts(fd, "\",\"signal\":");
    pm_trace_safe_put_u64(fd, (uint64_t)(unsigned)sig);
    pm_trace_safe_puts(fd, ",\"si_code\":");
    pm_trace_safe_put_u64(fd, (uint64_t)(si ? (unsigned)si->si_code : 0U));
    pm_trace_safe_puts(fd, ",\"fault_addr\":\"");
    pm_trace_safe_put_hex(fd, si ? (uintptr_t)si->si_addr : 0U);
    pm_trace_safe_puts(fd, "\",\"pc\":\"");
    pm_trace_safe_put_hex(fd, pc);
    pm_trace_safe_puts(fd, "\",\"lr\":\"");
    pm_trace_safe_put_hex(fd, lr);
    pm_trace_safe_puts(fd, "\",\"backtrace_pcs\":[");
    if (bt) {
        for (size_t i = 0; i < bt->count; i++) {
            if (i > 0) pm_trace_safe_puts(fd, ",");
            pm_trace_safe_puts(fd, "\"");
            pm_trace_safe_put_hex(fd, bt->pcs[i]);
            pm_trace_safe_puts(fd, "\"");
        }
    }
    pm_trace_safe_puts(fd, "],\"flight_tail\":[");
    uint64_t total = __atomic_load_n(&g_fr_seq, __ATOMIC_RELAXED);
    uint64_t tail_n = total < 16ULL ? total : 16ULL;
    uint64_t start = total - tail_n;
    for (uint64_t i = 0; i < tail_n; i++) {
        const pm_fr_entry_t *e = &g_fr_ring[(start + i) & (PM_FR_CAP - 1U)];
        if (i > 0) pm_trace_safe_puts(fd, ",");
        pm_trace_safe_puts(fd, "{\"frame\":");
        pm_trace_safe_put_u64(fd, e->frame_no);
        pm_trace_safe_puts(fd, ",\"kind\":\"");
        pm_trace_safe_puts(fd, e->kind);
        pm_trace_safe_puts(fd, "\",\"caller\":\"");
        pm_trace_safe_puts(fd, e->caller);
        pm_trace_safe_puts(fd, "\",\"detail\":\"");
        pm_trace_safe_puts(fd, e->detail);
        pm_trace_safe_puts(fd, "\"}");
    }
    pm_trace_safe_puts(fd, "]}\n");
}

static void pm_crash_handler(int sig, siginfo_t *si, void *uctx) {
    if (__atomic_exchange_n(&g_in_crash_handler, 1, __ATOMIC_SEQ_CST) != 0) {
        _exit(128 + sig);
    }

    uintptr_t pc = 0, lr = 0;
    if (uctx) {
        const ucontext_t *uc = (const ucontext_t *)uctx;
#if defined(__aarch64__)
        pc = (uintptr_t)uc->uc_mcontext.pc;
        lr = (uintptr_t)uc->uc_mcontext.regs[30];
#elif defined(__arm__)
        pc = (uintptr_t)uc->uc_mcontext.arm_pc & ~(uintptr_t)1U;
        lr = (uintptr_t)uc->uc_mcontext.arm_lr & ~(uintptr_t)1U;
#elif defined(__x86_64__)
        pc = (uintptr_t)uc->uc_mcontext.gregs[REG_RIP];
#endif
    }

    if (g_trace_base[0] != '\0') {
        char crash_path[560], maps_path[560];
        pm_trace_scopy(crash_path, sizeof(crash_path), g_trace_base);
        pm_trace_scopy(maps_path, sizeof(maps_path), g_trace_base);
        size_t blen = 0;
        while (crash_path[blen]) blen++;
        pm_trace_scopy(crash_path + blen, sizeof(crash_path) - blen, ".crash.json");
        pm_trace_scopy(maps_path + blen, sizeof(maps_path) - blen, ".crash.maps");

        /* 1. Copy /proc/self/maps via raw syscalls (zero heap, zero hook recursion) */
        int m_in  = (int)syscall(SYS_openat, AT_FDCWD, "/proc/self/maps", O_RDONLY, 0);
        int m_out = (int)syscall(SYS_openat, AT_FDCWD, maps_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (m_in >= 0 && m_out >= 0) {
            char mbuf[1024];
            ssize_t nr;
            while ((nr = read(m_in, mbuf, sizeof(mbuf))) > 0) {
                pm_trace_safe_write(m_out, mbuf, (size_t)nr);
            }
        }
        if (m_in >= 0) close(m_in);
        if (m_out >= 0) close(m_out);

        /* 2. Persist core registers + flight_tail FIRST so crash info survives even if unwind faults */
        int fd = (int)syscall(SYS_openat, AT_FDCWD, crash_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
        if (fd >= 0) {
            pm_write_crash_json_fd(fd, sig, si, pc, lr, NULL);
            close(fd);
        }

        /* 3. Attempt best-effort _Unwind_Backtrace (pre-resolved outside signal handler) */
        if (g_unwind_bt && g_unwind_getip) {
            pm_bt_state_t bt;
            memset(&bt, 0, sizeof(bt));
            g_unwind_bt(pm_unwind_cb, &bt);
            if (bt.count > 0) {
                int fd2 = (int)syscall(SYS_openat, AT_FDCWD, crash_path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
                if (fd2 >= 0) {
                    pm_write_crash_json_fd(fd2, sig, si, pc, lr, &bt);
                    close(fd2);
                }
            }
        }
    }

    struct sigaction dfl;
    memset(&dfl, 0, sizeof(dfl));
    dfl.sa_handler = SIG_DFL;
    sigaction(sig, &dfl, NULL);
    syscall(SYS_tgkill, (int)getpid(), (int)syscall(SYS_gettid), sig);
    _exit(128 + sig);
}

static int pm_trace_skip_comm(const char *comm) {
    if (!comm || !comm[0]) return 1;
    static const char *const k_skip[] = {
        "sh", "bash", "dash", "ash", "busybox", "grep", "egrep", "sed", "awk", "gawk", "mawk",
        "find", "cat", "ls", "cp", "mv", "rm", "mkdir", "chmod", "chown", "sleep", "kill", "pkill",
        "tar", "gzip", "head", "tail", "cut", "tr", "wc", "sort", "uniq", "tee", "env", "dirname",
        "basename", "readlink", "stat", "date", "uname", "id", "ps", "pgrep", "su", "sudo", "sync",
        "sway", "weston", "cage", "wayfire", "labwc", "pm-vpad", NULL
    };
    for (size_t i = 0; k_skip[i]; i++) {
        if (strcmp(comm, k_skip[i]) == 0) return 1;
    }
    return 0;
}

static void pm_trace_init_once(const char *out_dir, const char *comm) {
    if (!out_dir || !out_dir[0]) return;
    if (pm_trace_skip_comm(comm)) return;
    if (__atomic_exchange_n(&g_trace_inited, 1, __ATOMIC_ACQ_REL) != 0) return;

    pm_trace_scopy(g_trace_comm, sizeof(g_trace_comm), comm ? comm : "unknown");
    snprintf(g_trace_base, sizeof(g_trace_base), "%s/stats.%d", out_dir, (int)getpid());

    struct sigaction sa_usr1;
    memset(&sa_usr1, 0, sizeof(sa_usr1));
    sa_usr1.sa_handler = pm_sigusr1_handler;
    sa_usr1.sa_flags = SA_RESTART;
    sigaction(SIGUSR1, &sa_usr1, NULL);

    const char *no_crash = getenv("PM_DISABLE_CRASH_TRAP");
    if (no_crash && strcmp(no_crash, "1") == 0) return;

    /* Pre-resolve libgcc_s unwind helpers lazily (zero UND _Unwind_* link dependency on busybox/rm/sh) */
    void *ug = dlsym(RTLD_DEFAULT, "_Unwind_Backtrace");
    void *ui = dlsym(RTLD_DEFAULT, "_Unwind_GetIP");
    if (!ug || !ui) {
        void *lh = dlopen("libgcc_s.so.1", RTLD_LAZY | RTLD_LOCAL);
        if (lh) {
            ug = dlsym(lh, "_Unwind_Backtrace");
            ui = dlsym(lh, "_Unwind_GetIP");
        }
    }
    if (ug && ui) {
        g_unwind_bt = (pm_unwind_bt_fn)ug;
        g_unwind_getip = (pm_unwind_getip_fn)ui;
    }

    struct sigaction sa;
    memset(&sa, 0, sizeof(sa));
    sa.sa_sigaction = pm_crash_handler;
    sa.sa_flags = SA_SIGINFO | SA_RESETHAND;
    sigaction(SIGSEGV, &sa, NULL);
    sigaction(SIGBUS,  &sa, NULL);
    sigaction(SIGILL,  &sa, NULL);
    sigaction(SIGABRT, &sa, NULL);
    sigaction(SIGFPE,  &sa, NULL);
}

#endif /* PM_GLSTATS_TRACE_H */
