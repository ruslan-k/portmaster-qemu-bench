/*
 * pm-compat-shim (libpm_compat.so) — tiny MIT-licensed drop-in LD_PRELOAD compatibility shim
 * for PortMaster ARM64 / armhf ports (GLIBC_2.17+ / GLIBC_2.4+, zero external dependencies).
 *
 * Drop into $GAMEDIR/libs/libpm_compat.so and enable only the fixes your port needs:
 *   PM_SHIM_NO_GLFINISH=1       Turn glFinish() into a no-op (or =flush for glFlush())
 *                               -> fixes MALI_PIPELINE_STALL_RISK on Mali TBDR GPUs.
 *   PM_SHIM_FAST_OFFLINE=1      Fail external getaddrinfo() (EAI_NONAME) & non-local connect()
 *                               (ENETUNREACH) immediately -> eliminates 30-60s offline stalls.
 *   PM_SHIM_ICASE_OPEN=1        Transparent case-insensitive ENOENT fallback for read opens
 *                               inside PM_SHIM_GAMEDIR (or GAMEDIR) -> fixes Windows->Linux
 *                               ext4 case mismatches when paths are baked into packed archives.
 *
 * Build (ARM64, glibc 2.17+):
 *   zig cc -target aarch64-linux-gnu.2.28 -shared -fPIC -O2 -s -Wall -Wextra -Werror \
 *     port-shims/pm-compat-shim.c -o libpm_compat.so -ldl
 *
 * License: MIT
 */
#ifdef _TIME_BITS
#undef _TIME_BITS
#endif
#ifdef _FILE_OFFSET_BITS
#undef _FILE_OFFSET_BITS
#endif
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <stdarg.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/socket.h>
#include <unistd.h>

typedef void (*pm_egl_proc_t)(void);

static int g_init_done = 0;
static int g_no_glfinish = 0;     /* 0=off, 1=noop, 2=glFlush */
static int g_fast_offline = 0;    /* 0=off, 1=on */
static int g_icase_open = 0;      /* 0=off, 1=on */
static const char *g_gamedir = NULL;
static size_t g_gamedir_len = 0;
static _Thread_local int tl_in_shim = 0;

static void *(*real_dlsym_fn)(void *, const char *) = NULL;
static pm_egl_proc_t (*real_eglGetProcAddress)(const char *) = NULL;
static void (*real_glFinish)(void) = NULL;
static void (*real_glFlush)(void) = NULL;
static int (*real_getaddrinfo)(const char *, const char *, const struct addrinfo *, struct addrinfo **) = NULL;
static int (*real_connect)(int, const struct sockaddr *, socklen_t) = NULL;
static int (*real_open)(const char *, int, ...) = NULL;
static int (*real_openat)(int, const char *, int, ...) = NULL;
static FILE *(*real_fopen)(const char *, const char *) = NULL;
#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
static int (*real_open64)(const char *, int, ...) = NULL;
static int (*real_openat64)(int, const char *, int, ...) = NULL;
static FILE *(*real_fopen64)(const char *, const char *) = NULL;
#endif

static void *pm_raw_dlsym(void *handle, const char *sym) {
    void *(*fn)(void *, const char *) = __atomic_load_n(&real_dlsym_fn, __ATOMIC_ACQUIRE);
    if (!fn) {
        static const char *const vers[] = {
            "GLIBC_2.34",
#if defined(__aarch64__)
            "GLIBC_2.17",
#elif defined(__arm__)
            "GLIBC_2.4",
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
                fn = (void *(*)(void *, const char *))p;
                __atomic_store_n(&real_dlsym_fn, fn, __ATOMIC_RELEASE);
                break;
            }
        }
    }
    return fn ? fn(handle, sym) : NULL;
}

