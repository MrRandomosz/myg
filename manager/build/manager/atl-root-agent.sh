#!/bin/sh
# ATL WebOS Root Edition companion. Invoked through Homebrew Channel root exec or /var/lib/webosbrew/init.d.
# Deliberately does not change governors, CPU frequencies, OOM scores, mounts, signed images or system partitions.
set -u
umask 077

SELF=$0
# Resolve the init.d symlink so the real application root is found when invoked during boot.
while [ -L "$SELF" ]; do
    SELF_DIR=$(CDPATH= cd -- "$(dirname -- "$SELF")" 2>/dev/null && pwd -P) || exit 1
    LINK=$(readlink "$SELF" 2>/dev/null) || break
    case "$LINK" in /*) SELF=$LINK ;; *) SELF=$SELF_DIR/$LINK ;; esac
done
SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$SELF")" 2>/dev/null && pwd -P) || exit 1
APP_ROOT=$(dirname -- "$SCRIPT_DIR")
# When called from the manager IPK, the Android apps sit beside the manager app.
# The persistent copy uses the recorded path instead of guessing from /var/lib/webosbrew.
APPS_ROOT=$(dirname -- "$APP_ROOT")
APP_PREFIX=io.github.sarahahzub.webosatl.app.
STATE=/var/lib/webosbrew/atl-webos-enhanced
INIT=/var/lib/webosbrew/init.d
HOOK=$INIT/50-atl-webos-enhanced
HELPER=$STATE/atl-root-agent.sh
APPS_ROOT_FILE=$STATE/apps-root
MANAGER_ROOT_FILE=$STATE/manager-root
PIDFILE=$STATE/agent.pid
LOG=$STATE/agent.log
if [ -r "$APPS_ROOT_FILE" ]; then
    saved_apps_root=$(cat "$APPS_ROOT_FILE" 2>/dev/null)
    case "$saved_apps_root" in /*) APPS_ROOT=$saved_apps_root ;; esac
fi
if [ -r "$MANAGER_ROOT_FILE" ]; then
    saved_manager_root=$(cat "$MANAGER_ROOT_FILE" 2>/dev/null)
    case "$saved_manager_root" in /*) APP_ROOT=$saved_manager_root ;; esac
fi

say() { printf '%s\n' "$*"; }
fail() { log_event "error: $1"; say 'ATLROOT_OK=0'; say "message=$1"; exit 1; }

log_event() {
    [ -d "$STATE" ] || return 0
    if [ -f "$LOG" ]; then
        size=$(wc -c < "$LOG" 2>/dev/null || echo 0)
        case "$size" in *[!0-9]*|'') size=0 ;; esac
        if [ "$size" -gt 262144 ]; then
            tail -c 131072 "$LOG" > "$LOG.tmp" 2>/dev/null && mv -f "$LOG.tmp" "$LOG"
        fi
    fi
    printf '%s %s\n' "$(date '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date)" "$*" >> "$LOG" 2>/dev/null || true
    chmod 600 "$LOG" 2>/dev/null || true
}

is_root() { [ "$(id -u 2>/dev/null)" = 0 ]; }

read_setting() {
    file=$1 key=$2 default=$3
    value=$(sed -n "s/^${key}=//p" "$file" 2>/dev/null | head -n 1)
    [ -n "$value" ] && printf '%s' "$value" || printf '%s' "$default"
}

agent_running() {
    [ -r "$PIDFILE" ] || return 1
    pid=$(cat "$PIDFILE" 2>/dev/null)
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    kill -0 "$pid" 2>/dev/null || return 1
    [ -r "/proc/$pid/cmdline" ] || return 1
    cmd=$(tr '\000' ' ' < "/proc/$pid/cmdline" 2>/dev/null)
    case "$cmd" in *"$HELPER"*' daemon'*) return 0 ;; *) return 1 ;; esac
}

stop_agent() {
    if agent_running; then
        pid=$(cat "$PIDFILE" 2>/dev/null)
        kill "$pid" 2>/dev/null || true
        count=0
        while kill -0 "$pid" 2>/dev/null && [ "$count" -lt 5 ]; do sleep 1; count=$((count + 1)); done
        # Re-check the command line before SIGKILL in case the PID was reused after the daemon exited.
        if agent_running && [ "$(cat "$PIDFILE" 2>/dev/null)" = "$pid" ]; then
            kill -9 "$pid" 2>/dev/null || true
        fi
    fi
    rm -f "$PIDFILE"
    log_event 'root supervisor stopped'
}

start_agent() {
    mkdir -p "$STATE" "$INIT" || fail 'cannot create Homebrew Channel state directory'
    if agent_running; then return 0; fi
    rm -f "$PIDFILE"
    # Detach all standard streams: the root-exec Luna call must return immediately.
    [ -x "$HELPER" ] || fail 'persistent root helper is missing'
    nohup /bin/sh "$HELPER" daemon </dev/null >/dev/null 2>&1 &
    sleep 1
    if agent_running; then
        log_event 'root supervisor started'
        return 0
    fi
    fail 'root supervisor did not start'
}

install_hook() {
    mkdir -p "$INIT" "$STATE" || fail 'cannot create init.d directory'
    if [ -e "$HOOK" ] || [ -L "$HOOK" ]; then
        if [ -L "$HOOK" ] || [ ! -f "$HOOK" ] || ! grep -q '^# ATL WebOS Root Edition hook$' "$HOOK" 2>/dev/null; then
            fail 'the ATL startup-hook path is occupied by another file; refusing to replace it'
        fi
    fi
    chown 0:0 "$STATE" 2>/dev/null || fail 'cannot set root ownership on ATL state directory'
    chmod 700 "$STATE" 2>/dev/null || fail 'cannot secure ATL root state directory'
    [ -r "$SELF" ] || fail 'packaged root helper is not readable'

    # Do not execute privileged code from the developer app directory at boot. Copy the signed-package
    # payload into a root-owned, non-app-writable directory, then point a plain run-parts script at it.
    tmp=$HELPER.tmp
    cp "$SELF" "$tmp" || fail 'cannot stage persistent root helper'
    chown 0:0 "$tmp" 2>/dev/null || { rm -f "$tmp"; fail 'cannot set root ownership on persistent helper'; }
    chmod 700 "$tmp" || { rm -f "$tmp"; fail 'cannot secure persistent root helper'; }
    mv -f "$tmp" "$HELPER" || fail 'cannot activate persistent root helper'

    tmp=$APPS_ROOT_FILE.tmp
    printf '%s\n' "$APPS_ROOT" > "$tmp" || fail 'cannot save ATL apps directory'
    chown 0:0 "$tmp" 2>/dev/null || { rm -f "$tmp"; fail 'cannot set root ownership on ATL path config'; }
    chmod 600 "$tmp" || { rm -f "$tmp"; fail 'cannot secure ATL path config'; }
    mv -f "$tmp" "$APPS_ROOT_FILE" || fail 'cannot activate ATL path config'

    tmp=$MANAGER_ROOT_FILE.tmp
    printf '%s\n' "$APP_ROOT" > "$tmp" || fail 'cannot save ATL manager directory'
    chown 0:0 "$tmp" 2>/dev/null || { rm -f "$tmp"; fail 'cannot set root ownership on manager path config'; }
    chmod 600 "$tmp" || { rm -f "$tmp"; fail 'cannot secure manager path config'; }
    mv -f "$tmp" "$MANAGER_ROOT_FILE" || fail 'cannot activate manager path config'

    # Stage the run-parts hook in the private state directory, not in the root-executable init.d directory.
    tmp=$STATE/hook.tmp
    {
        printf '%s\n' '#!/bin/sh' '# ATL WebOS Root Edition hook' \
            'exec /bin/sh /var/lib/webosbrew/atl-webos-enhanced/atl-root-agent.sh boot'
    } > "$tmp" || fail 'cannot stage ATL boot hook'
    chown 0:0 "$tmp" 2>/dev/null || { rm -f "$tmp"; fail 'cannot set root ownership on boot hook'; }
    chmod 755 "$tmp" || { rm -f "$tmp"; fail 'cannot secure ATL boot hook'; }
    mv -f "$tmp" "$HOOK" || fail 'cannot activate ATL boot hook'
    log_event 'root startup hook installed'
}

remove_hook() {
    if [ -e "$HOOK" ] || [ -L "$HOOK" ]; then
        [ ! -L "$HOOK" ] && [ -f "$HOOK" ] && grep -q '^# ATL WebOS Root Edition hook$' "$HOOK" 2>/dev/null || \
            fail 'the ATL startup-hook path is not owned by ATL; refusing to remove it'
        rm -f "$HOOK" || fail 'cannot remove ATL startup hook'
    fi
}

cpu_cores() {
    n=$(grep -c '^processor[[:space:]]*:' /proc/cpuinfo 2>/dev/null || true)
    [ -n "$n" ] || n=$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo '?')
    printf '%s' "$n"
}

memory_mb() {
    awk '/^MemTotal:/ {printf "%d", $2/1024; exit}' /proc/meminfo 2>/dev/null
}

# MemAvailable includes reclaimable page cache. If the kernel does not expose it, auto reclaim is disabled.
memory_available_mb() {
    awk '/^MemAvailable:/ {printf "%d", $2/1024; found=1} END {if (!found) exit 1}' /proc/meminfo 2>/dev/null
}

thermal_max_millic() {
    max=0
    for f in /sys/class/thermal/thermal_zone*/temp; do
        [ -r "$f" ] || continue
        v=$(cat "$f" 2>/dev/null)
        case "$v" in ''|*[!0-9-]*) continue ;; esac
        # Do not guess when a sensor exports an unscaled or implausible value.
        [ "$v" -ge 1000 ] 2>/dev/null || continue
        [ "$v" -le 150000 ] 2>/dev/null || continue
        [ "$v" -gt "$max" ] && max=$v
    done
    [ "$max" -gt 0 ] || return 1
    printf '%s' "$max"
}

