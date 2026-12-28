#!/usr/bin/env bash
# Reproducibly builds the 3 ARM64 PortMaster golden regression corpus tarballs:
#   - corpus-gles.tar.gz          (GLES3 heavy shader + offscreen FBO + native viewport for gles_spirv & override_res)
#   - corpus-offline-shim.tar.gz  (libpm_compat.so PM_SHIM_ICASE_OPEN + PM_SHIM_FAST_OFFLINE + restrict=on net test)
#   - corpus-westonpack.tar.gz    (official weston_pkg_0.2.squashfs westonwrap.sh + nested Wayland/crusty GLES client)
#
# Usage: ./host/build-golden-corpus.sh [out_dir=$BENCH_DIR/corpus]
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
OUT_DIR="${1:-$BENCH_DIR/corpus}"
mkdir -p "$OUT_DIR"

if command -v zig >/dev/null 2>&1; then
  CC_ARM64=(zig cc -target aarch64-linux-gnu.2.28)
elif command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
  CC_ARM64=(aarch64-linux-gnu-gcc)
else
  echo "ERROR: Need zig or aarch64-linux-gnu-gcc to build ARM64 corpus binaries." >&2
  exit 1
fi

SHIM_SO=""
for cand in \
  "$BENCH_DIR/libpm_compat.aarch64.so" \
  "$REPO_ROOT/port-shims/build/libpm_compat.aarch64.so" \
  "${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/libpm_compat.aarch64.so"; do
  [[ -f "$cand" ]] && { SHIM_SO="$cand"; break; }
done
if [[ -z "$SHIM_SO" && -x "$SCRIPT_DIR/build-compat-shim.sh" ]]; then
  tmp_shim="$(mktemp -d)"
  "$SCRIPT_DIR/build-compat-shim.sh" aarch64 "$tmp_shim/libpm_compat.aarch64.so" >/dev/null
  SHIM_SO="$tmp_shim/libpm_compat.aarch64.so"
fi
if [[ -z "$SHIM_SO" || ! -f "$SHIM_SO" ]]; then
  echo "ERROR: libpm_compat.aarch64.so not found and could not be built." >&2
  exit 1
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK" "${tmp_shim:-}"' EXIT

# ---------------------------------------------------------------------------
# 1. Zero-header ARM64 SDL2 + GLES 3.00 heavy-shader two-pass demo
# ---------------------------------------------------------------------------
cat > "$WORK/corpus_gles.c" <<'CEOF'
#define _GNU_SOURCE
#include <dlfcn.h>
#include <signal.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static volatile sig_atomic_t g_stop = 0;
static void on_sig(int s) { (void)s; g_stop = 1; }

typedef uint32_t Uint32;
typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef int GLsizei;
typedef float GLfloat;
typedef char GLchar;

#define SDL_INIT_VIDEO 0x00000020u
#define SDL_WINDOW_FULLSCREEN_DESKTOP 0x00001001u
#define SDL_WINDOW_OPENGL 0x00000002u
#define SDL_WINDOW_SHOWN 0x00000004u
#define SDL_WINDOWPOS_CENTERED 0x2FFF0000
#define SDL_GL_CONTEXT_PROFILE_MASK 21
#define SDL_GL_CONTEXT_PROFILE_ES 0x0004
#define SDL_GL_CONTEXT_MAJOR_VERSION 17
#define SDL_GL_CONTEXT_MINOR_VERSION 18
#define SDL_GL_DOUBLEBUFFER 5

#define GL_COLOR_BUFFER_BIT 0x00004000u
#define GL_TRIANGLE_STRIP 0x0005u
#define GL_FLOAT 0x1406u
#define GL_UNSIGNED_BYTE 0x1401u
#define GL_RGBA 0x1908u
#define GL_TEXTURE_2D 0x0DE1u
#define GL_TEXTURE_MIN_FILTER 0x2801u
#define GL_TEXTURE_MAG_FILTER 0x2800u
#define GL_LINEAR 0x2601
#define GL_FRAMEBUFFER 0x8D40u
#define GL_COLOR_ATTACHMENT0 0x8CE0u
#define GL_ARRAY_BUFFER 0x8892u
#define GL_STATIC_DRAW 0x88E4u
#define GL_VERTEX_SHADER 0x8B31u
#define GL_FRAGMENT_SHADER 0x8B30u
#define GL_COMPILE_STATUS 0x8B81u
#define GL_LINK_STATUS 0x8B82u