static void pm_shim_ensure_init(void) {
    if (__atomic_load_n(&g_init_done, __ATOMIC_ACQUIRE)) return;
    const char *v = getenv("PM_SHIM_NO_GLFINISH");
    if (v && v[0] && strcmp(v, "0") != 0) {
        g_no_glfinish = (strcasecmp(v, "flush") == 0) ? 2 : 1;
    }
    v = getenv("PM_SHIM_FAST_OFFLINE");
    if (v && v[0] && strcmp(v, "0") != 0) g_fast_offline = 1;
    v = getenv("PM_SHIM_ICASE_OPEN");
    if (v && v[0] && strcmp(v, "0") != 0) g_icase_open = 1;
    const char *gd = getenv("PM_SHIM_GAMEDIR");
    if (!gd || !gd[0]) gd = getenv("GAMEDIR");
    if (gd && gd[0] == '/') {
        g_gamedir = gd;
        g_gamedir_len = strlen(gd);
        while (g_gamedir_len > 1 && g_gamedir[g_gamedir_len - 1] == '/') g_gamedir_len--;
    }
    __atomic_store_n(&g_init_done, 1, __ATOMIC_RELEASE);
}

#define SHIM_RESOLVE(fn) do { \
    if (!__atomic_load_n(&real_##fn, __ATOMIC_ACQUIRE)) { \
        void *_p = pm_raw_dlsym(RTLD_NEXT, #fn); \
        if (_p && _p != (void *)&fn) __atomic_store_n(&real_##fn, _p, __ATOMIC_RELEASE); \
    } \
} while (0)

/* ---- 1. glFinish() Mali TBDR stall elimination ---- */

void glFinish(void) {
    pm_shim_ensure_init();
    if (g_no_glfinish == 1) return;
    if (g_no_glfinish == 2) {
        if (!__atomic_load_n(&real_glFlush, __ATOMIC_ACQUIRE)) {
            void *_p = pm_raw_dlsym(RTLD_NEXT, "glFlush");
            if (_p) __atomic_store_n(&real_glFlush, _p, __ATOMIC_RELEASE);
        }
        if (real_glFlush) real_glFlush();
        return;
    }
    SHIM_RESOLVE(glFinish);
    if (real_glFinish) real_glFinish();
}

pm_egl_proc_t eglGetProcAddress(const char *procname) {
    SHIM_RESOLVE(eglGetProcAddress);
    if (!real_eglGetProcAddress) return NULL;
    pm_egl_proc_t p = real_eglGetProcAddress(procname);
    pm_shim_ensure_init();
    if (g_no_glfinish && p && procname && strcmp(procname, "glFinish") == 0) {
        if (p != (pm_egl_proc_t)&glFinish) __atomic_store_n(&real_glFinish, (void (*)(void))p, __ATOMIC_RELEASE);
        return (pm_egl_proc_t)&glFinish;
    }
    return p;
}

void *dlsym(void *handle, const char *symbol) {
    void *p = pm_raw_dlsym(handle, symbol);
    if (!p || handle == RTLD_NEXT) return p;
    pm_shim_ensure_init();
    if (g_no_glfinish && strcmp(symbol, "glFinish") == 0) {
        if (p != (void *)&glFinish) __atomic_store_n(&real_glFinish, (void (*)(void))p, __ATOMIC_RELEASE);
        return (void *)&glFinish;
    }
    return p;
}

/* ---- 2. Fast-fail offline networking (eliminates 30-60s Steam/telemetry DNS stalls) ---- */

static int shim_is_local_host(const char *node) {
    if (!node || !node[0]) return 1;
    if (strcmp(node, "localhost") == 0 || strcmp(node, "127.0.0.1") == 0 ||
        strcmp(node, "::1") == 0 || strcmp(node, "0.0.0.0") == 0 || strcmp(node, "::") == 0) {
        return 1;
    }
    return strncmp(node, "127.", 4) == 0;
}

int getaddrinfo(const char *node, const char *service,
                const struct addrinfo *hints, struct addrinfo **res) {
    pm_shim_ensure_init();
    if (g_fast_offline && !shim_is_local_host(node)) {
        return EAI_NONAME;
    }
    SHIM_RESOLVE(getaddrinfo);
    if (!real_getaddrinfo) return EAI_SYSTEM;
    return real_getaddrinfo(node, service, hints, res);
}

int connect(int sockfd, const struct sockaddr *addr, socklen_t addrlen) {
    pm_shim_ensure_init();
    if (g_fast_offline && addr) {
        if (addr->sa_family == AF_INET && addrlen >= (socklen_t)sizeof(struct sockaddr_in)) {
            uint32_t ip_h = ntohl(((const struct sockaddr_in *)addr)->sin_addr.s_addr);
            if (ip_h != 0u && (ip_h >> 24) != 127u) {
                errno = ENETUNREACH;
                return -1;
            }
        } else if (addr->sa_family == AF_INET6 && addrlen >= (socklen_t)sizeof(struct sockaddr_in6)) {
            const struct in6_addr *a6 = &((const struct sockaddr_in6 *)addr)->sin6_addr;
            if (!IN6_IS_ADDR_LOOPBACK(a6) && !IN6_IS_ADDR_UNSPECIFIED(a6)) {
                errno = ENETUNREACH;
                return -1;
            }
        }
    }
    SHIM_RESOLVE(connect);
    if (!real_connect) { errno = ENOSYS; return -1; }
    return real_connect(sockfd, addr, addrlen);
}

/* ---- 3. Case-insensitive read-open fallback inside PM_SHIM_GAMEDIR (zero cost on hits) ---- */

static int shim_join(char *dst, size_t dst_sz, const char *a, const char *b) {
    size_t la = strlen(a), lb = strlen(b);
    if (la + 1u + lb >= dst_sz) return 0;
    memcpy(dst, a, la);
    dst[la] = '/';
    memcpy(dst + la + 1u, b, lb);
    dst[la + 1u + lb] = '\0';
    return 1;
}

static int shim_find_ci(const char *dir_path, const char *name, char *out, size_t out_sz) {
    DIR *d = opendir(dir_path);
    if (!d) return 0;
    struct dirent *ent;
    int found = 0;
    while ((ent = readdir(d)) != NULL) {
        if (strcasecmp(ent->d_name, name) == 0) {
            size_t n = strlen(ent->d_name);
            if (n < out_sz) {
                memcpy(out, ent->d_name, n + 1u);
                found = 1;
            }
            break;
        }
    }
    closedir(d);
    return found;
}

static int shim_resolve_icase(int dirfd, const char *pathname, char *out, size_t out_sz) {
    pm_shim_ensure_init();
    if (!g_icase_open || !pathname || !pathname[0] || tl_in_shim) return 0;
    if (!g_gamedir || g_gamedir_len == 0) return 0;

    char full[512];
    if (pathname[0] == '/') {
        if (strncmp(pathname, g_gamedir, g_gamedir_len) != 0 ||
            (pathname[g_gamedir_len] != '/' && pathname[g_gamedir_len] != '\0')) {
            return 0;
        }
        if (strlen(pathname) >= sizeof(full)) return 0;
        strcpy(full, pathname);
    } else if (dirfd == AT_FDCWD) {
        char cwd[512];
        if (!getcwd(cwd, sizeof(cwd))) return 0;
        if (strncmp(cwd, g_gamedir, g_gamedir_len) != 0 ||
            (cwd[g_gamedir_len] != '/' && cwd[g_gamedir_len] != '\0')) {
            return 0;
        }
        if (!shim_join(full, sizeof(full), cwd, pathname)) return 0;
    } else {
        return 0;
    }

    const char *slash = strrchr(full, '/');
    if (!slash || slash == full || slash[1] == '\0') return 0;

    char parent[512];
    size_t plen = (size_t)(slash - full);
    if (plen >= sizeof(parent)) return 0;
    memcpy(parent, full, plen);
    parent[plen] = '\0';
    const char *base = slash + 1;

    tl_in_shim = 1;
    int ok = 0;
    char matched[256];
    if (shim_find_ci(parent, base, matched, sizeof(matched))) {
        ok = shim_join(out, out_sz, parent, matched);
    } else {
        const char *gslash = strrchr(parent, '/');
        if (gslash && gslash != parent && gslash[1] != '\0') {
            char gparent[512];
            size_t glen = (size_t)(gslash - parent);
            if (glen < sizeof(gparent)) {
                memcpy(gparent, parent, glen);
                gparent[glen] = '\0';
                char mdir[256];
                if (shim_find_ci(gparent, gslash + 1, mdir, sizeof(mdir))) {
                    char alt_p[512];
                    if (shim_join(alt_p, sizeof(alt_p), gparent, mdir)) {
                        if (shim_join(out, out_sz, alt_p, base) && access(out, F_OK) == 0) {
                            ok = 1;
                        } else if (shim_find_ci(alt_p, base, matched, sizeof(matched))) {
                            ok = shim_join(out, out_sz, alt_p, matched);
                        }
                    }
                }
            }
        }
    }
    tl_in_shim = 0;
    return ok;
}

int open(const char *pathname, int flags, ...) {
    SHIM_RESOLVE(open);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (!real_open) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_open(pathname, flags, mode) : real_open(pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) {
        char alt[512];
        if (shim_resolve_icase(AT_FDCWD, pathname, alt, sizeof(alt))) {
            fd = real_open(alt, flags);
        }
    }
    return fd;
}

#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
int open64(const char *pathname, int flags, ...) {
    SHIM_RESOLVE(open64);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (!real_open64) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_open64(pathname, flags, mode) : real_open64(pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) {
        char alt[512];
        if (shim_resolve_icase(AT_FDCWD, pathname, alt, sizeof(alt))) {
            fd = real_open64(alt, flags);
        }
    }
    return fd;
}
#endif

int openat(int dirfd, const char *pathname, int flags, ...) {
    SHIM_RESOLVE(openat);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (!real_openat) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_openat(dirfd, pathname, flags, mode) : real_openat(dirfd, pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) {
        char alt[512];
        if (shim_resolve_icase(dirfd, pathname, alt, sizeof(alt))) {
            fd = real_openat(AT_FDCWD, alt, flags);
        }
    }
    return fd;
}

#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
int openat64(int dirfd, const char *pathname, int flags, ...) {
    SHIM_RESOLVE(openat64);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (!real_openat64) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_openat64(dirfd, pathname, flags, mode) : real_openat64(dirfd, pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) {
        char alt[512];
        if (shim_resolve_icase(dirfd, pathname, alt, sizeof(alt))) {
            fd = real_openat64(AT_FDCWD, alt, flags);
        }
    }
    return fd;
}
#endif

FILE *fopen(const char *pathname, const char *mode) {
    SHIM_RESOLVE(fopen);
    if (!real_fopen) { errno = ENOSYS; return NULL; }
    FILE *fp = real_fopen(pathname, mode);
    if (!fp && errno == ENOENT && mode && mode[0] == 'r') {
        char alt[512];
        if (shim_resolve_icase(AT_FDCWD, pathname, alt, sizeof(alt))) {
            fp = real_fopen(alt, mode);
        }
    }
    return fp;
}

#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
FILE *fopen64(const char *pathname, const char *mode) {
    SHIM_RESOLVE(fopen64);
    if (!real_fopen64) { errno = ENOSYS; return NULL; }
    FILE *fp = real_fopen64(pathname, mode);
    if (!fp && errno == ENOENT && mode && mode[0] == 'r') {
        char alt[512];
        if (shim_resolve_icase(AT_FDCWD, pathname, alt, sizeof(alt))) {
            fp = real_fopen64(alt, mode);
        }
    }
    return fp;
}
#endif
