/*
 * pm-glstats-gles.h: GLES/EGL draw, FBO, VRAM, shader, and Mali-strict hooks
 * (included by pm-glstats.c).
 */
#ifndef PM_GLSTATS_GLES_H
#define PM_GLSTATS_GLES_H

/* ---- Exported GLES / EGL hooks ---- */

static inline void record_gl_draw_call(const void *caller) {
    if (!stats_enabled()) return;
    __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
    if (__builtin_expect(pm_pass_capture_active(), 0)) {
        pm_pass_record_draw("GLES", (uint64_t)tl_draw_fbo, tl_vp_w, tl_vp_h, (uint32_t)tl_program, caller);
    }
    if (tl_draw_fbo == 0 && tl_vp_set && tl_vp_w > 0 && tl_vp_h > 0) {
        uint64_t area = (uint64_t)tl_vp_w * (uint64_t)tl_vp_h;
        if (!tl_fbo0_drawn || area >= tl_fbo0_best_area) {
            tl_fbo0_best_x = tl_vp_x;
            tl_fbo0_best_y = tl_vp_y;
            tl_fbo0_best_w = tl_vp_w;
            tl_fbo0_best_h = tl_vp_h;
            tl_fbo0_best_area = area;
            tl_fbo0_drawn = 1;
        }
    }
}

void glViewport(GLint x, GLint y, GLsizei width, GLsizei height) {
    RESOLVE_GLES(glViewport);
    tl_vp_x = x;
    tl_vp_y = y;
    tl_vp_w = width;
    tl_vp_h = height;
    tl_vp_set = 1;
    if (real_glViewport) real_glViewport(x, y, width, height);
}

void glClear(GLenum mask) {
    RESOLVE_GLES(glClear);
    if (__builtin_expect(pm_pass_capture_active(), 0)) pm_pass_record_clear();
    if (real_glClear) real_glClear(mask);
}

void glUseProgram(GLuint program) {
    RESOLVE_GLES(glUseProgram);
    tl_program = program;
    if (real_glUseProgram) real_glUseProgram(program);
}

void glDrawArrays(GLenum mode, GLint first, GLsizei count) {
    RESOLVE_GLES(glDrawArrays);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawArrays) real_glDrawArrays(mode, first, count);
}

void glDrawElements(GLenum mode, GLsizei count, GLenum type, const void *indices) {
    RESOLVE_GLES(glDrawElements);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawElements) real_glDrawElements(mode, count, type, indices);
}

void glDrawRangeElements(GLenum mode, GLuint start, GLuint end, GLsizei count, GLenum type, const void *indices) {
    RESOLVE_GLES(glDrawRangeElements);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawRangeElements) real_glDrawRangeElements(mode, start, end, count, type, indices);
}

void glDrawArraysInstanced(GLenum mode, GLint first, GLsizei count, GLsizei instancecount) {
    RESOLVE_GLES(glDrawArraysInstanced);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawArraysInstanced) real_glDrawArraysInstanced(mode, first, count, instancecount);
}

void glDrawElementsInstanced(GLenum mode, GLsizei count, GLenum type, const void *indices, GLsizei instancecount) {
    RESOLVE_GLES(glDrawElementsInstanced);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawElementsInstanced) real_glDrawElementsInstanced(mode, count, type, indices, instancecount);
}

void glDrawElementsBaseVertex(GLenum mode, GLsizei count, GLenum type, const void *indices, GLint basevertex) {
    RESOLVE_GLES(glDrawElementsBaseVertex);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawElementsBaseVertex) real_glDrawElementsBaseVertex(mode, count, type, indices, basevertex);
}

void glDrawElementsInstancedBaseVertex(GLenum mode, GLsizei count, GLenum type, const void *indices, GLsizei instancecount, GLint basevertex) {
    RESOLVE_GLES(glDrawElementsInstancedBaseVertex);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawElementsInstancedBaseVertex) real_glDrawElementsInstancedBaseVertex(mode, count, type, indices, instancecount, basevertex);
}

void glDrawArraysIndirect(GLenum mode, const void *indirect) {
    RESOLVE_GLES(glDrawArraysIndirect);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawArraysIndirect) real_glDrawArraysIndirect(mode, indirect);
}

void glDrawElementsIndirect(GLenum mode, GLenum type, const void *indirect) {
    RESOLVE_GLES(glDrawElementsIndirect);
    record_gl_draw_call(__builtin_extract_return_addr(__builtin_return_address(0)));
    if (real_glDrawElementsIndirect) real_glDrawElementsIndirect(mode, type, indirect);
}