thermal_c() {
    max=0
    for f in /sys/class/thermal/thermal_zone*/temp; do
        [ -r "$f" ] || continue
        v=$(cat "$f" 2>/dev/null)
        case "$v" in ''|*[!0-9-]*) continue ;; esac
        [ "$v" -gt 0 ] 2>/dev/null || continue
        # Most Linux thermal drivers report milli-degrees C. Ignore implausible/unscaled sensor values.
        [ "$v" -le 150000 ] 2>/dev/null || continue
        [ "$v" -gt "$max" ] && max=$v
    done
    if [ "$max" -gt 0 ]; then awk -v v="$max" 'BEGIN {printf "%.1f C", v/1000}' ; else printf 'not exposed'; fi
}

gpu_devices() {
    found=
    for f in /dev/dri/card* /dev/mali*; do [ -e "$f" ] && found="$found ${f##*/}"; done
    [ -n "$found" ] && printf '%s' "${found# }" || printf 'not exposed'
}

governors() {
    found=
    for f in /sys/devices/system/cpu/cpufreq/policy*/scaling_governor; do
        [ -r "$f" ] || continue
        value=$(cat "$f" 2>/dev/null)
        [ -n "$value" ] && found="$found $value"
    done
    [ -n "$found" ] && printf '%s' "${found# }" || printf 'not exposed'
}