typedef struct {
    Uint32 format;
    int w, h, refresh_rate;
    void *driverdata;
} SDL_DisplayMode_min;

static const char *VS_SRC =
    "#version 300 es\n"
    "layout(location = 0) in vec2 aPos;\n"
    "out vec2 vUv;\n"
    "void main() {\n"
    "  vUv = aPos * 0.5 + 0.5;\n"
    "  gl_Position = vec4(aPos, 0.0, 1.0);\n"
    "}\n";

/* Intentionally heavy transcendental loop so Mali SPIR-V / malioc audit flags mali_heavy_shader_risk */
static const char *FS_SRC =
    "#version 300 es\n"
    "precision highp float;\n"
    "in vec2 vUv;\n"
    "uniform float uTime;\n"
    "out vec4 fragColor;\n"
    "void main() {\n"
    "  vec3 acc = vec3(0.0);\n"
    "  vec2 p = vUv * 2.0 - 1.0;\n"
    "  for (int i = 0; i < 40; i++) {\n"
    "    float fi = float(i) * 0.17 + uTime;\n"
    "    float s = sin(p.x * 6.0 + fi) * cos(p.y * 6.0 - fi);\n"
    "    float e = exp(-abs(s) * 1.5);\n"
    "    float w = pow(abs(s) + 0.05, 1.35) / (sqrt(dot(p, p) + 0.25) + 0.1);\n"
    "    acc += vec3(e * w, sin(w + fi) * 0.5 + 0.5, cos(e * 3.0 + fi) * 0.5 + 0.5) * 0.03;\n"
    "    p = vec2(p.x * cos(0.07) - p.y * sin(0.07), p.x * sin(0.07) + p.y * cos(0.07));\n"
    "  }\n"
    "  fragColor = vec4(clamp(acc, 0.0, 1.0), 1.0);\n"
    "}\n";

