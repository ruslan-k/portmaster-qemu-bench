#!/usr/bin/env bash
# Golden regression mini-corpus runner for the worker host (run after qemu-turbo rebuilds or CFW image updates).
# Exercises live QEMU slots across 6 end-to-end checks:
#   1. Native GLES3 heavy shader + SIGUSR1 inspect-passes + SPIR-V Mali audit
#   2. Offline restrict=on + NET_CALL_ATTEMPT + libpm_compat.so (PM_SHIM_FAST_OFFLINE + PM_SHIM_ICASE_OPEN)
#   3. weston_pkg_0.2.squashfs (crusty/westonwrap) LD_PRELOAD + compositor filtering (when present in runtimes-cache)
#   4. Cold override_res=720x720 (1:1 aspect ratio)
#   5. vulkan_venus_strict (rgvitapro-rocknix): vk_active=true + textureCompressionBC masked + vkCreateShaderModule .spv audit
#   6. armhf_weston_or_gles (r36s-archr / rgvitapro-rocknix): 32-bit armhf libpm_glstats.so + libpm_compat.so (+ westonwrap32)
#
# Usage:
#   run-golden-corpus.sh [profile=h700-muos|all] [corpus_dir=$BENCH_DIR/corpus] [vk_profile=rgvitapro-rocknix] [armhf_profile=r36s-archr]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
PROFILE="${1:-h700-muos}"
CORPUS_DIR="${2:-$BENCH_DIR/corpus}"
VK_PROFILE="${3:-rgvitapro-rocknix}"
ARMHF_PROFILE="${4:-r36s-archr}"

if [[ "$PROFILE" == "all" ]]; then
  CORE_PROFILE="h700-muos"
  RUN_EXTENDED=1
else
  CORE_PROFILE="$PROFILE"
  RUN_EXTENDED=1
  [[ "$PROFILE" == "rgvitapro-rocknix" ]] && VK_PROFILE="$PROFILE"
  [[ "$PROFILE" == "r36s-archr" || "$PROFILE" == "rgvitapro-rocknix" ]] && ARMHF_PROFILE="$PROFILE"
fi

if [[ ! -x "$BENCH_DIR/session-ctl.sh" ]]; then
  echo "Missing $BENCH_DIR/session-ctl.sh" >&2
  exit 1
fi

RESULTS=()
PASS_CNT=0
FAIL_CNT=0
SKIP_CNT=0

record_result() {
  local name="$1" status="$2" detail="$3"
  RESULTS+=("$(jq -cn --arg n "$name" --arg s "$status" --arg d "$detail" '{test:$n,status:$s,detail:$d}')")
  case "$status" in
    pass) PASS_CNT=$((PASS_CNT + 1)) ;;
    fail) FAIL_CNT=$((FAIL_CNT + 1)) ;;
    *)    SKIP_CNT=$((SKIP_CNT + 1)) ;;
  esac
}

# 1. Native GLES3 + SPIR-V + SIGUSR1 passes
if [[ -f "$CORPUS_DIR/corpus-gles.tar.gz" ]]; then
  echo "[golden-corpus] 1/6: Native GLES3 + SIGUSR1 passes + SPIR-V audit (${CORE_PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-gles.tar.gz" "Corpus GLES.sh" 4 120 "$CORE_PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    p_json=$("$BENCH_DIR/session-ctl.sh" inspect-passes "$sid" 2>/dev/null || echo '{}')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    pcnt=$(echo "$p_json" | jq -r '(.passes // []) | length')
    mheavy=$(echo "$c_json" | jq -r '.shader_validation.mali_heavy_shader_risk // false')
    spvcnt=$(echo "$c_json" | jq -r '.shader_validation.spirv_analyzed_count // 0')
    inpfds=$(echo "$s_json" | jq -r 'if .input_fds_open == null then -1 else .input_fds_open end')
    if (( pcnt >= 1 && spvcnt >= 1 && inpfds >= 0 )) && [[ "$mheavy" == "true" ]]; then
      record_result "gles_spirv" "pass" "profile=${CORE_PROFILE} passes=${pcnt} spirv=${spvcnt} mali_heavy=true input_fds=${inpfds}"
    else
      record_result "gles_spirv" "fail" "profile=${CORE_PROFILE} passes=${pcnt} spirv=${spvcnt} mali_heavy=${mheavy} input_fds=${inpfds}"
    fi
  else
    record_result "gles_spirv" "fail" "session_start failed (${CORE_PROFILE})"
  fi
else
  record_result "gles_spirv" "skip" "missing $CORPUS_DIR/corpus-gles.tar.gz"
