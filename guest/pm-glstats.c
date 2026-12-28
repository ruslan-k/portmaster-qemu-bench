/*
 * pm-glstats: lightweight zero-dependency LD_PRELOAD GLES/EGL + asset-ENOENT profiler
 * for PortMaster QEMU Bench & physical ARM64 handhelds (GLIBC_2.17+).
 *
 * Captures metrics that Mesa's VirGL GALLIUM_HUD cannot report and traps that Radeon 780M
 * silently forgives but real Mali / Linux ext4 handhelds fail on:
 *   - draw_calls_avg / draw_calls_max ("fake 60 FPS" CPU/draw-call overload guard)
 *   - fbo_switches_avg / fbo_switches_max (Mali TBDR tile-flush detector)
 *   - uma_vram_mb / uma_vram_peak_mb (textures + VBO/UBO + renderbuffers -> UMA_OOM_RISK)
 *   - desktop_tex_* (BC1..BC7 / S3TC / BPTC / RGTC) & max_tex_dim (>8192 Bifrost limit)
 *   - pipeline_stalls_avg / readpixels_total / glfinish_total (mid-frame Mali TBDR stalls)
 *   - late_shader_compiles / late_program_links (in-gameplay shader-stutter detector)
 *   - enoent_case_mismatches & enoent_spam under PM_GLSTATS_PORTS_DIR (Windows->Linux ext4 bug)
 *
 * Activated ONLY when PM_GLSTATS_DIR is set; non-GL child shells never write output files.
 * Build (ARM64, glibc 2.17+ runtime compatible):
 *   zig cc -target aarch64-linux-gnu.2.28 -shared -fPIC -O2 -s -Wall -Wextra -Werror \
 *     guest/pm-glstats.c -o pm-glstats.aarch64.so -ldl -lpthread
 */
#ifdef _TIME_BITS
#undef _TIME_BITS
#endif
#ifdef _FILE_OFFSET_BITS
#undef _FILE_OFFSET_BITS
#endif
#define _GNU_SOURCE
#include <dirent.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <pthread.h>
#include <stdarg.h>
#include <stddef.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <time.h>
#include <unistd.h>
#include "pm-glstats-trace.h"

typedef unsigned int GLenum;
typedef unsigned int GLuint;
typedef int GLint;
typedef int GLsizei;
typedef ptrdiff_t GLsizeiptr;
typedef char GLchar;
typedef void *EGLDisplay;
#include "pm-glstats-shaders.h"
typedef void *EGLSurface;
typedef unsigned int EGLBoolean;
typedef unsigned int EGLenum;
typedef int32_t EGLint;
typedef void (*egl_proc_t)(void);

/* Minimal Vulkan ABI types (zero vulkan/vulkan.h build dependency, Khronos 32/64-bit exact) */
typedef int32_t  pm_VkResult;
typedef void    *pm_VkInstance;
typedef void    *pm_VkPhysicalDevice;
typedef void    *pm_VkDevice;
typedef void    *pm_VkQueue;
typedef void    *pm_VkCommandBuffer;
typedef uint64_t pm_VkDeviceMemory;
typedef uint64_t pm_VkImage;
typedef void   (*pm_PFN_vkVoidFunction)(void);

typedef struct {
    uint32_t    sType;
    const void *pNext;
    uint64_t    allocationSize;
    uint32_t    memoryTypeIndex;
} pm_VkMemoryAllocateInfo;

/* VkPhysicalDeviceFeatures: 55 VkBool32 fields; index 22 == textureCompressionBC */
typedef struct {
    uint32_t fields[55];
} pm_VkPhysicalDeviceFeatures;

typedef struct {
    uint32_t sType;
    void    *pNext;
    pm_VkPhysicalDeviceFeatures features;
} pm_VkPhysicalDeviceFeatures2;

/* Prefix of VkPhysicalDeviceLimits (uint64_t ensures exact 8-byte alignment across x86_64/aarch64/armhf) */
typedef struct {
    uint32_t maxImageDimension1D;
    uint32_t maxImageDimension2D;
    uint32_t maxImageDimension3D;
    uint32_t maxImageDimensionCube;
    uint32_t maxImageArrayLayers;
    uint32_t _pad_u32[6];
    uint64_t bufferImageGranularity;
} pm_VkPhysicalDeviceLimitsPrefix;

typedef struct {
    uint32_t apiVersion;
    uint32_t driverVersion;
    uint32_t vendorID;
    uint32_t deviceID;
    uint32_t deviceType;
    char     deviceName[256];
    uint8_t  pipelineCacheUUID[16];
    pm_VkPhysicalDeviceLimitsPrefix limits;
} pm_VkPhysicalDevicePropertiesPrefix;

typedef struct {
    uint32_t sType;
    void    *pNext;
    pm_VkPhysicalDevicePropertiesPrefix properties;
} pm_VkPhysicalDeviceProperties2Prefix;

typedef struct {
    uint32_t linearTilingFeatures;
    uint32_t optimalTilingFeatures;
    uint32_t bufferFeatures;
} pm_VkFormatProperties;

typedef struct {
    uint32_t sType;
    void    *pNext;
    pm_VkFormatProperties formatProperties;
} pm_VkFormatProperties2;

typedef struct {
    uint32_t    sType;
    const void *pNext;
    uint32_t    flags;
    uint32_t    imageType;
    uint32_t    format;
    uint32_t    extent_w;
    uint32_t    extent_h;
    uint32_t    extent_d;
} pm_VkImageCreateInfoPrefix;

typedef struct {
    uint32_t    sType;
    const void *pNext;
    uint32_t    format;
    uint32_t    type;
    uint32_t    tiling;
    uint32_t    usage;
    uint32_t    flags;
} pm_VkPhysicalDeviceImageFormatInfo2;

#define PM_VK_FEAT_IDX_DUAL_SRC_BLEND   7u
#define PM_VK_FEAT_IDX_TEX_COMP_BC      22u
#define PM_VK_FMT_BC1_FIRST             131u
#define PM_VK_FMT_BC7_LAST              146u
#define PM_VK_ERROR_FORMAT_NOT_SUPPORTED (-11)

/* EGL constants */
#define EGL_FALSE                       0u
#define EGL_TRUE                        1u
#define EGL_HEIGHT                      0x3056
#define EGL_WIDTH                       0x3057
#define EGL_OPENGL_ES_API               0x30A0
#define EGL_OPENGL_API                  0x30A2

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

#define GL_VERSION                      0x1F02
#define GL_EXTENSIONS                   0x1F03
#define GL_NUM_EXTENSIONS               0x821D
#define GL_MAX_TEXTURE_SIZE             0x0D33
#define GL_MAX_RENDERBUFFER_SIZE        0x84E8
#define GL_MAX_CUBE_MAP_TEXTURE_SIZE    0x851C
#define GL_NUM_COMPRESSED_TEXTURE_FORMATS 0x86A2
#define GL_COMPRESSED_TEXTURE_FORMATS   0x86A3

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
#define OBJ_MAP_CAP        32768u
#define OBJ_MAP_MASK       (OBJ_MAP_CAP - 1u)
#define RECENT_WIN         64u
#define VK_FT_WIN          256u
#define LATE_SHADER_FRAME  120u
#define ENOENT_CAP         64u
#define ENOENT_PATH_MAX    224u

enum { KIND_TEX = 1u, KIND_BUF = 2u, KIND_RB = 3u, KIND_VK_MEM = 4u };

typedef struct {
    uint64_t key;
    uint64_t bytes;
    uint64_t base_bytes;
    uint8_t  used;
    uint8_t  kind;
    uint8_t  has_mips;
    uint8_t  mapped;
} obj_entry_t;

typedef struct {
    char     req[ENOENT_PATH_MAX];
    char     actual[ENOENT_PATH_MAX];
    uint32_t count;
    uint8_t  case_mismatch;
} enoent_entry_t;

static obj_entry_t g_obj_map[OBJ_MAP_CAP];
static pthread_mutex_t g_obj_lock = PTHREAD_MUTEX_INITIALIZER;
static uint64_t g_tex_bytes = 0;
static uint64_t g_buf_bytes = 0;
static uint64_t g_rb_bytes  = 0;
static uint64_t g_vk_bytes  = 0;
static uint64_t g_vk_mapped_bytes = 0;
static uint64_t g_vk_vram_peak = 0;
static uint64_t g_vram_peak = 0;
static uint32_t g_vk_bc_masked = 0;

/* Hot per-frame & Mali compatibility counters (lock-free atomics) */
static uint64_t g_frame_draws  = 0;
static uint64_t g_frame_fbos   = 0;
static uint64_t g_frame_stalls = 0;
static uint64_t g_frames_atomic = 0;

static uint64_t g_readpixels_total = 0;
static uint64_t g_glfinish_total   = 0;
static uint64_t g_shaders_compiled_total = 0;
static uint64_t g_programs_linked_total  = 0;
static uint64_t g_late_shader_compiles   = 0;
static uint64_t g_late_program_links     = 0;
static uint64_t g_vk_pipelines_total     = 0;
static uint64_t g_vk_late_pipelines      = 0;
static uint64_t g_exfat_symlinks         = 0;
static uint64_t g_exfat_bad_names        = 0;
static char     g_exfat_sample[ENOENT_PATH_MAX] = "";

static uint32_t g_max_tex_dim      = 0;
static uint64_t g_desktop_tex_s3tc = 0;
static uint64_t g_desktop_tex_bptc = 0;
static uint64_t g_desktop_tex_rgtc = 0;
static uint64_t g_desktop_gl_api_calls = 0;
static uint64_t g_desktop_gl_rejected  = 0;
static int      g_desktop_gl_context   = 0;
static int      g_gl_version_probed    = 0;
static char     g_gl_version_str[64]   = "";

/* Aggregated stats updated once per frame inside eglSwapBuffers / vkQueuePresentKHR */
static pthread_mutex_t g_stat_lock = PTHREAD_MUTEX_INITIALIZER;
static uint64_t g_frames = 0;
static uint64_t g_vk_frames = 0;
static uint64_t g_draws_total = 0;
static uint64_t g_draws_max = 0;
static uint64_t g_fbos_total = 0;
static uint64_t g_fbos_max = 0;
static uint64_t g_stalls_total = 0;
static uint64_t g_stalls_max = 0;
static uint32_t g_recent_draws[RECENT_WIN];
static uint32_t g_recent_fbos[RECENT_WIN];
static uint32_t g_recent_stalls[RECENT_WIN];
static uint32_t g_recent_count = 0;
static uint32_t g_recent_idx = 0;
static double   g_vk_ft_ms[VK_FT_WIN];
static uint32_t g_vk_ft_count = 0;
static uint32_t g_vk_ft_idx = 0;
static int64_t  g_vk_last_present_ns = 0;
static int64_t  g_last_flush_ns = 0;

