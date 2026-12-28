#!/usr/bin/env bash
# Guest pm-glstats deployment, runtime cache mounting, port launch, teardown audit, and state collection

find_or_build_glstats_so() {
  local arch="${1:-aarch64}"
  local cache_so="${XDG_CACHE_HOME:-$HOME/.cache}/portmaster-bench/pm-glstats.${arch}.so"
  local prebuilt="$BENCH_DIR/pm-glstats.${arch}.so"
  local src=""
  for cand in "$BENCH_DIR/pm-glstats.c" "$BENCH_DIR/../guest/pm-glstats.c"; do
    [[ -f "$cand" ]] && { src="$cand"; break; }
  done
  if [[ -f "$prebuilt" && ( -z "$src" || ! "$src" -nt "$prebuilt" ) ]]; then
    echo "$prebuilt"; return 0
  fi
  if [[ -f "$cache_so" && ( -z "$src" || ! "$src" -nt "$cache_so" ) ]]; then
    echo "$cache_so"; return 0
  fi
  if [[ -n "$src" ]]; then
    mkdir -p "$(dirname "$cache_so")"
    if command -v zig >/dev/null 2>&1; then
      local ztarget="aarch64-linux-gnu.2.28"
      [[ "$arch" == "armhf" ]] && ztarget="arm-linux-gnueabihf.2.28"
      if zig cc -target "$ztarget" -shared -fPIC -O2 -s -Wl,-soname,libpm_glstats.so "$src" -o "$cache_so" -ldl -lpthread 2>/dev/null; then
        echo "$cache_so"; return 0
      fi
    elif [[ "$arch" == "aarch64" ]] && command -v aarch64-linux-gnu-gcc >/dev/null 2>&1; then
      if aarch64-linux-gnu-gcc -shared -fPIC -O2 -s -Wl,-soname,libpm_glstats.so "$src" -o "$cache_so" -ldl -lpthread 2>/dev/null; then
        echo "$cache_so"; return 0
      fi
    elif [[ "$arch" == "armhf" ]] && command -v arm-linux-gnueabihf-gcc >/dev/null 2>&1; then
      if arm-linux-gnueabihf-gcc -shared -fPIC -O2 -s -Wl,-soname,libpm_glstats.so "$src" -o "$cache_so" -ldl -lpthread 2>/dev/null; then
        echo "$cache_so"; return 0
      fi
    fi
  fi
  [[ -f "$prebuilt" ]] && { echo "$prebuilt"; return 0; }
  [[ -f "$cache_so" ]] && { echo "$cache_so"; return 0; }
  return 1
}

launch_guest_port() {
  local launch_sh="$1"
  local env_b64="${2:-}"
  local glstats_64="" glstats_32=""
  glstats_64=$(find_or_build_glstats_so aarch64 2>/dev/null || true)
  glstats_32=$(find_or_build_glstats_so armhf 2>/dev/null || true)
  if [[ -n "$glstats_64" && -f "$glstats_64" ]]; then
    cat "$glstats_64" | "${SSH_CMD[@]}" "mkdir -p /tmp/pm-glstats/aarch64 && cat > /tmp/pm-glstats/aarch64/libpm_glstats.so && chmod 755 /tmp/pm-glstats/aarch64/libpm_glstats.so && ln -sfn libpm_glstats.so /tmp/pm-glstats/aarch64/pm-glstats.so && cp -f /tmp/pm-glstats/aarch64/libpm_glstats.so /tmp/pm-glstats.so && cp -f /tmp/pm-glstats/aarch64/libpm_glstats.so /tmp/pm-glstats/pm-glstats.so && cp -f /tmp/pm-glstats/aarch64/libpm_glstats.so /tmp/pm-glstats/libpm_glstats.so" 2>/dev/null || true
  fi
  if [[ -n "$glstats_32" && -f "$glstats_32" ]]; then
    cat "$glstats_32" | "${SSH_CMD[@]}" "mkdir -p /tmp/pm-glstats/armhf /tmp/pm-glstats/v8l /tmp/pm-glstats/v7l /tmp/pm-glstats/armv7l && cat > /tmp/pm-glstats/armhf/libpm_glstats.so && chmod 755 /tmp/pm-glstats/armhf/libpm_glstats.so && ln -sfn libpm_glstats.so /tmp/pm-glstats/armhf/pm-glstats.so && for _d in v8l v7l armv7l; do cp -f /tmp/pm-glstats/armhf/libpm_glstats.so /tmp/pm-glstats/\${_d}/libpm_glstats.so && ln -sfn libpm_glstats.so /tmp/pm-glstats/\${_d}/pm-glstats.so; done" 2>/dev/null || true
  fi
  local mali_max_dim="8192" mali_strict_default="0"
  case "${MALI_CORE:-}" in
    Mali-400|Mali-450) mali_max_dim="4096"; mali_strict_default="1" ;;
    Mali*) mali_strict_default="1" ;;
  esac
  if [[ -n "${PM_MALI_STRICT:-}" ]]; then
    mali_strict_default="$PM_MALI_STRICT"
  fi
  local launch_q ports_q user_q uid_q home_q xdg_q wl_q env_q penv_q mdim_q mstrict_q
  mdim_q=$(printf '%q' "$mali_max_dim")
  mstrict_q=$(printf '%q' "$mali_strict_default")
  launch_q=$(printf '%q' "$launch_sh")
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  user_q=$(printf '%q' "$GUEST_USER")
  uid_q=$(printf '%q' "$GUEST_UID")
  home_q=$(printf '%q' "$GUEST_HOME")
  xdg_q=$(printf '%q' "$GUEST_XDG_RUNTIME_DIR")
  wl_q=$(printf '%q' "${GUEST_WAYLAND_DISPLAY:-}")
  env_q=$(printf '%q' "$env_b64")
  penv_q=$(printf '%q' "${PROFILE_ENV_VARS:-}")

  "${SSH_CMD[@]}" "LAUNCH_SH=${launch_q} PORTS_DIR=${ports_q} GUEST_USER=${user_q} GUEST_UID=${uid_q} GUEST_HOME=${home_q} XDG_RUNTIME_DIR=${xdg_q} WAYLAND_SOCK=${wl_q} ENV_B64=${env_q} PROFILE_ENV_VARS=${penv_q} MALI_MAX_DIM=${mdim_q} MALI_STRICT_DEFAULT=${mstrict_q} bash -s" <<'EOF'
