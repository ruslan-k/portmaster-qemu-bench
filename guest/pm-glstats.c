/*
 * pm-glstats: lightweight zero-dependency LD_PRELOAD GLES/EGL profiler for PortMaster QEMU Bench.
 *
 * Captures per-frame metrics that Mesa's VirGL GALLIUM_HUD cannot report:
 *   - draw_calls_avg / draw_calls_max (guards against "fake 60 FPS" CPU/draw-call overload on Mali)
 *   - fbo_switches_avg / fbo_switches_max (catches expensive Mali TBDR tile flushes)
 *   - uma_vram_mb / uma_vram_peak_mb (tracks textures + VBO/UBO + renderbuffers so VirGL host RAM
 *     does not hide real UMA OOM crashes on 1 GB handhelds like R36S and TrimUI Smart Pro S)
 *
 * Activated ONLY when PM_GLSTATS_DIR is set; non-GL child shells never write output files.
 * Build (ARM64, glibc 2.28+ compatible):
 *   zig cc -target aarch64-linux-gnu.2.28 -shared -fPIC -O2 -Wall -Wextra -Werror \
 *     guest/pm-glstats.c -o pm-glstats.aarch64.so -ldl -lpthread
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <pthread.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef int GLsizei;
typedef ptrdiff_t GLsizeiptr;
typedef void *EGLDisplay;
typedef void *EGLSurface;
typedef unsigned int EGLBoolean;
typedef int32_t EGLint;
typedef void (*egl_proc_t)(void);

/* GLES2 / GLES3 enum constants */
#define GL_TEXTURE_2D                   0x0DE1
#define GL_TEXTURE_3D                   0x806F
#define GL_TEXTURE_CUBE_MAP             0x8513
#define GL_TEXTURE_CUBE_MAP_POSITIVE_X  0x8515
#define GL_TEXTURE_CUBE_MAP_NEGATIVE_Z  0x851A
#define GL_TEXTURE_2D_ARRAY             0x8C1A

#define GL_FRAMEBUFFER                  0x8D40
#define GL_DRAW_FRAMEBUFFER             0x8CA9
#define GL_RENDERBUFFER                 0x8D41

#define GL_ARRAY_BUFFER                 0x8892
#define GL_ELEMENT_ARRAY_BUFFER         0x8893
#define GL_PIXEL_PACK_BUFFER            0x88EB
#define GL_PIXEL_UNPACK_BUFFER          0x88EC
#define GL_UNIFORM_BUFFER               0x8A11
#define GL_TRANSFORM_FEEDBACK_BUFFER    0x8C8E
#define GL_COPY_READ_BUFFER             0x8F36
#define GL_COPY_WRITE_BUFFER            0x8F37
#define GL_DRAW_INDIRECT_BUFFER         0x8F3F
#define GL_SHADER_STORAGE_BUFFER        0x90D2
#define GL_DISPATCH_INDIRECT_BUFFER     0x90EE
#define GL_ATOMIC_COUNTER_BUFFER        0x92C0

/* Unsized & sized formats */
#define GL_ALPHA                        0x1906
#define GL_RGB                          0x1907
#define GL_RGBA                         0x1908
#define GL_LUMINANCE                    0x1909
#define GL_LUMINANCE_ALPHA              0x190A
#define GL_RED                          0x1903
#define GL_RG                           0x8227
#define GL_DEPTH_COMPONENT              0x1902
#define GL_DEPTH_STENCIL                0x84F9
#define GL_BGRA_EXT                     0x80E1

#define GL_UNSIGNED_BYTE                0x1401
#define GL_UNSIGNED_SHORT               0x1403
#define GL_UNSIGNED_INT                 0x1405
#define GL_FLOAT                        0x1406
#define GL_HALF_FLOAT                   0x140B
#define GL_HALF_FLOAT_OES               0x8D61
#define GL_UNSIGNED_SHORT_4_4_4_4       0x8033
#define GL_UNSIGNED_SHORT_5_5_5_1       0x8034
#define GL_UNSIGNED_SHORT_5_6_5         0x8363

#define GL_R8                           0x8229
#define GL_RG8                          0x822B
#define GL_R16F                         0x822D
#define GL_R32F                         0x822E
#define GL_RG16F                        0x822F
#define GL_RG32F                        0x8230
#define GL_RGBA4                        0x8056
#define GL_RGB5_A1                      0x8057
#define GL_RGB8                         0x8051
#define GL_RGBA8                        0x8058
#define GL_RGB10_A2                     0x8059
#define GL_RGB565                       0x8D62
#define GL_SRGB8                        0x8C41
#define GL_SRGB8_ALPHA8                 0x8C43
#define GL_RGBA32F                      0x8814
#define GL_RGB32F                       0x8815
#define GL_RGBA16F                      0x881A
#define GL_RGB16F                       0x881B
#define GL_R11F_G11F_B10F               0x8C3A
#define GL_RGB9_E5                      0x8C3D
#define GL_DEPTH_COMPONENT16            0x81A5
#define GL_DEPTH_COMPONENT24            0x81A6
#define GL_DEPTH_COMPONENT32F           0x8CAC
#define GL_DEPTH24_STENCIL8             0x88F0
#define GL_DEPTH32F_STENCIL8            0x8CAD
#define GL_STENCIL_INDEX8               0x8D48

/* Open-addressed hash table for live GL resource byte accounting (power of 2, ~1 MB BSS) */
#define OBJ_MAP_CAP   32768u
#define OBJ_MAP_MASK  (OBJ_MAP_CAP - 1u)
#define RECENT_WIN    64u

enum { KIND_TEX = 1u, KIND_BUF = 2u, KIND_RB = 3u };

typedef struct {
    uint64_t key;
    uint64_t bytes;
    uint64_t base_bytes;
    uint8_t  used;
    uint8_t  has_mips;
} obj_entry_t;

static obj_entry_t g_obj_map[OBJ_MAP_CAP];
static pthread_mutex_t g_obj_lock = PTHREAD_MUTEX_INITIALIZER;
static uint64_t g_tex_bytes = 0;
static uint64_t g_buf_bytes = 0;
static uint64_t g_rb_bytes  = 0;
static uint64_t g_vram_peak = 0;

