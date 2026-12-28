/*
 * pm-glstats-fs.h: POSIX filesystem exFAT compatibility, case-mismatch ENOENT
 * detection, and dlopen failure hooks (included by pm-glstats.c).
 */
#ifndef PM_GLSTATS_FS_H
#define PM_GLSTATS_FS_H

static int join_path(char *dst, size_t dst_sz, const char *a, const char *b) {
    size_t la = strlen(a), lb = strlen(b);
    if (la + 1u + lb >= dst_sz) return 0;
    memcpy(dst, a, la);
    dst[la] = '/';
    memcpy(dst + la + 1u, b, lb);
    dst[la + 1u + lb] = '\0';
    return 1;
}

static int find_ci_entry(const char *dir_path, const char *name, char *out_name, size_t out_sz) {
    DIR *d = opendir(dir_path);
    if (!d) return 0;
    struct dirent *ent;
    int found = 0;
    while ((ent = readdir(d)) != NULL) {
        if (strcasecmp(ent->d_name, name) == 0 && strcmp(ent->d_name, name) != 0) {
            safe_copy(out_name, out_sz, ent->d_name);
            found = 1;
            break;
        }
    }
    closedir(d);
    return found;
}

static int detect_case_mismatch_path(const char *full_path, char *out_actual, size_t out_sz) {
    const char *slash = strrchr(full_path, '/');
    if (!slash || slash == full_path || slash[1] == '\0') return 0;

    char parent[ENOENT_PATH_MAX];
    size_t plen = (size_t)(slash - full_path);
    if (plen >= sizeof(parent)) return 0;
    memcpy(parent, full_path, plen);
    parent[plen] = '\0';
    const char *base = slash + 1;

    /* 1. Direct parent exists, check basename case-insensitively */
    char matched[256];
    if (find_ci_entry(parent, base, matched, sizeof(matched))) {
        return join_path(out_actual, out_sz, parent, matched);
    }
    /* 2. Parent directory itself missing: check grandparent for case-mismatched dir */
    const char *gslash = strrchr(parent, '/');
    if (gslash && gslash != parent && gslash[1] != '\0') {
        char gparent[ENOENT_PATH_MAX];
        size_t glen = (size_t)(gslash - parent);
        if (glen < sizeof(gparent)) {
            memcpy(gparent, parent, glen);
            gparent[glen] = '\0';
            char matched_dir[256];
            if (find_ci_entry(gparent, gslash + 1, matched_dir, sizeof(matched_dir))) {
                char alt_parent[ENOENT_PATH_MAX];
                if (join_path(alt_parent, sizeof(alt_parent), gparent, matched_dir)) {
                    char alt_full[ENOENT_PATH_MAX];
                    if (join_path(alt_full, sizeof(alt_full), alt_parent, base) && access(alt_full, F_OK) == 0) {
                        safe_copy(out_actual, out_sz, alt_full);
                        return 1;
                    }
                    if (find_ci_entry(alt_parent, base, matched, sizeof(matched))) {
                        return join_path(out_actual, out_sz, alt_parent, matched);
                    }
                }
            }
        }
    }
    return 0;
}