fi

# 2. Offline restrict=on + NET_CALL_ATTEMPT + libpm_compat.so (icase open + fast offline)
if [[ -f "$CORPUS_DIR/corpus-offline-shim.tar.gz" ]]; then
  echo "[golden-corpus] 2/6: Offline restrict=on + libpm_compat.so (${CORE_PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-offline-shim.tar.gz" "Corpus Shim.sh" 3 120 "$CORE_PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    log_d=$(echo "$s_json" | jq -r '.log_delta // ""')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    alsa_hw=$(echo "$c_json" | jq -r '.gl_stats.alsa_hardcoded_hw // 0')
    alsa_per=$(echo "$c_json" | jq -r '.gl_stats.alsa_min_period_frames // 0')
    alsa_per_risk=$(echo "$c_json" | jq -r '.gl_stats.alsa_small_period_risk // false')
    if [[ "$log_d" == *"ICASE_OK=1"* && "$log_d" == *"OFFLINE_FAST=1"* && "$alsa_hw" -ge 1 && "$alsa_per" == "64" && "$alsa_per_risk" == "true" ]]; then
      record_result "offline_shim" "pass" "profile=${CORE_PROFILE} libpm_compat.so icase+fast-offline + alsa_hw=${alsa_hw} period=${alsa_per} verified"
    else
      record_result "offline_shim" "fail" "profile=${CORE_PROFILE} alsa_hw=${alsa_hw} alsa_per=${alsa_per} risk=${alsa_per_risk} log=${log_d:0:120}"
    fi
  else
    record_result "offline_shim" "fail" "session_start failed (${CORE_PROFILE})"
  fi
else
  record_result "offline_shim" "skip" "missing $CORPUS_DIR/corpus-offline-shim.tar.gz"
fi

# 3. weston_pkg_0.2.squashfs (crusty/westonwrap) LD_PRELOAD + compositor filter check
if [[ -f "$CORPUS_DIR/corpus-westonpack.tar.gz" ]]; then
  echo "[golden-corpus] 3/6: weston_pkg_0.2.squashfs (westonpack/crusty) (${CORE_PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-westonpack.tar.gz" "Corpus Weston.sh" 8 120 "$CORE_PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    log_d=$(echo "$s_json" | jq -r '.log_delta // ""')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    proc=$(echo "$c_json" | jq -r '.gl_stats.process // ""')
    frames=$(echo "$c_json" | jq -r '.gl_stats.frames // 0')
    if [[ "$log_d" == *"WESTON_SKIP=missing"* ]]; then
      record_result "westonpack" "skip" "weston_pkg_0.2.squashfs not in runtimes-cache.qcow2"
    elif [[ -n "$proc" && "$proc" != "weston" && "$proc" != "wp_weston" && "$frames" -gt 0 ]]; then
      record_result "westonpack" "pass" "profile=${CORE_PROFILE} nested weston filtered; tracked process=${proc} frames=${frames}"
    else
      record_result "westonpack" "fail" "profile=${CORE_PROFILE} proc=${proc} frames=${frames} log=${log_d:0:120}"
    fi
  else
    record_result "westonpack" "fail" "session_start failed (${CORE_PROFILE})"
  fi
else
  record_result "westonpack" "skip" "missing $CORPUS_DIR/corpus-westonpack.tar.gz"
fi

# 4. Cold override_res=720x720 (1:1 aspect ratio)
if [[ -f "$CORPUS_DIR/corpus-gles.tar.gz" ]]; then
  echo "[golden-corpus] 4/6: Cold override_res=720x720 (${CORE_PROFILE})..." >&2
  r_json=$("$BENCH_DIR/session-ctl.sh" test-res "$CORE_PROFILE" "$CORPUS_DIR/corpus-gles.tar.gz" "Corpus GLES.sh" 720x720 "sleep 1" 3 2>/dev/null || echo '{}')
  rok=$(echo "$r_json" | jq -r '.ok // false')
  rw=$(echo "$r_json" | jq -r '.display_width // 0')
  rh=$(echo "$r_json" | jq -r '.display_height // 0')
  if [[ "$rok" == "true" && "$rw" == "720" && "$rh" == "720" ]]; then
    record_result "override_res_720x720" "pass" "profile=${CORE_PROFILE} display=${rw}x${rh}"
  else
    record_result "override_res_720x720" "fail" "profile=${CORE_PROFILE} ok=${rok} display=${rw}x${rh}"
  fi
else
  record_result "override_res_720x720" "skip" "missing $CORPUS_DIR/corpus-gles.tar.gz"