/* Hot per-frame counters (lock-free atomic increments on draw/FBO) */
static uint64_t g_frame_draws = 0;
static uint64_t g_frame_fbos  = 0;

/* Aggregated stats updated once per frame inside eglSwapBuffers */
static pthread_mutex_t g_stat_lock = PTHREAD_MUTEX_INITIALIZER;
static uint64_t g_frames = 0;
static uint64_t g_draws_total = 0;
static uint64_t g_draws_max = 0;
static uint64_t g_fbos_total = 0;
static uint64_t g_fbos_max = 0;
static uint32_t g_recent_draws[RECENT_WIN];
static uint32_t g_recent_fbos[RECENT_WIN];
static uint32_t g_recent_count = 0;
static uint32_t g_recent_idx = 0;
static int64_t  g_last_flush_ns = 0;

/* Thread-local GL bindings (zero locking on glBind*) */
static _Thread_local GLuint tl_tex_2d = 0;
static _Thread_local GLuint tl_tex_3d = 0;
static _Thread_local GLuint tl_tex_2d_arr = 0;
static _Thread_local GLuint tl_tex_cube = 0;
static _Thread_local GLuint tl_rb = 0;
static _Thread_local GLuint tl_draw_fbo = 0;
static _Thread_local GLuint tl_buf[12] = {0};
static _Thread_local int    tl_in_swap = 0;

static const char *g_out_dir = NULL;
static int g_env_checked = 0;
static char g_comm[48] = "unknown";

/* Real function pointer cache */
static void *(*real_dlsym_fn)(void *, const char *) = NULL;
static egl_proc_t (*real_eglGetProcAddress)(const char *) = NULL;
static EGLBoolean (*real_eglSwapBuffers)(EGLDisplay, EGLSurface) = NULL;
static EGLBoolean (*real_eglSwapBuffersWithDamageKHR)(EGLDisplay, EGLSurface, const EGLint *, EGLint) = NULL;
static EGLBoolean (*real_eglSwapBuffersWithDamageEXT)(EGLDisplay, EGLSurface, const EGLint *, EGLint) = NULL;

static void (*real_glDrawArrays)(GLenum, GLint, GLsizei) = NULL;
static void (*real_glDrawElements)(GLenum, GLsizei, GLenum, const void *) = NULL;
static void (*real_glDrawRangeElements)(GLenum, GLuint, GLuint, GLsizei, GLenum, const void *) = NULL;
static void (*real_glDrawArraysInstanced)(GLenum, GLint, GLsizei, GLsizei) = NULL;
static void (*real_glDrawElementsInstanced)(GLenum, GLsizei, GLenum, const void *, GLsizei) = NULL;
static void (*real_glDrawElementsBaseVertex)(GLenum, GLsizei, GLenum, const void *, GLint) = NULL;
static void (*real_glDrawElementsInstancedBaseVertex)(GLenum, GLsizei, GLenum, const void *, GLsizei, GLint) = NULL;
static void (*real_glDrawArraysIndirect)(GLenum, const void *) = NULL;
static void (*real_glDrawElementsIndirect)(GLenum, GLenum, const void *) = NULL;
static void (*real_glBindFramebuffer)(GLenum, GLuint) = NULL;
static void (*real_glBindTexture)(GLenum, GLuint) = NULL;
static void (*real_glBindBuffer)(GLenum, GLuint) = NULL;
static void (*real_glBindRenderbuffer)(GLenum, GLuint) = NULL;
static void (*real_glTexImage2D)(GLenum, GLint, GLint, GLsizei, GLsizei, GLint, GLenum, GLenum, const void *) = NULL;
static void (*real_glTexStorage2D)(GLenum, GLsizei, GLenum, GLsizei, GLsizei) = NULL;
static void (*real_glCompressedTexImage2D)(GLenum, GLint, GLenum, GLsizei, GLsizei, GLint, GLsizei, const void *) = NULL;
static void (*real_glTexImage3D)(GLenum, GLint, GLint, GLsizei, GLsizei, GLsizei, GLint, GLenum, GLenum, const void *) = NULL;
static void (*real_glTexStorage3D)(GLenum, GLsizei, GLenum, GLsizei, GLsizei, GLsizei) = NULL;
static void (*real_glCompressedTexImage3D)(GLenum, GLint, GLenum, GLsizei, GLsizei, GLsizei, GLint, GLsizei, const void *) = NULL;
static void (*real_glGenerateMipmap)(GLenum) = NULL;
static void (*real_glBufferData)(GLenum, GLsizeiptr, const void *, GLenum) = NULL;
static void (*real_glRenderbufferStorage)(GLenum, GLenum, GLsizei, GLsizei) = NULL;
static void (*real_glRenderbufferStorageMultisample)(GLenum, GLsizei, GLenum, GLsizei, GLsizei) = NULL;
static void (*real_glDeleteTextures)(GLsizei, const GLuint *) = NULL;
static void (*real_glDeleteBuffers)(GLsizei, const GLuint *) = NULL;
static void (*real_glDeleteRenderbuffers)(GLsizei, const GLuint *) = NULL;

static int g_comm_loaded = 0;

static void load_comm_once(void) {
    if (g_comm_loaded) return;
    g_comm_loaded = 1;
    FILE *fp = fopen("/proc/self/comm", "r");
    if (!fp) return;
    char buf[48] = {0};
    if (fgets(buf, sizeof(buf), fp)) {
        size_t j = 0;
        for (size_t i = 0; buf[i] && j + 1 < sizeof(g_comm); i++) {
            unsigned char c = (unsigned char)buf[i];
            if ((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                (c >= '0' && c <= '9') || c == '.' || c == '_' || c == '-') {
                g_comm[j++] = (char)c;
            }
        }
        if (j > 0) g_comm[j] = '\0';
    }
    fclose(fp);
}

static int stats_enabled(void) {
    if (!__atomic_load_n(&g_env_checked, __ATOMIC_ACQUIRE)) {
        const char *d = getenv("PM_GLSTATS_DIR");
        if (d && d[0] != '\0') g_out_dir = d;
        __atomic_store_n(&g_env_checked, 1, __ATOMIC_RELEASE);
    }
    return g_out_dir != NULL;
}

static int64_t monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}

