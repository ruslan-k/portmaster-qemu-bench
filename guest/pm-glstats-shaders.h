/*
 * pm-glstats-shaders.h — Cold-path GLES shader source capture & compile/link failure dumper.
 *
 * Captures glShaderSource() text on the cold path so that whenever glCompileShader() or
 * glLinkProgram() fails (GL_COMPILE_STATUS == 0 / GL_LINK_STATUS == 0), the exact GLSL
 * source + glGetShaderInfoLog/glGetProgramInfoLog + caller module+0xRVA are written to
 * PM_SHADER_DUMP_DIR (falling back to MESA_SHADER_CAPTURE_PATH or /tmp/port-shaders).
 *
 * When PM_DUMP_SHADERS=all, also dumps valid compiled shaders (capped at 128) for offline
 * malioc / glslangValidator inspection even on drivers without MESA_SHADER_CAPTURE_PATH.
 * Set PM_DUMP_SHADERS=0 to disable.
 *
 * Included directly by guest/pm-glstats.c (preserves single-file compilation).
 */
#ifndef PM_GLSTATS_SHADERS_H
#define PM_GLSTATS_SHADERS_H

#define PM_GL_FRAGMENT_SHADER   0x8B30U
#define PM_GL_VERTEX_SHADER     0x8B31U
#define PM_GL_GEOMETRY_SHADER   0x8DD9U
#define PM_GL_COMPUTE_SHADER    0x91B9U
#define PM_GL_COMPILE_STATUS    0x8B81U
#define PM_GL_LINK_STATUS       0x8B82U

#define PM_SHADER_SLOTS         256U
#define PM_PROGRAM_SLOTS        128U
#define PM_SHADER_SRC_CAP       65536U
#define PM_SHADER_DUMP_ALL_CAP  128U

typedef struct {
    GLuint id;
    GLenum type;
    int    dumped;
    size_t len;
    char  *src;
} pm_shader_slot_t;

typedef struct {
    GLuint id;
    GLuint shaders[8];
    uint32_t count;
} pm_program_slot_t;

static pthread_mutex_t g_sh_lock = PTHREAD_MUTEX_INITIALIZER;
static pm_shader_slot_t  g_sh_slots[PM_SHADER_SLOTS];
static pm_program_slot_t g_pr_slots[PM_PROGRAM_SLOTS];
static uint32_t g_sh_dump_mode = 0; /* 0=uninit, 1=off, 2=failed(default), 3=all */
static char     g_sh_dump_dir[384];
static uint64_t g_shader_compile_errors = 0;
static uint64_t g_shader_link_errors = 0;
static uint32_t g_shaders_dumped_all = 0;

static GLuint (*real_glCreateShader)(GLenum) = NULL;
static void (*real_glShaderSource)(GLuint, GLsizei, const GLchar *const *, const GLint *) = NULL;
static void (*real_glDeleteShader)(GLuint) = NULL;
static void (*real_glAttachShader)(GLuint, GLuint) = NULL;
static void (*real_glGetShaderiv)(GLuint, GLenum, GLint *) = NULL;
static void (*real_glGetShaderInfoLog)(GLuint, GLsizei, GLsizei *, GLchar *) = NULL;
static void (*real_glGetProgramiv)(GLuint, GLenum, GLint *) = NULL;
static void (*real_glGetProgramInfoLog)(GLuint, GLsizei, GLsizei *, GLchar *) = NULL;

static void pm_sh_init_once_locked(void) {
    if (g_sh_dump_mode != 0) return;
    const char *env = getenv("PM_DUMP_SHADERS");
    if (env && (strcmp(env, "0") == 0 || strcasecmp(env, "off") == 0 || strcasecmp(env, "none") == 0)) {
        g_sh_dump_mode = 1;
    } else if (env && strcasecmp(env, "all") == 0) {
        g_sh_dump_mode = 3;
    } else {
        g_sh_dump_mode = 2; /* failed shaders by default */
    }
    const char *dir = getenv("PM_SHADER_DUMP_DIR");
    if (!dir || !dir[0]) dir = getenv("MESA_SHADER_CAPTURE_PATH");
    if (!dir || !dir[0]) dir = "/tmp/port-shaders";
    pm_trace_scopy(g_sh_dump_dir, sizeof(g_sh_dump_dir), dir);
}