status() {
    is_root || fail 'Homebrew Channel did not grant root privileges'
    hook=absent; [ -f "$HOOK" ] && grep -q '^# ATL WebOS Root Edition hook$' "$HOOK" 2>/dev/null && hook=installed
    agent=stopped; agent_running && agent=running
    say 'ATLROOT_OK=1'
    say 'available=1'
    say "message=Root execution is available"
    say "hook=$hook"
    say "agent=$agent"
    say "cpu_cores=$(cpu_cores)"
    say "mem_total_mb=$(memory_mb)"
    say "thermal_c=$(thermal_c)"
    say "gpu=$(gpu_devices)"
    say "governors=$(governors)"
    say "last_event=$(tail -n 1 "$LOG" 2>/dev/null | cut -c1-240)"
    if command -v renice >/dev/null 2>&1 || { command -v busybox >/dev/null 2>&1 && busybox renice --help >/dev/null 2>&1; }; then
        say "renice=available"
    else
        say "renice=unavailable"
    fi
}

# Read process metadata after the final ')' in /proc/PID/stat, avoiding spaces in comm.
app_pid_for() {
    app_dir=$1
    run_dir=$app_dir/run
    log_file=$run_dir/nr.log
    [ -r "$log_file" ] || return 1
    pid=$(tail -n 40 "$log_file" 2>/dev/null | sed -n 's/.*ATL pid \([0-9][0-9]*\).*/\1/p' | tail -n 1)
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    [ -r "/proc/$pid/cmdline" ] || return 1
    expected=$app_dir/app.apk
    tr '\000' '\n' < "/proc/$pid/cmdline" 2>/dev/null | grep -F -x -q "$expected" || return 1
    printf '%s' "$pid"
}

# Return only the xdgshim PID launched by this app. The launcher logs it and the executable path is checked
# before any signal is sent, so an unrelated process or a recycled PID is never targeted.
shim_pid_for() {
    app_dir=$1
    log_file=$app_dir/run/nr.log
    [ -r "$log_file" ] || return 1
    pid=$(tail -n 80 "$log_file" 2>/dev/null | sed -n 's/.*window helper pid \([0-9][0-9]*\).*/\1/p' | tail -n 1)
    case "$pid" in ''|*[!0-9]*) return 1 ;; esac
    [ -r "/proc/$pid/cmdline" ] || return 1
    exe=$(readlink "/proc/$pid/exe" 2>/dev/null) || return 1
    expected=$APP_ROOT/bin/xdgshim
    case "$exe" in "$expected"|"$expected (deleted)") ;; *) return 1 ;; esac
    app_id=${app_dir##*/}
    socket=/tmp/xdg/wayland-$(printf '%s' "$app_id" | tr . -)
    tr '\000' '\n' < "/proc/$pid/cmdline" 2>/dev/null | grep -F -x -q "$socket" || return 1
    printf '%s' "$pid"
}