static void check_exfat_path_compat(int dirfd, const char *path, int is_symlink) {
    if (!path || path[0] == '\0' || tl_in_fs_hook) return;
    if (!stats_enabled() || !g_ports_dir || g_ports_dir_len == 0) return;

    int saved_errno = errno;
    tl_in_fs_hook = 1;

    char full[ENOENT_PATH_MAX];
    const char *target = NULL;
    if (path[0] == '/') {
        if (strncmp(path, g_ports_dir, g_ports_dir_len) == 0 &&
            (path[g_ports_dir_len] == '/' || path[g_ports_dir_len] == '\0')) {
            safe_copy(full, sizeof(full), path);
            target = full;
        }
    } else if (dirfd == AT_FDCWD) {
        char cwd[ENOENT_PATH_MAX];
        if (getcwd(cwd, sizeof(cwd)) &&
            strncmp(cwd, g_ports_dir, g_ports_dir_len) == 0 &&
            (cwd[g_ports_dir_len] == '/' || cwd[g_ports_dir_len] == '\0')) {
            if (join_path(full, sizeof(full), cwd, path)) target = full;
        }
    }

    if (target && strstr(target, "/PortMaster/") == NULL) {
        const char *rel = target + g_ports_dir_len;
        if (*rel == '/') rel++;
        if (is_symlink) {
            __atomic_fetch_add(&g_exfat_symlinks, 1, __ATOMIC_RELAXED);
            pthread_mutex_lock(&g_enoent_lock);
            if (g_exfat_sample[0] == '\0') safe_copy(g_exfat_sample, sizeof(g_exfat_sample), rel);
            pthread_mutex_unlock(&g_enoent_lock);
            if (__atomic_fetch_add(&g_fr_cat_exfat, 1, __ATOMIC_RELAXED) < 8u) {
                pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                             "EXFAT_COMPAT", __builtin_extract_return_addr(__builtin_return_address(0)),
                             "symlink(%s)", rel);
            }
        } else {
            int bad = 0;
            const char *p = rel;
            while (*p && !bad) {
                const char *seg = p;
                while (*p && *p != '/') {
                    char c = *p;
                    if (c == ':' || c == '*' || c == '?' || c == '"' || c == '<' || c == '>' || c == '|' || c == '\\') {
                        bad = 1;
                        break;
                    }
                    p++;
                }
                size_t slen = (size_t)(p - seg);
                if (!bad && slen > 0 && !(slen == 1 && seg[0] == '.') && !(slen == 2 && seg[0] == '.' && seg[1] == '.')) {
                    char last_c = seg[slen - 1];
                    if (last_c == '.' || last_c == ' ') bad = 1;
                }
                if (*p == '/') p++;
            }
            if (bad) {
                __atomic_fetch_add(&g_exfat_bad_names, 1, __ATOMIC_RELAXED);
                pthread_mutex_lock(&g_enoent_lock);
                if (g_exfat_sample[0] == '\0') safe_copy(g_exfat_sample, sizeof(g_exfat_sample), rel);
                pthread_mutex_unlock(&g_enoent_lock);
                if (__atomic_fetch_add(&g_fr_cat_exfat, 1, __ATOMIC_RELAXED) < 8u) {
                    pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                                 "EXFAT_COMPAT", __builtin_extract_return_addr(__builtin_return_address(0)),
                                 "bad_name(%s)", rel);
                }
            }
        }
    }

    tl_in_fs_hook = 0;
    errno = saved_errno;
}

static void record_enoent(int dirfd, const char *path) {
    if (!path || path[0] == '\0' || tl_in_fs_hook) return;
    if (!stats_enabled() || !g_ports_dir || g_ports_dir_len == 0) return;

    int saved_errno = errno;
    tl_in_fs_hook = 1;

    char full[ENOENT_PATH_MAX];
    const char *target = NULL;
    if (path[0] == '/') {
        if (strncmp(path, g_ports_dir, g_ports_dir_len) == 0 &&
            (path[g_ports_dir_len] == '/' || path[g_ports_dir_len] == '\0')) {
            snprintf(full, sizeof(full), "%s", path);
            target = full;
        }
    } else if (dirfd == AT_FDCWD) {
        char cwd[ENOENT_PATH_MAX];
        if (getcwd(cwd, sizeof(cwd)) &&
            strncmp(cwd, g_ports_dir, g_ports_dir_len) == 0 &&
            (cwd[g_ports_dir_len] == '/' || cwd[g_ports_dir_len] == '\0')) {
            int n = snprintf(full, sizeof(full), "%s/%s", cwd, path);
            if (n > 0 && (size_t)n < sizeof(full)) target = full;
        }
    }

    if (target) {
        /* Skip PortMaster helper noise and common optional config/log probes */
        if (strstr(target, "/PortMaster/") == NULL) {
            const char *rel = target + g_ports_dir_len;
            if (*rel == '/') rel++;
            pthread_mutex_lock(&g_enoent_lock);
            g_enoent_ports_total++;
            int found = 0;
            for (uint32_t i = 0; i < g_enoent_entries; i++) {
                if (strcmp(g_enoent_tbl[i].req, rel) == 0) {
                    g_enoent_tbl[i].count++;
                    found = 1;
                    break;
                }
            }
            if (!found && g_enoent_entries < ENOENT_CAP) {
                enoent_entry_t *e = &g_enoent_tbl[g_enoent_entries++];
                snprintf(e->req, sizeof(e->req), "%s", rel);
                e->actual[0] = '\0';
                e->count = 1;
                e->case_mismatch = 0;
                char actual_full[ENOENT_PATH_MAX];
                if (detect_case_mismatch_path(target, actual_full, sizeof(actual_full))) {
                    const char *arel = actual_full;
                    if (strncmp(actual_full, g_ports_dir, g_ports_dir_len) == 0 && actual_full[g_ports_dir_len] == '/') {
                        arel = actual_full + g_ports_dir_len + 1;
                    }
                    snprintf(e->actual, sizeof(e->actual), "%s", arel);
                    e->case_mismatch = 1;
                }
            }
            pthread_mutex_unlock(&g_enoent_lock);
        }
    }

    tl_in_fs_hook = 0;
    errno = saved_errno;
}