set -euo pipefail
rm -f /tmp/port.log /tmp/port.log.offset /tmp/port.extlog.offset /tmp/port.pid /tmp/port.env_override /tmp/port.io.prev /tmp/port.vmstat.prev
touch /tmp/port.start_marker
if [[ -p /run/pm-vpad.fifo ]]; then
  echo 'reset' > /run/pm-vpad.fifo || true
elif [[ -p /run/r36s-vpad.fifo ]]; then
  echo 'reset' > /run/r36s-vpad.fifo || true
fi

if [[ -n "${ENV_B64:-}" ]]; then
  echo "$ENV_B64" | base64 -d > /tmp/port.env_override 2>/dev/null || true
fi

if [[ -f /etc/pm-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/pm-bench.env
elif [[ -f /etc/r36s-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/r36s-bench.env
fi
if [[ -n "${PROFILE_ENV_VARS:-}" ]]; then
  for kv in $PROFILE_ENV_VARS; do
    [[ "$kv" == *=* ]] && export "${kv?}"
  done
fi
if [[ -z "${WAYLAND_SOCK:-}" && "${SDL_VIDEODRIVER:-}" != "kmsdrm" ]]; then
  for s in "${XDG_RUNTIME_DIR}"/wayland-* "/run/user/${GUEST_UID}"/wayland-*; do
    [[ -S "$s" ]] && { XDG_RUNTIME_DIR="$(dirname "$s")"; WAYLAND_SOCK="$(basename "$s")"; break; }
  done
fi

chmod +x "${PORTS_DIR}/${LAUNCH_SH}" 2>/dev/null || true

# Optional shared read-only *.squashfs runtime cache attached via virtio-blk serial=PM_RUNTIMES
rt_dev=""
if [[ -b /dev/disk/by-id/virtio-PM_RUNTIMES ]]; then
  rt_dev="/dev/disk/by-id/virtio-PM_RUNTIMES"
else
  for sfile in /sys/block/vd*/serial; do
    [[ -r "$sfile" ]] || continue
    if [[ "$(tr -d '\0\r\n ' < "$sfile" 2>/dev/null || true)" == "PM_RUNTIMES" ]]; then
      bname="$(basename "$(dirname "$sfile")")"
      [[ -b "/dev/$bname" ]] && { rt_dev="/dev/$bname"; break; }
    fi
  done
fi
if [[ -n "$rt_dev" ]]; then
  mkdir -p /mnt/pm-runtimes
  if ! mountpoint -q /mnt/pm-runtimes 2>/dev/null; then
    mount -o ro "$rt_dev" /mnt/pm-runtimes 2>/dev/null || true
  fi
  if mountpoint -q /mnt/pm-runtimes 2>/dev/null; then
    modprobe squashfs 2>/dev/null || true
    modprobe loop 2>/dev/null || true
    for _li in 0 1 2 3 4 5 6 7; do
      [[ -b "/dev/loop${_li}" ]] || mknod -m 660 "/dev/loop${_li}" b 7 "$_li" 2>/dev/null || true
    done
    export PM_RUNTIMES_DIR=/mnt/pm-runtimes
    for pm_root in \
      "${controlfolder:-}" \
      /opt/system/Tools/PortMaster \
      /storage/.config/PortMaster \
      /mnt/mmc/MUOS/PortMaster \
      /mnt/SDCARD/Tools/PortMaster \
      /mnt/SDCARD/Persistent/portmaster/PortMaster \
      "${PORTS_DIR}/PortMaster" \
      "${GUEST_HOME}/.local/share/PortMaster" \
      "${GUEST_HOME}/.config/PortMaster"; do
      [[ -n "$pm_root" && -d "$pm_root" ]] || continue
      mkdir -p "$pm_root/libs" 2>/dev/null || continue
      for sq in /mnt/pm-runtimes/*.squashfs; do
        [[ -f "$sq" ]] || continue
        bn="$(basename "$sq")"
        [[ -e "$pm_root/libs/$bn" ]] && continue
        if ! ln -sf "$sq" "$pm_root/libs/$bn" 2>/dev/null; then
          touch "$pm_root/libs/$bn" 2>/dev/null && mount --bind "$sq" "$pm_root/libs/$bn" 2>/dev/null || true
        fi
      done
    done
  fi
fi

# Register multi-arch libpm_glstats.so in guest ld.so.cache so LD_PRELOAD="libpm_glstats.so"
# (no '$' or '/') survives double-eval wrappers like westonwrap.sh AND selects aarch64 vs armhf per PID.
PM_GLSTATS_LD_SPEC=""
if [[ -f /tmp/pm-glstats/aarch64/libpm_glstats.so ]]; then
  if command -v ldconfig >/dev/null 2>&1; then
    _ld_ok=0
    if [[ -d /etc/ld.so.conf.d ]] && grep -q 'ld\.so\.conf\.d' /etc/ld.so.conf 2>/dev/null; then
      printf '/tmp/pm-glstats/aarch64\n/tmp/pm-glstats/armhf\n' > /etc/ld.so.conf.d/zz-pm-glstats.conf 2>/dev/null && _ld_ok=1 || true
    elif [[ -w /etc/ld.so.conf ]]; then
      grep -qx '/tmp/pm-glstats/aarch64' /etc/ld.so.conf 2>/dev/null || printf '\n/tmp/pm-glstats/aarch64\n/tmp/pm-glstats/armhf\n' >> /etc/ld.so.conf 2>/dev/null || true
      _ld_ok=1
    fi
    if (( _ld_ok == 1 )) && ldconfig 2>/dev/null && ldconfig -p 2>/dev/null | grep -q 'libpm_glstats\.so'; then
      PM_GLSTATS_LD_SPEC="libpm_glstats.so"
    fi
  fi
  if [[ -z "$PM_GLSTATS_LD_SPEC" ]]; then
    PM_GLSTATS_LD_SPEC="/tmp/pm-glstats/\$PLATFORM/libpm_glstats.so"
  fi
elif [[ -f /tmp/pm-glstats.so ]]; then
  PM_GLSTATS_LD_SPEC="/tmp/pm-glstats.so"
fi

if [[ "$GUEST_USER" == "root" ]]; then
  export HOME="$GUEST_HOME"
  export XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR"
  [[ -n "${WAYLAND_SOCK:-}" ]] && export WAYLAND_DISPLAY="$WAYLAND_SOCK"
  command -v pw-metadata >/dev/null 2>&1 && pw-metadata -n settings 0 clock.force-quantum 2048 >/dev/null 2>&1 || true
  export MESA_GLES_VERSION_OVERRIDE=3.1
  if [[ -d /usr/lib/dri ]]; then
    export LIBGL_DRIVERS_PATH=/usr/lib/dri
  elif [[ -d /usr/lib/aarch64-linux-gnu/dri ]]; then
    export LIBGL_DRIVERS_PATH=/usr/lib/aarch64-linux-gnu/dri
  fi
  if [[ -d /usr/lib/gbm ]]; then
    export GBM_BACKENDS_PATH=/usr/lib/gbm
  elif [[ -d /usr/lib/aarch64-linux-gnu/gbm ]]; then
    export GBM_BACKENDS_PATH=/usr/lib/aarch64-linux-gnu/gbm
  fi
  # Ensure unversioned EGL/GLESv2/DRM/GBM symlinks exist on Debian/Ubuntu guests (required by weston_pkg_0.2 / crusty)
  if [[ -d /usr/lib/aarch64-linux-gnu ]]; then
    for _pair in "libdrm.so:libdrm.so.2" "libgbm.so:libgbm.so.1" "libEGL.so:libEGL.so.1" "libGLESv2.so:libGLESv2.so.2"; do
      _u="${_pair%%:*}"; _v="${_pair##*:}"
      [[ -e "/usr/lib/aarch64-linux-gnu/${_v}" && ! -e "/usr/lib/aarch64-linux-gnu/${_u}" ]] && ln -sf "$_v" "/usr/lib/aarch64-linux-gnu/${_u}" 2>/dev/null || true
    done
  fi
  rm -rf /tmp/port-shaders /tmp/port-hud /tmp/port-glstats && mkdir -p /tmp/port-shaders /tmp/port-hud /tmp/port-glstats
  export MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders
  export BOX64_SHOWSEGV=1
  export BOX64_SHOWBT=1
  export GALLIUM_HUD_VISIBLE=false
  export GALLIUM_HUD_DUMP_DIR=/tmp/port-hud
  export GALLIUM_HUD_PERIOD=0.5
  export GALLIUM_HUD="fps,frametime"
  if [[ -f /usr/share/vulkan/explicit_layer.d/VkLayer_MESA_overlay.json ]]; then
    export VK_INSTANCE_LAYERS="${VK_INSTANCE_LAYERS:+${VK_INSTANCE_LAYERS}:}VK_LAYER_MESA_overlay"
    export VK_LAYER_MESA_OVERLAY_CONFIG="output_file=/tmp/port-hud/vk-overlay.csv,fps,frame_timing,submit,draw"
  fi
  if [[ -s /tmp/port.env_override ]]; then
    # shellcheck disable=SC1091
    source /tmp/port.env_override
  fi
  if [[ -f /tmp/pm-strict-input.flag ]]; then
    unset SDL_GAMECONTROLLERCONFIG
  fi
  if [[ "${PM_DISABLE_GLSTATS:-0}" != "1" && -n "${PM_GLSTATS_LD_SPEC:-}" ]]; then
    export PM_GLSTATS_DIR=/tmp/port-glstats
    export PM_GLSTATS_PORTS_DIR="$PORTS_DIR"
    export PM_MALI_STRICT="${PM_MALI_STRICT:-${MALI_STRICT_DEFAULT:-0}}"
    export PM_MALI_MAX_TEX_DIM="${PM_MALI_MAX_TEX_DIM:-${MALI_MAX_DIM:-8192}}"
    export LD_PRELOAD="${PM_GLSTATS_LD_SPEC}${LD_PRELOAD:+:$LD_PRELOAD}"
  fi
  cd "$PORTS_DIR"
  rm -f /tmp/port-ld.log* /tmp/port-strace.log
  if [[ "${PM_DIAG_TRACE:-}" == "ld" ]]; then
    export LD_DEBUG=libs,bindings
    export LD_DEBUG_OUTPUT=/tmp/port-ld.log
    nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  elif [[ "${PM_DIAG_TRACE:-}" == "syscalls" ]] && command -v strace >/dev/null 2>&1; then
    nohup strace -f -e trace=file,process,ioctl,mmap -o /tmp/port-strace.log "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  else
    nohup "./${LAUNCH_SH}" >/tmp/port.log 2>&1 </dev/null &
  fi
  echo $! > /tmp/port.pid
else
  WL_PART=""
  [[ -n "${WAYLAND_SOCK:-}" ]] && WL_PART="WAYLAND_DISPLAY=${WAYLAND_SOCK}"
  PM_LD_SU="${PM_GLSTATS_LD_SPEC//\$/\\\$}"
  su - "$GUEST_USER" -c "export XDG_RUNTIME_DIR=${XDG_RUNTIME_DIR} ${WL_PART} ${PROFILE_ENV_VARS:-} MESA_GLES_VERSION_OVERRIDE=3.1 MESA_SHADER_CAPTURE_PATH=/tmp/port-shaders BOX64_SHOWSEGV=1 BOX64_SHOWBT=1 GALLIUM_HUD_VISIBLE=false GALLIUM_HUD_DUMP_DIR=/tmp/port-hud GALLIUM_HUD_PERIOD=0.5 GALLIUM_HUD=fps,frametime; if [ -f /usr/share/vulkan/explicit_layer.d/VkLayer_MESA_overlay.json ]; then export VK_INSTANCE_LAYERS=VK_LAYER_MESA_overlay VK_LAYER_MESA_OVERLAY_CONFIG=output_file=/tmp/port-hud/vk-overlay.csv,fps,frame_timing,submit,draw; fi; rm -rf /tmp/port-shaders /tmp/port-hud /tmp/port-glstats /tmp/port-ld.log* /tmp/port-strace.log && mkdir -p /tmp/port-shaders /tmp/port-hud /tmp/port-glstats; [ -s /tmp/port.env_override ] && source /tmp/port.env_override; [ -f /tmp/pm-strict-input.flag ] && unset SDL_GAMECONTROLLERCONFIG; if [ \"\${PM_DISABLE_GLSTATS:-0}\" != \"1\" ] && [ -n \"${PM_LD_SU:-}\" ]; then export PM_GLSTATS_DIR=/tmp/port-glstats PM_GLSTATS_PORTS_DIR='${PORTS_DIR}' PM_MALI_STRICT=\"\${PM_MALI_STRICT:-${MALI_STRICT_DEFAULT:-0}}\" PM_MALI_MAX_TEX_DIM=\"\${PM_MALI_MAX_TEX_DIM:-${MALI_MAX_DIM:-8192}}\" LD_PRELOAD=\"${PM_LD_SU}\${LD_PRELOAD:+:\$LD_PRELOAD}\"; fi; cd '${PORTS_DIR}'; if [ \"\${PM_DIAG_TRACE:-}\" = \"ld\" ]; then export LD_DEBUG=libs,bindings LD_DEBUG_OUTPUT=/tmp/port-ld.log; nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & elif [ \"\${PM_DIAG_TRACE:-}\" = \"syscalls\" ] && command -v strace >/dev/null 2>&1; then nohup strace -f -e trace=file,process,ioctl,mmap -o /tmp/port-strace.log ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & else nohup ./\"${LAUNCH_SH}\" >/tmp/port.log 2>&1 </dev/null & fi; echo \$! > /tmp/port.pid"
fi
EOF
}

audit_teardown_json() {
  local ports_q home_q
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  home_q=$(printf '%q' "$GUEST_HOME")
  "${SSH_CMD[@]}" "PORTS_DIR=${ports_q} GUEST_HOME=${home_q} bash -s" <<'EOF'
if [[ -f /etc/pm-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/pm-bench.env
elif [[ -f /etc/r36s-bench.env ]]; then
  # shellcheck disable=SC1091
  source /etc/r36s-bench.env
fi
join_csv() { tr '\n' ',' | sed 's/,,*/,/g; s/^,//; s/,$//'; }
orphans=$(cat /proc/[0-9]*/comm 2>/dev/null | grep -E '^(gptokeyb|gptokeyb2|box64|box86|gmloader|gmloadernext|love|godot|frt|higu-native|ua_host|wp_weston)$' | sort -u | join_csv || true)
ports_procs=$(ls -l /proc/[0-9]*/exe 2>/dev/null | awk -v pd="$PORTS_DIR/" 'index($0, "-> " pd) { split($0, a, "/"); p=a[3]; cmd=""; getline cmd < ("/proc/" p "/comm"); close("/proc/" p "/comm"); if (cmd != "") print cmd }' | sort -u | join_csv || true)
if [[ -n "$ports_procs" ]]; then
  if [[ -n "$orphans" ]]; then orphans="${orphans},${ports_procs}"; else orphans="$ports_procs"; fi
fi
squash_mounts=$(awk '$3 == "squashfs" && $2 !~ /^\/(usr|lib|var|sysroot|flash)/ {print $2}' /proc/mounts 2>/dev/null | join_csv || true)
bind_mounts=$(awk -v pd="$PORTS_DIR" -v gh="$GUEST_HOME" '
  $4 != "/" && $5 != pd && $5 != "/mnt/pm-runtimes" {
    if ((pd != "" && (index($4, pd) == 1 || index($5, pd) == 1)) ||
        (gh != "" && index($5, gh "/") == 1) ||
        $5 ~ /^\/tmp\/(pm-|weston|crusty)/) {
      print $5
    }
  }' /proc/self/mountinfo 2>/dev/null | sort -u | join_csv || true)
snd_holders=$(ls -l /proc/[0-9]*/fd/ 2>/dev/null | awk '/^\/proc\/[0-9]+\/fd\/:/ { split($0,a,"/"); p=a[3]; next } /-> \/dev\/snd\// { print p }' | sort -u | join_csv || true)
home_leaks=""
if [[ -d "$GUEST_HOME" && -f /tmp/port.start_marker ]]; then
  home_leaks=$(find "$GUEST_HOME" -xdev -mindepth 1 -newer /tmp/port.start_marker -type f \
    ! -path '*/.cache/*' ! -name '.bash_history' ! -path '*/.local/share/sway*' \
    ! -path '*/.local/state/wireplumber/*' ! -path '*/.config/PortMaster/*' ! -name 'pm_dialog.txt' \
    ! -name 'device_info_*.txt' ! -name '.boot_last_step' ! -path '*/.config/profile.d/*' \
    2>/dev/null | head -n 20 | join_csv || true)
fi
printf '{"orphan_processes":"%s","leftover_squashfs":"%s","leftover_bind_mounts":"%s","audio_dev_holders":"%s","unbound_home_files":"%s"}' \
  "$orphans" "$squash_mounts" "$bind_mounts" "$snd_holders" "$home_leaks"
EOF
}

collect_state_json() {
  local sid="$1" frame_mode="${2:-compact}"
  if [[ "$frame_mode" != "none" && "$frame_mode" != "strip" ]]; then
    qmp_shot "$WORKDIR" "$WORKDIR/frame.png"
  fi

  local ports_q guest_raw
  ports_q=$(printf '%q' "$GUEST_PORTS_DIR")
  guest_raw=$("${SSH_CMD[@]}" "PORTS_DIR=${ports_q} bash -s" <<'EOF'
pid=$(cat /tmp/port.pid 2>/dev/null || echo 0)
alive=false
if [[ "$pid" -gt 0 ]] && kill -0 "$pid" 2>/dev/null; then
  alive=true
else
  for exe in /proc/[0-9]*/exe; do
    t=$(readlink "$exe" 2>/dev/null || true)
    if [[ "$t" == "${PORTS_DIR}/"* ]]; then alive=true; break; fi
  done
fi
oom=$(dmesg | grep -c 'Out of memory' || true)
mem_avail=$(awk '/MemAvailable/ {print int($2/1024)}' /proc/meminfo)
zram_mb=$(awk '{print int($1/1048576)}' /sys/block/zram0/mm_stat 2>/dev/null || echo 0)
gl4es_proc=$(grep -sl 'gl4es' /proc/[0-9]*/maps 2>/dev/null | wc -l || echo 0)
alsa_running=$(grep -l 'state: RUNNING' /proc/asound/card*/pcm*p/sub*/status 2>/dev/null | wc -l || echo 0)

# Collect game process CPU % (for thread-aware estimated_hw_fps) and open input FDs (/dev/input/event*, /dev/tty*)
game_cpu_pct="0"
input_fds_open=0
if [[ "$alive" == "true" ]]; then
  _gpids=""
  for gf in /tmp/port-glstats/stats.*.json; do
    case "$gf" in *.passes.json|*.crash.json) continue ;; esac
    [[ -s "$gf" ]] || continue
    _gp=$(basename "$gf"); _gp="${_gp#stats.}"; _gp="${_gp%.json}"
    [[ "$_gp" =~ ^[0-9]+$ ]] && kill -0 "$_gp" 2>/dev/null && _gpids+="${_gp} "
  done
  [[ "$pid" -gt 0 ]] && kill -0 "$pid" 2>/dev/null && _gpids+="${pid} "
  for _cp in $(pgrep -x 'gptokeyb|gptokeyb2|wp_weston|Xwayland|sway' 2>/dev/null || true); do
    _gpids+="${_cp} "
  done
  _best_cpu="0"
  for _gp in $_gpids; do
    _c=$(ps -o %cpu= -p "$_gp" 2>/dev/null | awk '{print $1+0}' || echo 0)
    _best_cpu=$(awk -v a="$_best_cpu" -v b="${_c:-0}" 'BEGIN{printf "%.1f", (b>a?b:a)}')
    _nf=$(ls -l "/proc/${_gp}/fd/" 2>/dev/null | grep -cE '/dev/input/event|/dev/tty[0-9]' || true)
    input_fds_open=$((input_fds_open + _nf))
  done
  game_cpu_pct="$_best_cpu"
else
  input_fds_open=-1
fi

# Collect delta from /tmp/port.log AND auto-discovered port log.txt (for ports doing `exec > $GAMEDIR/log.txt`)
delta_raw=""
last=$(cat /tmp/port.log.offset 2>/dev/null || echo 0)
cur=$(stat -c %s /tmp/port.log 2>/dev/null || echo 0)
if (( cur > last )); then
  delta_raw+=$(tail -c +$((last + 1)) /tmp/port.log | tail -n 60)
  echo "$cur" > /tmp/port.log.offset
fi

ext_log=""
if [[ -f /tmp/port.start_marker ]]; then
  ext_log=$(find "$PORTS_DIR" -maxdepth 3 -newer /tmp/port.start_marker -type f \( -name 'log.txt' -o -name '*.log' \) ! -path '*/PortMaster/*' 2>/dev/null | head -n 1 || true)
fi
if [[ -n "$ext_log" && -f "$ext_log" ]]; then
  el_last=$(cat /tmp/port.extlog.offset 2>/dev/null || echo 0)
  el_cur=$(stat -c %s "$ext_log" 2>/dev/null || echo 0)
  if (( el_cur > el_last )); then
    el_chunk=$(tail -c +$((el_last + 1)) "$ext_log")
    hitch_cnt=$(printf '%s\n' "$el_chunk" | grep -c '^\[hitch\]' || true)
    el_clean=$(printf '%s\n' "$el_chunk" | grep -v '^\[hitch\]' | awk '
      { if ($0 == prev) { cnt++ } else { if (NR > 1) print (cnt > 1 ? prev "  [x" cnt "]" : prev); prev = $0; cnt = 1 } }
      END { if (NR > 0) print (cnt > 1 ? prev "  [x" cnt "]" : prev) }
    ' | tail -n 55 || true)
    [[ -n "$delta_raw" ]] && delta_raw+=$'\n'
    delta_raw+="[${ext_log}]"
    (( hitch_cnt > 0 )) && delta_raw+=" (${hitch_cnt} [hitch] lines omitted)"
    [[ -n "$el_clean" ]] && delta_raw+=$'\n'"$el_clean"
    echo "$el_cur" > /tmp/port.extlog.offset
  fi
fi

hud_raw=""
for hf in $(ls -1t /tmp/port-hud/fps* 2>/dev/null || true); do
  if [[ -s "$hf" ]]; then
    hud_raw=$(tail -n 20 "$hf" 2>/dev/null || true)
    break
  fi
done
dc_raw=""
for df in $(ls -1t /tmp/port-hud/draw-calls* 2>/dev/null || true); do
  if [[ -s "$df" ]]; then
    dc_raw=$(tail -n 20 "$df" 2>/dev/null || true)
    break
  fi
done
ft_raw=""
for ff in $(ls -1t /tmp/port-hud/frametime* 2>/dev/null || true); do
  if [[ -s "$ff" ]]; then
    ft_raw=$(tail -n 200 "$ff" 2>/dev/null || true)
    break
  fi
done
glstats_raw=""
for gf in /tmp/port-glstats/stats.*.json; do
  case "$gf" in *.passes.json|*.crash.json) continue ;; esac
  [[ -s "$gf" ]] && glstats_raw+="$(cat "$gf" 2>/dev/null)"$'\n'
done
vk_csv_raw=""
if [[ -s /tmp/port-hud/vk-overlay.csv ]]; then
  vk_csv_raw=$(head -n 1 /tmp/port-hud/vk-overlay.csv; tail -n 60 /tmp/port-hud/vk-overlay.csv)
fi

# Snapshot genuine block-layer read stats (/sys/block/sda|vdb/stat) for microSD streaming risk (zero pipe/socket noise)
io_rb_cur=0; io_ri_cur=0
io_ts_ms=$(date +%s%3N 2>/dev/null || echo $(( $(date +%s) * 1000 )))
blk_stat=""
if [[ -r /sys/block/sda/stat ]]; then
  blk_stat="/sys/block/sda/stat"
elif [[ -r /sys/block/vdb/stat ]]; then
  blk_stat="/sys/block/vdb/stat"
fi
if [[ -n "$blk_stat" ]]; then
  read -r _rios _rmrg _rsec _rest < "$blk_stat" 2>/dev/null || true
  io_ri_cur="${_rios:-0}"
  io_rb_cur=$(( ${_rsec:-0} * 512 ))
fi
io_rb_delta=-1; io_ri_delta=-1; io_dt_ms=0
if [[ -f /tmp/port.io.prev ]]; then
  read -r prev_ts prev_rb prev_ri < /tmp/port.io.prev 2>/dev/null || true
  if [[ -n "${prev_ts:-}" && "$io_ts_ms" -gt "$prev_ts" && "$io_rb_cur" -ge "${prev_rb:-0}" && "$io_ri_cur" -ge "${prev_ri:-0}" ]]; then
    io_dt_ms=$((io_ts_ms - prev_ts))
    io_rb_delta=$((io_rb_cur - prev_rb))
    io_ri_delta=$((io_ri_cur - prev_ri))
  fi
fi
printf '%s %s %s\n' "$io_ts_ms" "$io_rb_cur" "$io_ri_cur" > /tmp/port.io.prev

# Snapshot ZRAM swap paging (/proc/vmstat pswpin/pswpout) + memory PSI (some avg10) for ZRAM_THRASH_RISK
read -r sw_in_cur sw_out_cur <<< "$(awk '/^pswpin /{i=$2} /^pswpout /{o=$2} END{printf "%d %d", i+0, o+0}' /proc/vmstat 2>/dev/null || echo '0 0')"
psi_mem_some10=$(awk '/^some /{for(i=1;i<=NF;i++) if($i ~ /^avg10=/){sub(/^avg10=/,"",$i); print $i; exit}}' /proc/pressure/memory 2>/dev/null || echo 0)
[[ "$psi_mem_some10" =~ ^[0-9]+(\.[0-9]+)?$ ]] || psi_mem_some10="0"
sw_in_delta=-1; sw_out_delta=-1; sw_dt_ms=0
if [[ -f /tmp/port.vmstat.prev ]]; then
  read -r prev_sw_ts prev_sw_in prev_sw_out < /tmp/port.vmstat.prev 2>/dev/null || true
  if [[ -n "${prev_sw_ts:-}" && "$io_ts_ms" -gt "$prev_sw_ts" && "$sw_in_cur" -ge "${prev_sw_in:-0}" && "$sw_out_cur" -ge "${prev_sw_out:-0}" ]]; then
    sw_dt_ms=$((io_ts_ms - prev_sw_ts))
    sw_in_delta=$((sw_in_cur - prev_sw_in))
    sw_out_delta=$((sw_out_cur - prev_sw_out))
  fi
fi
printf '%s %s %s\n' "$io_ts_ms" "$sw_in_cur" "$sw_out_cur" > /tmp/port.vmstat.prev

hud_b64=$(printf '%s' "$hud_raw" | base64 -w0)
dc_b64=$(printf '%s' "$dc_raw" | base64 -w0)
ft_b64=$(printf '%s' "$ft_raw" | base64 -w0)
gls_b64=$(printf '%s' "$glstats_raw" | base64 -w0)
vkcsv_b64=$(printf '%s' "$vk_csv_raw" | base64 -w0)
delta=$(printf '%s' "$delta_raw" | base64 -w0)
printf '{"port_running":%s,"oom_kills":%d,"mem_avail_mb":%d,"zram_used_mb":%d,"gl4es_mapped_procs":%d,"alsa_pcm_running":%d,"proc_cpu_pct":%s,"input_fds_open":%d,"ext_log":"%s","io_rb_d":%d,"io_ri_d":%d,"io_dt_ms":%d,"sw_in_d":%d,"sw_out_d":%d,"sw_dt_ms":%d,"psi_mem_some10":%s,"delta_b64":"%s","hud_b64":"%s","dc_b64":"%s","ft_b64":"%s","gls_b64":"%s","vkcsv_b64":"%s"}' \
  "$alive" "$oom" "$mem_avail" "$zram_mb" "$gl4es_proc" "$alsa_running" "$game_cpu_pct" "$input_fds_open" "$ext_log" "$io_rb_delta" "$io_ri_delta" "$io_dt_ms" "$sw_in_delta" "$sw_out_delta" "$sw_dt_ms" "$psi_mem_some10" "$delta" "$hud_b64" "$dc_b64" "$ft_b64" "$gls_b64" "$vkcsv_b64"
EOF
)

  local delta_txt audio_json fps_json cal_json est_hw_json dc_b64 ft_b64 gls_b64 vkcsv_b64 glstats_json mem_avail_cur uma_tax_cur dev_ram_cur io_rb_d io_ri_d io_dt_ms io_json sw_in_d sw_out_d sw_dt_ms psi_m10 zram_cur zram_json cont_peers
  delta_txt=$(echo "$guest_raw" | jq -r '.delta_b64' | base64 -d 2>/dev/null || true)
  dc_b64=$(echo "$guest_raw" | jq -r '.dc_b64 // ""')
  ft_b64=$(echo "$guest_raw" | jq -r '.ft_b64 // ""')
  gls_b64=$(echo "$guest_raw" | jq -r '.gls_b64 // ""')
  vkcsv_b64=$(echo "$guest_raw" | jq -r '.vkcsv_b64 // ""')
  mem_avail_cur=$(echo "$guest_raw" | jq -r '.mem_avail_mb // -1')
  zram_cur=$(echo "$guest_raw" | jq -r '.zram_used_mb // 0')
  io_rb_d=$(echo "$guest_raw" | jq -r '.io_rb_d // -1')
  io_ri_d=$(echo "$guest_raw" | jq -r '.io_ri_d // -1')
  io_dt_ms=$(echo "$guest_raw" | jq -r '.io_dt_ms // 0')
  io_json="null"
  if (( io_dt_ms >= 1000 && io_rb_d >= 0 && io_ri_d >= 0 )); then
    local io_dt_s
    io_dt_s=$(awk -v ms="$io_dt_ms" 'BEGIN {printf "%.3f", ms / 1000.0}')
    io_json=$("$BENCH_DIR/analyze-media.py" io_stream "$io_rb_d" "$io_ri_d" "$io_dt_s" "${SD_BPS_READ:-35000000}" "${SD_IOPS:-1500}" 2>/dev/null || echo 'null')
    [[ -n "$io_json" ]] || io_json="null"
  fi
  sw_in_d=$(echo "$guest_raw" | jq -r '.sw_in_d // -1')
  sw_out_d=$(echo "$guest_raw" | jq -r '.sw_out_d // -1')
  sw_dt_ms=$(echo "$guest_raw" | jq -r '.sw_dt_ms // 0')
  psi_m10=$(echo "$guest_raw" | jq -r '.psi_mem_some10 // 0')
  zram_json="null"
  if (( sw_dt_ms >= 1000 && sw_in_d >= 0 && sw_out_d >= 0 )); then
    local sw_dt_s
    sw_dt_s=$(awk -v ms="$sw_dt_ms" 'BEGIN {printf "%.3f", ms / 1000.0}')
    zram_json=$("$BENCH_DIR/analyze-media.py" zram_thrash "$sw_in_d" "$sw_out_d" "$sw_dt_s" "$psi_m10" "$zram_cur" 2>/dev/null || echo 'null')
    zram_json=$(sanitize_json "$zram_json" "null")
    if [[ "$zram_json" != "null" ]]; then
      printf '%s\n' "$zram_json" > "$WORKDIR/zram_last.json" 2>/dev/null || true
      if [[ "$(echo "$zram_json" | jq -r '.zram_thrash_risk // false')" == "true" ]]; then
        printf '%s\n' "$zram_json" > "$WORKDIR/zram_worst.json" 2>/dev/null || true
      fi
    fi
  fi
  local hud_decoded
  hud_decoded=$(echo "$guest_raw" | jq -r '.hud_b64 // ""' | base64 -d 2>/dev/null || true)
  fps_json="null"
  if [[ -n "$hud_decoded" ]]; then
    fps_json=$(printf '%s' "$hud_decoded" | "$BENCH_DIR/analyze-media.py" hud_fps - 20 "$dc_b64" "$ft_b64" 2>/dev/null || true)
  fi
  fps_json=$(sanitize_json "$fps_json" "null")
  cal_json=$(read_cal_fidelity_json "$PROFILE" 2>/dev/null || echo "null")
  uma_tax_cur=$(echo "$cal_json" | jq -r '.uma_vram_tax_mb // empty' 2>/dev/null || true)
  [[ -n "$uma_tax_cur" ]] || uma_tax_cur="${UMA_VRAM_TAX_MB:-0}"
  dev_ram_cur=$(( ${QEMU_RAM_MB:-0} + ${uma_tax_cur%.*} ))
  local proc_cpu_cur input_fds_cur zram_cal_cur cma_cal_cur
  proc_cpu_cur=$(echo "$guest_raw" | jq -r '.proc_cpu_pct // -1')
  input_fds_cur=$(echo "$guest_raw" | jq -r '.input_fds_open // -1')
  zram_cal_cur=$(echo "$cal_json" | jq -r '.zram_mb // -1' 2>/dev/null || echo -1)
  cma_cal_cur=$(echo "$cal_json" | jq -r '.cma_total_mb // 0' 2>/dev/null || echo 0)
  glstats_json="null"
  if [[ -n "$gls_b64" ]]; then
    glstats_json=$("$BENCH_DIR/analyze-media.py" glstats "$gls_b64" "$mem_avail_cur" "$uma_tax_cur" "$dev_ram_cur" 1 "${MALI_CORE:-}" "$zram_cal_cur" "$cma_cal_cur" "$input_fds_cur" 2>/dev/null || echo 'null')
    [[ -n "$glstats_json" ]] || glstats_json="null"
  fi
  if [[ "$fps_json" == "null" && -n "$vkcsv_b64" ]]; then
    fps_json=$(printf '%s' "$vkcsv_b64" | base64 -d 2>/dev/null | "$BENCH_DIR/analyze-media.py" vk_overlay_fps - 20 2>/dev/null || echo 'null')
    [[ -n "$fps_json" ]] || fps_json="null"
  fi
  if [[ "$fps_json" == "null" && "$glstats_json" != "null" ]]; then
    fps_json=$("$BENCH_DIR/analyze-media.py" vk_glstats_fps "$glstats_json" 2>/dev/null || echo 'null')
    [[ -n "$fps_json" ]] || fps_json="null"
  fi
  # Capture post-warmup QMP info jit checkpoint once frames >= 120 to separate startup Mono JIT from gameplay SMC
  if [[ ! -f "$WORKDIR/jit_gameplay.json" && "$glstats_json" != "null" ]]; then
    local _gframes
    _gframes=$(echo "$glstats_json" | jq -r '.frames // 0' 2>/dev/null || echo 0)
    if (( _gframes >= 120 )); then
      "$BENCH_DIR/analyze-media.py" qmp_jit "$WORKDIR/qmp.sock" > "$WORKDIR/jit_gameplay.json" 2>/dev/null || rm -f "$WORKDIR/jit_gameplay.json"
    fi
  fi
  est_hw_json=$("$BENCH_DIR/analyze-media.py" hw_fps_est "$fps_json" "$cal_json" "${DISPLAY_REFRESH:-60}" "${MALI_CORE:-}" "null" "$glstats_json" "$proc_cpu_cur" 2>/dev/null || echo 'null')
  [[ -n "$est_hw_json" ]] || est_hw_json="null"
  encode_frame_b64 "$WORKDIR" "$WORKDIR/frame.png" "$frame_mode"
  audio_json=$("$BENCH_DIR/analyze-media.py" audio "$WORKDIR/audio.wav" 2.5 2>/dev/null || echo '{}')
  local vid_quick="null"
  if [[ -s "$WORKDIR/frame.png" ]]; then
    vid_quick=$("$BENCH_DIR/analyze-media.py" video "$WORKDIR/frame.png" "-" "$DISPLAY_WIDTH" "$DISPLAY_HEIGHT" 2>/dev/null || echo 'null')
    vid_quick=$(sanitize_json "$vid_quick" "null")
  fi
  cont_peers=$(detect_core_contention_json 2>/dev/null || echo '[]')
  local hints_json
  hints_json=$("$BENCH_DIR/analyze-media.py" remediation "$glstats_json" "$io_json" "null" "$audio_json" "null" "$vid_quick" "$zram_json" 2>/dev/null || echo '[]')
  [[ -n "$hints_json" ]] || hints_json="[]"
  if [[ "$(echo "$cont_peers" | jq 'length')" -gt 0 ]]; then
    hints_json=$(echo "$hints_json" | jq '. + [{code:"CPU_CORE_CONTENTION", action:"Another active unpaused accurate session overlaps physical host cores (e.g. rgvitapro-rocknix + tsps-spruce on cores 4..7); pass freeze_on_think=true or close the peer session for repeatable FPS/p99."}]')
  fi

  echo "$guest_raw" | jq \
    --arg sid "$sid" \
    --arg prof "$PROFILE" \
    --arg dev "$DEVICE_NAME" \
    --arg cfw "$CFW_NAME" \
    --arg slot "$SLOT" \
    --arg log_delta "$delta_txt" \
    --arg fmime "$FRAME_MIME" \
    --rawfile frame "$WORKDIR/frame.b64" \
    --argjson audio "$audio_json" \
    --argjson fps "$fps_json" \
    --argjson gls "$glstats_json" \
    --argjson iost "$io_json" \
    --argjson zram "$zram_json" \
    --argjson est_hw "$est_hw_json" \
    --argjson hints "$hints_json" \
    --argjson peers "$cont_peers" \
    'del(.delta_b64, .hud_b64, .dc_b64, .ft_b64, .gls_b64, .vkcsv_b64, .io_rb_d, .io_ri_d, .io_dt_ms, .sw_in_d, .sw_out_d, .sw_dt_ms, .psi_mem_some10) + {session_id: $sid, profile: $prof, device: $dev, cfw: $cfw, slot: ($slot|tonumber), fps_hud: $fps, gl_stats: $gls, io_streaming: $iost, zram_thrashing: $zram, estimated_hw_fps: $est_hw, audio_live: $audio, log_delta: $log_delta, frame_mime: $fmime, frame_b64: $frame} + (if ($hints|length) > 0 then {remediation_hints: $hints} else {} end) + (if ($peers|length) > 0 then {cpu_contention_warning: true, cpu_contention_peers: $peers} else {} end)'
}