int main(void) {
    signal(SIGTERM, on_sig);
    signal(SIGINT, on_sig);

    void *sdl = dlopen("libSDL2-2.0.so.0", RTLD_NOW | RTLD_GLOBAL);
    if (!sdl) sdl = dlopen("libSDL2.so", RTLD_NOW | RTLD_GLOBAL);
    if (!sdl) { fprintf(stderr, "dlopen libSDL2 failed: %s\n", dlerror()); return 2; }

    int (*SDL_Init)(Uint32) = dlsym(sdl, "SDL_Init");
    void (*SDL_Quit)(void) = dlsym(sdl, "SDL_Quit");
    const char *(*SDL_GetError)(void) = dlsym(sdl, "SDL_GetError");
    int (*SDL_GL_SetAttribute)(int, int) = dlsym(sdl, "SDL_GL_SetAttribute");
    int (*SDL_GetCurrentDisplayMode)(int, SDL_DisplayMode_min *) = dlsym(sdl, "SDL_GetCurrentDisplayMode");
    void *(*SDL_CreateWindow)(const char *, int, int, int, int, Uint32) = dlsym(sdl, "SDL_CreateWindow");
    void (*SDL_DestroyWindow)(void *) = dlsym(sdl, "SDL_DestroyWindow");
    void *(*SDL_GL_CreateContext)(void *) = dlsym(sdl, "SDL_GL_CreateContext");
    void (*SDL_GL_DeleteContext)(void *) = dlsym(sdl, "SDL_GL_DeleteContext");
    void (*SDL_GL_SwapWindow)(void *) = dlsym(sdl, "SDL_GL_SwapWindow");
    void (*SDL_GL_GetDrawableSize)(void *, int *, int *) = dlsym(sdl, "SDL_GL_GetDrawableSize");
    void *(*SDL_GL_GetProcAddress)(const char *) = dlsym(sdl, "SDL_GL_GetProcAddress");
    int (*SDL_PollEvent)(void *) = dlsym(sdl, "SDL_PollEvent");
    const char *(*SDL_GetCurrentVideoDriver)(void) = dlsym(sdl, "SDL_GetCurrentVideoDriver");

    if (SDL_Init(SDL_INIT_VIDEO) != 0) {
        fprintf(stderr, "SDL_Init failed: %s\n", SDL_GetError());
        return 3;
    }
    fprintf(stderr, "CORPUS_SDL_DRIVER=%s\n", SDL_GetCurrentVideoDriver ? SDL_GetCurrentVideoDriver() : "unknown");
    fflush(stderr);

    SDL_GL_SetAttribute(SDL_GL_CONTEXT_PROFILE_MASK, SDL_GL_CONTEXT_PROFILE_ES);
    SDL_GL_SetAttribute(SDL_GL_CONTEXT_MAJOR_VERSION, 3);
    SDL_GL_SetAttribute(SDL_GL_CONTEXT_MINOR_VERSION, 0);
    SDL_GL_SetAttribute(SDL_GL_DOUBLEBUFFER, 1);

    int w = 640, h = 480;
    const char *ew = getenv("DISPLAY_WIDTH");
    const char *eh = getenv("DISPLAY_HEIGHT");
    if (ew && atoi(ew) > 0) w = atoi(ew);
    if (eh && atoi(eh) > 0) h = atoi(eh);
    SDL_DisplayMode_min dm;
    memset(&dm, 0, sizeof(dm));
    if (SDL_GetCurrentDisplayMode && SDL_GetCurrentDisplayMode(0, &dm) == 0 && dm.w > 0 && dm.h > 0) {
        w = dm.w; h = dm.h;
    }

    Uint32 flags = SDL_WINDOW_OPENGL | SDL_WINDOW_SHOWN;
    const char *drv = SDL_GetCurrentVideoDriver ? SDL_GetCurrentVideoDriver() : "";
    if (drv && strcmp(drv, "kmsdrm") == 0) flags |= SDL_WINDOW_FULLSCREEN_DESKTOP;

    void *win = SDL_CreateWindow("CorpusGLES", SDL_WINDOWPOS_CENTERED, SDL_WINDOWPOS_CENTERED, w, h, flags);
    if (!win) { fprintf(stderr, "SDL_CreateWindow failed: %s\n", SDL_GetError()); SDL_Quit(); return 4; }
    void *ctx = SDL_GL_CreateContext(win);
    if (!ctx) { fprintf(stderr, "SDL_GL_CreateContext failed: %s\n", SDL_GetError()); SDL_DestroyWindow(win); SDL_Quit(); return 5; }

    void *gles = dlopen("libGLESv2.so.2", RTLD_NOW | RTLD_GLOBAL);
    if (!gles) gles = dlopen("libGLESv2.so", RTLD_NOW | RTLD_GLOBAL);
#define LOAD_GL(ret, name, args) \
    ret (*p_##name) args = (ret (*) args)(SDL_GL_GetProcAddress ? SDL_GL_GetProcAddress(#name) : NULL); \
    if (!p_##name && gles) p_##name = (ret (*) args)dlsym(gles, #name);

    LOAD_GL(GLuint, glCreateShader, (GLenum))
    LOAD_GL(void, glShaderSource, (GLuint, GLsizei, const GLchar *const *, const GLint *))
    LOAD_GL(void, glCompileShader, (GLuint))
    LOAD_GL(void, glGetShaderiv, (GLuint, GLenum, GLint *))
    LOAD_GL(GLuint, glCreateProgram, (void))
    LOAD_GL(void, glAttachShader, (GLuint, GLuint))
    LOAD_GL(void, glLinkProgram, (GLuint))
    LOAD_GL(void, glUseProgram, (GLuint))
    LOAD_GL(GLint, glGetUniformLocation, (GLuint, const GLchar *))
    LOAD_GL(void, glUniform1f, (GLint, GLfloat))
    LOAD_GL(void, glGenBuffers, (GLsizei, GLuint *))
    LOAD_GL(void, glBindBuffer, (GLenum, GLuint))
    LOAD_GL(void, glBufferData, (GLenum, ptrdiff_t, const void *, GLenum))
    LOAD_GL(void, glEnableVertexAttribArray, (GLuint))
    LOAD_GL(void, glVertexAttribPointer, (GLuint, GLint, GLenum, unsigned char, GLsizei, const void *))
    LOAD_GL(void, glGenTextures, (GLsizei, GLuint *))
    LOAD_GL(void, glBindTexture, (GLenum, GLuint))
    LOAD_GL(void, glTexParameteri, (GLenum, GLenum, GLint))
    LOAD_GL(void, glTexImage2D, (GLenum, GLint, GLint, GLsizei, GLsizei, GLint, GLenum, GLenum, const void *))
    LOAD_GL(void, glGenFramebuffers, (GLsizei, GLuint *))
    LOAD_GL(void, glBindFramebuffer, (GLenum, GLuint))
    LOAD_GL(void, glFramebufferTexture2D, (GLenum, GLenum, GLenum, GLuint, GLint))
    LOAD_GL(void, glViewport, (GLint, GLint, GLsizei, GLsizei))
    LOAD_GL(void, glClearColor, (GLfloat, GLfloat, GLfloat, GLfloat))
    LOAD_GL(void, glClear, (GLenum))
    LOAD_GL(void, glDrawArrays, (GLenum, GLint, GLsizei))

    GLuint vs = p_glCreateShader(GL_VERTEX_SHADER);
    p_glShaderSource(vs, 1, &VS_SRC, NULL);
    p_glCompileShader(vs);
    GLuint fs = p_glCreateShader(GL_FRAGMENT_SHADER);
    p_glShaderSource(fs, 1, &FS_SRC, NULL);
    p_glCompileShader(fs);
    GLint ok = 0; p_glGetShaderiv(fs, GL_COMPILE_STATUS, &ok);
    GLuint prog = p_glCreateProgram();
    p_glAttachShader(prog, vs);
    p_glAttachShader(prog, fs);
    p_glLinkProgram(prog);
    GLint uTime = p_glGetUniformLocation(prog, "uTime");

    static const float quad[8] = { -1.f, -1.f, 1.f, -1.f, -1.f, 1.f, 1.f, 1.f };
    GLuint vbo = 0;
    p_glGenBuffers(1, &vbo);
    p_glBindBuffer(GL_ARRAY_BUFFER, vbo);
    p_glBufferData(GL_ARRAY_BUFFER, sizeof(quad), quad, GL_STATIC_DRAW);

    GLuint fbo = 0, tex = 0;
    p_glGenTextures(1, &tex);
    p_glBindTexture(GL_TEXTURE_2D, tex);
    p_glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MIN_FILTER, GL_LINEAR);
    p_glTexParameteri(GL_TEXTURE_2D, GL_TEXTURE_MAG_FILTER, GL_LINEAR);
    p_glTexImage2D(GL_TEXTURE_2D, 0, GL_RGBA, 256, 256, 0, GL_RGBA, GL_UNSIGNED_BYTE, NULL);
    p_glGenFramebuffers(1, &fbo);
    p_glBindFramebuffer(GL_FRAMEBUFFER, fbo);
    p_glFramebufferTexture2D(GL_FRAMEBUFFER, GL_COLOR_ATTACHMENT0, GL_TEXTURE_2D, tex, 0);
    p_glBindFramebuffer(GL_FRAMEBUFFER, 0);

    printf("CORPUS_GLES_READY=1 SHADER_OK=%d SIZE=%dx%d\n", ok, w, h);
    fflush(stdout);

    unsigned char ev[128];
    float t = 0.0f;
    while (!g_stop) {
        if (SDL_PollEvent) {
            while (SDL_PollEvent(ev)) {
                Uint32 et = *(Uint32 *)ev;
                if (et == 0x100u) g_stop = 1; /* SDL_QUIT */
            }
        }
        int dw = w, dh = h;
        if (SDL_GL_GetDrawableSize) SDL_GL_GetDrawableSize(win, &dw, &dh);
        if (dw <= 0) dw = w;
        if (dh <= 0) dh = h;

        p_glBindBuffer(GL_ARRAY_BUFFER, vbo);
        p_glEnableVertexAttribArray(0);
        p_glVertexAttribPointer(0, 2, GL_FLOAT, 0, 0, (const void *)0);
        p_glUseProgram(prog);
        if (uTime >= 0) p_glUniform1f(uTime, t);

        /* Pass 1: offscreen FBO */
        p_glBindFramebuffer(GL_FRAMEBUFFER, fbo);
        p_glViewport(0, 0, 256, 256);
        p_glClearColor(0.1f, 0.2f, 0.3f, 1.0f);
        p_glClear(GL_COLOR_BUFFER_BIT);
        p_glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);

        /* Pass 2: FBO 0 (display) */
        p_glBindFramebuffer(GL_FRAMEBUFFER, 0);
        p_glViewport(0, 0, dw, dh);
        p_glClearColor(0.05f, 0.05f, 0.1f, 1.0f);
        p_glClear(GL_COLOR_BUFFER_BIT);
        p_glDrawArrays(GL_TRIANGLE_STRIP, 0, 4);

        SDL_GL_SwapWindow(win);
        t += 0.04f;
        usleep(16000);
    }

    SDL_GL_DeleteContext(ctx);
    SDL_DestroyWindow(win);
    SDL_Quit();
    return 0;
}
CEOF

