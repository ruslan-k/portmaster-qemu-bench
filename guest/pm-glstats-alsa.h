/*
 * pm-glstats-alsa.h: Zero-header ALSA PCM parameter audit hooks (included by pm-glstats.c).
 * Catches two common pure-ALSA handheld bugs masked by QEMU's permissive -audiodev wav backend:
 *   1. ALSA_HARDCODED_HW_RISK: direct snd_pcm_open("hw:0,0" / "plughw:...") bypassing default/dmix
 *   2. ALSA_SMALL_PERIOD_RISK: tiny period_size (< 256 frames) causing I2S XRUN crackle on A35/A53
 */
#ifndef PM_GLSTATS_ALSA_H
#define PM_GLSTATS_ALSA_H

typedef void pm_snd_pcm_t;
typedef void pm_snd_pcm_hw_params_t;
typedef unsigned long pm_snd_pcm_uframes_t;

static int (*real_snd_pcm_open)(pm_snd_pcm_t **, const char *, int, int) = NULL;
static int (*real_snd_pcm_hw_params_set_period_size)(pm_snd_pcm_t *, pm_snd_pcm_hw_params_t *, pm_snd_pcm_uframes_t, int) = NULL;
static int (*real_snd_pcm_hw_params_set_period_size_near)(pm_snd_pcm_t *, pm_snd_pcm_hw_params_t *, pm_snd_pcm_uframes_t *, int *) = NULL;
static int (*real_snd_pcm_hw_params_set_period_size_min)(pm_snd_pcm_t *, pm_snd_pcm_hw_params_t *, pm_snd_pcm_uframes_t *, int *) = NULL;

#define RESOLVE_ALSA(fn) do { \
    if (!__atomic_load_n(&real_##fn, __ATOMIC_ACQUIRE)) { \
        void *_p = raw_dlsym(RTLD_NEXT, #fn); \
        if (_p && _p != (void *)&fn) __atomic_store_n(&real_##fn, _p, __ATOMIC_RELEASE); \
    } \
} while (0)

static void pm_alsa_record_period(pm_snd_pcm_uframes_t frames, void *ret_addr) {
    if (!stats_enabled() || frames == 0u || frames > 65536u) return;
    uint32_t f32 = (uint32_t)frames;
    uint32_t cur = __atomic_load_n(&g_alsa_min_period_frames, __ATOMIC_RELAXED);
    while (cur == 0u || f32 < cur) {
        if (__atomic_compare_exchange_n(&g_alsa_min_period_frames, &cur, f32, 0, __ATOMIC_RELAXED, __ATOMIC_RELAXED)) {
            break;
        }
    }
    if (f32 < 256u && __atomic_fetch_add(&g_fr_cat_alsa, 1, __ATOMIC_RELAXED) < 4u) {
        pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                     "ALSA_SMALL_PERIOD", ret_addr, "period_frames=%u (<256)", f32);
        pthread_mutex_lock(&g_stat_lock);
        flush_stats_locked();
        pthread_mutex_unlock(&g_stat_lock);
    }
}

int snd_pcm_open(pm_snd_pcm_t **pcmp, const char *name, int stream, int mode) {
    RESOLVE_ALSA(snd_pcm_open);
    if (stats_enabled() && name && name[0]) {
        int is_hw = (strncmp(name, "hw:", 3) == 0 || strncmp(name, "plughw:", 7) == 0 ||
                     strncmp(name, "front:", 6) == 0 || strncmp(name, "sysdefault:CARD=", 16) == 0);
        if (is_hw) {
            __atomic_fetch_add(&g_alsa_hardcoded_hw, 1ULL, __ATOMIC_RELAXED);
            pthread_mutex_lock(&g_enoent_lock);
            if (g_alsa_open_name[0] == '\0') {
                safe_copy(g_alsa_open_name, sizeof(g_alsa_open_name), name);
            }
            pthread_mutex_unlock(&g_enoent_lock);
            if (__atomic_fetch_add(&g_fr_cat_alsa, 1, __ATOMIC_RELAXED) < 4u) {
                pm_fr_record((uint32_t)__atomic_load_n(&g_frames_atomic, __ATOMIC_RELAXED),
                             "ALSA_HARDCODED_HW", __builtin_return_address(0),
                             "snd_pcm_open(%.48s)", name);
                pthread_mutex_lock(&g_stat_lock);
                flush_stats_locked();
                pthread_mutex_unlock(&g_stat_lock);
            }
        }
    }
    if (!real_snd_pcm_open) return -ENOSYS;
    return real_snd_pcm_open(pcmp, name, stream, mode);
}

int snd_pcm_hw_params_set_period_size(pm_snd_pcm_t *pcm, pm_snd_pcm_hw_params_t *params, pm_snd_pcm_uframes_t val, int dir) {
    RESOLVE_ALSA(snd_pcm_hw_params_set_period_size);
    pm_alsa_record_period(val, __builtin_return_address(0));
    if (!real_snd_pcm_hw_params_set_period_size) return -ENOSYS;
    return real_snd_pcm_hw_params_set_period_size(pcm, params, val, dir);
}

int snd_pcm_hw_params_set_period_size_near(pm_snd_pcm_t *pcm, pm_snd_pcm_hw_params_t *params, pm_snd_pcm_uframes_t *val, int *dir) {
    RESOLVE_ALSA(snd_pcm_hw_params_set_period_size_near);
    int rc = real_snd_pcm_hw_params_set_period_size_near ? real_snd_pcm_hw_params_set_period_size_near(pcm, params, val, dir) : -ENOSYS;
    if (rc >= 0 && val) pm_alsa_record_period(*val, __builtin_return_address(0));
    return rc;
}

int snd_pcm_hw_params_set_period_size_min(pm_snd_pcm_t *pcm, pm_snd_pcm_hw_params_t *params, pm_snd_pcm_uframes_t *val, int *dir) {
    RESOLVE_ALSA(snd_pcm_hw_params_set_period_size_min);
    int rc = real_snd_pcm_hw_params_set_period_size_min ? real_snd_pcm_hw_params_set_period_size_min(pcm, params, val, dir) : -ENOSYS;
    if (rc >= 0 && val) pm_alsa_record_period(*val, __builtin_return_address(0));
    return rc;
}

#endif /* PM_GLSTATS_ALSA_H */