process_start_ticks() {
    # Field 22 in /proc/PID/stat. Strip through the final ')' because comm may contain spaces.
    sed 's/^.*) //' "/proc/$1/stat" 2>/dev/null | awk '{print $20}'
}

hidden_app() {
    shim=$1/run/shim.log
    previous=$shim.1
    [ -r "$shim" ] || [ -r "$previous" ] || return 1
    # Logs are append-only and rotate. Read the previous segment first, then the current one,
    # and reset state at each per-launch marker so a stale minimize event cannot hide a new app.
    state=$( { [ -r "$previous" ] && tail -n 500 "$previous"; [ -r "$shim" ] && tail -n 500 "$shim"; } 2>/dev/null | awk '
        /ATL shim session start/ { session=1; state="visible"; next }
        session && /window minimized/ { state="hidden" }
        session && /window shown again|window restored/ { state="shown" }
        END { if (session) print state; else print "legacy" }')
    case "$state" in
        hidden) return 0 ;;
        shown|visible) return 1 ;;
        *)
            # Compatibility fallback for pre-migration/custom launchers without session markers.
            last=$(tail -n 100 "$shim" 2>/dev/null | grep -E 'window minimized|window shown again|window restored' | tail -n 1)
            case "$last" in *'window minimized'*) return 0 ;; *) return 1 ;; esac
            ;;
    esac
}

tune_pid() {
    pid=$1 nice=$2
    [ -d "/proc/$pid/task" ] || return 0
    for task in /proc/"$pid"/task/[0-9]*; do
        [ -d "$task" ] || continue
        tid=${task##*/}
        # Avoid resetting an already-correct value every five seconds. /proc stat fields after comm begin
        # with state; the 17th such field is nice (Linux stat field 19).
        current=$(sed 's/^.*) //' "/proc/$tid/stat" 2>/dev/null | awk '{print $17}')
        [ "$current" = "$nice" ] && continue
        # Only nice values are touched; no scheduler policy, affinity, clocks or OOM controls.
        if command -v renice >/dev/null 2>&1; then
            renice -n "$nice" -p "$tid" >/dev/null 2>&1 || true
        elif command -v busybox >/dev/null 2>&1; then
            busybox renice -n "$nice" -p "$tid" >/dev/null 2>&1 || true
        fi
    done
}

supervise_once() {
    reclaimed=0
    available=$(memory_available_mb 2>/dev/null || true)
    thermal=$(thermal_max_millic 2>/dev/null || true)
    for app_dir in "$APPS_ROOT"/$APP_PREFIX*; do
        [ -d "$app_dir/run" ] || continue
        app_id=${app_dir##*/}
        settings=$app_dir/run/settings.conf
        profile=$(read_setting "$settings" ROOT_SCHED system)
        background=$(read_setting "$settings" BACKGROUND close)
        case "$profile" in
            performance) target=-2 ;;
            eco) target=3 ;;
            balanced) target=-1 ;;
            adaptive)
                # Adaptive is deliberately a niceness policy, not a frequency/governor override.
                # Unknown sensors choose Balanced rather than assuming the SoC is cool.
                case "$thermal" in ''|*[!0-9]*) target=-1 ;;
                    *) if [ "$thermal" -ge 85000 ]; then target=3
                       elif [ "$thermal" -ge 78000 ]; then target=-1
                       else target=-2; fi ;;
                esac
                ;;
            system|*) target=0 ;;
        esac
        pid=$(app_pid_for "$app_dir") || continue
        if hidden_app "$app_dir"; then
            case "$background" in
                keep) target=6 ;;
                auto)
                    target=6
                    # Only reclaim one explicitly opted-in, hidden app per pass, and only below
                    # 96 MB MemAvailable. A missing MemAvailable metric disables this feature.
                    if [ "$reclaimed" -eq 0 ] && [ -n "$available" ] && [ "$available" -le 96 ] 2>/dev/null; then
                        shim_pid=$(shim_pid_for "$app_dir" 2>/dev/null || true)
                        if [ -n "$shim_pid" ] && kill -0 "$shim_pid" 2>/dev/null; then
                            start_ticks=$(process_start_ticks "$shim_pid")
                            case "$start_ticks" in ''|*[!0-9]*) start_ticks=unknown ;; esac
                            marker=$STATE/auto-reclaim-$app_id
                            identity=$shim_pid:$start_ticks
                            previous=$(cat "$marker" 2>/dev/null || true)
                            if [ "$previous" != "$identity" ] && kill -TERM "$shim_pid" 2>/dev/null; then
                                printf '%s\n' "$identity" > "$marker" 2>/dev/null || true
                                chmod 600 "$marker" 2>/dev/null || true
                                log_event "auto reclaim: requested graceful close for hidden $app_id (available=${available}MB, shim=$shim_pid)"
                                reclaimed=1
                                break
                            fi
                        fi
                    fi
                    ;;
            esac
        fi
        tune_pid "$pid" "$target"
    done
}