/* Latest FBO 0 viewport vs EGL surface geometry (updated on swap) */
static int32_t  g_surf_w = 0;
static int32_t  g_surf_h = 0;
static int32_t  g_fbo0_vp_x = 0;
static int32_t  g_fbo0_vp_y = 0;
static int32_t  g_fbo0_vp_w = 0;
static int32_t  g_fbo0_vp_h = 0;
static int      g_fbo0_vp_valid = 0;

/* ENOENT case-mismatch & missing-asset poll-spam table (only touched on ENOENT inside ports dir) */
static pthread_mutex_t g_enoent_lock = PTHREAD_MUTEX_INITIALIZER;
static enoent_entry_t g_enoent_tbl[ENOENT_CAP];
static uint32_t g_enoent_entries = 0;
static uint64_t g_enoent_ports_total = 0;

/* Thread-local GL bindings, viewport & recursion guards */
static _Thread_local GLuint tl_tex_2d = 0;
static _Thread_local GLuint tl_tex_3d = 0;
static _Thread_local GLuint tl_tex_2d_arr = 0;
static _Thread_local GLuint tl_tex_cube = 0;
static _Thread_local GLuint tl_rb = 0;
static _Thread_local GLuint tl_draw_fbo = 0;
static _Thread_local GLuint tl_program = 0;
static _Thread_local GLuint tl_buf[12] = {0};
static _Thread_local EGLenum tl_bound_egl_api = EGL_OPENGL_ES_API;
static _Thread_local GLint   tl_vp_x = 0, tl_vp_y = 0;
static _Thread_local GLsizei tl_vp_w = 0, tl_vp_h = 0;
static _Thread_local int     tl_vp_set = 0;
static _Thread_local GLint   tl_fbo0_best_x = 0, tl_fbo0_best_y = 0;
static _Thread_local GLsizei tl_fbo0_best_w = 0, tl_fbo0_best_h = 0;
static _Thread_local uint64_t tl_fbo0_best_area = 0;
static _Thread_local int     tl_fbo0_drawn = 0;
static _Thread_local int     tl_in_swap = 0;
static _Thread_local int     tl_in_fs_hook = 0;
static _Thread_local int     tl_in_vk_gpa = 0;
static _Thread_local int     tl_in_dlopen = 0;

static const char *g_out_dir = NULL;
static const char *g_ports_dir = NULL;
static size_t g_ports_dir_len = 0;
static int g_mali_strict = 0;
static int g_allow_desktop_gl = 0;
static GLint g_mali_max_tex_dim = 8192;
static int g_env_checked = 0;
static char g_comm[48] = "unknown";
static int g_comm_loaded = 0;

/* PM_MALI_STRICT=1 filtered extension string, indexed table & compressed format caches */
static pthread_mutex_t g_ext_lock = PTHREAD_MUTEX_INITIALIZER;
static const unsigned char *g_ext_raw_ptr = NULL;
static char g_ext_filtered_buf[65536];
static const unsigned char *g_exti_ptrs[1024];
static uint32_t g_exti_count = 0;
static GLint g_exti_raw_num = -1;
static uint32_t g_ext_masked_count = 0;
static GLint g_comp_fmts[256];
static uint32_t g_comp_fmts_count = 0;
static GLint g_comp_fmts_raw_num = -1;
static uint32_t g_comp_fmts_masked = 0;

/* Real function pointer cache */
static void *(*real_dlsym_fn)(void *, const char *) = NULL;
static void *(*real_dlopen)(const char *, int) = NULL;
static int (*real_open)(const char *, int, ...) = NULL;
static int (*real_openat)(int, const char *, int, ...) = NULL;
static FILE *(*real_fopen)(const char *, const char *) = NULL;
static int (*real_symlink)(const char *, const char *) = NULL;
static int (*real_symlinkat)(const char *, int, const char *) = NULL;
#if !defined(_FILE_OFFSET_BITS) || _FILE_OFFSET_BITS != 64
static int (*real_open64)(const char *, int, ...) = NULL;
static int (*real_openat64)(int, const char *, int, ...) = NULL;
static FILE *(*real_fopen64)(const char *, const char *) = NULL;
#endif

static egl_proc_t (*real_eglGetProcAddress)(const char *) = NULL;
static EGLBoolean (*real_eglBindAPI)(EGLenum) = NULL;
static EGLBoolean (*real_eglQuerySurface)(EGLDisplay, EGLSurface, EGLint, EGLint *) = NULL;
static EGLBoolean (*real_eglSwapBuffers)(EGLDisplay, EGLSurface) = NULL;
static EGLBoolean (*real_eglSwapBuffersWithDamageKHR)(EGLDisplay, EGLSurface, const EGLint *, EGLint) = NULL;
static EGLBoolean (*real_eglSwapBuffersWithDamageEXT)(EGLDisplay, EGLSurface, const EGLint *, EGLint) = NULL;

static void (*real_glViewport)(GLint, GLint, GLsizei, GLsizei) = NULL;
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
static void (*real_glClear)(GLenum) = NULL;
static void (*real_glUseProgram)(GLuint) = NULL;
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
static void (*real_glReadPixels)(GLint, GLint, GLsizei, GLsizei, GLenum, GLenum, void *) = NULL;
static void (*real_glFinish)(void) = NULL;
static void (*real_glCompileShader)(GLuint) = NULL;
static void (*real_glLinkProgram)(GLuint) = NULL;
static const unsigned char *(*real_glGetString)(GLenum) = NULL;
static const unsigned char *(*real_glGetStringi)(GLenum, GLuint) = NULL;
static void (*real_glGetIntegerv)(GLenum, GLint *) = NULL;

/* Vulkan real function pointers (guarded to Khronos libvulkan.so loader only) */
static pm_PFN_vkVoidFunction (*real_vkGetInstanceProcAddr)(pm_VkInstance, const char *) = NULL;
static pm_PFN_vkVoidFunction (*real_vkGetDeviceProcAddr)(pm_VkDevice, const char *) = NULL;
static void (*real_vkGetPhysicalDeviceFeatures)(pm_VkPhysicalDevice, pm_VkPhysicalDeviceFeatures *) = NULL;
static void (*real_vkGetPhysicalDeviceFeatures2)(pm_VkPhysicalDevice, pm_VkPhysicalDeviceFeatures2 *) = NULL;
static void (*real_vkGetPhysicalDeviceFeatures2KHR)(pm_VkPhysicalDevice, pm_VkPhysicalDeviceFeatures2 *) = NULL;
static void (*real_vkGetPhysicalDeviceProperties)(pm_VkPhysicalDevice, pm_VkPhysicalDevicePropertiesPrefix *) = NULL;
static void (*real_vkGetPhysicalDeviceProperties2)(pm_VkPhysicalDevice, pm_VkPhysicalDeviceProperties2Prefix *) = NULL;
static void (*real_vkGetPhysicalDeviceProperties2KHR)(pm_VkPhysicalDevice, pm_VkPhysicalDeviceProperties2Prefix *) = NULL;
static void (*real_vkGetPhysicalDeviceFormatProperties)(pm_VkPhysicalDevice, uint32_t, pm_VkFormatProperties *) = NULL;
static void (*real_vkGetPhysicalDeviceFormatProperties2)(pm_VkPhysicalDevice, uint32_t, pm_VkFormatProperties2 *) = NULL;
static void (*real_vkGetPhysicalDeviceFormatProperties2KHR)(pm_VkPhysicalDevice, uint32_t, pm_VkFormatProperties2 *) = NULL;
static pm_VkResult (*real_vkGetPhysicalDeviceImageFormatProperties)(pm_VkPhysicalDevice, uint32_t, uint32_t, uint32_t, uint32_t, uint32_t, void *) = NULL;
static pm_VkResult (*real_vkGetPhysicalDeviceImageFormatProperties2)(pm_VkPhysicalDevice, const pm_VkPhysicalDeviceImageFormatInfo2 *, void *) = NULL;
static pm_VkResult (*real_vkGetPhysicalDeviceImageFormatProperties2KHR)(pm_VkPhysicalDevice, const pm_VkPhysicalDeviceImageFormatInfo2 *, void *) = NULL;
static pm_VkResult (*real_vkCreateGraphicsPipelines)(pm_VkDevice, uint64_t, uint32_t, const void *, const void *, uint64_t *) = NULL;
static pm_VkResult (*real_vkCreateComputePipelines)(pm_VkDevice, uint64_t, uint32_t, const void *, const void *, uint64_t *) = NULL;
static pm_VkResult (*real_vkCreateImage)(pm_VkDevice, const pm_VkImageCreateInfoPrefix *, const void *, pm_VkImage *) = NULL;
static pm_VkResult (*real_vkAllocateMemory)(pm_VkDevice, const pm_VkMemoryAllocateInfo *, const void *, pm_VkDeviceMemory *) = NULL;
static void (*real_vkFreeMemory)(pm_VkDevice, pm_VkDeviceMemory, const void *) = NULL;
static pm_VkResult (*real_vkMapMemory)(pm_VkDevice, pm_VkDeviceMemory, uint64_t, uint64_t, uint32_t, void **) = NULL;
static void (*real_vkUnmapMemory)(pm_VkDevice, pm_VkDeviceMemory) = NULL;
static pm_VkResult (*real_vkQueuePresentKHR)(pm_VkQueue, const void *) = NULL;
static void (*real_vkCmdBeginRenderPass)(pm_VkCommandBuffer, const void *, uint32_t) = NULL;
static void (*real_vkCmdBeginRenderPass2)(pm_VkCommandBuffer, const void *, const void *) = NULL;
static void (*real_vkCmdBeginRenderPass2KHR)(pm_VkCommandBuffer, const void *, const void *) = NULL;
static void (*real_vkCmdBeginRendering)(pm_VkCommandBuffer, const void *) = NULL;
static void (*real_vkCmdBeginRenderingKHR)(pm_VkCommandBuffer, const void *) = NULL;
static void (*real_vkCmdDraw)(pm_VkCommandBuffer, uint32_t, uint32_t, uint32_t, uint32_t) = NULL;
static void (*real_vkCmdDrawIndexed)(pm_VkCommandBuffer, uint32_t, uint32_t, uint32_t, int32_t, uint32_t) = NULL;
static void (*real_vkCmdDrawIndirect)(pm_VkCommandBuffer, uint64_t, uint64_t, uint32_t, uint32_t) = NULL;
static void (*real_vkCmdDrawIndexedIndirect)(pm_VkCommandBuffer, uint64_t, uint64_t, uint32_t, uint32_t) = NULL;