static void *get_real_dlsym(void) {
    void *(*fn)(void *, const char *) = __atomic_load_n(&real_dlsym_fn, __ATOMIC_ACQUIRE);
    if (fn) return (void *)fn;
    static const char *const vers[] = {
        "GLIBC_2.34",
#if defined(__aarch64__)
        "GLIBC_2.17",
#elif defined(__x86_64__)
        "GLIBC_2.2.5",
#else
        "GLIBC_2.17",
        "GLIBC_2.4",
#endif
    };
    for (size_t i = 0; i < sizeof(vers) / sizeof(vers[0]); i++) {
        void *p = dlvsym(RTLD_NEXT, "dlsym", vers[i]);
        if (p) {
            __atomic_store_n(&real_dlsym_fn, (void *(*)(void *, const char *))p, __ATOMIC_RELEASE);
            return p;
        }
    }
    return NULL;
}

static void *raw_dlsym(void *handle, const char *name) {
    void *(*fn)(void *, const char *) = (void *(*)(void *, const char *))get_real_dlsym();
    return fn ? fn(handle, name) : NULL;
}

static void *resolve_egl_sym(const char *name, void *self_fn) {
    void *p = raw_dlsym(RTLD_NEXT, name);
    if (p && p != self_fn) return p;
    void *h = dlopen("libEGL.so.1", RTLD_LAZY | RTLD_NOLOAD);
    if (!h) h = dlopen("libEGL.so", RTLD_LAZY | RTLD_NOLOAD);
    if (h) {
        p = raw_dlsym(h, name);
        if (p && p != self_fn) return p;
    }
    return NULL;
}

static void *resolve_gles_sym(const char *name, void *self_fn) {
    void *p = raw_dlsym(RTLD_NEXT, name);
    if (p && p != self_fn) return p;
    egl_proc_t (*gpa)(const char *) = __atomic_load_n(&real_eglGetProcAddress, __ATOMIC_ACQUIRE);
    if (gpa) {
        p = (void *)gpa(name);
        if (p && p != self_fn) return p;
    }
    void *h = dlopen("libGLESv2.so.2", RTLD_LAZY | RTLD_NOLOAD);
    if (!h) h = dlopen("libGLESv2.so", RTLD_LAZY | RTLD_NOLOAD);
    if (h) {
        p = raw_dlsym(h, name);
        if (p && p != self_fn) return p;
    }
    return NULL;
}

#define RESOLVE_GLES(fn) do { \
    if (!__atomic_load_n(&real_##fn, __ATOMIC_ACQUIRE)) { \
        void *_p = resolve_gles_sym(#fn, (void *)&fn); \
        if (_p) __atomic_store_n(&real_##fn, _p, __ATOMIC_RELEASE); \
    } \
} while (0)

#define RESOLVE_EGL(fn) do { \
    if (!__atomic_load_n(&real_##fn, __ATOMIC_ACQUIRE)) { \
        void *_p = resolve_egl_sym(#fn, (void *)&fn); \
        if (_p) __atomic_store_n(&real_##fn, _p, __ATOMIC_RELEASE); \
    } \
} while (0)

/* ---- Hash map for GL object byte accounting (linear probing + backward-shift delete) ---- */

static uint32_t obj_hash(uint64_t k) {
    k ^= k >> 33;
    k *= 0xff51afd7ed558ccdULL;
    k ^= k >> 33;
    return (uint32_t)(k & OBJ_MAP_MASK);
}

static uint64_t *kind_total_ptr(uint32_t kind) {
    if (kind == KIND_TEX) return &g_tex_bytes;
    if (kind == KIND_BUF) return &g_buf_bytes;
    return &g_rb_bytes;
}

static void update_peak_locked(void) {
    uint64_t tot = g_tex_bytes + g_buf_bytes + g_rb_bytes;
    if (tot > g_vram_peak) g_vram_peak = tot;
}

static void obj_set_bytes(uint32_t kind, GLuint id, uint64_t bytes, int is_mip_add) {
    if (id == 0) return;
    uint64_t key = ((uint64_t)kind << 32) | (uint64_t)id;
    pthread_mutex_lock(&g_obj_lock);
    uint32_t idx = obj_hash(key);
    uint64_t *tot = kind_total_ptr(kind);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) {
            g_obj_map[s].key = key;
            g_obj_map[s].bytes = bytes;
            g_obj_map[s].base_bytes = is_mip_add ? 0 : bytes;
            g_obj_map[s].used = 1;
            g_obj_map[s].has_mips = (uint8_t)(is_mip_add ? 1 : 0);
            *tot += bytes;
            update_peak_locked();
            pthread_mutex_unlock(&g_obj_lock);
            return;
        }
        if (g_obj_map[s].key == key) {
            uint64_t old = g_obj_map[s].bytes;
            uint64_t next;
            if (is_mip_add) {
                uint64_t cap = g_obj_map[s].base_bytes ? (g_obj_map[s].base_bytes + g_obj_map[s].base_bytes / 2u) : (old + bytes);
                next = old + bytes;
                if (next > cap) next = cap;
                g_obj_map[s].has_mips = 1;
            } else {
                next = bytes;
                g_obj_map[s].base_bytes = bytes;
                g_obj_map[s].has_mips = 0;
            }
            if (*tot >= old) *tot -= old; else *tot = 0;
            *tot += next;
            g_obj_map[s].bytes = next;
            update_peak_locked();
            pthread_mutex_unlock(&g_obj_lock);
            return;
        }
    }
    pthread_mutex_unlock(&g_obj_lock);
}

static void obj_mark_mipmap(GLuint id) {
    if (id == 0) return;
    uint64_t key = ((uint64_t)KIND_TEX << 32) | (uint64_t)id;
    pthread_mutex_lock(&g_obj_lock);
    uint32_t idx = obj_hash(key);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) break;
        if (g_obj_map[s].key == key) {
            if (!g_obj_map[s].has_mips && g_obj_map[s].base_bytes > 0) {
                uint64_t extra = g_obj_map[s].base_bytes / 3u;
                g_obj_map[s].bytes += extra;
                g_obj_map[s].has_mips = 1;
                g_tex_bytes += extra;
                update_peak_locked();
            }
            break;
        }
    }
    pthread_mutex_unlock(&g_obj_lock);
}