void glReadPixels(GLint x, GLint y, GLsizei width, GLsizei height, GLenum format, GLenum type, void *data) {
    RESOLVE_GLES(glReadPixels);
    if (stats_enabled()) {
        const void *caller = __builtin_extract_return_addr(__builtin_return_address(0));
        __atomic_fetch_add(&g_frame_stalls, 1, __ATOMIC_RELAXED);
        __atomic_fetch_add(&g_readpixels_total, 1, __ATOMIC_RELAXED);
        pm_pass_record_stall(caller);
        if (__atomic_fetch_add(&g_fr_cat_stall, 1, __ATOMIC_RELAXED) < 16u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "PIPE_STALL", caller, "glReadPixels(%dx%d, fmt=0x%x)", (int)width, (int)height, (unsigned)format);
        }
    }
    if (real_glReadPixels) real_glReadPixels(x, y, width, height, format, type, data);
}

void glFinish(void) {
    RESOLVE_GLES(glFinish);
    if (stats_enabled()) {
        const void *caller = __builtin_extract_return_addr(__builtin_return_address(0));
        __atomic_fetch_add(&g_frame_stalls, 1, __ATOMIC_RELAXED);
        __atomic_fetch_add(&g_glfinish_total, 1, __ATOMIC_RELAXED);
        pm_pass_record_stall(caller);
        if (__atomic_fetch_add(&g_fr_cat_stall, 1, __ATOMIC_RELAXED) < 16u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "PIPE_STALL", caller, "glFinish()");
        }
    }
    if (real_glFinish) real_glFinish();
}

GLuint glCreateShader(GLenum type) {
    RESOLVE_GLES(glCreateShader);
    GLuint id = real_glCreateShader ? real_glCreateShader(type) : 0U;
    if (id != 0U && stats_enabled()) pm_sh_on_create(type, id);
    return id;
}

void glShaderSource(GLuint shader, GLsizei count, const GLchar *const *string, const GLint *length) {
    RESOLVE_GLES(glShaderSource);
    if (stats_enabled()) pm_sh_on_source(shader, count, string, length);
    if (real_glShaderSource) real_glShaderSource(shader, count, string, length);
}

void glDeleteShader(GLuint shader) {
    RESOLVE_GLES(glDeleteShader);
    if (stats_enabled()) pm_sh_on_delete(shader);
    if (real_glDeleteShader) real_glDeleteShader(shader);
}

void glAttachShader(GLuint program, GLuint shader) {
    RESOLVE_GLES(glAttachShader);
    if (stats_enabled()) pm_sh_on_attach(program, shader);
    if (real_glAttachShader) real_glAttachShader(program, shader);
}

void glCompileShader(GLuint shader) {
    RESOLVE_GLES(glCompileShader);
    const void *caller = __builtin_extract_return_addr(__builtin_return_address(0));
    uint32_t fno = 0;
    int enabled = stats_enabled();
    if (enabled) {
        __atomic_fetch_add(&g_shaders_compiled_total, 1, __ATOMIC_RELAXED);
        fno = (uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED);
        if (fno >= LATE_SHADER_FRAME) {
            __atomic_fetch_add(&g_late_shader_compiles, 1, __ATOMIC_RELAXED);
        }
    }
    if (real_glCompileShader) real_glCompileShader(shader);
    if (enabled) {
        if (!real_glGetShaderiv) real_glGetShaderiv = (void (*)(GLuint, GLenum, GLint *))resolve_gles_sym("glGetShaderiv", NULL);
        if (!real_glGetShaderInfoLog) real_glGetShaderInfoLog = (void (*)(GLuint, GLsizei, GLsizei *, GLchar *))resolve_gles_sym("glGetShaderInfoLog", NULL);
        pm_sh_check_compile(shader, caller, fno);
    }
}

void glLinkProgram(GLuint program) {
    RESOLVE_GLES(glLinkProgram);
    const void *caller = __builtin_extract_return_addr(__builtin_return_address(0));
    uint32_t fno = 0;
    int enabled = stats_enabled();
    if (enabled) {
        __atomic_fetch_add(&g_programs_linked_total, 1, __ATOMIC_RELAXED);
        fno = (uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED);
        if (fno >= LATE_SHADER_FRAME) {
            __atomic_fetch_add(&g_late_program_links, 1, __ATOMIC_RELAXED);
        }
    }
    if (real_glLinkProgram) real_glLinkProgram(program);
    if (enabled) {
        if (!real_glGetProgramiv) real_glGetProgramiv = (void (*)(GLuint, GLenum, GLint *))resolve_gles_sym("glGetProgramiv", NULL);
        if (!real_glGetProgramInfoLog) real_glGetProgramInfoLog = (void (*)(GLuint, GLsizei, GLsizei *, GLchar *))resolve_gles_sym("glGetProgramInfoLog", NULL);
        pm_sh_check_link(program, caller, fno);
    }
}