static inline int pm_sh_enabled(void) {
    uint32_t m = __atomic_load_n(&g_sh_dump_mode, __ATOMIC_RELAXED);
    if (m == 1) return 0;
    return 1;
}

static const char *pm_sh_ext(GLenum type) {
    switch (type) {
        case PM_GL_VERTEX_SHADER:   return "vert";
        case PM_GL_FRAGMENT_SHADER: return "frag";
        case PM_GL_COMPUTE_SHADER:  return "comp";
        case PM_GL_GEOMETRY_SHADER: return "geom";
        default:                    return "glsl";
    }
}

static pm_shader_slot_t *pm_sh_find_or_alloc_locked(GLuint id, int create) {
    if (id == 0) return NULL;
    pm_shader_slot_t *empty = NULL;
    for (uint32_t i = 0; i < PM_SHADER_SLOTS; i++) {
        if (g_sh_slots[i].id == id) return &g_sh_slots[i];
        if (!empty && g_sh_slots[i].id == 0) empty = &g_sh_slots[i];
    }
    if (!create) return NULL;
    if (!empty) {
        /* Evict oldest slot (index 0) cleanly if cache fills */
        empty = &g_sh_slots[id % PM_SHADER_SLOTS];
        free(empty->src);
        memset(empty, 0, sizeof(*empty));
    }
    empty->id = id;
    return empty;
}

static pm_program_slot_t *pm_pr_find_or_alloc_locked(GLuint id, int create) {
    if (id == 0) return NULL;
    pm_program_slot_t *empty = NULL;
    for (uint32_t i = 0; i < PM_PROGRAM_SLOTS; i++) {
        if (g_pr_slots[i].id == id) return &g_pr_slots[i];
        if (!empty && g_pr_slots[i].id == 0) empty = &g_pr_slots[i];
    }
    if (!create) return NULL;
    if (!empty) {
        empty = &g_pr_slots[id % PM_PROGRAM_SLOTS];
        memset(empty, 0, sizeof(*empty));
    }
    empty->id = id;
    return empty;
}

static void pm_sh_write_file_raw(const char *path, const char *data, size_t len) {
    int fd = (int)syscall(SYS_openat, AT_FDCWD, path, O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd < 0) return;
    pm_trace_safe_write(fd, data, len);
    close(fd);
}

static void pm_sh_dump_source_locked(pm_shader_slot_t *sl, const char *prefix) {
    if (!sl || !sl->src || sl->len == 0 || !g_sh_dump_dir[0]) return;
    char path[512];
    snprintf(path, sizeof(path), "%s/%s_%d_%u.%s",
             g_sh_dump_dir, prefix, (int)getpid(), (unsigned)sl->id, pm_sh_ext(sl->type));
    pm_sh_write_file_raw(path, sl->src, sl->len);
    sl->dumped = 1;
}

static void pm_sh_on_create(GLenum type, GLuint id) {
    if (id == 0 || !pm_sh_enabled()) return;
    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    if (g_sh_dump_mode >= 2) {
        pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(id, 1);
        if (sl) {
            sl->type = type;
            sl->dumped = 0;
        }
    }
    pthread_mutex_unlock(&g_sh_lock);
}

static void pm_sh_on_source(GLuint shader, GLsizei count, const GLchar *const *strings, const GLint *lengths) {
    if (shader == 0 || count <= 0 || !strings || !pm_sh_enabled()) return;
    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    if (g_sh_dump_mode < 2) {
        pthread_mutex_unlock(&g_sh_lock);
        return;
    }
    size_t total = 0;
    for (GLsizei i = 0; i < count && total < PM_SHADER_SRC_CAP; i++) {
        if (!strings[i]) continue;
        size_t slen = (lengths && lengths[i] >= 0) ? (size_t)lengths[i] : strlen(strings[i]);
        if (total + slen > PM_SHADER_SRC_CAP) slen = PM_SHADER_SRC_CAP - total;
        total += slen;
    }
    char *copy = (char *)malloc(total + 1U);
    if (copy) {
        size_t pos = 0;
        for (GLsizei i = 0; i < count && pos < total; i++) {
            if (!strings[i]) continue;
            size_t slen = (lengths && lengths[i] >= 0) ? (size_t)lengths[i] : strlen(strings[i]);
            if (pos + slen > total) slen = total - pos;
            memcpy(copy + pos, strings[i], slen);
            pos += slen;
        }
        copy[pos] = '\0';
        pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(shader, 1);
        if (sl) {
            free(sl->src);
            sl->src = copy;
            sl->len = pos;
            sl->dumped = 0;
        } else {
            free(copy);
        }
    }
    pthread_mutex_unlock(&g_sh_lock);
}

