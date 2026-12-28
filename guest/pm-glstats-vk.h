/*
 * pm-glstats-vk.h: Lightweight Vulkan telemetry, render-pass, VRAM, and
 * Mali-strict BC/dualSrcBlend masking hooks (included by pm-glstats.c).
 */
#ifndef PM_GLSTATS_VK_H
#define PM_GLSTATS_VK_H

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

static void pm_vk_dump_spirv_module(const uint32_t *code, size_t code_size) {
    if (!code || code_size < 20u || (code_size & 3u) != 0u || code_size > (2u * 1024u * 1024u)) return;
    if (code[0] != 0x07230203u) return;

    /* FNV-1a 64-bit hash to deduplicate identical SPIR-V modules across pipelines */
    uint64_t h = 14695981039346656037ULL;
    const uint8_t *bytes = (const uint8_t *)code;
    for (size_t i = 0; i < code_size; i++) {
        h ^= (uint64_t)bytes[i];
        h *= 1099511628211ULL;
    }

    pthread_mutex_lock(&g_vk_spv_lock);
    if (g_vk_spv_hash_count >= 64u) {
        pthread_mutex_unlock(&g_vk_spv_lock);
        return;
    }
    for (uint32_t i = 0; i < g_vk_spv_hash_count; i++) {
        if (g_vk_spv_hashes[i] == h) {
            pthread_mutex_unlock(&g_vk_spv_lock);
            return;
        }
    }
    g_vk_spv_hashes[g_vk_spv_hash_count++] = h;
    pthread_mutex_unlock(&g_vk_spv_lock);

    pthread_mutex_lock(&g_sh_lock);
    pm_sh_init_once_locked();
    if (g_sh_dump_mode >= 2 && g_sh_dump_dir[0]) {
        char path[512];
        snprintf(path, sizeof(path), "%s/vk_mod_%d_%016llx.spv",
                 g_sh_dump_dir, (int)getpid(), (unsigned long long)h);
        pm_sh_write_file_raw(path, (const char *)code, code_size);
        __atomic_fetch_add(&g_vk_spv_dumped, 1ULL, __ATOMIC_RELAXED);
    }
    pthread_mutex_unlock(&g_sh_lock);
}

pm_VkResult vkCreateShaderModule(pm_VkDevice device, const pm_VkShaderModuleCreateInfo *pCreateInfo, const void *pAllocator, pm_VkShaderModule *pShaderModule) {
    RESOLVE_VK(vkCreateShaderModule);
    if (stats_enabled() && pCreateInfo && pCreateInfo->pCode && pCreateInfo->codeSize >= 20u) {
        pm_vk_dump_spirv_module(pCreateInfo->pCode, pCreateInfo->codeSize);
    }
    return real_vkCreateShaderModule ? real_vkCreateShaderModule(device, pCreateInfo, pAllocator, pShaderModule) : -1;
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
    HOOK_VK_PROC(vkCreateShaderModule);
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


#endif /* PM_GLSTATS_VK_H */