# ---------------------------------------------------------------------------
# 2. ARM64 libpm_compat.so offline + icase-open verifier
# ---------------------------------------------------------------------------
cat > "$WORK/corpus_shim.c" <<'CEOF'
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <errno.h>
#include <netdb.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <time.h>
#include <unistd.h>

static volatile sig_atomic_t g_stop = 0;
static void on_sig(int s) { (void)s; g_stop = 1; }

static double now_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec * 1000.0 + (double)ts.tv_nsec / 1e6;
}

int main(void) {
    signal(SIGTERM, on_sig);
    signal(SIGINT, on_sig);

    int icase_ok = 0;
    FILE *fp = fopen("assets/testasset.TXT", "r");
    if (fp) {
        char buf[64] = {0};
        if (fgets(buf, sizeof(buf), fp) && strncmp(buf, "HELLO_ICASE", 11) == 0) {
            icase_ok = 1;
        }
        fclose(fp);
    }

    double t0 = now_ms();
    struct addrinfo *res = NULL;
    int gai_rc = getaddrinfo("example.com", "443", NULL, &res);
    if (res) freeaddrinfo(res);
    double gai_ms = now_ms() - t0;

    int fd = socket(AF_INET, SOCK_STREAM, 0);
    int conn_rc = -1, conn_err = 0;
    double t1 = now_ms();
    if (fd >= 0) {
        struct sockaddr_in sa;
        memset(&sa, 0, sizeof(sa));
        sa.sin_family = AF_INET;
        sa.sin_port = htons(443);
        inet_pton(AF_INET, "1.1.1.1", &sa.sin_addr);
        conn_rc = connect(fd, (struct sockaddr *)&sa, sizeof(sa));
        conn_err = errno;
        close(fd);
    }
    double conn_ms = now_ms() - t1;

    int offline_fast = (gai_rc != 0 && gai_ms < 250.0 && conn_rc != 0 && conn_ms < 250.0) ? 1 : 0;
    printf("ICASE_OK=%d OFFLINE_FAST=%d gai_rc=%d gai_ms=%.1f conn_err=%d conn_ms=%.1f\n",
           icase_ok, offline_fast, gai_rc, gai_ms, conn_err, conn_ms);
    fflush(stdout);

    for (int i = 0; i < 60 && !g_stop; i++) {
        usleep(250000);
    }
    return 0;
}
CEOF