static void pm_sh_on_delete(GLuint shader) {
    if (shader == 0 || !pm_sh_enabled()) return;
    pthread_mutex_lock(&g_sh_lock);
    pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(shader, 0);
    if (sl) {
        free(sl->src);
        memset(sl, 0, sizeof(*sl));
    }
    pthread_mutex_unlock(&g_sh_lock);
}

static void pm_sh_dump_program(uint32_t program) {
    if (program == 0 || !pm_sh_enabled()) return;
    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    if (g_sh_dump_mode >= 2 && g_sh_dump_dir[0]) {
        pm_program_slot_t *pr = pm_pr_find_or_alloc_locked((GLuint)program, 0);
        if (pr) {
            for (uint32_t i = 0; i < pr->count; i++) {
                pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(pr->shaders[i], 0);
                if (sl && sl->src && sl->len > 0) {
                    char path[512];
                    snprintf(path, sizeof(path), "%s/pass_prog_%d_%u_sh%u.%s",
                             g_sh_dump_dir, (int)getpid(), (unsigned)program,
                             (unsigned)sl->id, pm_sh_ext(sl->type));
                    pm_sh_write_file_raw(path, sl->src, sl->len);
                }
            }
        }
    }
    pthread_mutex_unlock(&g_sh_lock);
}

static void pm_sh_on_attach(GLuint program, GLuint shader) {
    if (program == 0 || shader == 0 || !pm_sh_enabled()) return;
    g_pass_dump_prog_cb = pm_sh_dump_program;
    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    if (g_sh_dump_mode >= 2) {
        pm_program_slot_t *pr = pm_pr_find_or_alloc_locked(program, 1);
        if (pr) {
            int exists = 0;
            for (uint32_t i = 0; i < pr->count; i++) {
                if (pr->shaders[i] == shader) { exists = 1; break; }
            }
            if (!exists && pr->count < 8U) pr->shaders[pr->count++] = shader;
        }
    }
    pthread_mutex_unlock(&g_sh_lock);
}

static void pm_sh_check_compile(GLuint shader, const void *caller, uint32_t frame_no) {
    if (shader == 0 || !pm_sh_enabled() || !real_glGetShaderiv) return;
    GLint ok = 1;
    real_glGetShaderiv(shader, PM_GL_COMPILE_STATUS, &ok);

    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    uint32_t mode = g_sh_dump_mode;
    if (mode < 2) {
        pthread_mutex_unlock(&g_sh_lock);
        return;
    }

    if (ok == 0) {
        __atomic_fetch_add(&g_shader_compile_errors, 1ULL, __ATOMIC_RELAXED);
        pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(shader, 0);
        const char *stage = sl ? pm_sh_ext(sl->type) : "glsl";
        if (sl) pm_sh_dump_source_locked(sl, "failed_shader");

        char log_buf[4096];
        log_buf[0] = '\0';
        if (real_glGetShaderInfoLog) {
            GLsizei out_len = 0;
            real_glGetShaderInfoLog(shader, (GLsizei)(sizeof(log_buf) - 1U), &out_len, log_buf);
            if (out_len < 0) out_len = 0;
            if ((size_t)out_len >= sizeof(log_buf)) out_len = (GLsizei)(sizeof(log_buf) - 1U);
            log_buf[out_len] = '\0';
        }
        char caller_str[96];
        pm_resolve_rva(caller, caller_str, sizeof(caller_str));

        char err_path[512];
        snprintf(err_path, sizeof(err_path), "%s/failed_shader_%d_%u.err.txt",
                 g_sh_dump_dir, (int)getpid(), (unsigned)shader);
        char report[4608];
        int n = snprintf(report, sizeof(report),
                         "kind: compile_error\npid: %d\nshader_id: %u\nstage: %s\ncaller: %s\n"
                         "source_file: failed_shader_%d_%u.%s\n--- INFO LOG ---\n%s\n",
                         (int)getpid(), (unsigned)shader, stage, caller_str,
                         (int)getpid(), (unsigned)shader, stage, log_buf);
        if (n > 0) {
            size_t wlen = (size_t)n < sizeof(report) ? (size_t)n : (sizeof(report) - 1U);
            pm_sh_write_file_raw(err_path, report, wlen);
        }
        pthread_mutex_unlock(&g_sh_lock);

        char short_log[96];
        pm_trace_scopy(short_log, sizeof(short_log), log_buf);
        for (size_t i = 0; short_log[i]; i++) {
            if (short_log[i] == '\n' || short_log[i] == '\r') short_log[i] = ' ';
        }
        pm_fr_record(frame_no, "SHADER_ERR", caller, "shader=%u (%s) %s",
                     (unsigned)shader, stage, short_log);
        return;
    }

    if (mode == 3 && g_shaders_dumped_all < PM_SHADER_DUMP_ALL_CAP) {
        pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(shader, 0);
        if (sl && !sl->dumped) {
            pm_sh_dump_source_locked(sl, "dumped_shader");
            g_shaders_dumped_all++;
        }
    }
    pthread_mutex_unlock(&g_sh_lock);
}

