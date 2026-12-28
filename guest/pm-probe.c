// pm-probe.c — Zero-dependency static Hardware-Twin fingerprinter for PortMaster handhelds & QEMU guests (v2.2).
// Measures per-cluster CPU (INT ALU + ARM NEON SIMD + L2/DRAM bandwidth + game-engine kernels:
// 32 MiB SoftMMU pointer-chasing, indirect virtual-dispatch interpreter, scalar IEEE-754 2D physics,
// and I-cache SMC self-modifying-code micro-benchmark + active cpufreq governor/MHz),
// idle RAM/ZRAM/CMA, exFAT/ports microSD sequential & 4K random IOPS, ABI (GLIBC/pagesize/armhf), display & gamepad.
//
// Build (ARM64 static): aarch64-linux-gnu-gcc -static -O2 -Wall -Wextra -Werror guest/pm-probe.c -o pm-probe.aarch64 -lm
// Build (native test):  gcc -O2 -Wall -Wextra -Werror guest/pm-probe.c -o /tmp/pm-probe -lm
#define _GNU_SOURCE
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <linux/fb.h>
#include <math.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <time.h>
#include <unistd.h>

#ifdef __GLIBC__
#include <gnu/libc-version.h>
#endif

#if defined(__aarch64__) || defined(__ARM_NEON)
#include <arm_neon.h>
#define HAVE_ARM_NEON 1
#else
#define HAVE_ARM_NEON 0
#endif

#define MAX_CPUS 64
#define MAX_CLUSTERS 8

typedef struct {
    int cpu_ids[MAX_CPUS];
    int count;
    int capacity;
    long max_khz;
    long cur_khz;
    char governor[32];
    double int_mops;
    double neon_mops;
    double mem_mbps;
    double ptr_chase_mops;
    double indirect_mops;
    double fp_phys_mops;
    double smc_kops;
    double composite_score;
    double game_score;
} CpuCluster;

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static int read_first_line(const char *path, char *buf, size_t sz) {
    FILE *f = fopen(path, "r");
    if (!f) return -1;
    if (!fgets(buf, (int)sz, f)) {
        fclose(f);
        return -1;
    }
    fclose(f);
    size_t len = strlen(buf);
    while (len > 0 && (buf[len - 1] == '\n' || buf[len - 1] == '\r' || buf[len - 1] == '\0')) {
        buf[--len] = '\0';
    }
    return 0;
}

static long read_long_file(const char *path, long fallback) {
    char buf[128];
    if (read_first_line(path, buf, sizeof(buf)) != 0) return fallback;
    char *end = NULL;
    long v = strtol(buf, &end, 10);
    return (end && end != buf) ? v : fallback;
}

static void json_escape(FILE *out, const char *s) {
    fputc('"', out);
    for (const unsigned char *p = (const unsigned char *)s; p && *p; p++) {
        if (*p == '"' || *p == '\\') {
            fputc('\\', out);
            fputc(*p, out);
        } else if (*p == '\n') {
            fputs("\\n", out);
        } else if (*p == '\r') {
            fputs("\\r", out);
        } else if (*p == '\t') {
            fputs("\\t", out);
        } else if (*p >= 0x20) {
            fputc(*p, out);
        }
    }
    fputc('"', out);
}

static int pin_to_cpu(int cpu_id) {
    cpu_set_t set;
    CPU_ZERO(&set);
    if (cpu_id >= 0 && cpu_id < CPU_SETSIZE) {
        CPU_SET(cpu_id, &set);
        return sched_setaffinity(0, sizeof(set), &set);
    }
    return -1;
}

// 1. Branchy integer ALU + small LUT mix (approximates GML/Lua/Mono/game-logic workload)
static volatile uint64_t g_int_sink = 0;