echo "[build-golden-corpus] Compiling ARM64 corpus binaries with ${CC_ARM64[*]}..."
"${CC_ARM64[@]}" -O2 -s -Wall -Wextra -Werror "$WORK/corpus_gles.c" -o "$WORK/corpus_gles" -ldl
"${CC_ARM64[@]}" -O2 -s -Wall -Wextra -Werror "$WORK/corpus_shim.c" -o "$WORK/corpus_shim"

# Package 1: corpus-gles.tar.gz
mkdir -p "$WORK/pkg1/corpus_gles"
cp "$WORK/corpus_gles" "$WORK/pkg1/corpus_gles/corpus_gles"
chmod +x "$WORK/pkg1/corpus_gles/corpus_gles"
cat > "$WORK/pkg1/Corpus GLES.sh" <<'SH1'
#!/bin/bash
XDG_DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
if [ -d "/opt/system/Tools/PortMaster/" ]; then controlfolder="/opt/system/Tools/PortMaster"
elif [ -d "/opt/tools/PortMaster/" ]; then controlfolder="/opt/tools/PortMaster"
elif [ -d "$XDG_DATA_HOME/PortMaster/" ]; then controlfolder="$XDG_DATA_HOME/PortMaster"
else controlfolder="/roms/ports/PortMaster"; fi
[ -f "$controlfolder/control.txt" ] && source "$controlfolder/control.txt"
[ -f "${controlfolder}/mod_${CFW_NAME}.txt" ] && source "${controlfolder}/mod_${CFW_NAME}.txt"
command -v get_controls >/dev/null 2>&1 && get_controls
GAMEDIR="$(cd "$(dirname "$0")/corpus_gles" && pwd)"
cd "$GAMEDIR"
exec "$GAMEDIR/corpus_gles"
SH1
chmod +x "$WORK/pkg1/Corpus GLES.sh"
tar -C "$WORK/pkg1" -czf "$OUT_DIR/corpus-gles.tar.gz" "Corpus GLES.sh" "corpus_gles"