fi

# 5. Vulkan Venus Mali-strict + direct vkCreateShaderModule SPIR-V audit (on Vulkan-capable profile)
if (( RUN_EXTENDED == 1 )) && [[ -f "$CORPUS_DIR/corpus-vulkan.tar.gz" && -f "$BENCH_DIR/profiles/${VK_PROFILE}/profile.env" ]]; then
  echo "[golden-corpus] 5/6: Vulkan Venus Mali-strict + SPIR-V module audit (${VK_PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-vulkan.tar.gz" "Corpus Vulkan.sh" 4 120 "$VK_PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    log_d=$(echo "$s_json" | jq -r '.log_delta // ""')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    vka=$(echo "$c_json" | jq -r '.gl_stats.vk_active // false')
    vkspv=$(echo "$c_json" | jq -r '.gl_stats.vk_spv_dumped // 0')
    spvcnt=$(echo "$c_json" | jq -r '.shader_validation.spirv_analyzed_count // 0')
    if [[ "$log_d" == *"VK_SKIP="* ]]; then
      record_result "vulkan_venus_strict" "skip" "profile=${VK_PROFILE} ${log_d:0:80}"
    elif [[ "$log_d" == *"VK_BC_MASKED=1"* && "$log_d" == *"VK_SPV_OK=1"* && "$vka" == "true" && "$vkspv" -ge 1 && "$spvcnt" -ge 1 ]]; then
      record_result "vulkan_venus_strict" "pass" "profile=${VK_PROFILE} vk_active=true bc_masked=1 vk_spv=${vkspv} spirv=${spvcnt}"
    else
      record_result "vulkan_venus_strict" "fail" "profile=${VK_PROFILE} vk_active=${vka} vk_spv=${vkspv} spirv=${spvcnt} log=${log_d:0:120}"
    fi
  else
    record_result "vulkan_venus_strict" "fail" "session_start failed (${VK_PROFILE})"
  fi
else
  record_result "vulkan_venus_strict" "skip" "missing corpus-vulkan.tar.gz or profile ${VK_PROFILE}"
fi

# 6. 32-bit armhf multi-arch libpm_glstats.so + libpm_compat.so (+ westonwrap32)
if (( RUN_EXTENDED == 1 )) && [[ -f "$CORPUS_DIR/corpus-armhf.tar.gz" && -f "$BENCH_DIR/profiles/${ARMHF_PROFILE}/profile.env" ]]; then
  echo "[golden-corpus] 6/6: 32-bit armhf multi-arch preload + westonwrap32 (${ARMHF_PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-armhf.tar.gz" "Corpus Armhf.sh" 12 120 "$ARMHF_PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    log_d=$(echo "$s_json" | jq -r '.log_delta // ""')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    proc=$(echo "$c_json" | jq -r '.gl_stats.process // ""')
    netc=$(echo "$c_json" | jq -r '.gl_stats.net_call_attempts // 0')
    if [[ "$log_d" == *"ARMHF_SKIP="* ]]; then
      record_result "armhf_weston_or_gles" "skip" "profile=${ARMHF_PROFILE} ${log_d:0:80}"
    elif [[ "$log_d" == *"IS32=1 ICASE32_OK=1 OFFLINE32_OK=1 STATFS32_OK=1"* && "$proc" == "corpus_armhf" && "$netc" -ge 1 ]]; then
      weston_note=""
      [[ "$log_d" == *"ARMHF_weston IS32=1"* ]] && weston_note=" westonwrap32=ok"
      record_result "armhf_weston_or_gles" "pass" "profile=${ARMHF_PROFILE} proc=${proc} net_calls=${netc}${weston_note}"
    else
      record_result "armhf_weston_or_gles" "fail" "profile=${ARMHF_PROFILE} proc=${proc} net=${netc} log=${log_d:0:120}"
    fi
  else
    record_result "armhf_weston_or_gles" "fail" "session_start failed (${ARMHF_PROFILE})"
  fi
else
  record_result "armhf_weston_or_gles" "skip" "missing corpus-armhf.tar.gz or profile ${ARMHF_PROFILE}"
fi

SUMMARY=$(printf '%s\n' "${RESULTS[@]}" | jq -s --arg prof "$PROFILE" --argjson p "$PASS_CNT" --argjson f "$FAIL_CNT" --argjson s "$SKIP_CNT" \
  '{profile: $prof, ok: ($f == 0), passed: $p, failed: $f, skipped: $s, results: .}')
printf '%s\n' "$SUMMARY"
(( FAIL_CNT == 0 ))