static void obj_delete_one_locked(uint32_t kind, GLuint id) {
    if (id == 0) return;
    uint64_t key = ((uint64_t)kind << 32) | (uint64_t)id;
    uint32_t idx = obj_hash(key);
    uint64_t *tot = kind_total_ptr(kind);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) return;
        if (g_obj_map[s].key == key) {
            if (*tot >= g_obj_map[s].bytes) *tot -= g_obj_map[s].bytes; else *tot = 0;
            /* Backward-shift deletion preserves linear-probe chains without tombstones */
            uint32_t hole = s;
            for (uint32_t step = 1; step < OBJ_MAP_CAP; step++) {
                uint32_t cur = (s + step) & OBJ_MAP_MASK;
                if (!g_obj_map[cur].used) break;
                uint32_t home = obj_hash(g_obj_map[cur].key);
                uint32_t dist_cur  = (cur - home) & OBJ_MAP_MASK;
                uint32_t dist_hole = (cur - hole) & OBJ_MAP_MASK;
                if (dist_cur >= dist_hole) {
                    g_obj_map[hole] = g_obj_map[cur];
                    hole = cur;
                }
            }
            g_obj_map[hole].used = 0;
            g_obj_map[hole].key = 0;
            g_obj_map[hole].bytes = 0;
            return;
        }
    }
}

static void obj_delete_many(uint32_t kind, GLsizei n, const GLuint *ids) {
    if (n <= 0 || !ids) return;
    pthread_mutex_lock(&g_obj_lock);
    for (GLsizei i = 0; i < n; i++) obj_delete_one_locked(kind, ids[i]);
    pthread_mutex_unlock(&g_obj_lock);
}

/* ---- Texture / Renderbuffer byte-size estimators ---- */

static uint64_t estimate_storage_level_bytes(GLenum internalfmt, GLsizei w, GLsizei h, GLsizei d) {
    if (w <= 0 || h <= 0 || d <= 0) return 0;
    uint64_t uw = (uint64_t)w, uh = (uint64_t)h, ud = (uint64_t)d;

    /* ETC2 / EAC (4x4 blocks) */
    if (internalfmt >= 0x9270 && internalfmt <= 0x9279) {
        uint64_t bpb = (internalfmt == 0x9270 || internalfmt == 0x9271 ||
                        internalfmt == 0x9274 || internalfmt == 0x9275 ||
                        internalfmt == 0x9276 || internalfmt == 0x9277) ? 8u : 16u;
        return ((uw + 3u) / 4u) * ((uh + 3u) / 4u) * ud * bpb;
    }
    /* S3TC / DXT / BCn (4x4 blocks) */
    if ((internalfmt >= 0x83F0 && internalfmt <= 0x83F3) ||
        (internalfmt >= 0x8C4C && internalfmt <= 0x8C4F) ||
        (internalfmt >= 0x8E8C && internalfmt <= 0x8E8F)) {
        uint64_t bpb = (internalfmt == 0x83F0 || internalfmt == 0x83F1 ||
                        internalfmt == 0x8C4C || internalfmt == 0x8C4D) ? 8u : 16u;
        return ((uw + 3u) / 4u) * ((uh + 3u) / 4u) * ud * bpb;
    }
    /* ASTC (16 bytes per bw x bh block) */
    if ((internalfmt >= 0x93B0 && internalfmt <= 0x93BD) ||
        (internalfmt >= 0x93D0 && internalfmt <= 0x93DD)) {
        static const uint8_t bw_tbl[14] = {4,5,5,6,6,8,8,8,10,10,10,10,12,12};
        static const uint8_t bh_tbl[14] = {4,4,5,5,6,5,6,8,5,6,8,10,10,12};
        uint32_t i = (internalfmt >= 0x93D0) ? (internalfmt - 0x93D0) : (internalfmt - 0x93B0);
        uint64_t bw = bw_tbl[i], bh = bh_tbl[i];
        return ((uw + bw - 1u) / bw) * ((uh + bh - 1u) / bh) * ud * 16u;
    }

    uint64_t bpp = 4u;
    switch (internalfmt) {
        case GL_R8: case GL_ALPHA: case GL_LUMINANCE: case GL_RED: case GL_STENCIL_INDEX8:
            bpp = 1u; break;
        case GL_RG8: case GL_RG: case GL_LUMINANCE_ALPHA: case GL_R16F:
        case GL_RGB565: case GL_RGBA4: case GL_RGB5_A1: case GL_DEPTH_COMPONENT16:
            bpp = 2u; break;
        case GL_RGBA16F: case GL_RGB16F: case GL_RG32F: case GL_DEPTH32F_STENCIL8:
            bpp = 8u; break;
        case GL_RGBA32F: case GL_RGB32F:
            bpp = 16u; break;
        case GL_RGB8: case GL_SRGB8: case GL_RGB:
        case GL_RGBA8: case GL_SRGB8_ALPHA8: case GL_RGBA: case GL_BGRA_EXT:
        case GL_RGB10_A2: case GL_R11F_G11F_B10F: case GL_RGB9_E5:
        case GL_R32F: case GL_RG16F:
        case GL_DEPTH_COMPONENT24: case GL_DEPTH_COMPONENT32F: case GL_DEPTH24_STENCIL8:
        case GL_DEPTH_COMPONENT: case GL_DEPTH_STENCIL:
        default:
            bpp = 4u; break;
    }
    return uw * uh * ud * bpp;
}