static void pm_sh_check_link(GLuint program, const void *caller, uint32_t frame_no) {
    if (program == 0 || !pm_sh_enabled() || !real_glGetProgramiv) return;
    GLint ok = 1;
    real_glGetProgramiv(program, PM_GL_LINK_STATUS, &ok);
    if (ok != 0) return;

    __atomic_fetch_add(&g_shader_link_errors, 1ULL, __ATOMIC_RELAXED);
    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    if (g_sh_dump_mode < 2) {
        pthread_mutex_unlock(&g_sh_lock);
        return;
    }

    char attached_str[128] = "";
    size_t apos = 0;
    pm_program_slot_t *pr = pm_pr_find_or_alloc_locked(program, 0);
    if (pr) {
        for (uint32_t i = 0; i < pr->count; i++) {
            pm_shader_slot_t *sl = pm_sh_find_or_alloc_locked(pr->shaders[i], 0);
            if (sl && !sl->dumped) pm_sh_dump_source_locked(sl, "failed_shader");
            if (apos + 16U < sizeof(attached_str)) {
                apos += (size_t)snprintf(attached_str + apos, sizeof(attached_str) - apos,
                                         "%s%u", i ? "," : "", (unsigned)pr->shaders[i]);
            }
        }
    }

    char log_buf[4096];
    log_buf[0] = '\0';
    if (real_glGetProgramInfoLog) {
        GLsizei out_len = 0;
        real_glGetProgramInfoLog(program, (GLsizei)(sizeof(log_buf) - 1U), &out_len, log_buf);
        if (out_len < 0) out_len = 0;
        if ((size_t)out_len >= sizeof(log_buf)) out_len = (GLsizei)(sizeof(log_buf) - 1U);
        log_buf[out_len] = '\0';
    }
    char caller_str[96];
    pm_resolve_rva(caller, caller_str, sizeof(caller_str));

    char err_path[512];
    snprintf(err_path, sizeof(err_path), "%s/failed_program_%d_%u.err.txt",
             g_sh_dump_dir, (int)getpid(), (unsigned)program);
    char report[4608];
    int n = snprintf(report, sizeof(report),
                     "kind: link_error\npid: %d\nprogram_id: %u\nattached_shaders: %s\ncaller: %s\n"
                     "--- INFO LOG ---\n%s\n",
                     (int)getpid(), (unsigned)program, attached_str, caller_str, log_buf);
    if (n > 0) {
        size_t wlen = (size_t)n < sizeof(report) ? (size_t)n : (sizeof(report) - 1U);
        pm_sh_write_file_raw(err_path, report, wlen);
    }
    pthread_mutex_unlock(&g_sh_lock);

    char short_log[96];
    pm_trace_scopy(short_log, sizeof(short_log), log_buf);
    for (size_t i = 0; short_log[i]; i++) {
        if (short_log[i] == '\n' || short_log[i] == '\r') short_log[i] = ' ';
    }
    pm_fr_record(frame_no, "SHADER_LINK_ERR", caller, "program=%u %s",
                 (unsigned)program, short_log);
}

#endif /* PM_GLSTATS_SHADERS_H */