const unsigned char *glGetStringi(GLenum name, GLuint index);
void glGetIntegerv(GLenum pname, GLint *data);

static void refresh_exti_cache_locked(void) {
    RESOLVE_GLES(glGetIntegerv);
    RESOLVE_GLES(glGetStringi);
    if (!real_glGetIntegerv || !real_glGetStringi) return;
    GLint raw_num = 0;
    real_glGetIntegerv(GL_NUM_EXTENSIONS, &raw_num);
    if (raw_num < 0) raw_num = 0;
    if (raw_num == g_exti_raw_num && g_exti_count > 0) return;

    g_exti_raw_num = raw_num;
    g_exti_count = 0;
    uint32_t masked = 0;
    for (GLint i = 0; i < raw_num && g_exti_count < 1024u; i++) {
        const unsigned char *s = real_glGetStringi(GL_EXTENSIONS, (GLuint)i);
        if (!s) continue;
        if (is_blocked_mali_ext((const char *)s)) {
            masked++;
            continue;
        }
        g_exti_ptrs[g_exti_count++] = s;
    }
    if (masked > g_ext_masked_count) g_ext_masked_count = masked;
}

static void refresh_comp_fmts_cache_locked(void) {
    RESOLVE_GLES(glGetIntegerv);
    if (!real_glGetIntegerv) return;
    GLint raw_num = 0;
    real_glGetIntegerv(GL_NUM_COMPRESSED_TEXTURE_FORMATS, &raw_num);
    if (raw_num < 0) raw_num = 0;
    if (raw_num == g_comp_fmts_raw_num && g_comp_fmts_raw_num >= 0) return;

    g_comp_fmts_raw_num = raw_num;
    g_comp_fmts_count = 0;
    uint32_t masked = 0;
    if (raw_num > 0) {
        GLint stack_buf[256];
        GLint *buf = stack_buf;
        if (raw_num > 256) {
            buf = (GLint *)malloc((size_t)raw_num * sizeof(GLint));
            if (!buf) return;
        }
        real_glGetIntegerv(GL_COMPRESSED_TEXTURE_FORMATS, buf);
        for (GLint i = 0; i < raw_num; i++) {
            if (is_blocked_mali_comp_fmt(buf[i])) {
                masked++;
                continue;
            }
            if (g_comp_fmts_count < 256u) g_comp_fmts[g_comp_fmts_count++] = buf[i];
        }
        if (buf != stack_buf) free(buf);
    }
    if (masked > g_comp_fmts_masked) g_comp_fmts_masked = masked;
}

const unsigned char *glGetString(GLenum name) {
    RESOLVE_GLES(glGetString);
    if (!real_glGetString) return NULL;
    const unsigned char *raw = real_glGetString(name);
    ensure_env_loaded();
    if (name == GL_VERSION && raw) {
        check_gl_version_str((const char *)raw);
        return raw;
    }
    if (!g_mali_strict || name != GL_EXTENSIONS || !raw) return raw;

    pthread_mutex_lock(&g_ext_lock);
    if (raw != g_ext_raw_ptr) {
        g_ext_raw_ptr = raw;
        size_t out_pos = 0;
        uint32_t masked = 0;
        const char *p = (const char *)raw;
        while (*p) {
            while (*p == ' ' || *p == '\t' || *p == '\n' || *p == '\r') p++;
            if (!*p) break;
            const char *start = p;
            while (*p && *p != ' ' && *p != '\t' && *p != '\n' && *p != '\r') p++;
            size_t len = (size_t)(p - start);
            char tok[128];
            if (len >= sizeof(tok)) len = sizeof(tok) - 1u;
            memcpy(tok, start, len);
            tok[len] = '\0';
            if (is_blocked_mali_ext(tok)) {
                masked++;
                continue;
            }
            if (out_pos + len + 2u < sizeof(g_ext_filtered_buf)) {
                if (out_pos > 0) g_ext_filtered_buf[out_pos++] = ' ';
                memcpy(g_ext_filtered_buf + out_pos, tok, len);
                out_pos += len;
            }
        }
        g_ext_filtered_buf[out_pos] = '\0';
        if (masked > g_ext_masked_count) g_ext_masked_count = masked;
    }
    pthread_mutex_unlock(&g_ext_lock);
    return (const unsigned char *)g_ext_filtered_buf;
}