static uint64_t estimate_teximage_bytes(GLint internalfmt, GLenum fmt, GLenum type, GLsizei w, GLsizei h, GLsizei d) {
    if (w <= 0 || h <= 0 || d <= 0) return 0;
    /* If unsized internal format (GLES2 style), refine bpp from (fmt, type) */
    if (internalfmt == (GLint)GL_RGBA || internalfmt == (GLint)GL_RGB ||
        internalfmt == (GLint)GL_ALPHA || internalfmt == (GLint)GL_LUMINANCE ||
        internalfmt == (GLint)GL_LUMINANCE_ALPHA || internalfmt == (GLint)GL_BGRA_EXT) {
        if (type == GL_UNSIGNED_SHORT_5_6_5 || type == GL_UNSIGNED_SHORT_4_4_4_4 || type == GL_UNSIGNED_SHORT_5_5_5_1) {
            return (uint64_t)w * (uint64_t)h * (uint64_t)d * 2u;
        }
        if (type == GL_HALF_FLOAT || type == GL_HALF_FLOAT_OES) {
            return (uint64_t)w * (uint64_t)h * (uint64_t)d * ((fmt == GL_RGBA) ? 8u : 4u);
        }
        if (type == GL_FLOAT) {
            return (uint64_t)w * (uint64_t)h * (uint64_t)d * ((fmt == GL_RGBA) ? 16u : 4u);
        }
    }
    return estimate_storage_level_bytes((GLenum)internalfmt, w, h, d);
}

static int buf_target_slot(GLenum target) {
    switch (target) {
        case GL_ARRAY_BUFFER:              return 0;
        case GL_ELEMENT_ARRAY_BUFFER:      return 1;
        case GL_UNIFORM_BUFFER:            return 2;
        case GL_PIXEL_PACK_BUFFER:         return 3;
        case GL_PIXEL_UNPACK_BUFFER:       return 4;
        case GL_COPY_READ_BUFFER:          return 5;
        case GL_COPY_WRITE_BUFFER:         return 6;
        case GL_TRANSFORM_FEEDBACK_BUFFER: return 7;
        case GL_SHADER_STORAGE_BUFFER:     return 8;
        case GL_DRAW_INDIRECT_BUFFER:      return 9;
        case GL_DISPATCH_INDIRECT_BUFFER:  return 10;
        case GL_ATOMIC_COUNTER_BUFFER:     return 11;
        default:                           return -1;
    }
}

static GLuint current_tex_for_target(GLenum target, int *is_cube_face) {
    if (is_cube_face) *is_cube_face = 0;
    if (target == GL_TEXTURE_2D) return tl_tex_2d;
    if (target == GL_TEXTURE_3D) return tl_tex_3d;
    if (target == GL_TEXTURE_2D_ARRAY) return tl_tex_2d_arr;
    if (target == GL_TEXTURE_CUBE_MAP) return tl_tex_cube;
    if (target >= GL_TEXTURE_CUBE_MAP_POSITIVE_X && target <= GL_TEXTURE_CUBE_MAP_NEGATIVE_Z) {
        if (is_cube_face) *is_cube_face = 1;
        return tl_tex_cube;
    }
    return 0;
}

/* ---- Stats flush (atomic temp + rename) ---- */

static void flush_stats_locked(void) {
    if (!g_out_dir || g_frames == 0) return;
    load_comm_once();

    uint64_t tex_b, buf_b, rb_b, peak_b;
    pthread_mutex_lock(&g_obj_lock);
    tex_b = g_tex_bytes;
    buf_b = g_buf_bytes;
    rb_b  = g_rb_bytes;
    peak_b = g_vram_peak;
    pthread_mutex_unlock(&g_obj_lock);
    uint64_t cur_b = tex_b + buf_b + rb_b;
    if (cur_b > peak_b) peak_b = cur_b;

    uint64_t rec_d_sum = 0, rec_d_max = 0, rec_f_sum = 0, rec_f_max = 0;
    for (uint32_t i = 0; i < g_recent_count; i++) {
        rec_d_sum += g_recent_draws[i];
        if (g_recent_draws[i] > rec_d_max) rec_d_max = g_recent_draws[i];
        rec_f_sum += g_recent_fbos[i];
        if (g_recent_fbos[i] > rec_f_max) rec_f_max = g_recent_fbos[i];
    }
    double d_avg = (double)g_draws_total / (double)g_frames;
    double f_avg = (double)g_fbos_total / (double)g_frames;
    double rd_avg = g_recent_count ? ((double)rec_d_sum / (double)g_recent_count) : d_avg;
    double rf_avg = g_recent_count ? ((double)rec_f_sum / (double)g_recent_count) : f_avg;

    char tmp_path[512], dst_path[512];
    pid_t pid = getpid();
    snprintf(tmp_path, sizeof(tmp_path), "%s/stats.%d.tmp", g_out_dir, (int)pid);
    snprintf(dst_path, sizeof(dst_path), "%s/stats.%d.json", g_out_dir, (int)pid);

    FILE *fp = fopen(tmp_path, "w");
    if (!fp) return;
    fprintf(
        fp,
        "{\"pid\":%d,\"comm\":\"%s\",\"frames\":%llu,"
        "\"draw_calls_total\":%llu,\"draw_calls_avg\":%.1f,\"draw_calls_max\":%llu,"
        "\"recent_draw_calls_avg\":%.1f,\"recent_draw_calls_max\":%llu,"
        "\"fbo_switches_avg\":%.1f,\"fbo_switches_max\":%llu,"
        "\"recent_fbo_switches_avg\":%.1f,\"recent_fbo_switches_max\":%llu,"
        "\"uma_vram_mb\":%.1f,\"uma_vram_peak_mb\":%.1f,"
        "\"tex_mb\":%.1f,\"buf_mb\":%.1f,\"rb_mb\":%.1f}\n",
        (int)pid, g_comm, (unsigned long long)g_frames,
        (unsigned long long)g_draws_total, d_avg, (unsigned long long)g_draws_max,
        rd_avg, (unsigned long long)rec_d_max,
        f_avg, (unsigned long long)g_fbos_max,
        rf_avg, (unsigned long long)rec_f_max,
        (double)cur_b / 1048576.0, (double)peak_b / 1048576.0,
        (double)tex_b / 1048576.0, (double)buf_b / 1048576.0, (double)rb_b / 1048576.0
    );
    fclose(fp);
    rename(tmp_path, dst_path);
}