static void *get_real_dlsym(void) {
    void *(*fn)(void *, const char *) = __atomic_load_n(&real_dlsym_fn, __ATOMIC_ACQUIRE);
    if (fn) return (void *)fn;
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

static void load_comm_once(void) {
    if (g_comm_loaded) return;
    g_comm_loaded = 1;
    tl_in_fs_hook = 1;
    FILE *fp = fopen("/proc/self/comm", "r");
    tl_in_fs_hook = 0;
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

static void ensure_env_loaded(void) {
    if (!__atomic_load_n(&g_env_checked, __ATOMIC_ACQUIRE)) {
        const char *d = getenv("PM_GLSTATS_DIR");
        if (d && d[0] != '\0') g_out_dir = d;
        const char *pd = getenv("PM_GLSTATS_PORTS_DIR");
        if (pd && pd[0] == '/') {
            g_ports_dir = pd;
            g_ports_dir_len = strlen(pd);
            while (g_ports_dir_len > 1 && pd[g_ports_dir_len - 1] == '/') g_ports_dir_len--;
        }
        const char *ms = getenv("PM_MALI_STRICT");
        if (ms && strcmp(ms, "1") == 0) {
            g_mali_strict = 1;
            const char *md = getenv("PM_MALI_MAX_TEX_DIM");
            if (md && md[0] != '\0') {
                int v = atoi(md);
                if (v >= 1024 && v <= 16384) g_mali_max_tex_dim = (GLint)v;
            }
        }
        const char *adg = getenv("PM_ALLOW_DESKTOP_GL");
        if (adg && strcmp(adg, "1") == 0) g_allow_desktop_gl = 1;
        __atomic_store_n(&g_env_checked, 1, __ATOMIC_RELEASE);
    }
}

static int stats_enabled(void) {
    ensure_env_loaded();
    return g_out_dir != NULL;
}

static int hooks_active(void) {
    ensure_env_loaded();
    return g_out_dir != NULL || g_mali_strict;
}

static int is_blocked_mali_ext(const char *ext) {
    if (!ext || !ext[0]) return 0;
    return (strcasestr(ext, "s3tc") != NULL ||
            strcasestr(ext, "dxt") != NULL ||
            strcasestr(ext, "bptc") != NULL ||
            strcasestr(ext, "rgtc") != NULL ||
            strcasestr(ext, "latc") != NULL ||
            strcasestr(ext, "texture_compression_bc") != NULL);
}

static int is_blocked_mali_comp_fmt(GLint fmt) {
    uint32_t u = (uint32_t)fmt;
    /* S3TC / DXT1-5 & sRGB S3TC */
    if ((u >= 0x83F0u && u <= 0x83F3u) || (u >= 0x8C4Cu && u <= 0x8C4Fu)) return 1;
    /* RGTC (BC4/BC5) & LATC */
    if ((u >= 0x8DBBu && u <= 0x8DBEu) || (u >= 0x8C70u && u <= 0x8C73u)) return 1;
    /* BPTC (BC6H/BC7) */
    if (u >= 0x8E8Cu && u <= 0x8E8Fu) return 1;
    /* 3DFX FXT1 */
    if (u == 0x86B0u || u == 0x86B1u) return 1;
    return 0;
}

static int is_vulkan_loader_sym(void *real_p) {
    if (!real_p) return 0;
    Dl_info dli;
    if (!dladdr(real_p, &dli) || !dli.dli_fname) return 0;
    const char *slash = strrchr(dli.dli_fname, '/');
    const char *base = slash ? slash + 1 : dli.dli_fname;
    return (strcmp(base, "libvulkan.so") == 0 || strncmp(base, "libvulkan.so.", 13) == 0);
}

static void *internal_dlopen_noload(const char *lib) {
    if (!__atomic_load_n(&real_dlopen, __ATOMIC_ACQUIRE)) {
        void *_p = raw_dlsym(RTLD_NEXT, "dlopen");
        if (_p && _p != (void *)&dlopen) __atomic_store_n(&real_dlopen, _p, __ATOMIC_RELEASE);
    }
    if (!real_dlopen) return NULL;
    tl_in_dlopen = 1;
    void *h = real_dlopen(lib, RTLD_LAZY | RTLD_NOLOAD);
    tl_in_dlopen = 0;
    return h;
}

static void *resolve_vk_sym(const char *name, void *self_fn) {
    void *p = raw_dlsym(RTLD_NEXT, name);
    if (p && p != self_fn && is_vulkan_loader_sym(p)) return p;
    void *h = internal_dlopen_noload("libvulkan.so.1");
    if (!h) h = internal_dlopen_noload("libvulkan.so");
    if (h) {
        p = raw_dlsym(h, name);
        if (p && p != self_fn) return p;
    }
    return NULL;
}

#define RESOLVE_VK(fn) do { \
    if (!__atomic_load_n(&real_##fn, __ATOMIC_ACQUIRE)) { \
        void *_p = resolve_vk_sym(#fn, (void *)&fn); \
        if (_p) __atomic_store_n(&real_##fn, _p, __ATOMIC_RELEASE); \
    } \
} while (0)

static int64_t monotonic_ns(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (int64_t)ts.tv_sec * 1000000000LL + (int64_t)ts.tv_nsec;
}

static void *resolve_egl_sym(const char *name, void *self_fn) {
    void *p = raw_dlsym(RTLD_NEXT, name);
    if (p && p != self_fn) return p;
    void *h = internal_dlopen_noload("libEGL.so.1");
    if (!h) h = internal_dlopen_noload("libEGL.so");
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
    void *h = internal_dlopen_noload("libGLESv2.so.2");
    if (!h) h = internal_dlopen_noload("libGLESv2.so");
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

#define RESOLVE_LIBC(fn) do { \
    if (!__atomic_load_n(&real_##fn, __ATOMIC_ACQUIRE)) { \
        void *_p = raw_dlsym(RTLD_NEXT, #fn); \
        if (_p && _p != (void *)&fn) __atomic_store_n(&real_##fn, _p, __ATOMIC_RELEASE); \
    } \
} while (0)

/* ---- Mali texture compatibility & max dimension checks ---- */

static void update_max_tex_dim(GLsizei w, GLsizei h) {
    uint32_t m = (uint32_t)((w > h) ? w : h);
    if (m == 0) return;
    uint32_t cur = __atomic_load_n(&g_max_tex_dim, __ATOMIC_RELAXED);
    while (m > cur && !__atomic_compare_exchange_n(&g_max_tex_dim, &cur, m, 1, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
    }
}

static void record_tex_compat(GLenum internalfmt, GLsizei w, GLsizei h) {
    update_max_tex_dim(w, h);
    /* S3TC / DXT1-5 (0x83F0..0x83F3, sRGB 0x8C4C..0x8C4F) */
    if ((internalfmt >= 0x83F0 && internalfmt <= 0x83F3) ||
        (internalfmt >= 0x8C4C && internalfmt <= 0x8C4F)) {
        __atomic_fetch_add(&g_desktop_tex_s3tc, 1, __ATOMIC_RELAXED);
        if (__atomic_fetch_add(&g_fr_cat_tex, 1, __ATOMIC_RELAXED) < 16u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "DESKTOP_TEX", __builtin_extract_return_addr(__builtin_return_address(0)),
                         "S3TC fmt=0x%x %dx%d", (unsigned)internalfmt, (int)w, (int)h);
        }
    }
    /* BPTC / BC6H / BC7 (0x8E8C..0x8E8F) */
    else if (internalfmt >= 0x8E8C && internalfmt <= 0x8E8F) {
        __atomic_fetch_add(&g_desktop_tex_bptc, 1, __ATOMIC_RELAXED);
        if (__atomic_fetch_add(&g_fr_cat_tex, 1, __ATOMIC_RELAXED) < 16u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "DESKTOP_TEX", __builtin_extract_return_addr(__builtin_return_address(0)),
                         "BPTC fmt=0x%x %dx%d", (unsigned)internalfmt, (int)w, (int)h);
        }
    }
    /* RGTC / BC4 / BC5 (0x8DBB..0x8DBE) */
    else if (internalfmt >= 0x8DBB && internalfmt <= 0x8DBE) {
        __atomic_fetch_add(&g_desktop_tex_rgtc, 1, __ATOMIC_RELAXED);
        if (__atomic_fetch_add(&g_fr_cat_tex, 1, __ATOMIC_RELAXED) < 16u) {
            pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                         "DESKTOP_TEX", __builtin_extract_return_addr(__builtin_return_address(0)),
                         "RGTC fmt=0x%x %dx%d", (unsigned)internalfmt, (int)w, (int)h);
        }
    }
}

/* ---- Hash map for GL/Vulkan object byte accounting (linear probing + backward-shift delete) ---- */

static uint32_t obj_hash_key(uint32_t kind, uint64_t k) {
    k ^= (uint64_t)kind * 0x9e3779b97f4a7c15ULL;
    k ^= k >> 33;
    k *= 0xff51afd7ed558ccdULL;
    k ^= k >> 33;
    return (uint32_t)(k & OBJ_MAP_MASK);
}

static uint64_t *kind_total_ptr(uint32_t kind) {
    if (kind == KIND_TEX) return &g_tex_bytes;
    if (kind == KIND_BUF) return &g_buf_bytes;
    if (kind == KIND_VK_MEM) return &g_vk_bytes;
    return &g_rb_bytes;
}

static void update_peak_locked(void) {
    uint64_t vk_dev = (g_vk_bytes >= g_vk_mapped_bytes) ? (g_vk_bytes - g_vk_mapped_bytes) : 0u;
    if (vk_dev > g_vk_vram_peak) g_vk_vram_peak = vk_dev;
    uint64_t tot = g_tex_bytes + g_buf_bytes + g_rb_bytes + vk_dev;
    if (tot > g_vram_peak) g_vram_peak = tot;
}

static void obj_set_bytes(uint32_t kind, uint64_t id, uint64_t bytes, int is_mip_add) {
    if (id == 0) return;
    pthread_mutex_lock(&g_obj_lock);
    uint32_t idx = obj_hash_key(kind, id);
    uint64_t *tot = kind_total_ptr(kind);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) {
            g_obj_map[s].key = id;
            g_obj_map[s].bytes = bytes;
            g_obj_map[s].base_bytes = is_mip_add ? 0 : bytes;
            g_obj_map[s].used = 1;
            g_obj_map[s].kind = (uint8_t)kind;
            g_obj_map[s].has_mips = (uint8_t)(is_mip_add ? 1 : 0);
            g_obj_map[s].mapped = 0;
            *tot += bytes;
            update_peak_locked();
            pthread_mutex_unlock(&g_obj_lock);
            return;
        }
        if (g_obj_map[s].kind == (uint8_t)kind && g_obj_map[s].key == id) {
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
            if (kind == KIND_VK_MEM && g_obj_map[s].mapped) {
                if (g_vk_mapped_bytes >= old) g_vk_mapped_bytes -= old; else g_vk_mapped_bytes = 0;
                g_vk_mapped_bytes += next;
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

static void obj_set_vk_mapped(uint64_t id, int mapped) {
    if (id == 0) return;
    pthread_mutex_lock(&g_obj_lock);
    uint32_t idx = obj_hash_key(KIND_VK_MEM, id);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) break;
        if (g_obj_map[s].kind == (uint8_t)KIND_VK_MEM && g_obj_map[s].key == id) {
            if (mapped && !g_obj_map[s].mapped) {
                g_obj_map[s].mapped = 1;
                g_vk_mapped_bytes += g_obj_map[s].bytes;
            } else if (!mapped && g_obj_map[s].mapped) {
                g_obj_map[s].mapped = 0;
                if (g_vk_mapped_bytes >= g_obj_map[s].bytes) g_vk_mapped_bytes -= g_obj_map[s].bytes;
                else g_vk_mapped_bytes = 0;
                update_peak_locked();
            }
            break;
        }
    }
    pthread_mutex_unlock(&g_obj_lock);
}

static void obj_mark_mipmap(GLuint id) {
    if (id == 0) return;
    pthread_mutex_lock(&g_obj_lock);
    uint32_t idx = obj_hash_key(KIND_TEX, (uint64_t)id);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) break;
        if (g_obj_map[s].kind == (uint8_t)KIND_TEX && g_obj_map[s].key == (uint64_t)id) {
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

static void obj_delete_one_locked(uint32_t kind, uint64_t id) {
    if (id == 0) return;
    uint32_t idx = obj_hash_key(kind, id);
    uint64_t *tot = kind_total_ptr(kind);
    for (uint32_t probe = 0; probe < OBJ_MAP_CAP; probe++) {
        uint32_t s = (idx + probe) & OBJ_MAP_MASK;
        if (!g_obj_map[s].used) return;
        if (g_obj_map[s].kind == (uint8_t)kind && g_obj_map[s].key == id) {
            if (kind == KIND_VK_MEM && g_obj_map[s].mapped) {
                if (g_vk_mapped_bytes >= g_obj_map[s].bytes) g_vk_mapped_bytes -= g_obj_map[s].bytes;
                else g_vk_mapped_bytes = 0;
            }
            if (*tot >= g_obj_map[s].bytes) *tot -= g_obj_map[s].bytes; else *tot = 0;
            uint32_t hole = s;
            for (uint32_t step = 1; step < OBJ_MAP_CAP; step++) {
                uint32_t cur = (s + step) & OBJ_MAP_MASK;
                if (!g_obj_map[cur].used) break;
                uint32_t home = obj_hash_key(g_obj_map[cur].kind, g_obj_map[cur].key);
                uint32_t dist_cur  = (cur - home) & OBJ_MAP_MASK;
                uint32_t dist_hole = (cur - hole) & OBJ_MAP_MASK;
                if (dist_cur >= dist_hole) {
                    g_obj_map[hole] = g_obj_map[cur];
                    hole = cur;
                }
            }
            g_obj_map[hole].used = 0;
            g_obj_map[hole].kind = 0;
            g_obj_map[hole].key = 0;
            g_obj_map[hole].bytes = 0;
            g_obj_map[hole].mapped = 0;
            return;
        }
    }
}

static void obj_delete_one(uint32_t kind, uint64_t id) {
    if (id == 0) return;
    pthread_mutex_lock(&g_obj_lock);
    obj_delete_one_locked(kind, id);
    pthread_mutex_unlock(&g_obj_lock);
}

static void obj_delete_many(uint32_t kind, GLsizei n, const GLuint *ids) {
    if (n <= 0 || !ids) return;
    pthread_mutex_lock(&g_obj_lock);
    for (GLsizei i = 0; i < n; i++) obj_delete_one_locked(kind, (uint64_t)ids[i]);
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
    /* S3TC / DXT / BCn / RGTC (4x4 blocks) */
    if ((internalfmt >= 0x83F0 && internalfmt <= 0x83F3) ||
        (internalfmt >= 0x8C4C && internalfmt <= 0x8C4F) ||
        (internalfmt >= 0x8E8C && internalfmt <= 0x8E8F) ||
        (internalfmt >= 0x8DBB && internalfmt <= 0x8DBE)) {
        uint64_t bpb = (internalfmt == 0x83F0 || internalfmt == 0x83F1 ||
                        internalfmt == 0x8C4C || internalfmt == 0x8C4D ||
                        internalfmt == 0x8DBB || internalfmt == 0x8DBC) ? 8u : 16u;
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
        default:
            bpp = 4u; break;
    }
    return uw * uh * ud * bpp;
}

static uint64_t estimate_teximage_bytes(GLint internalfmt, GLenum fmt, GLenum type, GLsizei w, GLsizei h, GLsizei d) {
    if (w <= 0 || h <= 0 || d <= 0) return 0;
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

/* ---- Case-mismatch ENOENT detector (zero overhead on hits; runs only on ENOENT in ports dir) ---- */

static void safe_copy(char *dst, size_t dst_sz, const char *src) {
    if (dst_sz == 0) return;
    size_t len = strlen(src);
    if (len >= dst_sz) len = dst_sz - 1u;
    memcpy(dst, src, len);
    dst[len] = '\0';
}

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

/* ---- JSON string sanitizer + atomic stats flush ---- */

static void write_json_str(FILE *fp, const char *s) {
    fputc('"', fp);
    for (; *s; s++) {
        unsigned char c = (unsigned char)*s;
        if (c == '"' || c == '\\') { fputc('\\', fp); fputc(c, fp); }
        else if (c >= 0x20 && c < 0x7f) { fputc(c, fp); }
    }
    fputc('"', fp);
}

static void check_gl_version_str(const char *ver) {
    if (!ver || !ver[0]) return;
    pthread_mutex_lock(&g_ext_lock);
    if (g_gl_version_str[0] == '\0') safe_copy(g_gl_version_str, sizeof(g_gl_version_str), ver);
    pthread_mutex_unlock(&g_ext_lock);
    if (strncmp(ver, "OpenGL ES", 9) != 0) {
        __atomic_store_n(&g_desktop_gl_context, 1, __ATOMIC_RELAXED);
    }
}

static void flush_stats_locked(void) {
    uint64_t d_gl_rej_chk = __atomic_load_n(&g_desktop_gl_rejected, __ATOMIC_RELAXED);
    int d_gl_ctx_chk = __atomic_load_n(&g_desktop_gl_context, __ATOMIC_RELAXED);
    uint64_t exfat_chk = __atomic_load_n(&g_exfat_symlinks, __ATOMIC_RELAXED) + __atomic_load_n(&g_exfat_bad_names, __ATOMIC_RELAXED);
    if (!g_out_dir || (g_frames == 0 && d_gl_rej_chk == 0 && !d_gl_ctx_chk && exfat_chk == 0)) return;
    load_comm_once();

    uint64_t tex_b, buf_b, rb_b, vk_tot_b, vk_map_b, vk_peak_b, peak_b;
    pthread_mutex_lock(&g_obj_lock);
    tex_b = g_tex_bytes;
    buf_b = g_buf_bytes;
    rb_b  = g_rb_bytes;
    vk_tot_b = g_vk_bytes;
    vk_map_b = g_vk_mapped_bytes;
    vk_peak_b = g_vk_vram_peak;
    peak_b = g_vram_peak;
    pthread_mutex_unlock(&g_obj_lock);
    uint64_t vk_dev_b = (vk_tot_b >= vk_map_b) ? (vk_tot_b - vk_map_b) : 0u;
    uint64_t cur_b = tex_b + buf_b + rb_b + vk_dev_b;
    if (cur_b > peak_b) peak_b = cur_b;
    if (vk_dev_b > vk_peak_b) vk_peak_b = vk_dev_b;

    uint64_t rec_d_sum = 0, rec_d_max = 0, rec_f_sum = 0, rec_f_max = 0, rec_s_sum = 0, rec_s_max = 0;
    for (uint32_t i = 0; i < g_recent_count; i++) {
        rec_d_sum += g_recent_draws[i];
        if (g_recent_draws[i] > rec_d_max) rec_d_max = g_recent_draws[i];
        rec_f_sum += g_recent_fbos[i];
        if (g_recent_fbos[i] > rec_f_max) rec_f_max = g_recent_fbos[i];
        rec_s_sum += g_recent_stalls[i];
        if (g_recent_stalls[i] > rec_s_max) rec_s_max = g_recent_stalls[i];
    }
    double denom = (g_frames > 0) ? (double)g_frames : 1.0;
    double d_avg = (double)g_draws_total / denom;
    double f_avg = (double)g_fbos_total / denom;
    double s_avg = (double)g_stalls_total / denom;
    double rd_avg = g_recent_count ? ((double)rec_d_sum / (double)g_recent_count) : d_avg;
    double rf_avg = g_recent_count ? ((double)rec_f_sum / (double)g_recent_count) : f_avg;
    double rs_avg = g_recent_count ? ((double)rec_s_sum / (double)g_recent_count) : s_avg;

    uint32_t max_dim   = __atomic_load_n(&g_max_tex_dim, __ATOMIC_RELAXED);
    uint64_t d_s3tc    = __atomic_load_n(&g_desktop_tex_s3tc, __ATOMIC_RELAXED);
    uint64_t d_bptc    = __atomic_load_n(&g_desktop_tex_bptc, __ATOMIC_RELAXED);
    uint64_t d_rgtc    = __atomic_load_n(&g_desktop_tex_rgtc, __ATOMIC_RELAXED);
    uint64_t d_gl_api  = __atomic_load_n(&g_desktop_gl_api_calls, __ATOMIC_RELAXED);
    uint64_t d_gl_rej  = __atomic_load_n(&g_desktop_gl_rejected, __ATOMIC_RELAXED);
    int      d_gl_ctx  = __atomic_load_n(&g_desktop_gl_context, __ATOMIC_RELAXED);
    uint64_t rp_tot    = __atomic_load_n(&g_readpixels_total, __ATOMIC_RELAXED);
    uint64_t gf_tot    = __atomic_load_n(&g_glfinish_total, __ATOMIC_RELAXED);
    uint64_t sh_tot    = __atomic_load_n(&g_shaders_compiled_total, __ATOMIC_RELAXED);
    uint64_t pr_tot    = __atomic_load_n(&g_programs_linked_total, __ATOMIC_RELAXED);
    uint64_t sh_err    = __atomic_load_n(&g_shader_compile_errors, __ATOMIC_RELAXED);
    uint64_t pr_err    = __atomic_load_n(&g_shader_link_errors, __ATOMIC_RELAXED);
    uint64_t sh_late   = __atomic_load_n(&g_late_shader_compiles, __ATOMIC_RELAXED);
    uint64_t pr_late   = __atomic_load_n(&g_late_program_links, __ATOMIC_RELAXED);
    uint64_t vk_pso    = __atomic_load_n(&g_vk_pipelines_total, __ATOMIC_RELAXED);
    uint64_t vk_pso_lt = __atomic_load_n(&g_vk_late_pipelines, __ATOMIC_RELAXED);
    uint64_t ex_sym    = __atomic_load_n(&g_exfat_symlinks, __ATOMIC_RELAXED);
    uint64_t ex_bad    = __atomic_load_n(&g_exfat_bad_names, __ATOMIC_RELAXED);

    char gl_ver_copy[64];
    pthread_mutex_lock(&g_ext_lock);
    safe_copy(gl_ver_copy, sizeof(gl_ver_copy), g_gl_version_str);
    uint32_t masked_exts = g_ext_masked_count;
    uint32_t masked_cfmt = g_comp_fmts_masked;
    pthread_mutex_unlock(&g_ext_lock);

    char tmp_path[512], dst_path[512];
    pid_t pid = getpid();
    snprintf(tmp_path, sizeof(tmp_path), "%s/stats.%d.tmp", g_out_dir, (int)pid);
    snprintf(dst_path, sizeof(dst_path), "%s/stats.%d.json", g_out_dir, (int)pid);

    tl_in_fs_hook = 1;
    FILE *fp = fopen(tmp_path, "w");
    tl_in_fs_hook = 0;
    if (!fp) return;
    fprintf(
        fp,
        "{\"pid\":%d,\"comm\":\"%s\",\"frames\":%llu,"
        "\"draw_calls_total\":%llu,\"draw_calls_avg\":%.1f,\"draw_calls_max\":%llu,"
        "\"recent_draw_calls_avg\":%.1f,\"recent_draw_calls_max\":%llu,"
        "\"fbo_switches_avg\":%.1f,\"fbo_switches_max\":%llu,"
        "\"recent_fbo_switches_avg\":%.1f,\"recent_fbo_switches_max\":%llu,"
        "\"pipeline_stalls_total\":%llu,\"pipeline_stalls_avg\":%.2f,\"pipeline_stalls_max\":%llu,"
        "\"recent_pipeline_stalls_avg\":%.2f,\"recent_pipeline_stalls_max\":%llu,"
        "\"readpixels_total\":%llu,\"glfinish_total\":%llu,"
        "\"max_tex_dim\":%u,\"desktop_tex_s3tc\":%llu,\"desktop_tex_bptc\":%llu,\"desktop_tex_rgtc\":%llu,"
        "\"desktop_gl_context\":%s,\"desktop_gl_api_calls\":%llu,\"desktop_gl_rejected\":%llu,"
        "\"shaders_compiled_total\":%llu,\"programs_linked_total\":%llu,"
        "\"shader_compile_errors\":%llu,\"shader_link_errors\":%llu,"
        "\"late_shader_compiles\":%llu,\"late_program_links\":%llu,"
        "\"vk_pipelines_total\":%llu,\"vk_late_pipelines\":%llu,"
        "\"exfat_symlinks\":%llu,\"exfat_bad_names\":%llu,"
        "\"mali_strict\":%s,\"mali_masked_exts\":%u,\"mali_masked_comp_fmts\":%u,\"mali_vk_bc_masked\":%u,"
        "\"surface_w\":%d,\"surface_h\":%d,\"fbo0_vp\":[%d,%d,%d,%d],"
        "\"uma_vram_mb\":%.1f,\"uma_vram_peak_mb\":%.1f,"
        "\"tex_mb\":%.1f,\"buf_mb\":%.1f,\"rb_mb\":%.1f,"
        "\"vk_active\":%s,\"vk_frames\":%llu,\"vk_vram_mb\":%.1f,\"vk_vram_peak_mb\":%.1f,"
        "\"vk_vram_mapped_mb\":%.1f,\"vk_vram_total_mb\":%.1f",
        (int)pid, g_comm, (unsigned long long)g_frames,
        (unsigned long long)g_draws_total, d_avg, (unsigned long long)g_draws_max,
        rd_avg, (unsigned long long)rec_d_max,
        f_avg, (unsigned long long)g_fbos_max,
        rf_avg, (unsigned long long)rec_f_max,
        (unsigned long long)g_stalls_total, s_avg, (unsigned long long)g_stalls_max,
        rs_avg, (unsigned long long)rec_s_max,
        (unsigned long long)rp_tot, (unsigned long long)gf_tot,
        max_dim, (unsigned long long)d_s3tc, (unsigned long long)d_bptc, (unsigned long long)d_rgtc,
        d_gl_ctx ? "true" : "false", (unsigned long long)d_gl_api, (unsigned long long)d_gl_rej,
        (unsigned long long)sh_tot, (unsigned long long)pr_tot,
        (unsigned long long)sh_err, (unsigned long long)pr_err,
        (unsigned long long)sh_late, (unsigned long long)pr_late,
        (unsigned long long)vk_pso, (unsigned long long)vk_pso_lt,
        (unsigned long long)ex_sym, (unsigned long long)ex_bad,
        g_mali_strict ? "true" : "false", masked_exts, masked_cfmt,
        __atomic_load_n(&g_vk_bc_masked, __ATOMIC_RELAXED),
        (int)g_surf_w, (int)g_surf_h,
        g_fbo0_vp_valid ? (int)g_fbo0_vp_x : 0,
        g_fbo0_vp_valid ? (int)g_fbo0_vp_y : 0,
        g_fbo0_vp_valid ? (int)g_fbo0_vp_w : 0,
        g_fbo0_vp_valid ? (int)g_fbo0_vp_h : 0,
        (double)cur_b / 1048576.0, (double)peak_b / 1048576.0,
        (double)tex_b / 1048576.0, (double)buf_b / 1048576.0, (double)rb_b / 1048576.0,
        (g_vk_frames > 0 || vk_peak_b > 0 || vk_tot_b > 0) ? "true" : "false", (unsigned long long)g_vk_frames,
        (double)vk_dev_b / 1048576.0, (double)vk_peak_b / 1048576.0,
        (double)vk_map_b / 1048576.0, (double)vk_tot_b / 1048576.0
    );

    if (gl_ver_copy[0] != '\0') {
        fputs(",\"gl_version\":", fp);
        write_json_str(fp, gl_ver_copy);
    }
    pthread_mutex_lock(&g_enoent_lock);
    if (g_exfat_sample[0] != '\0') {
        fputs(",\"exfat_sample\":", fp);
        write_json_str(fp, g_exfat_sample);
    }
    pthread_mutex_unlock(&g_enoent_lock);

    if (g_vk_ft_count > 0) {
        double sorted[VK_FT_WIN];
        double sum_ft = 0.0;
        for (uint32_t i = 0; i < g_vk_ft_count; i++) {
            double v = g_vk_ft_ms[i];
            sum_ft += v;
            uint32_t j = i;
            while (j > 0 && sorted[j - 1] > v) {
                sorted[j] = sorted[j - 1];
                j--;
            }
            sorted[j] = v;
        }
        double ft_avg = sum_ft / (double)g_vk_ft_count;
        uint32_t p99_idx = (uint32_t)((double)g_vk_ft_count * 0.99);
        if (p99_idx >= g_vk_ft_count) p99_idx = g_vk_ft_count - 1u;
        double ft_p99 = sorted[p99_idx];
        double ft_max = sorted[g_vk_ft_count - 1u];
        uint32_t last_idx = (g_vk_ft_idx + VK_FT_WIN - 1u) % VK_FT_WIN;
        double ft_last = g_vk_ft_ms[last_idx];
        double fps_avg = (ft_avg > 0.05) ? (1000.0 / ft_avg) : 0.0;
        double fps_min = (ft_max > 0.05) ? (1000.0 / ft_max) : 0.0;
        double fps_p1  = (ft_p99 > 0.05) ? (1000.0 / ft_p99) : 0.0;
        double fps_max = (sorted[0] > 0.05) ? (1000.0 / sorted[0]) : 0.0;
        double fps_last = (ft_last > 0.05) ? (1000.0 / ft_last) : 0.0;
        fprintf(
            fp,
            ",\"vk_fps_samples\":%u,\"vk_fps_avg\":%.1f,\"vk_fps_min\":%.1f,"
            "\"vk_fps_p1_low\":%.1f,\"vk_fps_max\":%.1f,\"vk_fps_last\":%.1f,"
            "\"vk_frametime_avg_ms\":%.2f,\"vk_frametime_p99_ms\":%.2f",
            g_vk_ft_count, fps_avg, fps_min, fps_p1, fps_max, fps_last, ft_avg, ft_p99
        );
    }

    pthread_mutex_lock(&g_enoent_lock);
    fprintf(fp, ",\"enoent_ports_total\":%llu,\"enoent_case_mismatches\":[", (unsigned long long)g_enoent_ports_total);
    int first = 1, emitted = 0;
    for (uint32_t i = 0; i < g_enoent_entries && emitted < 12; i++) {
        if (!g_enoent_tbl[i].case_mismatch) continue;
        if (!first) fputc(',', fp);
        first = 0;
        emitted++;
        fputs("{\"requested\":", fp);
        write_json_str(fp, g_enoent_tbl[i].req);
        fputs(",\"actual\":", fp);
        write_json_str(fp, g_enoent_tbl[i].actual);
        fprintf(fp, ",\"count\":%u}", g_enoent_tbl[i].count);
    }
    fputs("],\"enoent_spam\":[", fp);
    first = 1; emitted = 0;
    for (uint32_t i = 0; i < g_enoent_entries && emitted < 8; i++) {
        if (g_enoent_tbl[i].count < 20u) continue;
        if (!first) fputc(',', fp);
        first = 0;
        emitted++;
        fputs("{\"path\":", fp);
        write_json_str(fp, g_enoent_tbl[i].req);
        fprintf(fp, ",\"count\":%u}", g_enoent_tbl[i].count);
    }
    pthread_mutex_unlock(&g_enoent_lock);

    pm_fr_entry_t fr_snap[32];
    size_t fr_n = pm_fr_snapshot(fr_snap, 32);
    fputs("],\"flight_recorder\":[", fp);
    for (size_t i = 0; i < fr_n; i++) {
        if (i > 0) fputc(',', fp);
        fprintf(fp, "{\"frame\":%u,\"tid\":%d,\"kind\":", fr_snap[i].frame_no, fr_snap[i].tid);
        write_json_str(fp, fr_snap[i].kind);
        fputs(",\"caller\":", fp);
        write_json_str(fp, fr_snap[i].caller);
        fputs(",\"detail\":", fp);
        write_json_str(fp, fr_snap[i].detail);
        fputc('}', fp);
    }

    fputs("]}\n", fp);
    fclose(fp);
    rename(tmp_path, dst_path);
}

static void on_frame_swap_ex(int is_vk, int32_t surf_w, int32_t surf_h, int vp_valid, int32_t vpx, int32_t vpy, int32_t vpw, int32_t vph) {
    if (!stats_enabled()) return;
    uint64_t draws  = __atomic_exchange_n(&g_frame_draws, 0, __ATOMIC_RELAXED);
    uint64_t fbos   = __atomic_exchange_n(&g_frame_fbos, 0, __ATOMIC_RELAXED);
    uint64_t stalls = __atomic_exchange_n(&g_frame_stalls, 0, __ATOMIC_RELAXED);
    int64_t now = monotonic_ns();

    pthread_mutex_lock(&g_stat_lock);
    g_frames++;
    __atomic_store_n(&g_frames_atomic, g_frames, __ATOMIC_RELAXED);
    pm_pass_on_present((uint32_t)g_frames);
    if (is_vk) {
        g_vk_frames++;
        if (g_vk_last_present_ns > 0 && now > g_vk_last_present_ns) {
            double dt_ms = (double)(now - g_vk_last_present_ns) / 1000000.0;
            if (dt_ms >= 0.2 && dt_ms <= 5000.0) {
                g_vk_ft_ms[g_vk_ft_idx] = dt_ms;
                g_vk_ft_idx = (g_vk_ft_idx + 1u) % VK_FT_WIN;
                if (g_vk_ft_count < VK_FT_WIN) g_vk_ft_count++;
            }
        }
        g_vk_last_present_ns = now;
    } else if (surf_w > 0 && surf_h > 0) {
        g_surf_w = surf_w;
        g_surf_h = surf_h;
        if (vp_valid && vpw > 0 && vph > 0) {
            g_fbo0_vp_x = vpx;
            g_fbo0_vp_y = vpy;
            g_fbo0_vp_w = vpw;
            g_fbo0_vp_h = vph;
            g_fbo0_vp_valid = 1;
        }
    }

    g_draws_total += draws;
    if (draws > g_draws_max) g_draws_max = draws;
    g_fbos_total += fbos;
    if (fbos > g_fbos_max) g_fbos_max = fbos;
    g_stalls_total += stalls;
    if (stalls > g_stalls_max) g_stalls_max = stalls;

    g_recent_draws[g_recent_idx]  = (draws > UINT32_MAX)  ? UINT32_MAX : (uint32_t)draws;
    g_recent_fbos[g_recent_idx]   = (fbos > UINT32_MAX)   ? UINT32_MAX : (uint32_t)fbos;
    g_recent_stalls[g_recent_idx] = (stalls > UINT32_MAX) ? UINT32_MAX : (uint32_t)stalls;
    g_recent_idx = (g_recent_idx + 1u) % RECENT_WIN;
    if (g_recent_count < RECENT_WIN) g_recent_count++;

    if (g_frames == 1 || (now - g_last_flush_ns) >= 400000000LL) {
        g_last_flush_ns = now;
        flush_stats_locked();
    }
    pthread_mutex_unlock(&g_stat_lock);
}

__attribute__((constructor))
static void pm_glstats_init(void) {
    /* For box64/box86, ld-linux already preloaded us into the native ARM process; scrub our
     * own $PLATFORM token from LD_PRELOAD so box64's internal x86_64 loader stays warning-free. */
    load_comm_once();
    ensure_env_loaded();
    if (g_out_dir) {
        tl_in_dlopen = 1;
        pm_trace_init_once(g_out_dir, g_comm);
        tl_in_dlopen = 0;
    }
    if (strncmp(g_comm, "box64", 5) == 0 || strncmp(g_comm, "box86", 5) == 0) {
        const char *lp = getenv("LD_PRELOAD");
        if (lp && strstr(lp, "pm-glstats") != NULL) {
            char cleaned[1024];
            size_t out = 0;
            const char *p = lp;
            while (*p) {
                while (*p == ':' || *p == ' ' || *p == '\t') p++;
                if (!*p) break;
                const char *st = p;
                while (*p && *p != ':' && *p != ' ' && *p != '\t') p++;
                size_t len = (size_t)(p - st);
                char tok[256];
                if (len >= sizeof(tok)) len = sizeof(tok) - 1u;
                memcpy(tok, st, len);
                tok[len] = '\0';
                if (strstr(tok, "pm-glstats") != NULL) continue;
                if (out + len + 2u < sizeof(cleaned)) {
                    if (out > 0) cleaned[out++] = ':';
                    memcpy(cleaned + out, tok, len);
                    out += len;
                }
            }
            cleaned[out] = '\0';
            if (out > 0) setenv("LD_PRELOAD", cleaned, 1);
            else unsetenv("LD_PRELOAD");
        }
    }
}

__attribute__((destructor))
static void pm_glstats_fini(void) {
    uint64_t d_gl_rej = __atomic_load_n(&g_desktop_gl_rejected, __ATOMIC_RELAXED);
    int d_gl_ctx = __atomic_load_n(&g_desktop_gl_context, __ATOMIC_RELAXED);
    uint64_t exfat_cnt = __atomic_load_n(&g_exfat_symlinks, __ATOMIC_RELAXED) + __atomic_load_n(&g_exfat_bad_names, __ATOMIC_RELAXED);
    if (g_out_dir && (g_frames > 0 || d_gl_rej > 0 || d_gl_ctx || exfat_cnt > 0)) {
        pthread_mutex_lock(&g_stat_lock);
        flush_stats_locked();
        pthread_mutex_unlock(&g_stat_lock);
    }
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

/* ---- Lightweight Vulkan telemetry & Mali-Strict hooks (libvulkan.so loader only) ---- */

static inline void apply_vk_mali_strict_features(pm_VkPhysicalDeviceFeatures *f) {
    ensure_env_loaded();
    if (!g_mali_strict || !f) return;
    if (f->fields[PM_VK_FEAT_IDX_TEX_COMP_BC]) {
        f->fields[PM_VK_FEAT_IDX_TEX_COMP_BC] = 0u;
        __atomic_fetch_add(&g_vk_bc_masked, 1, __ATOMIC_RELAXED);
    }
    /* Mali Bifrost/Valhall lacks hardware dualSrcBlend (common DXVK/FNA pipeline trap) */
    if (f->fields[PM_VK_FEAT_IDX_DUAL_SRC_BLEND]) {
        f->fields[PM_VK_FEAT_IDX_DUAL_SRC_BLEND] = 0u;
    }
}

static inline void apply_vk_mali_strict_props(pm_VkPhysicalDevicePropertiesPrefix *p) {
    ensure_env_loaded();
    if (!g_mali_strict || !p) return;
    uint32_t lim = (g_mali_max_tex_dim > 0) ? (uint32_t)g_mali_max_tex_dim : 8192u;
    if (p->limits.maxImageDimension2D > lim) p->limits.maxImageDimension2D = lim;
    if (p->limits.maxImageDimensionCube > lim) p->limits.maxImageDimensionCube = lim;
}

static inline void apply_vk_mali_strict_fmt(uint32_t fmt, pm_VkFormatProperties *fp) {
    ensure_env_loaded();
    if (g_mali_strict && fp && fmt >= PM_VK_FMT_BC1_FIRST && fmt <= PM_VK_FMT_BC7_LAST) {
        if (fp->linearTilingFeatures || fp->optimalTilingFeatures || fp->bufferFeatures) {
            __atomic_fetch_add(&g_vk_bc_masked, 1, __ATOMIC_RELAXED);
        }
        fp->linearTilingFeatures = 0u;
        fp->optimalTilingFeatures = 0u;
        fp->bufferFeatures = 0u;
    }
}

void vkGetPhysicalDeviceFeatures(pm_VkPhysicalDevice pd, pm_VkPhysicalDeviceFeatures *pFeatures) {
    RESOLVE_VK(vkGetPhysicalDeviceFeatures);
    if (real_vkGetPhysicalDeviceFeatures) real_vkGetPhysicalDeviceFeatures(pd, pFeatures);
    apply_vk_mali_strict_features(pFeatures);
}

void vkGetPhysicalDeviceFeatures2(pm_VkPhysicalDevice pd, pm_VkPhysicalDeviceFeatures2 *pFeatures) {
    RESOLVE_VK(vkGetPhysicalDeviceFeatures2);
    if (real_vkGetPhysicalDeviceFeatures2) real_vkGetPhysicalDeviceFeatures2(pd, pFeatures);
    if (pFeatures) apply_vk_mali_strict_features(&pFeatures->features);
}

void vkGetPhysicalDeviceFeatures2KHR(pm_VkPhysicalDevice pd, pm_VkPhysicalDeviceFeatures2 *pFeatures) {
    RESOLVE_VK(vkGetPhysicalDeviceFeatures2KHR);
    if (real_vkGetPhysicalDeviceFeatures2KHR) real_vkGetPhysicalDeviceFeatures2KHR(pd, pFeatures);
    if (pFeatures) apply_vk_mali_strict_features(&pFeatures->features);
}

void vkGetPhysicalDeviceProperties(pm_VkPhysicalDevice pd, pm_VkPhysicalDevicePropertiesPrefix *pProps) {
    RESOLVE_VK(vkGetPhysicalDeviceProperties);
    if (real_vkGetPhysicalDeviceProperties) real_vkGetPhysicalDeviceProperties(pd, pProps);
    apply_vk_mali_strict_props(pProps);
}

void vkGetPhysicalDeviceProperties2(pm_VkPhysicalDevice pd, pm_VkPhysicalDeviceProperties2Prefix *pProps) {
    RESOLVE_VK(vkGetPhysicalDeviceProperties2);
    if (real_vkGetPhysicalDeviceProperties2) real_vkGetPhysicalDeviceProperties2(pd, pProps);
    if (pProps) apply_vk_mali_strict_props(&pProps->properties);
}

void vkGetPhysicalDeviceProperties2KHR(pm_VkPhysicalDevice pd, pm_VkPhysicalDeviceProperties2Prefix *pProps) {
    RESOLVE_VK(vkGetPhysicalDeviceProperties2KHR);
    if (real_vkGetPhysicalDeviceProperties2KHR) real_vkGetPhysicalDeviceProperties2KHR(pd, pProps);
    if (pProps) apply_vk_mali_strict_props(&pProps->properties);
}

void vkGetPhysicalDeviceFormatProperties(pm_VkPhysicalDevice pd, uint32_t format, pm_VkFormatProperties *pFmtProps) {
    RESOLVE_VK(vkGetPhysicalDeviceFormatProperties);
    if (real_vkGetPhysicalDeviceFormatProperties) real_vkGetPhysicalDeviceFormatProperties(pd, format, pFmtProps);
    apply_vk_mali_strict_fmt(format, pFmtProps);
}

void vkGetPhysicalDeviceFormatProperties2(pm_VkPhysicalDevice pd, uint32_t format, pm_VkFormatProperties2 *pFmtProps) {
    RESOLVE_VK(vkGetPhysicalDeviceFormatProperties2);
    if (real_vkGetPhysicalDeviceFormatProperties2) real_vkGetPhysicalDeviceFormatProperties2(pd, format, pFmtProps);
    if (pFmtProps) apply_vk_mali_strict_fmt(format, &pFmtProps->formatProperties);
}

void vkGetPhysicalDeviceFormatProperties2KHR(pm_VkPhysicalDevice pd, uint32_t format, pm_VkFormatProperties2 *pFmtProps) {
    RESOLVE_VK(vkGetPhysicalDeviceFormatProperties2KHR);
    if (real_vkGetPhysicalDeviceFormatProperties2KHR) real_vkGetPhysicalDeviceFormatProperties2KHR(pd, format, pFmtProps);
    if (pFmtProps) apply_vk_mali_strict_fmt(format, &pFmtProps->formatProperties);
}

pm_VkResult vkGetPhysicalDeviceImageFormatProperties(pm_VkPhysicalDevice pd, uint32_t format, uint32_t type, uint32_t tiling, uint32_t usage, uint32_t flags, void *pProps) {
    RESOLVE_VK(vkGetPhysicalDeviceImageFormatProperties);
    ensure_env_loaded();
    if (g_mali_strict && format >= PM_VK_FMT_BC1_FIRST && format <= PM_VK_FMT_BC7_LAST) {
        __atomic_fetch_add(&g_vk_bc_masked, 1, __ATOMIC_RELAXED);
        return PM_VK_ERROR_FORMAT_NOT_SUPPORTED;
    }
    return real_vkGetPhysicalDeviceImageFormatProperties ? real_vkGetPhysicalDeviceImageFormatProperties(pd, format, type, tiling, usage, flags, pProps) : -1;
}

pm_VkResult vkGetPhysicalDeviceImageFormatProperties2(pm_VkPhysicalDevice pd, const pm_VkPhysicalDeviceImageFormatInfo2 *pInfo, void *pProps) {
    RESOLVE_VK(vkGetPhysicalDeviceImageFormatProperties2);
    ensure_env_loaded();
    if (g_mali_strict && pInfo && pInfo->format >= PM_VK_FMT_BC1_FIRST && pInfo->format <= PM_VK_FMT_BC7_LAST) {
        __atomic_fetch_add(&g_vk_bc_masked, 1, __ATOMIC_RELAXED);
        return PM_VK_ERROR_FORMAT_NOT_SUPPORTED;
    }
    return real_vkGetPhysicalDeviceImageFormatProperties2 ? real_vkGetPhysicalDeviceImageFormatProperties2(pd, pInfo, pProps) : -1;
}

pm_VkResult vkGetPhysicalDeviceImageFormatProperties2KHR(pm_VkPhysicalDevice pd, const pm_VkPhysicalDeviceImageFormatInfo2 *pInfo, void *pProps) {
    RESOLVE_VK(vkGetPhysicalDeviceImageFormatProperties2KHR);
    ensure_env_loaded();
    if (g_mali_strict && pInfo && pInfo->format >= PM_VK_FMT_BC1_FIRST && pInfo->format <= PM_VK_FMT_BC7_LAST) {
        __atomic_fetch_add(&g_vk_bc_masked, 1, __ATOMIC_RELAXED);
        return PM_VK_ERROR_FORMAT_NOT_SUPPORTED;
    }
    return real_vkGetPhysicalDeviceImageFormatProperties2KHR ? real_vkGetPhysicalDeviceImageFormatProperties2KHR(pd, pInfo, pProps) : -1;
}

pm_VkResult vkCreateGraphicsPipelines(pm_VkDevice device, uint64_t cache, uint32_t count, const void *pCreateInfos, const void *pAllocator, uint64_t *pPipelines) {
    RESOLVE_VK(vkCreateGraphicsPipelines);
    if (stats_enabled() && count > 0) {
        __atomic_fetch_add(&g_vk_pipelines_total, count, __ATOMIC_RELAXED);
        if (__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED) >= LATE_SHADER_FRAME) {
            __atomic_fetch_add(&g_vk_late_pipelines, count, __ATOMIC_RELAXED);
        }
    }
    return real_vkCreateGraphicsPipelines ? real_vkCreateGraphicsPipelines(device, cache, count, pCreateInfos, pAllocator, pPipelines) : -1;
}

pm_VkResult vkCreateComputePipelines(pm_VkDevice device, uint64_t cache, uint32_t count, const void *pCreateInfos, const void *pAllocator, uint64_t *pPipelines) {
    RESOLVE_VK(vkCreateComputePipelines);
    if (stats_enabled() && count > 0) {
        __atomic_fetch_add(&g_vk_pipelines_total, count, __ATOMIC_RELAXED);
        if (__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED) >= LATE_SHADER_FRAME) {
            __atomic_fetch_add(&g_vk_late_pipelines, count, __ATOMIC_RELAXED);
        }
    }
    return real_vkCreateComputePipelines ? real_vkCreateComputePipelines(device, cache, count, pCreateInfos, pAllocator, pPipelines) : -1;
}

pm_VkResult vkCreateImage(pm_VkDevice device, const pm_VkImageCreateInfoPrefix *pCreateInfo, const void *pAllocator, pm_VkImage *pImage) {
    RESOLVE_VK(vkCreateImage);
    if (!real_vkCreateImage) return -1;
    if (stats_enabled() && pCreateInfo) {
        update_max_tex_dim((GLsizei)pCreateInfo->extent_w, (GLsizei)pCreateInfo->extent_h);
        uint32_t f = pCreateInfo->format;
        if (f >= 131u && f <= 138u) __atomic_fetch_add(&g_desktop_tex_s3tc, 1, __ATOMIC_RELAXED);
        else if (f >= 139u && f <= 142u) __atomic_fetch_add(&g_desktop_tex_rgtc, 1, __ATOMIC_RELAXED);
        else if (f >= 143u && f <= 146u) __atomic_fetch_add(&g_desktop_tex_bptc, 1, __ATOMIC_RELAXED);
    }
    return real_vkCreateImage(device, pCreateInfo, pAllocator, pImage);
}

pm_VkResult vkAllocateMemory(pm_VkDevice device, const pm_VkMemoryAllocateInfo *pAllocateInfo, const void *pAllocator, pm_VkDeviceMemory *pMemory) {
    RESOLVE_VK(vkAllocateMemory);
    if (!real_vkAllocateMemory) return -1;
    pm_VkResult res = real_vkAllocateMemory(device, pAllocateInfo, pAllocator, pMemory);
    if (res == 0 && stats_enabled() && pAllocateInfo && pMemory && *pMemory != 0) {
        obj_set_bytes(KIND_VK_MEM, *pMemory, pAllocateInfo->allocationSize, 0);
    }
    return res;
}

void vkFreeMemory(pm_VkDevice device, pm_VkDeviceMemory memory, const void *pAllocator) {
    RESOLVE_VK(vkFreeMemory);
    if (stats_enabled() && memory != 0) {
        obj_delete_one(KIND_VK_MEM, memory);
    }
    if (real_vkFreeMemory) real_vkFreeMemory(device, memory, pAllocator);
}

pm_VkResult vkMapMemory(pm_VkDevice device, pm_VkDeviceMemory memory, uint64_t offset, uint64_t size, uint32_t flags, void **ppData) {
    RESOLVE_VK(vkMapMemory);
    if (!real_vkMapMemory) return -1;
    pm_VkResult res = real_vkMapMemory(device, memory, offset, size, flags, ppData);
    if (res == 0 && stats_enabled() && memory != 0) {
        obj_set_vk_mapped(memory, 1);
    }
    return res;
}

void vkUnmapMemory(pm_VkDevice device, pm_VkDeviceMemory memory) {
    RESOLVE_VK(vkUnmapMemory);
    if (stats_enabled() && memory != 0) {
        obj_set_vk_mapped(memory, 0);
    }
    if (real_vkUnmapMemory) real_vkUnmapMemory(device, memory);
}

pm_VkResult vkQueuePresentKHR(pm_VkQueue queue, const void *pPresentInfo) {
    RESOLVE_VK(vkQueuePresentKHR);
    if (!real_vkQueuePresentKHR) return -1;
    pm_VkResult res = real_vkQueuePresentKHR(queue, pPresentInfo);
    if (!tl_in_swap) {
        tl_in_swap = 1;
        on_frame_swap_ex(1, 0, 0, 0, 0, 0, 0, 0);
        tl_in_swap = 0;
    }
    return res;
}

void vkCmdBeginRenderPass(pm_VkCommandBuffer cb, const void *pRPB, uint32_t contents) {
    RESOLVE_VK(vkCmdBeginRenderPass);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_begin("VK", (uint64_t)(uintptr_t)pRPB, 0, 0, 0,
                          __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdBeginRenderPass) real_vkCmdBeginRenderPass(cb, pRPB, contents);
}

void vkCmdBeginRenderPass2(pm_VkCommandBuffer cb, const void *pRPB, const void *pSBI) {
    RESOLVE_VK(vkCmdBeginRenderPass2);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_begin("VK", (uint64_t)(uintptr_t)pRPB, 0, 0, 0,
                          __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdBeginRenderPass2) real_vkCmdBeginRenderPass2(cb, pRPB, pSBI);
}

void vkCmdBeginRenderPass2KHR(pm_VkCommandBuffer cb, const void *pRPB, const void *pSBI) {
    RESOLVE_VK(vkCmdBeginRenderPass2KHR);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_begin("VK", (uint64_t)(uintptr_t)pRPB, 0, 0, 0,
                          __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdBeginRenderPass2KHR) real_vkCmdBeginRenderPass2KHR(cb, pRPB, pSBI);
}

void vkCmdBeginRendering(pm_VkCommandBuffer cb, const void *pRI) {
    RESOLVE_VK(vkCmdBeginRendering);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_begin("VK", (uint64_t)(uintptr_t)pRI, 0, 0, 0,
                          __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdBeginRendering) real_vkCmdBeginRendering(cb, pRI);
}

void vkCmdBeginRenderingKHR(pm_VkCommandBuffer cb, const void *pRI) {
    RESOLVE_VK(vkCmdBeginRenderingKHR);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_fbos, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_begin("VK", (uint64_t)(uintptr_t)pRI, 0, 0, 0,
                          __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdBeginRenderingKHR) real_vkCmdBeginRenderingKHR(cb, pRI);
}

void vkCmdDraw(pm_VkCommandBuffer cb, uint32_t vc, uint32_t ic, uint32_t fv, uint32_t fi) {
    RESOLVE_VK(vkCmdDraw);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_record_draw("VK", 0, 0, 0, 0, __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdDraw) real_vkCmdDraw(cb, vc, ic, fv, fi);
}

void vkCmdDrawIndexed(pm_VkCommandBuffer cb, uint32_t idx_cnt, uint32_t ic, uint32_t fi, int32_t vo, uint32_t finst) {
    RESOLVE_VK(vkCmdDrawIndexed);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_record_draw("VK", 0, 0, 0, 0, __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdDrawIndexed) real_vkCmdDrawIndexed(cb, idx_cnt, ic, fi, vo, finst);
}

void vkCmdDrawIndirect(pm_VkCommandBuffer cb, uint64_t buf, uint64_t off, uint32_t dc, uint32_t stride) {
    RESOLVE_VK(vkCmdDrawIndirect);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_record_draw("VK", 0, 0, 0, 0, __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdDrawIndirect) real_vkCmdDrawIndirect(cb, buf, off, dc, stride);
}

void vkCmdDrawIndexedIndirect(pm_VkCommandBuffer cb, uint64_t buf, uint64_t off, uint32_t dc, uint32_t stride) {
    RESOLVE_VK(vkCmdDrawIndexedIndirect);
    if (stats_enabled()) {
        __atomic_fetch_add(&g_frame_draws, 1, __ATOMIC_RELAXED);
        if (__builtin_expect(pm_pass_capture_active(), 0)) {
            pm_pass_record_draw("VK", 0, 0, 0, 0, __builtin_extract_return_addr(__builtin_return_address(0)));
        }
    }
    if (real_vkCmdDrawIndexedIndirect) real_vkCmdDrawIndexedIndirect(cb, buf, off, dc, stride);
}

pm_PFN_vkVoidFunction vkGetDeviceProcAddr(pm_VkDevice device, const char *pName);
pm_PFN_vkVoidFunction vkGetInstanceProcAddr(pm_VkInstance instance, const char *pName);

#define HOOK_VK_PROC(fn) do { \
    if (strcmp(pName, #fn) == 0) { \
        if (real_p != (void *)&fn) __atomic_store_n(&real_##fn, real_p, __ATOMIC_RELEASE); \
        return (pm_PFN_vkVoidFunction)&fn; \
    } \
} while (0)

static pm_PFN_vkVoidFunction intercept_vk_proc(const char *pName, void *real_p) {
    if (!pName || !real_p || !hooks_active()) return (pm_PFN_vkVoidFunction)real_p;
    HOOK_VK_PROC(vkGetDeviceProcAddr);
    HOOK_VK_PROC(vkGetPhysicalDeviceFeatures);
    HOOK_VK_PROC(vkGetPhysicalDeviceFeatures2);
    HOOK_VK_PROC(vkGetPhysicalDeviceFeatures2KHR);
    HOOK_VK_PROC(vkGetPhysicalDeviceProperties);
    HOOK_VK_PROC(vkGetPhysicalDeviceProperties2);
    HOOK_VK_PROC(vkGetPhysicalDeviceProperties2KHR);
    HOOK_VK_PROC(vkGetPhysicalDeviceFormatProperties);
    HOOK_VK_PROC(vkGetPhysicalDeviceFormatProperties2);
    HOOK_VK_PROC(vkGetPhysicalDeviceFormatProperties2KHR);
    HOOK_VK_PROC(vkGetPhysicalDeviceImageFormatProperties);
    HOOK_VK_PROC(vkGetPhysicalDeviceImageFormatProperties2);
    HOOK_VK_PROC(vkGetPhysicalDeviceImageFormatProperties2KHR);
    HOOK_VK_PROC(vkCreateGraphicsPipelines);
    HOOK_VK_PROC(vkCreateComputePipelines);
    HOOK_VK_PROC(vkCreateImage);
    HOOK_VK_PROC(vkAllocateMemory);
    HOOK_VK_PROC(vkFreeMemory);
    HOOK_VK_PROC(vkMapMemory);
    HOOK_VK_PROC(vkUnmapMemory);
    HOOK_VK_PROC(vkQueuePresentKHR);
    HOOK_VK_PROC(vkCmdBeginRenderPass);
    HOOK_VK_PROC(vkCmdBeginRenderPass2);
    HOOK_VK_PROC(vkCmdBeginRenderPass2KHR);
    HOOK_VK_PROC(vkCmdBeginRendering);
    HOOK_VK_PROC(vkCmdBeginRenderingKHR);
    HOOK_VK_PROC(vkCmdDraw);
    HOOK_VK_PROC(vkCmdDrawIndexed);
    HOOK_VK_PROC(vkCmdDrawIndirect);
    HOOK_VK_PROC(vkCmdDrawIndexedIndirect);
    return (pm_PFN_vkVoidFunction)real_p;
}

pm_PFN_vkVoidFunction vkGetDeviceProcAddr(pm_VkDevice device, const char *pName) {
    RESOLVE_VK(vkGetDeviceProcAddr);
    if (!real_vkGetDeviceProcAddr) return NULL;
    if (tl_in_vk_gpa) return real_vkGetDeviceProcAddr(device, pName);
    tl_in_vk_gpa = 1;
    pm_PFN_vkVoidFunction real_p = real_vkGetDeviceProcAddr(device, pName);
    tl_in_vk_gpa = 0;
    if (!real_p || !pName || strcmp(pName, "vkGetDeviceProcAddr") == 0) return real_p;
    return intercept_vk_proc(pName, (void *)real_p);
}

pm_PFN_vkVoidFunction vkGetInstanceProcAddr(pm_VkInstance instance, const char *pName) {
    RESOLVE_VK(vkGetInstanceProcAddr);
    if (!real_vkGetInstanceProcAddr) return NULL;
    if (tl_in_vk_gpa) return real_vkGetInstanceProcAddr(instance, pName);
    tl_in_vk_gpa = 1;
    pm_PFN_vkVoidFunction real_p = real_vkGetInstanceProcAddr(instance, pName);
    tl_in_vk_gpa = 0;
    if (!real_p || !pName || strcmp(pName, "vkGetInstanceProcAddr") == 0) return real_p;
    return intercept_vk_proc(pName, (void *)real_p);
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
    if (procname[0] == 'v' && procname[1] == 'k') {
        if (!hooks_active() || !is_vulkan_loader_sym(real_p)) return real_p;
        HOOK_PROC(vkGetInstanceProcAddr);
        HOOK_PROC(vkGetDeviceProcAddr);
        HOOK_PROC(vkGetPhysicalDeviceFeatures);
        HOOK_PROC(vkGetPhysicalDeviceFeatures2);
        HOOK_PROC(vkGetPhysicalDeviceFeatures2KHR);
        HOOK_PROC(vkGetPhysicalDeviceProperties);
        HOOK_PROC(vkGetPhysicalDeviceProperties2);
        HOOK_PROC(vkGetPhysicalDeviceProperties2KHR);
        HOOK_PROC(vkGetPhysicalDeviceFormatProperties);
        HOOK_PROC(vkGetPhysicalDeviceFormatProperties2);
        HOOK_PROC(vkGetPhysicalDeviceFormatProperties2KHR);
        HOOK_PROC(vkGetPhysicalDeviceImageFormatProperties);
        HOOK_PROC(vkGetPhysicalDeviceImageFormatProperties2);
        HOOK_PROC(vkGetPhysicalDeviceImageFormatProperties2KHR);
        HOOK_PROC(vkCreateGraphicsPipelines);
        HOOK_PROC(vkCreateComputePipelines);
        HOOK_PROC(vkCreateImage);
        HOOK_PROC(vkAllocateMemory);
        HOOK_PROC(vkFreeMemory);
        HOOK_PROC(vkMapMemory);
        HOOK_PROC(vkUnmapMemory);
        HOOK_PROC(vkQueuePresentKHR);
        HOOK_PROC(vkCmdBeginRenderPass);
        HOOK_PROC(vkCmdBeginRenderPass2);
        HOOK_PROC(vkCmdBeginRenderPass2KHR);
        HOOK_PROC(vkCmdBeginRendering);
        HOOK_PROC(vkCmdBeginRenderingKHR);
        HOOK_PROC(vkCmdDraw);
        HOOK_PROC(vkCmdDrawIndexed);
        HOOK_PROC(vkCmdDrawIndirect);
        HOOK_PROC(vkCmdDrawIndexedIndirect);
        return real_p;
    }
    if ((procname[0] != 'g' || procname[1] != 'l') &&
        (procname[0] != 'e' || procname[1] != 'g')) {
        return real_p;
    }
    HOOK_PROC(eglGetProcAddress);
    HOOK_PROC(eglBindAPI);
    HOOK_PROC(eglSwapBuffers);
    HOOK_PROC(eglSwapBuffersWithDamageKHR);
    HOOK_PROC(eglSwapBuffersWithDamageEXT);
    HOOK_PROC(glViewport);
    HOOK_PROC(glDrawArrays);
    HOOK_PROC(glDrawElements);
    HOOK_PROC(glDrawRangeElements);
    HOOK_PROC(glDrawArraysInstanced);
    HOOK_PROC(glDrawElementsInstanced);
    HOOK_PROC(glDrawElementsBaseVertex);
    HOOK_PROC(glDrawElementsInstancedBaseVertex);
    HOOK_PROC(glDrawArraysIndirect);
    HOOK_PROC(glDrawElementsIndirect);
    HOOK_PROC(glReadPixels);
    HOOK_PROC(glFinish);
    HOOK_PROC(glCreateShader);
    HOOK_PROC(glShaderSource);
    HOOK_PROC(glDeleteShader);
    HOOK_PROC(glAttachShader);
    HOOK_PROC(glCompileShader);
    HOOK_PROC(glLinkProgram);
    HOOK_PROC(glGetString);
    HOOK_PROC(glGetStringi);
    HOOK_PROC(glGetIntegerv);
    HOOK_PROC(glBindFramebuffer);
    HOOK_PROC(glClear);
    HOOK_PROC(glUseProgram);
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
    if (!real_p || !procname || !hooks_active()) return real_p;
    if (strcmp(procname, "eglGetProcAddress") == 0) return real_p;
    return (egl_proc_t)intercept_symbol(procname, (void *)real_p);
}

void *dlsym(void *handle, const char *symbol) {
    void *real_p = raw_dlsym(handle, symbol);
    if (!real_p || handle == RTLD_NEXT || !hooks_active()) return real_p;
    return intercept_symbol(symbol, real_p);
}