# Package 2: corpus-offline-shim.tar.gz
mkdir -p "$WORK/pkg2/corpus_shim/libs" "$WORK/pkg2/corpus_shim/Assets"
cp "$WORK/corpus_shim" "$WORK/pkg2/corpus_shim/corpus_shim"
cp "$SHIM_SO" "$WORK/pkg2/corpus_shim/libs/libpm_compat.so"
printf 'HELLO_ICASE\n' > "$WORK/pkg2/corpus_shim/Assets/TestAsset.txt"
chmod +x "$WORK/pkg2/corpus_shim/corpus_shim" "$WORK/pkg2/corpus_shim/libs/libpm_compat.so"
cat > "$WORK/pkg2/Corpus Shim.sh" <<'SH2'
#!/bin/bash
XDG_DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
if [ -d "/opt/system/Tools/PortMaster/" ]; then controlfolder="/opt/system/Tools/PortMaster"
elif [ -d "/opt/tools/PortMaster/" ]; then controlfolder="/opt/tools/PortMaster"
elif [ -d "$XDG_DATA_HOME/PortMaster/" ]; then controlfolder="$XDG_DATA_HOME/PortMaster"
else controlfolder="/roms/ports/PortMaster"; fi
[ -f "$controlfolder/control.txt" ] && source "$controlfolder/control.txt"
GAMEDIR="$(cd "$(dirname "$0")/corpus_shim" && pwd)"
cd "$GAMEDIR"
export PM_SHIM_FAST_OFFLINE=1
export PM_SHIM_ICASE_OPEN=1
export PM_SHIM_NO_GLFINISH=flush
export LD_PRELOAD="$GAMEDIR/libs/libpm_compat.so${LD_PRELOAD:+:$LD_PRELOAD}"
exec "$GAMEDIR/corpus_shim"
SH2
chmod +x "$WORK/pkg2/Corpus Shim.sh"
tar -C "$WORK/pkg2" -czf "$OUT_DIR/corpus-offline-shim.tar.gz" "Corpus Shim.sh" "corpus_shim"