static double bench_int_mops(double target_sec) {
    static uint32_t lut[256];
    for (uint32_t i = 0; i < 256; i++) {
        lut[i] = (i * 2654435761u) ^ (i >> 3);
    }
    uint64_t x = 0x9e3779b97f4a7c15ULL;
    uint64_t acc = 0x123456789abcdef0ULL;
    uint64_t ops = 0;
    const uint64_t chunk = 200000;
    double t0 = now_sec();
    double elapsed = 0.0;

    do {
        for (uint64_t i = 0; i < chunk; i++) {
            x ^= x << 13;
            x ^= x >> 7;
            x ^= x << 17;
            uint32_t idx = (uint32_t)(x & 255u);
            uint32_t v = lut[idx];
            if ((v & 3u) == 0u) {
                acc += (x ^ v);
            } else if ((v & 3u) == 1u) {
                acc ^= (x + (uint64_t)v * 33u);
            } else {
                acc = ((acc << 5) | (acc >> 59)) + v;
            }
        }
        ops += chunk * 8ULL; // ~8 integer ops per iteration
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    g_int_sink ^= acc ^ x;
    return (elapsed > 1e-6) ? ((double)ops / 1e6 / elapsed) : 0.0;
}

// 2. Vector SIMD workload (ARM NEON f32x4 FMA/blend on aarch64/arm, 4-wide portable float loop on x86_64)
static volatile float g_simd_sink = 0.0f;

static double bench_neon_mops(double target_sec) {
    float a[1024] __attribute__((aligned(16)));
    float b[1024] __attribute__((aligned(16)));
    float c[1024] __attribute__((aligned(16)));
    for (int i = 0; i < 1024; i++) {
        a[i] = 0.25f + (float)(i & 63) * 0.01f;
        b[i] = 0.50f + (float)((i * 7) & 63) * 0.005f;
        c[i] = 0.125f;
    }

    uint64_t ops = 0;
    double t0 = now_sec();
    double elapsed = 0.0;
    float sum = 0.0f;

    do {
#if HAVE_ARM_NEON
        float32x4_t acc0 = vdupq_n_f32(0.0f);
        float32x4_t acc1 = vdupq_n_f32(0.0f);
        float32x4_t k = vdupq_n_f32(0.9995f);
        for (int rep = 0; rep < 32; rep++) {
            for (int i = 0; i < 1024; i += 8) {
                float32x4_t va0 = vld1q_f32(&a[i]);
                float32x4_t vb0 = vld1q_f32(&b[i]);
                float32x4_t vc0 = vld1q_f32(&c[i]);
                float32x4_t va1 = vld1q_f32(&a[i + 4]);
                float32x4_t vb1 = vld1q_f32(&b[i + 4]);
                float32x4_t vc1 = vld1q_f32(&c[i + 4]);
                vc0 = vmlaq_f32(vc0, va0, vb0);
                vc1 = vmlaq_f32(vc1, va1, vb1);
                vc0 = vmulq_f32(vc0, k);
                vc1 = vmulq_f32(vc1, k);
                vst1q_f32(&c[i], vc0);
                vst1q_f32(&c[i + 4], vc1);
                acc0 = vaddq_f32(acc0, vc0);
                acc1 = vaddq_f32(acc1, vc1);
            }
        }
        float tmp[4];
        vst1q_f32(tmp, vaddq_f32(acc0, acc1));
        sum += tmp[0] + tmp[1] + tmp[2] + tmp[3];
#else
        float acc = 0.0f;
        for (int rep = 0; rep < 32; rep++) {
            for (int i = 0; i < 1024; i++) {
                float v = (c[i] + a[i] * b[i]) * 0.9995f;
                c[i] = v;
                acc += v;
            }
        }
        sum += acc;
#endif
        ops += 32ULL * 1024ULL * 4ULL; // 4 fp ops per lane
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    g_simd_sink += sum;
    return (elapsed > 1e-6) ? ((double)ops / 1e6 / elapsed) : 0.0;
}

// 3. L2/DRAM streaming + strided bandwidth sweep (8 MiB working set)
static volatile uint64_t g_mem_sink = 0;

static double bench_mem_mbps(double target_sec) {
    const size_t bytes = 8u * 1024u * 1024u;
    const size_t n = bytes / sizeof(uint64_t);
    uint64_t *buf = (uint64_t *)malloc(bytes);
    if (!buf) return 0.0;
    for (size_t i = 0; i < n; i++) buf[i] = (uint64_t)i * 11400714819323198485ULL;

    uint64_t total_bytes = 0;
    uint64_t acc = 0;
    double t0 = now_sec();
    double elapsed = 0.0;

    do {
        // Sequential read + write pass (16 MiB traffic)
        for (size_t i = 0; i < n; i += 4) {
            uint64_t v0 = buf[i];
            uint64_t v1 = buf[i + 1];
            uint64_t v2 = buf[i + 2];
            uint64_t v3 = buf[i + 3];
            buf[i] = v0 ^ 0x55aa55aaULL;
            acc += v0 + v1 + v2 + v3;
        }
        // Cache-line strided read pass (64B stride)
        for (size_t i = 0; i < n; i += 8) {
            acc ^= buf[i];
        }
        total_bytes += bytes + (bytes / 4) + (bytes / 8);
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    g_mem_sink ^= acc;
    free(buf);
    return (elapsed > 1e-6) ? ((double)total_bytes / (1024.0 * 1024.0) / elapsed) : 0.0;
}

// 4. Random 32 MiB pointer-chasing across 64B cache lines (beats desktop 16 MiB L3 & exercises QEMU SoftMMU TLB,
// approximating scattered Unity/Mono/V8/Box2D object-heap traversal)
static volatile uint32_t g_ptr_sink = 0;

static double bench_ptr_chase_mops(double target_sec) {
    const uint32_t stride_u32 = 16u; // 64 bytes per node (1 cache line)
    const uint32_t num_nodes = 524288u; // 524288 * 64B = 32 MiB
    uint32_t *arena = (uint32_t *)malloc((size_t)num_nodes * stride_u32 * sizeof(uint32_t));
    if (!arena) return 0.0;

    // Build a single randomized Hamiltonian cycle (Sattolo's algorithm) so every hop is data-dependent
    uint32_t *perm = (uint32_t *)malloc((size_t)num_nodes * sizeof(uint32_t));
    if (!perm) {
        free(arena);
        return 0.0;
    }
    for (uint32_t i = 0; i < num_nodes; i++) perm[i] = i;
    uint64_t rng = 0xd1b54a32d192ed03ULL;
    for (uint32_t i = num_nodes - 1u; i > 0u; i--) {
        rng ^= rng << 13;
        rng ^= rng >> 7;
        rng ^= rng << 17;
        uint32_t j = (uint32_t)(rng % i); // strictly < i for Sattolo single cycle
        uint32_t tmp = perm[i];
        perm[i] = perm[j];
        perm[j] = tmp;
    }
    for (uint32_t i = 0; i < num_nodes; i++) {
        uint32_t cur = perm[i];
        uint32_t nxt = perm[(i + 1u) % num_nodes];
        arena[(size_t)cur * stride_u32] = nxt * stride_u32;
    }
    free(perm);

    uint32_t idx = 0u;
    uint64_t hops = 0;
    const uint64_t chunk = 65536ULL;
    double t0 = now_sec();
    double elapsed = 0.0;

    do {
        for (uint64_t i = 0; i < chunk; i += 4ULL) {
            idx = arena[idx];
            idx = arena[idx];
            idx = arena[idx];
            idx = arena[idx];
        }
        hops += chunk;
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    g_ptr_sink ^= idx;
    free(arena);
    return (elapsed > 1e-6) ? ((double)hops / 1e6 / elapsed) : 0.0;
}

// 5. Indirect virtual-dispatch / bytecode interpreter loop (16 noinline handlers exercising branch predictor
// and QEMU TCG TB jump-cache lookups, approximating Mono JIT / V8 / GML / C++ vtable calls)
typedef uint64_t (*DispatchFn)(uint64_t a, uint64_t b);

#define DEF_OP(N, EXPR) \
    __attribute__((noinline)) static uint64_t disp_op_##N(uint64_t a, uint64_t b) { return (EXPR); }

DEF_OP(0,  a + b + 1u)
DEF_OP(1,  a ^ (b << 3))
DEF_OP(2,  (a - b) ^ 0x55aa55aaULL)
DEF_OP(3,  ((a << 5) | (a >> 59)) + b)
DEF_OP(4,  (a * 33u) ^ b)
DEF_OP(5,  a + ((b >> 2) ^ 0x9e3779b9ULL))
DEF_OP(6,  (a ^ b) + (b & 255u))
DEF_OP(7,  ((a >> 7) | (a << 57)) ^ b)
DEF_OP(8,  a + (b * 17u) + 7u)
DEF_OP(9,  (a ^ (b >> 5)) + 0x12345u)
DEF_OP(10, a - ((b << 1) ^ 0x7f4a7c15ULL))
DEF_OP(11, ((a << 11) | (a >> 53)) + (b ^ 13u))
DEF_OP(12, (a & 0xffffffffULL) + (b >> 1) + 0x3c6ef372ULL)
DEF_OP(13, (a ^ (a >> 16)) + b)
DEF_OP(14, (a * 65599u) ^ (b + 3u))
DEF_OP(15, ((a >> 3) + (b << 2)) ^ 0xa5a5a5a5ULL)

static volatile uint64_t g_indirect_sink = 0;

static double bench_indirect_mops(double target_sec) {
    static DispatchFn const table[16] = {
        disp_op_0, disp_op_1, disp_op_2, disp_op_3,
        disp_op_4, disp_op_5, disp_op_6, disp_op_7,
        disp_op_8, disp_op_9, disp_op_10, disp_op_11,
        disp_op_12, disp_op_13, disp_op_14, disp_op_15
    };
    uint8_t bc[4096];
    uint64_t rng = 0x243f6a8885a308d3ULL;
    for (int i = 0; i < 4096; i++) {
        rng ^= rng << 13;
        rng ^= rng >> 7;
        rng ^= rng << 17;
        bc[i] = (uint8_t)(rng & 15u);
    }

    uint64_t acc = 0x0123456789abcdefULL;
    uint64_t b = 0xfedcba9876543210ULL;
    uint64_t calls = 0;
    double t0 = now_sec();
    double elapsed = 0.0;

    do {
        for (int rep = 0; rep < 32; rep++) {
            for (int i = 0; i < 4096; i++) {
                uint8_t op = bc[i] ^ (uint8_t)(acc & 3u);
                acc = table[op & 15u](acc, b);
                b = (b + 0x9e3779b97f4a7c15ULL) ^ (acc >> 11);
            }
        }
        calls += 32ULL * 4096ULL;
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    g_indirect_sink ^= acc ^ b;
    return (elapsed > 1e-6) ? ((double)calls / 1e6 / elapsed) : 0.0;
}

// 6. Scalar IEEE-754 float 2D rigid-body physics kernel (sqrtf, pairwise separation, impulse clamping, AABB branches —
// explicitly non-vectorized to mirror Box2D / Unity C++ scalar physics)
typedef struct {
    float x, y, vx, vy, r;
} PhysBody;

static volatile float g_phys_sink = 0.0f;

__attribute__((noinline))
#if defined(__GNUC__) && !defined(__clang__)
__attribute__((optimize("no-tree-vectorize")))
#endif
static double bench_fp_phys_mops(double target_sec) {
    PhysBody b[128];
    for (int i = 0; i < 128; i++) {
        b[i].x = (float)((i * 37) % 100) * 0.5f;
        b[i].y = (float)((i * 53) % 100) * 0.5f;
        b[i].vx = ((i & 1) ? 1.0f : -1.0f) * (0.25f + (float)(i & 7) * 0.1f);
        b[i].vy = ((i & 2) ? 1.0f : -1.0f) * (0.20f + (float)(i & 5) * 0.1f);
        b[i].r = 1.5f + (float)(i & 3) * 0.25f;
    }

    const float dt = 0.0166667f;
    uint64_t ops = 0;
    double t0 = now_sec();
    double elapsed = 0.0;

    do {
        for (int step = 0; step < 8; step++) {
#if defined(__clang__)
#pragma clang loop vectorize(disable)
#endif
            for (int i = 0; i < 128; i++) {
                b[i].vy -= 9.81f * dt;
                b[i].x += b[i].vx * dt;
                b[i].y += b[i].vy * dt;
                if (b[i].x < 0.0f) { b[i].x = 0.0f; b[i].vx = -b[i].vx * 0.85f; }
                else if (b[i].x > 50.0f) { b[i].x = 50.0f; b[i].vx = -b[i].vx * 0.85f; }
                if (b[i].y < 0.0f) { b[i].y = 0.0f; b[i].vy = -b[i].vy * 0.85f; }
                else if (b[i].y > 50.0f) { b[i].y = 50.0f; b[i].vy = -b[i].vy * 0.85f; }
            }
            for (int i = 0; i < 128; i++) {
#if defined(__clang__)
#pragma clang loop vectorize(disable)
#endif
                for (int j = i + 1; j < 128; j++) {
                    float dx = b[j].x - b[i].x;
                    float dy = b[j].y - b[i].y;
                    float dist2 = dx * dx + dy * dy + 1e-6f;
                    float rsum = b[i].r + b[j].r;
                    if (dist2 < rsum * rsum) {
                        float dist = sqrtf(dist2);
                        float inv = 1.0f / dist;
                        float nx = dx * inv;
                        float ny = dy * inv;
                        float rvx = b[j].vx - b[i].vx;
                        float rvy = b[j].vy - b[i].vy;
                        float vn = rvx * nx + rvy * ny;
                        if (vn < 0.0f) {
                            float imp = -0.9f * vn;
                            b[i].vx -= imp * nx;
                            b[i].vy -= imp * ny;
                            b[j].vx += imp * nx;
                            b[j].vy += imp * ny;
                        }
                    }
                }
            }
        }
        // 8 steps * (128*127/2 = 8128 pairs * ~8 fp ops)
        ops += 8ULL * 8128ULL * 8ULL;
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    float sum = 0.0f;
    for (int i = 0; i < 128; i++) sum += b[i].x + b[i].y + b[i].vx + b[i].vy;
    g_phys_sink += sum;
    return (elapsed > 1e-6) ? ((double)ops / 1e6 / elapsed) : 0.0;
}

// 7. Self-Modifying Code / I-cache invalidation micro-benchmark (kilo-patches/sec).
// Exposes the exact gap between real ARM64 (dc cvau; ic ivau in ~ns) vs QEMU SoftMMU 4KB PAGE_WRITE_INV traps.
static volatile uint32_t g_smc_sink = 0;

static double bench_smc_kops(double target_sec) {
    if (target_sec > 0.25) target_sec = 0.25;
#if defined(__aarch64__) || defined(__x86_64__)
    unsigned char *page = (unsigned char *)mmap(
        NULL, 4096, PROT_READ | PROT_WRITE | PROT_EXEC,
        MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (page == MAP_FAILED) return 0.0;

    uint32_t (*fn)(void) = (uint32_t (*)(void))(void *)page;
    uint64_t ops = 0;
    uint32_t acc = 0;
    uint32_t imm = 1u;
    double t0 = now_sec();
    double elapsed = 0.0;

    do {
        for (int i = 0; i < 64; i++) {
            imm = (imm + 7u) & 0xFFFFu;
#if defined(__aarch64__)
            uint32_t insn0 = 0x52800000u | (imm << 5); /* movz w0, #imm */
            uint32_t insn1 = 0xd65f03c0u;              /* ret */
            memcpy(page, &insn0, 4);
            memcpy(page + 4, &insn1, 4);
            __builtin___clear_cache((char *)page, (char *)page + 8);
#elif defined(__x86_64__)
            page[0] = 0xB8; /* mov eax, imm32 */
            memcpy(page + 1, &imm, 4);
            page[5] = 0xC3; /* ret */
            __builtin___clear_cache((char *)page, (char *)page + 6);
#endif
            acc += fn();
        }
        ops += 64ULL;
        elapsed = now_sec() - t0;
    } while (elapsed < target_sec);

    g_smc_sink ^= acc;
    munmap(page, 4096);
    return (elapsed > 1e-6) ? ((double)ops / 1e3 / elapsed) : 0.0;
#else
    (void)target_sec;
    return 0.0;
#endif
}

static int cpu_is_online(int cpu, const cpu_set_t *avail_mask) {
    if (avail_mask && cpu >= 0 && cpu < CPU_SETSIZE && !CPU_ISSET(cpu, avail_mask)) {
        return 0;
    }
    char p_onl[128];
    snprintf(p_onl, sizeof(p_onl), "/sys/devices/system/cpu/cpu%d/online", cpu);
    if (access(p_onl, R_OK) == 0 && read_long_file(p_onl, 1) == 0) {
        return 0;
    }
    return 1;
}

static int discover_clusters(CpuCluster clusters[MAX_CLUSTERS]) {
    cpu_set_t avail_mask;
    int have_mask = (sched_getaffinity(0, sizeof(avail_mask), &avail_mask) == 0);
    int ncpu_limit = MAX_CPUS;
    if (!have_mask) {
        int n = (int)sysconf(_SC_NPROCESSORS_CONF);
        if (n >= 1 && n < ncpu_limit) ncpu_limit = n;
    }

    int nclusters = 0;
    for (int cpu = 0; cpu < ncpu_limit; cpu++) {
        if (have_mask) {
            if (!CPU_ISSET(cpu, &avail_mask)) continue;
        } else {
            char p_dir[128];
            snprintf(p_dir, sizeof(p_dir), "/sys/devices/system/cpu/cpu%d", cpu);
            if (access(p_dir, F_OK) != 0) continue;
        }
        if (!cpu_is_online(cpu, have_mask ? &avail_mask : NULL)) continue;
        char p_cap[128], p_freq[128];
        snprintf(p_cap, sizeof(p_cap), "/sys/devices/system/cpu/cpu%d/cpu_capacity", cpu);
        snprintf(p_freq, sizeof(p_freq), "/sys/devices/system/cpu/cpu%d/cpufreq/scaling_max_freq", cpu);
        long khz = read_long_file(p_freq, 0);
        if (khz <= 0) {
            snprintf(p_freq, sizeof(p_freq), "/sys/devices/system/cpu/cpu%d/cpufreq/cpuinfo_max_freq", cpu);
            khz = read_long_file(p_freq, 0);
        }
        int cap = (int)read_long_file(p_cap, 1024);

        int found = -1;
        for (int c = 0; c < nclusters; c++) {
            if (clusters[c].capacity == cap && clusters[c].max_khz == khz) {
                found = c;
                break;
            }
        }
        if (found < 0 && nclusters < MAX_CLUSTERS) {
            found = nclusters++;
            memset(&clusters[found], 0, sizeof(CpuCluster));
            clusters[found].capacity = cap;
            clusters[found].max_khz = khz;
        }
        if (found >= 0 && clusters[found].count < MAX_CPUS) {
            clusters[found].cpu_ids[clusters[found].count++] = cpu;
        }
    }
    return nclusters;
}

typedef struct {
    long mem_total_mb;
    long mem_avail_idle_mb;
    long zram_total_mb;
    long cma_total_mb;
    long cma_free_mb;
} MemStats;

static MemStats collect_mem_stats(void) {
    MemStats st = {0, 0, 0, 0, 0};
    FILE *f = fopen("/proc/meminfo", "r");
    if (f) {
        char line[256];
        while (fgets(line, sizeof(line), f)) {
            long val = 0;
            if (sscanf(line, "MemTotal: %ld kB", &val) == 1) st.mem_total_mb = val / 1024;
            else if (sscanf(line, "MemAvailable: %ld kB", &val) == 1) st.mem_avail_idle_mb = val / 1024;
            else if (sscanf(line, "CmaTotal: %ld kB", &val) == 1) st.cma_total_mb = val / 1024;
            else if (sscanf(line, "CmaFree: %ld kB", &val) == 1) st.cma_free_mb = val / 1024;
        }
        fclose(f);
    }
    long zbytes = read_long_file("/sys/block/zram0/disksize", 0);
    st.zram_total_mb = zbytes / (1024 * 1024);
    return st;
}

typedef struct {
    int ok;
    char dir[256];
    double seq_write_bps;
    double seq_read_bps;
    double rand_4k_iops;
} StorageStats;

static void detect_ports_dir(char *out, size_t sz, const char *override_dir) {
    if (override_dir && override_dir[0]) {
        snprintf(out, sz, "%s", override_dir);
        return;
    }
    const char *candidates[] = {
        "/storage/roms/ports",
        "/mnt/SDCARD/Roms/ports",
        "/mnt/SDCARD/Roms/PORTS",
        "/roms/ports",
        "/roms2/ports",
        "/mnt/sdcard/ROMS/Ports",
        "/mnt/mmc/ROMS/Ports",
        "/mnt/SDCARD/Data/ports",
        "/userdata/roms/ports",
        "/tmp",
        NULL
    };
    for (int i = 0; candidates[i]; i++) {
        if (access(candidates[i], W_OK) == 0) {
            snprintf(out, sz, "%s", candidates[i]);
            return;
        }
    }
    snprintf(out, sz, "/tmp");
}

static StorageStats bench_storage(const char *ports_dir, size_t file_mb, int rand_ops) {
    StorageStats st;
    memset(&st, 0, sizeof(st));
    snprintf(st.dir, sizeof(st.dir), "%s", ports_dir);

    char fpath[320];
    snprintf(fpath, sizeof(fpath), "%s/.pm_probe_io_%d.tmp", ports_dir, (int)getpid());

    const size_t blk = 256u * 1024u;
    const size_t total = file_mb * 1024u * 1024u;
    unsigned char *buf = (unsigned char *)malloc(blk);
    if (!buf) return st;
    for (size_t i = 0; i < blk; i++) buf[i] = (unsigned char)((i * 31u + 17u) & 0xffu);

    int fd = open(fpath, O_CREAT | O_TRUNC | O_RDWR, 0600);
    if (fd < 0) {
        free(buf);
        return st;
    }

    // Sequential write + fsync
    double t0 = now_sec();
    size_t written = 0;
    while (written < total) {
        ssize_t w = write(fd, buf, blk);
        if (w <= 0) break;
        written += (size_t)w;
    }
    fsync(fd);
    double tw = now_sec() - t0;
    if (written > 0 && tw > 1e-6) st.seq_write_bps = (double)written / tw;

    // Evict page cache for this file before measuring reads
#ifdef POSIX_FADV_DONTNEED
    posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED);
#endif
    lseek(fd, 0, SEEK_SET);

    // Sequential read
    t0 = now_sec();
    size_t read_tot = 0;
    while (read_tot < written) {
        ssize_t r = read(fd, buf, blk);
        if (r <= 0) break;
        read_tot += (size_t)r;
    }
    double tr = now_sec() - t0;
    if (read_tot > 0 && tr > 1e-6) st.seq_read_bps = (double)read_tot / tr;

    // Random 4K reads
#ifdef POSIX_FADV_DONTNEED
    posix_fadvise(fd, 0, 0, POSIX_FADV_DONTNEED);
#endif
    size_t num_4k = written / 4096u;
    if (num_4k > 1 && rand_ops > 0) {
        uint64_t rng = 0x123456789abcdef1ULL;
        int done = 0;
        t0 = now_sec();
        for (int i = 0; i < rand_ops; i++) {
            rng ^= rng << 13;
            rng ^= rng >> 7;
            rng ^= rng << 17;
            off_t off = (off_t)((rng % num_4k) * 4096u);
            if (pread(fd, buf, 4096u, off) == 4096) done++;
        }
        double ti = now_sec() - t0;
        if (done > 0 && ti > 1e-6) st.rand_4k_iops = (double)done / ti;
    }

    close(fd);
    unlink(fpath);
    free(buf);
    st.ok = (written > 0);
    return st;
}

static void detect_display(int *w_out, int *h_out, int *hz_out, char *backend, size_t bsz) {
    *w_out = 0;
    *h_out = 0;
    *hz_out = 60;
    const char *wl = getenv("WAYLAND_DISPLAY");
    snprintf(backend, bsz, "%s", (wl && wl[0]) ? "wayland" : "kmsdrm");

    // Probe DRM modes first
    DIR *d = opendir("/sys/class/drm");
    if (d) {
        struct dirent *de;
        while ((de = readdir(d)) != NULL) {
            if (strncmp(de->d_name, "card", 4) != 0 || !strchr(de->d_name, '-')) continue;
            char st_path[320], mode_path[320], status[32], mode[64];
            snprintf(st_path, sizeof(st_path), "/sys/class/drm/%s/status", de->d_name);
            if (read_first_line(st_path, status, sizeof(status)) == 0 && strcmp(status, "connected") == 0) {
                snprintf(mode_path, sizeof(mode_path), "/sys/class/drm/%s/modes", de->d_name);
                if (read_first_line(mode_path, mode, sizeof(mode)) == 0) {
                    int w = 0, h = 0;
                    if (sscanf(mode, "%dx%d", &w, &h) == 2 && w > 0 && h > 0) {
                        *w_out = w;
                        *h_out = h;
                        break;
                    }
                }
            }
        }
        closedir(d);
    }

    if (*w_out == 0) {
        int fb_fd = open("/dev/fb0", O_RDONLY);
        if (fb_fd >= 0) {
            struct fb_var_screeninfo vinfo;
            memset(&vinfo, 0, sizeof(vinfo));
            if (ioctl(fb_fd, FBIOGET_VSCREENINFO, &vinfo) == 0 && vinfo.xres > 0 && vinfo.yres > 0) {
                *w_out = (int)vinfo.xres;
                *h_out = (int)vinfo.yres;
            }
            close(fb_fd);
        }
    }

    if (*w_out == 0) {
        char mbuf[64];
        if (read_first_line("/sys/class/graphics/fb0/mode", mbuf, sizeof(mbuf)) == 0) {
            const char *p = strchr(mbuf, ':');
            p = p ? (p + 1) : mbuf;
            int w = 0, h = 0;
            if (sscanf(p, "%dx%d", &w, &h) == 2 && w > 0 && h > 0) {
                *w_out = w;
                *h_out = h;
            }
        }
    }

    if (*w_out == 0) {
        char vbuf[64];
        if (read_first_line("/sys/class/graphics/fb0/virtual_size", vbuf, sizeof(vbuf)) == 0) {
            int w = 0, h = 0;
            if (sscanf(vbuf, "%d,%d", &w, &h) == 2 && w > 0 && h > 0) {
                *w_out = w;
                *h_out = h;
            }
        }
    }
}

static void detect_gamepad(char *name_out, size_t nsz, char *vid_out, size_t vsz, char *pid_out, size_t psz) {
    snprintf(name_out, nsz, "unknown");
    snprintf(vid_out, vsz, "0x0000");
    snprintf(pid_out, psz, "0x0000");

    FILE *f = fopen("/proc/bus/input/devices", "r");
    if (!f) return;
    char line[512];
    char cur_name[128] = "";
    char cur_vid[16] = "0000";
    char cur_pid[16] = "0000";
    int is_js = 0;

    while (fgets(line, sizeof(line), f)) {
        if (line[0] == '\n') {
            if (is_js && cur_name[0]) {
                snprintf(name_out, nsz, "%s", cur_name);
                snprintf(vid_out, vsz, "0x%s", cur_vid);
                snprintf(pid_out, psz, "0x%s", cur_pid);
                break;
            }
            cur_name[0] = '\0';
            is_js = 0;
            continue;
        }
        if (strncmp(line, "I:", 2) == 0) {
            char *vp = strstr(line, "Vendor=");
            char *pp = strstr(line, "Product=");
            if (vp) sscanf(vp + 7, "%4s", cur_vid);
            if (pp) sscanf(pp + 8, "%4s", cur_pid);
        } else if (strncmp(line, "N: Name=\"", 9) == 0) {
            const char *s = line + 9;
            const char *e = strrchr(s, '"');
            size_t len = e ? (size_t)(e - s) : strlen(s);
            if (len >= sizeof(cur_name)) len = sizeof(cur_name) - 1;
            memcpy(cur_name, s, len);
            cur_name[len] = '\0';
        } else if (strncmp(line, "H: Handlers=", 12) == 0) {
            if (strstr(line, "js0") || strstr(line, "js1")) is_js = 1;
        }
    }
    fclose(f);
}

static void detect_system_glibc(char *out, size_t sz) {
    const char *paths[] = {
        "/lib/libc.so.6",
        "/usr/lib/libc.so.6",
        "/lib/aarch64-linux-gnu/libc.so.6",
        "/usr/lib/aarch64-linux-gnu/libc.so.6",
        "/lib64/libc.so.6",
        NULL
    };
    int best_maj = -1, best_min = -1;
    for (int p = 0; paths[p]; p++) {
        FILE *f = fopen(paths[p], "rb");
        if (!f) continue;
        unsigned char buf[65536];
        size_t n;
        char tok[32];
        size_t tlen = 0;
        while ((n = fread(buf, 1, sizeof(buf), f)) > 0) {
            for (size_t i = 0; i < n; i++) {
                unsigned char ch = buf[i];
                if (ch >= 0x20 && ch < 0x7f) {
                    if (tlen + 1 < sizeof(tok)) tok[tlen++] = (char)ch;
                } else {
                    if (tlen >= 9 && strncmp(tok, "GLIBC_", 6) == 0) {
                        tok[tlen] = '\0';
                        int maj = 0, min = 0;
                        if (sscanf(tok + 6, "%d.%d", &maj, &min) == 2 && maj == 2 && min >= 17 && min <= 99) {
                            if (maj > best_maj || (maj == best_maj && min > best_min)) {
                                best_maj = maj;
                                best_min = min;
                            }
                        }
                    }
                    tlen = 0;
                }
            }
        }
        fclose(f);
        if (best_maj > 0) break;
    }
    if (best_maj > 0) {
        snprintf(out, sz, "%d.%d", best_maj, best_min);
        return;
    }
#ifdef __GLIBC__
    snprintf(out, sz, "%s", gnu_get_libc_version());
#else
    snprintf(out, sz, "unknown");
#endif
}

static int detect_compat_armhf(void) {
    if (access("/lib/ld-linux-armhf.so.3", F_OK) == 0 ||
        access("/usr/lib/ld-linux-armhf.so.3", F_OK) == 0 ||
        access("/lib/arm-linux-gnueabihf/ld-linux-armhf.so.3", F_OK) == 0) {
        return 1;
    }
    return 0;
}

int main(int argc, char **argv) {
    const char *out_path = NULL;
    const char *ports_dir_arg = NULL;
    int duration_ms = 600;   // per microbenchmark (3 * 0.6s = ~1.8s per cluster)
    int io_mb = 8;           // sequential I/O test size in MiB
    int io_rand_ops = 512;   // 4K random read operations
    int skip_io = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) {
            out_path = argv[++i];
        } else if (strcmp(argv[i], "--ports-dir") == 0 && i + 1 < argc) {
            ports_dir_arg = argv[++i];
        } else if (strcmp(argv[i], "--duration-ms") == 0 && i + 1 < argc) {
            duration_ms = atoi(argv[++i]);
            if (duration_ms < 50) duration_ms = 50;
        } else if (strcmp(argv[i], "--io-mb") == 0 && i + 1 < argc) {
            io_mb = atoi(argv[++i]);
            if (io_mb < 1) io_mb = 1;
        } else if (strcmp(argv[i], "--rand-ops") == 0 && i + 1 < argc) {
            io_rand_ops = atoi(argv[++i]);
        } else if (strcmp(argv[i], "--skip-io") == 0) {
            skip_io = 1;
        } else if (strcmp(argv[i], "--help") == 0 || strcmp(argv[i], "-h") == 0) {
            fprintf(stderr,
                "Usage: pm-probe [--out fingerprint.json] [--ports-dir /storage/roms/ports] "
                "[--duration-ms 600] [--io-mb 8] [--rand-ops 512] [--skip-io]\n");
            return 0;
        }
    }

    double dur_sec = (double)duration_ms / 1000.0;

    // 1. Collect memory BEFORE heavy allocations (idle snapshot)
    MemStats mem = collect_mem_stats();

    // 2. Discover CPU clusters and benchmark each cluster pinned to its first CPU
    CpuCluster clusters[MAX_CLUSTERS];
    int nclusters = discover_clusters(clusters);
    for (int c = 0; c < nclusters; c++) {
        pin_to_cpu(clusters[c].cpu_ids[0]);
        clusters[c].int_mops = bench_int_mops(dur_sec);
        clusters[c].neon_mops = bench_neon_mops(dur_sec);
        clusters[c].mem_mbps = bench_mem_mbps(dur_sec);
        clusters[c].ptr_chase_mops = bench_ptr_chase_mops(dur_sec);
        clusters[c].indirect_mops = bench_indirect_mops(dur_sec);
        clusters[c].fp_phys_mops = bench_fp_phys_mops(dur_sec);
        clusters[c].smc_kops = bench_smc_kops(dur_sec);
        {
            char p_cur[128], p_gov[128];
            int c0 = clusters[c].cpu_ids[0];
            snprintf(p_cur, sizeof(p_cur), "/sys/devices/system/cpu/cpu%d/cpufreq/scaling_cur_freq", c0);
            clusters[c].cur_khz = read_long_file(p_cur, 0);
            snprintf(p_gov, sizeof(p_gov), "/sys/devices/system/cpu/cpu%d/cpufreq/scaling_governor", c0);
            if (read_first_line(p_gov, clusters[c].governor, sizeof(clusters[c].governor)) != 0) {
                snprintf(clusters[c].governor, sizeof(clusters[c].governor), "unknown");
            }
        }
        clusters[c].composite_score =
            0.50 * clusters[c].int_mops +
            0.30 * clusters[c].neon_mops +
            0.20 * clusters[c].mem_mbps;
        clusters[c].game_score =
            0.35 * (clusters[c].ptr_chase_mops * 10.0) +
            0.35 * (clusters[c].indirect_mops * 5.0) +
            0.30 * clusters[c].fp_phys_mops;
    }

    // 3. Storage microSD/ports benchmark
    char ports_dir[256];
    detect_ports_dir(ports_dir, sizeof(ports_dir), ports_dir_arg);
    StorageStats stor;
    memset(&stor, 0, sizeof(stor));
    snprintf(stor.dir, sizeof(stor.dir), "%s", ports_dir);
    if (!skip_io) {
        stor = bench_storage(ports_dir, (size_t)io_mb, io_rand_ops);
    }

    // 4. ABI, DTB model, display, gamepad
    struct utsname uts;
    memset(&uts, 0, sizeof(uts));
    uname(&uts);

    char dtb_model[256] = "unknown";
    if (read_first_line("/proc/device-tree/model", dtb_model, sizeof(dtb_model)) != 0) {
        snprintf(dtb_model, sizeof(dtb_model), "unknown");
    }

    char glibc_ver[32] = "unknown";
    detect_system_glibc(glibc_ver, sizeof(glibc_ver));
    long pagesize = sysconf(_SC_PAGESIZE);
    int compat_armhf = detect_compat_armhf();

    int disp_w = 0, disp_h = 0, disp_hz = 60;
    char disp_backend[32] = "kmsdrm";
    detect_display(&disp_w, &disp_h, &disp_hz, disp_backend, sizeof(disp_backend));

    char pad_name[128], pad_vid[16], pad_pid[16];
    detect_gamepad(pad_name, sizeof(pad_name), pad_vid, sizeof(pad_vid), pad_pid, sizeof(pad_pid));

    FILE *out = stdout;
    if (out_path && strcmp(out_path, "-") != 0) {
        out = fopen(out_path, "w");
        if (!out) {
            perror("fopen --out");
            return 1;
        }
    }

    fprintf(out, "{\n");
    fprintf(out, "  \"schema_version\": 1,\n");
    fprintf(out, "  \"probe_version\": \"pm-probe-2.2\",\n");
    fprintf(out, "  \"device_tree_model\": "); json_escape(out, dtb_model); fprintf(out, ",\n");
    fprintf(out, "  \"abi\": {\n");
    fprintf(out, "    \"arch\": "); json_escape(out, uts.machine); fprintf(out, ",\n");
    fprintf(out, "    \"kernel_release\": "); json_escape(out, uts.release); fprintf(out, ",\n");
    fprintf(out, "    \"pagesize\": %ld,\n", pagesize);
    fprintf(out, "    \"max_glibc\": "); json_escape(out, glibc_ver); fprintf(out, ",\n");
    fprintf(out, "    \"compat_armhf\": %s,\n", compat_armhf ? "true" : "false");
    fprintf(out, "    \"neon_enabled\": %s,\n", HAVE_ARM_NEON ? "true" : "false");
    fprintf(out, "    \"display_backend\": "); json_escape(out, disp_backend); fprintf(out, "\n");
    fprintf(out, "  },\n");

    fprintf(out, "  \"cpu_clusters\": [\n");
    for (int c = 0; c < nclusters; c++) {
        fprintf(out, "    {\n");
        fprintf(out, "      \"index\": %d,\n", c);
        fprintf(out, "      \"cpus\": [");
        for (int j = 0; j < clusters[c].count; j++) {
            fprintf(out, "%s%d", j ? ", " : "", clusters[c].cpu_ids[j]);
        }
        fprintf(out, "],\n");
        fprintf(out, "      \"count\": %d,\n", clusters[c].count);
        fprintf(out, "      \"capacity\": %d,\n", clusters[c].capacity);
        fprintf(out, "      \"max_khz\": %ld,\n", clusters[c].max_khz);
        fprintf(out, "      \"scaling_cur_freq_mhz\": %ld,\n", clusters[c].cur_khz / 1000L);
        fprintf(out, "      \"scaling_governor\": "); json_escape(out, clusters[c].governor[0] ? clusters[c].governor : "unknown"); fprintf(out, ",\n");
        fprintf(out, "      \"int_mops\": %.2f,\n", clusters[c].int_mops);
        fprintf(out, "      \"neon_mops\": %.2f,\n", clusters[c].neon_mops);
        fprintf(out, "      \"mem_mbps\": %.2f,\n", clusters[c].mem_mbps);
        fprintf(out, "      \"ptr_chase_mops\": %.2f,\n", clusters[c].ptr_chase_mops);
        fprintf(out, "      \"indirect_mops\": %.2f,\n", clusters[c].indirect_mops);
        fprintf(out, "      \"fp_phys_mops\": %.2f,\n", clusters[c].fp_phys_mops);
        fprintf(out, "      \"smc_kops\": %.2f,\n", clusters[c].smc_kops);
        fprintf(out, "      \"composite_score\": %.2f,\n", clusters[c].composite_score);
        fprintf(out, "      \"game_score\": %.2f\n", clusters[c].game_score);
        fprintf(out, "    }%s\n", (c + 1 < nclusters) ? "," : "");
    }
    fprintf(out, "  ],\n");

    fprintf(out, "  \"memory\": {\n");
    fprintf(out, "    \"mem_total_mb\": %ld,\n", mem.mem_total_mb);
    fprintf(out, "    \"mem_avail_idle_mb\": %ld,\n", mem.mem_avail_idle_mb);
    fprintf(out, "    \"zram_mb\": %ld,\n", mem.zram_total_mb);
    fprintf(out, "    \"cma_total_mb\": %ld,\n", mem.cma_total_mb);
    fprintf(out, "    \"cma_free_mb\": %ld\n", mem.cma_free_mb);
    fprintf(out, "  },\n");

    fprintf(out, "  \"storage_ports\": {\n");
    fprintf(out, "    \"ok\": %s,\n", stor.ok ? "true" : "false");
    fprintf(out, "    \"dir\": "); json_escape(out, stor.dir); fprintf(out, ",\n");
    fprintf(out, "    \"seq_read_bps\": %.0f,\n", stor.seq_read_bps);
    fprintf(out, "    \"seq_write_bps\": %.0f,\n", stor.seq_write_bps);
    fprintf(out, "    \"rand_4k_iops\": %.1f\n", stor.rand_4k_iops);
    fprintf(out, "  },\n");

    fprintf(out, "  \"display\": {\n");
    fprintf(out, "    \"width\": %d,\n", disp_w);
    fprintf(out, "    \"height\": %d,\n", disp_h);
    fprintf(out, "    \"refresh_hz\": %d\n", disp_hz);
    fprintf(out, "  },\n");

    fprintf(out, "  \"gamepad\": {\n");
    fprintf(out, "    \"name\": "); json_escape(out, pad_name); fprintf(out, ",\n");
    fprintf(out, "    \"vendor\": "); json_escape(out, pad_vid); fprintf(out, ",\n");
    fprintf(out, "    \"product\": "); json_escape(out, pad_pid); fprintf(out, "\n");
    fprintf(out, "  }\n");
    fprintf(out, "}\n");

    if (out != stdout) fclose(out);
    return 0;
}