/* ---- Exported dlopen & filesystem hooks (fast zero-overhead passthrough on hits) ---- */

void *dlopen(const char *filename, int flags) {
    if (!__atomic_load_n(&real_dlopen, __ATOMIC_ACQUIRE)) {
        void *_p = raw_dlsym(RTLD_NEXT, "dlopen");
        if (_p && _p != (void *)&dlopen) __atomic_store_n(&real_dlopen, _p, __ATOMIC_RELEASE);
    }
    if (!real_dlopen) return NULL;
    void *h = real_dlopen(filename, flags);
    if (!h && filename && !tl_in_dlopen && stats_enabled() && !(flags & RTLD_NOLOAD)) {
        if (__atomic_fetch_add(&g_fr_cat_dl, 1, __ATOMIC_RELAXED) < 16u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "DLOPEN_NULL", __builtin_extract_return_addr(__builtin_return_address(0)),
                         "dlopen(%s, 0x%x) -> NULL", filename, flags);
        }
    }
    return h;
}

int symlink(const char *target, const char *linkpath) {
    RESOLVE_LIBC(symlink);
    check_exfat_path_compat(AT_FDCWD, linkpath, 1);
    if (!real_symlink) { errno = ENOSYS; return -1; }
    return real_symlink(target, linkpath);
}

int symlinkat(const char *target, int newdirfd, const char *linkpath) {
    RESOLVE_LIBC(symlinkat);
    check_exfat_path_compat(newdirfd, linkpath, 1);
    if (!real_symlinkat) { errno = ENOSYS; return -1; }
    return real_symlinkat(target, newdirfd, linkpath);
}

int open(const char *pathname, int flags, ...) {
    RESOLVE_LIBC(open);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (flags & (O_CREAT | O_WRONLY | O_RDWR)) check_exfat_path_compat(AT_FDCWD, pathname, 0);
    if (!real_open) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_open(pathname, flags, mode) : real_open(pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) record_enoent(AT_FDCWD, pathname);
    return fd;
}

#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
int open64(const char *pathname, int flags, ...) {
    RESOLVE_LIBC(open64);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (flags & (O_CREAT | O_WRONLY | O_RDWR)) check_exfat_path_compat(AT_FDCWD, pathname, 0);
    if (!real_open64) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_open64(pathname, flags, mode) : real_open64(pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) record_enoent(AT_FDCWD, pathname);
    return fd;
}
#endif

int openat(int dirfd, const char *pathname, int flags, ...) {
    RESOLVE_LIBC(openat);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (flags & (O_CREAT | O_WRONLY | O_RDWR)) check_exfat_path_compat(dirfd, pathname, 0);
    if (!real_openat) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_openat(dirfd, pathname, flags, mode) : real_openat(dirfd, pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) record_enoent(dirfd, pathname);
    return fd;
}

#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
int openat64(int dirfd, const char *pathname, int flags, ...) {
    RESOLVE_LIBC(openat64);
    mode_t mode = 0;
    if (flags & (O_CREAT | O_TMPFILE)) {
        va_list ap;
        va_start(ap, flags);
        mode = (mode_t)va_arg(ap, unsigned int);
        va_end(ap);
    }
    if (flags & (O_CREAT | O_WRONLY | O_RDWR)) check_exfat_path_compat(dirfd, pathname, 0);
    if (!real_openat64) { errno = ENOSYS; return -1; }
    int fd = (flags & (O_CREAT | O_TMPFILE)) ? real_openat64(dirfd, pathname, flags, mode) : real_openat64(dirfd, pathname, flags);
    if (fd < 0 && errno == ENOENT && !(flags & O_CREAT)) record_enoent(dirfd, pathname);
    return fd;
}
#endif

FILE *fopen(const char *pathname, const char *mode) {
    RESOLVE_LIBC(fopen);
    if (mode && (strchr(mode, 'w') || strchr(mode, 'a') || strchr(mode, '+'))) check_exfat_path_compat(AT_FDCWD, pathname, 0);
    if (!real_fopen) { errno = ENOSYS; return NULL; }
    FILE *fp = real_fopen(pathname, mode);
    if (!fp && errno == ENOENT && mode && mode[0] == 'r') record_enoent(AT_FDCWD, pathname);
    return fp;
}