# Package 3: corpus-westonpack.tar.gz
mkdir -p "$WORK/pkg3/corpus_weston"
cp "$WORK/corpus_gles" "$WORK/pkg3/corpus_weston/corpus_weston"
chmod +x "$WORK/pkg3/corpus_weston/corpus_weston"
cat > "$WORK/pkg3/Corpus Weston.sh" <<'SH3'
#!/bin/bash
XDG_DATA_HOME=${XDG_DATA_HOME:-$HOME/.local/share}
if [ -d "/opt/system/Tools/PortMaster/" ]; then controlfolder="/opt/system/Tools/PortMaster"
elif [ -d "/opt/tools/PortMaster/" ]; then controlfolder="/opt/tools/PortMaster"
elif [ -d "$XDG_DATA_HOME/PortMaster/" ]; then controlfolder="$XDG_DATA_HOME/PortMaster"
else controlfolder="/roms/ports/PortMaster"; fi
[ -f "$controlfolder/control.txt" ] && source "$controlfolder/control.txt"
[ -f "${controlfolder}/mod_${CFW_NAME}.txt" ] && source "${controlfolder}/mod_${CFW_NAME}.txt"
command -v get_controls >/dev/null 2>&1 && get_controls

GAMEDIR="$(cd "$(dirname "$0")/corpus_weston" && pwd)"
cd "$GAMEDIR"

WESTON_SQ=""
for cand in \
  "$controlfolder/libs/weston_pkg_0.2.squashfs" \
  "/mnt/pm-runtimes/weston_pkg_0.2.squashfs" \
  "/mnt/mmc/MUOS/PortMaster/libs/weston_pkg_0.2.squashfs"; do
  [ -f "$cand" ] && { WESTON_SQ="$cand"; break; }
done
if [ -z "$WESTON_SQ" ]; then
  echo "WESTON_SKIP=missing"
  exit 0
fi

WESTON_MNT="/tmp/pm-weston-corpus"
mkdir -p "$WESTON_MNT"
mountpoint -q "$WESTON_MNT" || mount -t squashfs -o loop,ro "$WESTON_SQ" "$WESTON_MNT"

CHILD_PID=0
cleanup_weston() {
  [ "$CHILD_PID" -gt 0 ] && kill -TERM "$CHILD_PID" >/dev/null 2>&1 || true
  pkill -TERM -x corpus_weston >/dev/null 2>&1 || true
  "$WESTON_MNT/westonwrap.sh" cleanup >/dev/null 2>&1 || true
  pkill -9 -f "wp_weston( |$)" >/dev/null 2>&1 || true
  pkill -9 -x seatd >/dev/null 2>&1 || true
  umount -l "$WESTON_MNT" >/dev/null 2>&1 || true
}
trap cleanup_weston EXIT TERM INT

# Launch real weston_pkg_0.2.squashfs (seatd + wp_weston + Xwayland) and run our Wayland GLES client inside it
"$WESTON_MNT/westonwrap.sh" headless pixman kiosk system env SDL_VIDEODRIVER=wayland "$GAMEDIR/corpus_weston" &
CHILD_PID=$!
wait "$CHILD_PID" 2>/dev/null || true
SH3
chmod +x "$WORK/pkg3/Corpus Weston.sh"
tar -C "$WORK/pkg3" -czf "$OUT_DIR/corpus-westonpack.tar.gz" "Corpus Weston.sh" "corpus_weston"

ls -lh "$OUT_DIR"/corpus-*.tar.gz