const unsigned char *glGetStringi(GLenum name, GLuint index) {
    RESOLVE_GLES(glGetStringi);
    if (!real_glGetStringi) return NULL;
    ensure_env_loaded();
    if (!g_mali_strict || name != GL_EXTENSIONS) return real_glGetStringi(name, index);

    pthread_mutex_lock(&g_ext_lock);
    refresh_exti_cache_locked();
    const unsigned char *res = (index < g_exti_count) ? g_exti_ptrs[index] : NULL;
    pthread_mutex_unlock(&g_ext_lock);
    return res;
}

void glGetIntegerv(GLenum pname, GLint *data) {
    RESOLVE_GLES(glGetIntegerv);
    if (!real_glGetIntegerv) return;
    ensure_env_loaded();
    if (g_mali_strict && data) {
        if (pname == GL_NUM_EXTENSIONS) {
            pthread_mutex_lock(&g_ext_lock);
            refresh_exti_cache_locked();
            *data = (GLint)g_exti_count;
            pthread_mutex_unlock(&g_ext_lock);
            return;
        }
        if (pname == GL_NUM_COMPRESSED_TEXTURE_FORMATS) {
            pthread_mutex_lock(&g_ext_lock);
            refresh_comp_fmts_cache_locked();
            *data = (GLint)g_comp_fmts_count;
            pthread_mutex_unlock(&g_ext_lock);
            return;
        }
        if (pname == GL_COMPRESSED_TEXTURE_FORMATS) {
            pthread_mutex_lock(&g_ext_lock);
            refresh_comp_fmts_cache_locked();
            for (uint32_t i = 0; i < g_comp_fmts_count; i++) data[i] = g_comp_fmts[i];
            pthread_mutex_unlock(&g_ext_lock);
            return;
        }
    }
    real_glGetIntegerv(pname, data);
    if (g_mali_strict && data &&
        (pname == GL_MAX_TEXTURE_SIZE || pname == GL_MAX_RENDERBUFFER_SIZE || pname == GL_MAX_CUBE_MAP_TEXTURE_SIZE)) {
        if (*data > g_mali_max_tex_dim) *data = g_mali_max_tex_dim;
    }
}