#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
FILE *fopen64(const char *pathname, const char *mode) {
    RESOLVE_LIBC(fopen64);
    if (mode && (strchr(mode, 'w') || strchr(mode, 'a') || strchr(mode, '+'))) check_exfat_path_compat(AT_FDCWD, pathname, 0);
    if (!real_fopen64) { errno = ENOSYS; return NULL; }
    FILE *fp = real_fopen64(pathname, mode);
    if (!fp && errno == ENOENT && mode && mode[0] == 'r') record_enoent(AT_FDCWD, pathname);
    return fp;
}
#endif

/* ---- Offline handheld audit: non-local DNS/TCP call attempts (zero overhead on AF_UNIX / loopback) ---- */

static int pm_is_local_host_str(const char *node) {
    if (!node || node[0] == '\0') return 1;
    if (strcmp(node, "localhost") == 0 || strcmp(node, "127.0.0.1") == 0 ||
        strcmp(node, "::1") == 0 || strcmp(node, "0.0.0.0") == 0 || strcmp(node, "::") == 0) {
        return 1;
    }
    if (strncmp(node, "127.", 4) == 0) return 1;
    return 0;
}

int getaddrinfo(const char *node, const char *service,
                const struct addrinfo *hints, struct addrinfo **res) {
    RESOLVE_LIBC(getaddrinfo);
    if (stats_enabled() && !pm_is_local_host_str(node)) {
        __atomic_fetch_add(&g_net_call_attempts, 1, __ATOMIC_RELAXED);
        if (__atomic_fetch_add(&g_fr_cat_net, 1, __ATOMIC_RELAXED) < 8u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "NET_CALL_ATTEMPT", __builtin_extract_return_addr(__builtin_return_address(0)),
                         "getaddrinfo(%s:%s)", node, service ? service : "");
        }
    }
    if (!real_getaddrinfo) return EAI_SYSTEM;
    return real_getaddrinfo(node, service, hints, res);
}

int connect(int sockfd, const struct sockaddr *addr, socklen_t addrlen) {
    RESOLVE_LIBC(connect);
    if (stats_enabled() && addr != NULL) {
        if (addr->sa_family == AF_INET && addrlen >= (socklen_t)sizeof(struct sockaddr_in)) {
            const struct sockaddr_in *sin = (const struct sockaddr_in *)addr;
            uint32_t ip_h = ntohl(sin->sin_addr.s_addr);
            if (ip_h != 0u && (ip_h >> 24) != 127u) {
                __atomic_fetch_add(&g_net_call_attempts, 1, __ATOMIC_RELAXED);
                if (__atomic_fetch_add(&g_fr_cat_net, 1, __ATOMIC_RELAXED) < 8u) {
                    char ipbuf[INET_ADDRSTRLEN] = "?";
                    inet_ntop(AF_INET, &sin->sin_addr, ipbuf, sizeof(ipbuf));
                    pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                                 "NET_CALL_ATTEMPT", __builtin_extract_return_addr(__builtin_return_address(0)),
                                 "connect(%s:%u)", ipbuf, (unsigned)ntohs(sin->sin_port));
                }
            }
        } else if (addr->sa_family == AF_INET6 && addrlen >= (socklen_t)sizeof(struct sockaddr_in6)) {
            const struct sockaddr_in6 *sin6 = (const struct sockaddr_in6 *)addr;
            if (!IN6_IS_ADDR_LOOPBACK(&sin6->sin6_addr) && !IN6_IS_ADDR_UNSPECIFIED(&sin6->sin6_addr)) {
                __atomic_fetch_add(&g_net_call_attempts, 1, __ATOMIC_RELAXED);
                if (__atomic_fetch_add(&g_fr_cat_net, 1, __ATOMIC_RELAXED) < 8u) {
                    char ipbuf[INET6_ADDRSTRLEN] = "?";
                    inet_ntop(AF_INET6, &sin6->sin6_addr, ipbuf, sizeof(ipbuf));
                    pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                                 "NET_CALL_ATTEMPT", __builtin_extract_return_addr(__builtin_return_address(0)),
                                 "connect([%s]:%u)", ipbuf, (unsigned)ntohs(sin6->sin6_port));
                }
            }
        }
    }
    if (!real_connect) { errno = ENOSYS; return -1; }
    return real_connect(sockfd, addr, addrlen);
}


#endif /* PM_GLSTATS_FS_H */