daemon() {
    is_root || exit 1
    mkdir -p "$STATE" || exit 1
    echo $$ > "$PIDFILE"
    log_event 'root supervisor daemon active'
    trap 'log_event "root supervisor exiting"; rm -f "$PIDFILE"' EXIT HUP INT TERM
    while { [ -f "$HOOK" ] && grep -q '^# ATL WebOS Root Edition hook$' "$HOOK" 2>/dev/null; } || [ "${ATL_ROOT_FOREGROUND:-0}" = 1 ]; do
        supervise_once
        sleep 5
    done
    rm -f "$PIDFILE"
}


usb_exec() {
    is_root || fail 'Homebrew Channel did not grant root privileges'
    mount_path=${2:-}
    case "$mount_path" in /tmp/usb/*/*) ;; *) fail 'USB mount path is outside /tmp/usb' ;; esac
    rest=${mount_path#/tmp/usb/}
    dev=${rest%%/*}
    part=${rest#*/}
    case "$dev:$part" in *[!A-Za-z0-9._:-]*|*/*|:|:*) fail 'invalid USB mount path' ;; esac
    [ -d "$mount_path" ] && [ ! -L "$mount_path" ] || fail 'USB mount point is not a real directory'
    canonical=$(CDPATH= cd -- "$mount_path" 2>/dev/null && pwd -P) || fail 'cannot resolve USB mount point'
    [ "$canonical" = "$mount_path" ] || fail 'USB mount point resolves outside its expected path'
    entry=$(awk -v p="$mount_path" '$2 == p { print $3 " " $4 }' /proc/mounts | tail -n 1)
    [ -n "$entry" ] || fail 'path is not a mounted USB partition'
    fstype=${entry%% *}
    opts=${entry#* }
    case "$fstype" in vfat|exfat|ntfs|ntfs3|fuseblk|ext2|ext3|ext4) ;; *) fail "unsupported USB filesystem: $fstype" ;; esac
    case ",$opts," in *,noexec,*)
        mount -o remount,exec "$mount_path" >/dev/null 2>&1 || fail 'could not enable execution on this USB mount'
        ;;
    esac
    probe="$mount_path/.atl-root-exec-probe-$$"
    printf '%s\n' '#!/bin/sh' 'exit 0' > "$probe" || fail 'cannot write USB execution probe'
    chmod 700 "$probe" 2>/dev/null || true
    "$probe" >/dev/null 2>&1 || { rm -f "$probe"; fail 'USB filesystem still blocks execution after remount' ; }
    rm -f "$probe"
    log_event "USB execution enabled on $mount_path ($fstype)"
    say 'ATLROOT_OK=1'
    say 'message=USB execution enabled on the selected mount only'
}

case "${1:-boot}" in
    usb-exec)
        usb_exec "$@"
        ;;
    status)
        status
        ;;
    install|enable)
        is_root || fail 'Homebrew Channel did not grant root privileges'
        install_hook
        start_agent
        say 'ATLROOT_OK=1'
        say 'message=Root startup integration installed and supervisor started'
        ;;
    disable)
        is_root || fail 'Homebrew Channel did not grant root privileges'
        remove_hook
        log_event 'root integration disabled'
        stop_agent
        say 'ATLROOT_OK=1'
        say 'message=Root supervisor stopped and boot hook removed'
        ;;
    uninstall)
        is_root || fail 'Homebrew Channel did not grant root privileges'
        remove_hook
        log_event 'root integration removed'
        stop_agent
        rm -rf "$STATE"
        say 'ATLROOT_OK=1'
        say 'message=ATL root integration removed; ATL apps were not changed'
        ;;
    daemon)
        daemon
        ;;
    boot)
        # Homebrew Channel run-parts invokes this hook without arguments.
        is_root || exit 1
        start_agent
        ;;
    *)
        fail 'unsupported root helper action'
        ;;
esac