static void on_frame_swap(void) {
    if (!stats_enabled()) return;
    uint64_t draws = __atomic_exchange_n(&g_frame_draws, 0, __ATOMIC_RELAXED);
    uint64_t fbos  = __atomic_exchange_n(&g_frame_fbos, 0, __ATOMIC_RELAXED);

    pthread_mutex_lock(&g_stat_lock);
    g_frames++;
    g_draws_total += draws;
    if (draws > g_draws_max) g_draws_max = draws;
    g_fbos_total += fbos;
    if (fbos > g_fbos_max) g_fbos_max = fbos;

    g_recent_draws[g_recent_idx] = (draws > UINT32_MAX) ? UINT32_MAX : (uint32_t)draws;
    g_recent_fbos[g_recent_idx]  = (fbos > UINT32_MAX)  ? UINT32_MAX : (uint32_t)fbos;
    g_recent_idx = (g_recent_idx + 1u) % RECENT_WIN;
    if (g_recent_count < RECENT_WIN) g_recent_count++;

    int64_t now = monotonic_ns();
    if (g_frames == 1 || (now - g_last_flush_ns) >= 400000000LL) {
        g_last_flush_ns = now;
        flush_stats_locked();
    }
    pthread_mutex_unlock(&g_stat_lock);
}

__attribute__((destructor))
static void pm_glstats_fini(void) {
    if (g_out_dir && g_frames > 0) {
        pthread_mutex_lock(&g_stat_lock);
        flush_stats_locked();
        pthread_mutex_unlock(&g_stat_lock);
    }
}

/* ---- Exported GLES / EGL hooks ---- */

void glDrawArrays(GLenum mode, GLint first, GLsizei count) {
    RESOLVE_GLES(glDrawArrays);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawArrays) real_glDrawArrays(mode, first, count);
}

void glDrawElements(GLenum mode, GLsizei count, GLenum type, const void *indices) {
    RESOLVE_GLES(glDrawElements);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawElements) real_glDrawElements(mode, count, type, indices);
}

void glDrawRangeElements(GLenum mode, GLuint start, GLuint end, GLsizei count, GLenum type, const void *indices) {
    RESOLVE_GLES(glDrawRangeElements);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawRangeElements) real_glDrawRangeElements(mode, start, end, count, type, indices);
}

void glDrawArraysInstanced(GLenum mode, GLint first, GLsizei count, GLsizei instancecount) {
    RESOLVE_GLES(glDrawArraysInstanced);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawArraysInstanced) real_glDrawArraysInstanced(mode, first, count, instancecount);
}

void glDrawElementsInstanced(GLenum mode, GLsizei count, GLenum type, const void *indices, GLsizei instancecount) {
    RESOLVE_GLES(glDrawElementsInstanced);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawElementsInstanced) real_glDrawElementsInstanced(mode, count, type, indices, instancecount);
}

void glDrawElementsBaseVertex(GLenum mode, GLsizei count, GLenum type, const void *indices, GLint basevertex) {
    RESOLVE_GLES(glDrawElementsBaseVertex);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawElementsBaseVertex) real_glDrawElementsBaseVertex(mode, count, type, indices, basevertex);
}

void glDrawElementsInstancedBaseVertex(GLenum mode, GLsizei count, GLenum type, const void *indices, GLsizei instancecount, GLint basevertex) {
    RESOLVE_GLES(glDrawElementsInstancedBaseVertex);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawElementsInstancedBaseVertex) real_glDrawElementsInstancedBaseVertex(mode, count, type, indices, instancecount, basevertex);
}

void glDrawArraysIndirect(GLenum mode, const void *indirect) {
    RESOLVE_GLES(glDrawArraysIndirect);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawArraysIndirect) real_glDrawArraysIndirect(mode, indirect);
}

void glDrawElementsIndirect(GLenum mode, GLenum type, const void *indirect) {
    RESOLVE_GLES(glDrawElementsIndirect);
    if (stats_enabled()) __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (real_glDrawElementsIndirect) real_glDrawElementsIndirect(mode, type, indirect);
}

void glBindFramebuffer(GLenum target, GLuint framebuffer) {
    RESOLVE_GLES(glBindFramebuffer);
    if (stats_enabled() && (target == GL_FRAMEBUFFER || target == GL_DRAW_FRAMEBUFFER)) {
        if (framebuffer != tl_draw_fbo) {
            tl_draw_fbo = framebuffer;
            __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        }
    }
    if (real_glBindFramebuffer) real_glBindFramebuffer(target, framebuffer);
}

void glBindTexture(GLenum target, GLuint texture) {
    RESOLVE_GLES(glBindTexture);
    if (target == GL_TEXTURE_2D) tl_tex_2d = texture;
    else if (target == GL_TEXTURE_3D) tl_tex_3d = texture;
    else if (target == GL_TEXTURE_2D_ARRAY) tl_tex_2d_arr = texture;
    else if (target == GL_TEXTURE_CUBE_MAP) tl_tex_cube = texture;
    if (real_glBindTexture) real_glBindTexture(target, texture);
}

void glBindBuffer(GLenum target, GLuint buffer) {
    RESOLVE_GLES(glBindBuffer);
    int slot = buf_target_slot(target);
    if (slot >= 0) tl_buf[slot] = buffer;
    if (real_glBindBuffer) real_glBindBuffer(target, buffer);
}

void glBindRenderbuffer(GLenum target, GLuint renderbuffer) {
    RESOLVE_GLES(glBindRenderbuffer);
    if (target == GL_RENDERBUFFER) tl_rb = renderbuffer;
    if (real_glBindRenderbuffer) real_glBindRenderbuffer(target, renderbuffer);
}

void glTexImage2D(GLenum target, GLint level, GLint internalformat, GLsizei width, GLsizei height, GLint border, GLenum format, GLenum type, const void *pixels) {
    RESOLVE_GLES(glTexImage2D);
    if (stats_enabled()) {
        int is_cube = 0;
        GLuint tid = current_tex_for_target(target, &is_cube);
        uint64_t b = estimate_teximage_bytes(internalformat, format, type, width, height, 1);
        if (is_cube && level == 0) b *= 6u;
        if (tid && (!is_cube || target == GL_TEXTURE_CUBE_MAP_POSITIVE_X || level == 0)) {
            obj_set_bytes(KIND_TEX, tid, b, level > 0);
        }
    }
    if (real_glTexImage2D) real_glTexImage2D(target, level, internalformat, width, height, border, format, type, pixels);
}

