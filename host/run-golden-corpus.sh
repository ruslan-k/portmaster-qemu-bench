#!/usr/bin/env bash
# Golden regression mini-corpus runner for the worker host (run after qemu-turbo rebuilds or CFW image updates).
# Exercises live QEMU slots across:
#   1. Native GLES3 heavy shader + SIGUSR1 inspect-passes + SPIR-V Mali audit
#   2. Offline restrict=on + NET_CALL_ATTEMPT + libpm_compat.so (PM_SHIM_FAST_OFFLINE + PM_SHIM_ICASE_OPEN)
#   3. weston_pkg_0.2.squashfs (crusty/westonwrap) LD_PRELOAD + compositor filtering (when present in runtimes-cache)
#   4. Cold override_res=720x720 (1:1 aspect ratio)
# Usage: run-golden-corpus.sh [profile=h700-muos] [corpus_dir=$BENCH_DIR/corpus]
set -euo pipefail

BENCH_DIR="${PM_BENCH_DIR:-$HOME/pm-bench}"
[[ ! -d "$BENCH_DIR" && -d "$HOME/r36s-bench" ]] && BENCH_DIR="$HOME/r36s-bench"
PROFILE="${1:-h700-muos}"
CORPUS_DIR="${2:-$BENCH_DIR/corpus}"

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
  echo "[golden-corpus] 1/4: Native GLES3 + SIGUSR1 passes + SPIR-V audit (${PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-gles.tar.gz" "Corpus GLES.sh" 4 120 "$PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    p_json=$("$BENCH_DIR/session-ctl.sh" inspect-passes "$sid" 2>/dev/null || echo '{}')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    pcnt=$(echo "$p_json" | jq -r '(.passes // []) | length')
    mheavy=$(echo "$c_json" | jq -r '.shader_validation.mali_heavy_shader_risk // false')
    spvcnt=$(echo "$c_json" | jq -r '.shader_validation.spirv_analyzed_count // 0')
    if (( pcnt >= 1 && spvcnt >= 1 )) && [[ "$mheavy" == "true" ]]; then
      record_result "gles_spirv" "pass" "passes=${pcnt} spirv=${spvcnt} mali_heavy=true"
    else
      record_result "gles_spirv" "fail" "passes=${pcnt} spirv=${spvcnt} mali_heavy=${mheavy}"
    fi
  else
    record_result "gles_spirv" "fail" "session_start failed"
  fi
else
  record_result "gles_spirv" "skip" "missing $CORPUS_DIR/corpus-gles.tar.gz"
fi

# 2. Offline restrict=on + NET_CALL_ATTEMPT + libpm_compat.so (icase open + fast offline)
if [[ -f "$CORPUS_DIR/corpus-offline-shim.tar.gz" ]]; then
  echo "[golden-corpus] 2/4: Offline restrict=on + libpm_compat.so (${PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-offline-shim.tar.gz" "Corpus Shim.sh" 3 120 "$PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    log_d=$(echo "$s_json" | jq -r '.log_delta // ""')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    if [[ "$log_d" == *"ICASE_OK=1"* && "$log_d" == *"OFFLINE_FAST=1"* ]]; then
      record_result "offline_shim" "pass" "libpm_compat.so icase+fast-offline verified"
    else
      record_result "offline_shim" "fail" "unexpected log: ${log_d:0:120}"
    fi
  else
    record_result "offline_shim" "fail" "session_start failed"
  fi
else
  record_result "offline_shim" "skip" "missing $CORPUS_DIR/corpus-offline-shim.tar.gz"
fi

# 3. weston_pkg_0.2.squashfs (crusty/westonpack) LD_PRELOAD + compositor filter check
if [[ -f "$CORPUS_DIR/corpus-westonpack.tar.gz" ]]; then
  echo "[golden-corpus] 3/4: weston_pkg_0.2.squashfs (westonpack/crusty) (${PROFILE})..." >&2
  s_json=$("$BENCH_DIR/session-ctl.sh" start accurate "$CORPUS_DIR/corpus-westonpack.tar.gz" "Corpus Weston.sh" 8 120 "$PROFILE" none 2>/dev/null || echo '{}')
  sid=$(echo "$s_json" | jq -r '.session_id // empty')
  if [[ -n "$sid" ]]; then
    log_d=$(echo "$s_json" | jq -r '.log_delta // ""')
    c_json=$("$BENCH_DIR/session-ctl.sh" close "$sid" 0 2>/dev/null || echo '{}')
    proc=$(echo "$c_json" | jq -r '.gl_stats.process // ""')
    frames=$(echo "$c_json" | jq -r '.gl_stats.frames // 0')
    if [[ "$log_d" == *"WESTON_SKIP=missing"* ]]; then
      record_result "westonpack" "skip" "weston_pkg_0.2.squashfs not in runtimes-cache.qcow2"
    elif [[ -n "$proc" && "$proc" != "weston" && "$frames" -gt 0 ]]; then
      record_result "westonpack" "pass" "nested weston filtered; tracked process=${proc} frames=${frames}"
    else
      record_result "westonpack" "fail" "proc=${proc} frames=${frames} log=${log_d:0:120}"
    fi
  else
    record_result "westonpack" "fail" "session_start failed"
  fi
else
  record_result "westonpack" "skip" "missing $CORPUS_DIR/corpus-westonpack.tar.gz"
fi

# 4. Cold override_res=720x720 (1:1 aspect ratio)
if [[ -f "$CORPUS_DIR/corpus-gles.tar.gz" ]]; then
  echo "[golden-corpus] 4/4: Cold override_res=720x720 (${PROFILE})..." >&2
  r_json=$("$BENCH_DIR/session-ctl.sh" test-res "$PROFILE" "$CORPUS_DIR/corpus-gles.tar.gz" "Corpus GLES.sh" 720x720 "sleep 1" 3 2>/dev/null || echo '{}')
  rok=$(echo "$r_json" | jq -r '.ok // false')
  rw=$(echo "$r_json" | jq -r '.display_width // 0')
  rh=$(echo "$r_json" | jq -r '.display_height // 0')
  if [[ "$rok" == "true" && "$rw" == "720" && "$rh" == "720" ]]; then
    record_result "override_res_720x720" "pass" "display=${rw}x${rh}"
  else
    record_result "override_res_720x720" "fail" "ok=${rok} display=${rw}x${rh}"
  fi
else
  record_result "override_res_720x720" "skip" "missing $CORPUS_DIR/corpus-gles.tar.gz"
fi

SUMMARY=$(printf '%s\n' "${RESULTS[@]}" | jq -s --arg prof "$PROFILE" --argjson p "$PASS_CNT" --argjson f "$FAIL_CNT" --argjson s "$SKIP_CNT" \
  '{profile: $prof, ok: ($f == 0), passed: $p, failed: $f, skipped: $s, results: .}')
printf '%s\n' "$SUMMARY"
(( FAIL_CNT == 0 ))