void glBindFramebuffer(GLenum target, GLuint framebuffer) {
    RESOLVE_GLES(glBindFramebuffer);
    if (stats_enabled() && (target == GL_FRAMEBUFFER || target == GL_DRAW_FRAMEBUFFER)) {
        if (framebuffer != tl_draw_fbo) {
            tl_draw_fbo = framebuffer;
            __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        }
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_begin("GLES", (uint64_t)framebuffer, tl_vp_w, tl_vp_h, 0,
                          __builtin_extract_return_addr(__builtin_return_address(0)));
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
        record_tex_compat((GLenum)internalformat, width, height);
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
        record_tex_compat(internalformat, width, height);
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
    if (stats_enabled()) {
        record_tex_compat(internalformat, width, height);
        if (imageSize > 0) {
            int is_cube = 0;
            GLuint tid = current_tex_for_target(target, &is_cube);
            uint64_t b = (uint64_t)imageSize;
            if (is_cube && level == 0) b *= 6u;
            if (tid && (!is_cube || target == GL_TEXTURE_CUBE_MAP_POSITIVE_X || level == 0)) {
                obj_set_bytes(KIND_TEX, tid, b, level > 0);
            }
        }
    }
    if (real_glCompressedTexImage2D) real_glCompressedTexImage2D(target, level, internalformat, width, height, border, imageSize, data);
}

void glTexImage3D(GLenum target, GLint level, GLint internalformat, GLsizei width, GLsizei height, GLsizei depth, GLint border, GLenum format, GLenum type, const void *pixels) {
    RESOLVE_GLES(glTexImage3D);
    if (stats_enabled()) {
        record_tex_compat((GLenum)internalformat, width, height);
        GLuint tid = current_tex_for_target(target, NULL);
        uint64_t b = estimate_teximage_bytes(internalformat, format, type, width, height, depth);
        if (tid) obj_set_bytes(KIND_TEX, tid, b, level > 0);
    }
    if (real_glTexImage3D) real_glTexImage3D(target, level, internalformat, width, height, depth, border, format, type, pixels);
}

void glTexStorage3D(GLenum target, GLsizei levels, GLenum internalformat, GLsizei width, GLsizei height, GLsizei depth) {
    RESOLVE_GLES(glTexStorage3D);
    if (stats_enabled()) {
        record_tex_compat(internalformat, width, height);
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
    if (stats_enabled()) {
        record_tex_compat(internalformat, width, height);
        if (imageSize > 0) {
            GLuint tid = current_tex_for_target(target, NULL);
            if (tid) obj_set_bytes(KIND_TEX, tid, (uint64_t)imageSize, level > 0);
        }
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
        update_max_tex_dim(width, height);
        obj_set_bytes(KIND_RB, tl_rb, estimate_storage_level_bytes(internalformat, width, height, 1), 0);
    }
    if (real_glRenderbufferStorage) real_glRenderbufferStorage(target, internalformat, width, height);
}

void glRenderbufferStorageMultisample(GLenum target, GLsizei samples, GLenum internalformat, GLsizei width, GLsizei height) {
    RESOLVE_GLES(glRenderbufferStorageMultisample);
    if (stats_enabled() && target == GL_RENDERBUFFER && tl_rb) {
        update_max_tex_dim(width, height);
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

EGLBoolean eglBindAPI(EGLenum api) {
    RESOLVE_EGL(eglBindAPI);
    ensure_env_loaded();
    if (api == EGL_OPENGL_API) {
        __atomic_fetch_add(&g_desktop_gl_api_calls, 1, __ATOMIC_RELAXED);
        if (__atomic_fetch_add(&g_fr_cat_dgl, 1, __ATOMIC_RELAXED) < 8u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "DESKTOP_GL", __builtin_extract_return_addr(__builtin_return_address(0)),
                         "eglBindAPI(EGL_OPENGL_API) strict=%d", g_mali_strict);
        }
        if (g_mali_strict && !g_allow_desktop_gl) {
            __atomic_fetch_add(&g_desktop_gl_rejected, 1, __ATOMIC_RELAXED);
            return EGL_FALSE;
        }
    }
    EGLBoolean ok = real_eglBindAPI ? real_eglBindAPI(api) : EGL_FALSE;
    if (ok) tl_bound_egl_api = api;
    return ok;
}

static void on_egl_swap(EGLDisplay dpy, EGLSurface surface) {
    if (!stats_enabled()) return;
    if (!__atomic_exchange_n(&g_gl_version_probed, 1, __ATOMIC_RELAXED)) {
        if (tl_bound_egl_api == EGL_OPENGL_API) {
            __atomic_store_n(&g_desktop_gl_context, 1, __ATOMIC_RELAXED);
        }
        RESOLVE_GLES(glGetString);
        if (real_glGetString) {
            const unsigned char *ver = real_glGetString(GL_VERSION);
            if (ver) check_gl_version_str((const char *)ver);
        }
    }
    EGLint sw = 0, sh = 0;
    if (!__atomic_load_n(&real_eglQuerySurface, __ATOMIC_ACQUIRE)) {
        void *_p = resolve_egl_sym("eglQuerySurface", NULL);
        if (_p) __atomic_store_n(&real_eglQuerySurface, _p, __ATOMIC_RELEASE);
    }
    if (real_eglQuerySurface && dpy && surface) {
        real_eglQuerySurface(dpy, surface, EGL_WIDTH, &sw);
        real_eglQuerySurface(dpy, surface, EGL_HEIGHT, &sh);
    }
    on_frame_swap_ex(0, sw, sh, tl_fbo0_drawn, tl_fbo0_best_x, tl_fbo0_best_y, tl_fbo0_best_w, tl_fbo0_best_h);
    tl_fbo0_drawn = 0;
    tl_fbo0_best_area = 0;
}

EGLBoolean eglSwapBuffers(EGLDisplay dpy, EGLSurface surface) {
    RESOLVE_EGL(eglSwapBuffers);
    if (!tl_in_swap) {
        tl_in_swap = 1;
        on_egl_swap(dpy, surface);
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
        on_egl_swap(dpy, surface);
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
        on_egl_swap(dpy, surface);
        EGLBoolean ok = real_eglSwapBuffersWithDamageEXT ? real_eglSwapBuffersWithDamageEXT(dpy, surface, rects, n_rects) : 0;
        tl_in_swap = 0;
        return ok;
    }
    return real_eglSwapBuffersWithDamageEXT ? real_eglSwapBuffersWithDamageEXT(dpy, surface, rects, n_rects) : 0;
}


#endif /* PM_GLSTATS_GLES_H */