void glTexStorage2D(GLenum target, GLsizei levels, GLenum internalformat, GLsizei width, GLsizei height) {
    RESOLVE_GLES(glTexStorage2D);
    if (stats_enabled()) {
        int is_cube = 0;
        GLuint tid = current_tex_for_target(target, &is_cube);
        uint64_t total = 0;
        GLsizei w = width, h = height;
        GLsizei lv = (levels > 0 && levels <= 16) ? levels : 1;
        for (GLsizei i = 0; i < lv; i++) {
            total += estimate_storage_level_bytes(internalformat, w, h, 1);
            if (w > 1) w >>= 1;
            if (h > 1) h >>= 1;
        }
        if (target == GL_TEXTURE_CUBE_MAP) total *= 6u;
        if (tid) obj_set_bytes(KIND_TEX, tid, total, 0);
    }
    if (real_glTexStorage2D) real_glTexStorage2D(target, levels, internalformat, width, height);
}

void glCompressedTexImage2D(GLenum target, GLint level, GLenum internalformat, GLsizei width, GLsizei height, GLint border, GLsizei imageSize, const void *data) {
    RESOLVE_GLES(glCompressedTexImage2D);
    if (stats_enabled() && imageSize > 0) {
        int is_cube = 0;
        GLuint tid = current_tex_for_target(target, &is_cube);
        uint64_t b = (uint64_t)imageSize;
        if (is_cube && level == 0) b *= 6u;
        if (tid && (!is_cube || target == GL_TEXTURE_CUBE_MAP_POSITIVE_X || level == 0)) {
            obj_set_bytes(KIND_TEX, tid, b, level > 0);
        }
    }
    if (real_glCompressedTexImage2D) real_glCompressedTexImage2D(target, level, internalformat, width, height, border, imageSize, data);
}

void glTexImage3D(GLenum target, GLint level, GLint internalformat, GLsizei width, GLsizei height, GLsizei depth, GLint border, GLenum format, GLenum type, const void *pixels) {
    RESOLVE_GLES(glTexImage3D);
    if (stats_enabled()) {
        GLuint tid = current_tex_for_target(target, NULL);
        uint64_t b = estimate_teximage_bytes(internalformat, format, type, width, height, depth);
        if (tid) obj_set_bytes(KIND_TEX, tid, b, level > 0);
    }
    if (real_glTexImage3D) real_glTexImage3D(target, level, internalformat, width, height, depth, border, format, type, pixels);
}

void glTexStorage3D(GLenum target, GLsizei levels, GLenum internalformat, GLsizei width, GLsizei height, GLsizei depth) {
    RESOLVE_GLES(glTexStorage3D);
    if (stats_enabled()) {
        GLuint tid = current_tex_for_target(target, NULL);
        uint64_t total = 0;
        GLsizei w = width, h = height, d = depth;
        GLsizei lv = (levels > 0 && levels <= 16) ? levels : 1;
        for (GLsizei i = 0; i < lv; i++) {
            total += estimate_storage_level_bytes(internalformat, w, h, d);
            if (w > 1) w >>= 1;
            if (h > 1) h >>= 1;
            if (target == GL_TEXTURE_3D && d > 1) d >>= 1;
        }
        if (tid) obj_set_bytes(KIND_TEX, tid, total, 0);
    }
    if (real_glTexStorage3D) real_glTexStorage3D(target, levels, internalformat, width, height, depth);
}

void glCompressedTexImage3D(GLenum target, GLint level, GLenum internalformat, GLsizei width, GLsizei height, GLsizei depth, GLint border, GLsizei imageSize, const void *data) {
    RESOLVE_GLES(glCompressedTexImage3D);
    if (stats_enabled() && imageSize > 0) {
        GLuint tid = current_tex_for_target(target, NULL);
        if (tid) obj_set_bytes(KIND_TEX, tid, (uint64_t)imageSize, level > 0);
    }
    if (real_glCompressedTexImage3D) real_glCompressedTexImage3D(target, level, internalformat, width, height, depth, border, imageSize, data);
}

void glGenerateMipmap(GLenum target) {
    RESOLVE_GLES(glGenerateMipmap);
    if (stats_enabled()) {
        GLuint tid = current_tex_for_target(target, NULL);
        if (tid) obj_mark_mipmap(tid);
    }
    if (real_glGenerateMipmap) real_glGenerateMipmap(target);
}

void glBufferData(GLenum target, GLsizeiptr size, const void *data, GLenum usage) {
    RESOLVE_GLES(glBufferData);
    if (stats_enabled() && size >= 0) {
        int slot = buf_target_slot(target);
        if (slot >= 0 && tl_buf[slot]) obj_set_bytes(KIND_BUF, tl_buf[slot], (uint64_t)size, 0);
    }
    if (real_glBufferData) real_glBufferData(target, size, data, usage);
}

void glRenderbufferStorage(GLenum target, GLenum internalformat, GLsizei width, GLsizei height) {
    RESOLVE_GLES(glRenderbufferStorage);
    if (stats_enabled() && target == GL_RENDERBUFFER && tl_rb) {
        obj_set_bytes(KIND_RB, tl_rb, estimate_storage_level_bytes(internalformat, width, height, 1), 0);
    }
    if (real_glRenderbufferStorage) real_glRenderbufferStorage(target, internalformat, width, height);
}

void glRenderbufferStorageMultisample(GLenum target, GLsizei samples, GLenum internalformat, GLsizei width, GLsizei height) {
    RESOLVE_GLES(glRenderbufferStorageMultisample);
    if (stats_enabled() && target == GL_RENDERBUFFER && tl_rb) {
        uint64_t mult = (samples > 1) ? (uint64_t)samples : 1u;
        obj_set_bytes(KIND_RB, tl_rb, estimate_storage_level_bytes(internalformat, width, height, 1) * mult, 0);
    }
    if (real_glRenderbufferStorageMultisample) real_glRenderbufferStorageMultisample(target, samples, internalformat, width, height);
}

void glDeleteTextures(GLsizei n, const GLuint *textures) {
    RESOLVE_GLES(glDeleteTextures);
    if (stats_enabled()) obj_delete_many(KIND_TEX, n, textures);
    if (real_glDeleteTextures) real_glDeleteTextures(n, textures);
}

void glDeleteBuffers(GLsizei n, const GLuint *buffers) {
    RESOLVE_GLES(glDeleteBuffers);
    if (stats_enabled()) obj_delete_many(KIND_BUF, n, buffers);
    if (real_glDeleteBuffers) real_glDeleteBuffers(n, buffers);
}

void glDeleteRenderbuffers(GLsizei n, const GLuint *renderbuffers) {
    RESOLVE_GLES(glDeleteRenderbuffers);
    if (stats_enabled()) obj_delete_many(KIND_RB, n, renderbuffers);
    if (real_glDeleteRenderbuffers) real_glDeleteRenderbuffers(n, renderbuffers);
}

EGLBoolean eglSwapBuffers(EGLDisplay dpy, EGLSurface surface) {
    RESOLVE_EGL(eglSwapBuffers);
    if (!tl_in_swap) {
        tl_in_swap = 1;
        on_frame_swap();
        EGLBoolean ok = real_eglSwapBuffers ? real_eglSwapBuffers(dpy, surface) : 0;
        tl_in_swap = 0;
        return ok;
    }
    return real_eglSwapBuffers ? real_eglSwapBuffers(dpy, surface) : 0;
}

EGLBoolean eglSwapBuffersWithDamageKHR(EGLDisplay dpy, EGLSurface surface, const EGLint *rects, EGLint n_rects) {
    RESOLVE_EGL(eglSwapBuffersWithDamageKHR);
    if (!tl_in_swap) {
        tl_in_swap = 1;
        on_frame_swap();
        EGLBoolean ok = real_eglSwapBuffersWithDamageKHR ? real_eglSwapBuffersWithDamageKHR(dpy, surface, rects, n_rects) : 0;
        tl_in_swap = 0;
        return ok;
    }
    return real_eglSwapBuffersWithDamageKHR ? real_eglSwapBuffersWithDamageKHR(dpy, surface, rects, n_rects) : 0;
}

EGLBoolean eglSwapBuffersWithDamageEXT(EGLDisplay dpy, EGLSurface surface, const EGLint *rects, EGLint n_rects) {
    RESOLVE_EGL(eglSwapBuffersWithDamageEXT);
    if (!tl_in_swap) {
        tl_in_swap = 1;
        on_frame_swap();
        EGLBoolean ok = real_eglSwapBuffersWithDamageEXT ? real_eglSwapBuffersWithDamageEXT(dpy, surface, rects, n_rects) : 0;
        tl_in_swap = 0;
        return ok;
    }
    return real_eglSwapBuffersWithDamageEXT ? real_eglSwapBuffersWithDamageEXT(dpy, surface, rects, n_rects) : 0;
}

egl_proc_t eglGetProcAddress(const char *procname);

#define HOOK_PROC(fn) do { \
    if (strcmp(procname, #fn) == 0) { \
        if (real_p != (void *)&fn) __atomic_store_n(&real_##fn, real_p, __ATOMIC_RELEASE); \
        return (void *)&fn; \
    } \
} while (0)

static void *intercept_symbol(const char *procname, void *real_p) {
    if (!procname || !real_p) return real_p;
    if ((procname[0] != 'g' || procname[1] != 'l') &&
        (procname[0] != 'e' || procname[1] != 'g')) {
        return real_p;
    }
    HOOK_PROC(eglGetProcAddress);
    HOOK_PROC(eglSwapBuffers);
    HOOK_PROC(eglSwapBuffersWithDamageKHR);
    HOOK_PROC(eglSwapBuffersWithDamageEXT);
    HOOK_PROC(glDrawArrays);
    HOOK_PROC(glDrawElements);
    HOOK_PROC(glDrawRangeElements);
    HOOK_PROC(glDrawArraysInstanced);
    HOOK_PROC(glDrawElementsInstanced);
    HOOK_PROC(glDrawElementsBaseVertex);
    HOOK_PROC(glDrawElementsInstancedBaseVertex);
    HOOK_PROC(glDrawArraysIndirect);
    HOOK_PROC(glDrawElementsIndirect);
    HOOK_PROC(glBindFramebuffer);
    HOOK_PROC(glBindTexture);
    HOOK_PROC(glBindBuffer);
    HOOK_PROC(glBindRenderbuffer);
    HOOK_PROC(glTexImage2D);
    HOOK_PROC(glTexStorage2D);
    HOOK_PROC(glCompressedTexImage2D);
    HOOK_PROC(glTexImage3D);
    HOOK_PROC(glTexStorage3D);
    HOOK_PROC(glCompressedTexImage3D);
    HOOK_PROC(glGenerateMipmap);
    HOOK_PROC(glBufferData);
    HOOK_PROC(glRenderbufferStorage);
    HOOK_PROC(glRenderbufferStorageMultisample);
    HOOK_PROC(glDeleteTextures);
    HOOK_PROC(glDeleteBuffers);
    HOOK_PROC(glDeleteRenderbuffers);
    return real_p;
}

egl_proc_t eglGetProcAddress(const char *procname) {
    RESOLVE_EGL(eglGetProcAddress);
    if (!real_eglGetProcAddress) return NULL;
    egl_proc_t real_p = real_eglGetProcAddress(procname);
    if (!real_p || !procname || !stats_enabled()) return real_p;
    if (strcmp(procname, "eglGetProcAddress") == 0) return real_p;
    return (egl_proc_t)intercept_symbol(procname, (void *)real_p);
}

void *dlsym(void *handle, const char *symbol) {
    void *real_p = raw_dlsym(handle, symbol);
    if (!real_p || handle == RTLD_NEXT || !stats_enabled()) return real_p;
    return intercept_symbol(symbol, real_p);
}
