#!/bin/bash
# Exact-unit activation controls. Native commands are shell recording functions,
# so neither a PATH mistake nor an absolute executable can reach a supervisor.
set -euo pipefail
TEST_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
. "$TEST_DIR/../claudlobby/_runtime_scripts/supervisor.sh"
T="$(mktemp -d "${TMPDIR:?}/activation-supervisor.XXXXXX")"; trap 'rm -rf "$T"' EXIT
TRACE="$T/trace"; : > "$TRACE"
DELAY_UNLOAD="$T/delay-unload"; DELAY_ON_BOOTOUT=0; QUERY_FAIL_ON_BOOTOUT=0; REPLACE_ON_BOOTOUT=0
EXIT_TIMEOUT=""  # launchctl print reports none unless a test sets one
file="$T/worker.service"; target=worker.service; : > "$file"
CALLER_RC=0; QUERY_FAIL=0; FAIL_ACTION=""; SHADOW=0; TEST_MANAGER=Aqua; JOB_PID=600
enabled=enabled; load=loaded; active=active; group=/user.slice/worker.service
STOP_SETTLE=0; SETTLE_FILE="$T/settle-count"
old_enabled=enabled; launched=1
# The stand-ins read the unit's state from the variables above by name, so a local
# of the same name in the code under test would hide it.
systemctl() {
    [ "$1" = --user ]; shift
    if [ "$1" = show ]; then
        if [ "$2" = --property=KillMode,KillSignal,SendSIGKILL ]; then
            printf 'KillMode=%s\nKillSignal=15\nSendSIGKILL=yes\n' "${JOB_KILL_MODE:-control-group}"
            return
        fi
        [ "$QUERY_FAIL" = 0 ] || return 7
        local fragment="$file"
        [ "$load" != masked ] || fragment="${MASK_FRAGMENT:-/dev/null}"
        if [ "$active" = deactivating ] && [ -f "$SETTLE_FILE" ]; then
            pending=$(cat "$SETTLE_FILE")
            pending=$((pending - 1)); printf '%s' "$pending" > "$SETTLE_FILE"
            [ "$pending" -gt 0 ] || active=inactive
        fi
        [ -z "${SHOWS:-}" ] || printf 'show\n' >> "$SHOWS"
        local reported_group="$group"  # none once systemd has collected the unit
        [ -z "${COLLECTED:-}" ] || [ ! -e "$COLLECTED" ] || reported_group=""
        printf 'Id=%s\nLoadState=%s\nActiveState=%s\nSubState=%s\nUnitFileState=%s\nFragmentPath=%s\nControlGroup=%s\nMainPID=%s\nControlPID=%s\n' \
            "$target" "$load" "$active" "${sub:-running}" "$enabled" "$fragment" "$reported_group" "${main_pid:-0}" "${control_pid:-0}"
        return
    fi
    printf '%s\n' "$*" >> "$TRACE"
    [ "$1" != "$FAIL_ACTION" ] || return 9
    case "$1" in
        mask) if [ "$SHADOW" = 0 ]; then load=masked; enabled=masked-runtime; fi ;;
        stop) if [ "$STOP_SETTLE" -gt 0 ]; then active=deactivating; else active="${STOP_RESULT:-inactive}"; fi ;;
        unmask) load=loaded; enabled="$old_enabled"; rm -f "${XDG_RUNTIME_DIR:-$T/no-runtime}/systemd/user/$target" ;;
        start) active=active; [ "$2" != --no-block ] || active=activating ;;
        disable)  # what a stop can leave: a failed unit, processes, an unreadable state
            active="${STOP_RESULT:-inactive}"; group="${STOP_GROUP-$group}"
            main_pid="${STOP_MAIN_PID-${main_pid:-0}}"; control_pid="${STOP_CONTROL_PID-${control_pid:-0}}"
            QUERY_FAIL="${STOP_QUERY_FAIL:-$QUERY_FAIL}" ;;
        enable|restart) active=active ;;
        reset-failed) [ "$active" != failed ] || active=inactive ;;
        daemon-reload) ;;
        *) return 98 ;;
    esac
}
launchctl() {
    case "$1" in
        manageruid) printf '501\n' ;;
        managername) printf '%s\n' "$TEST_MANAGER" ;;
        print)
            printf '%s = {\n\tproperties = runatload | inferred program\n' "$2"
            [ -z "$EXIT_TIMEOUT" ] || printf '\texit timeout = %s\n' "$EXIT_TIMEOUT"
            printf '}\n' ;;
        list)
            [ "$QUERY_FAIL" = 0 ] || return 7
            printf 'PID\tStatus\tLabel\n799\t0\tcom.apple.Terminal\n'
            if [ -f "$DELAY_UNLOAD" ]; then
                local pending
                pending=$(cat "$DELAY_UNLOAD")
                if [ "$pending" -gt 0 ]; then
                    printf '%s' "$((pending - 1))" > "$DELAY_UNLOAD"
                    printf '%s\t0\t%s\n' "$JOB_PID" "${target##*/}"
                    return
                fi
            fi
            [ "$launched" = 0 ] || printf '%s\t0\t%s\n' "$JOB_PID" "${target##*/}"
            ;;
        bootout|bootstrap)
            printf '%s\n' "$*" >> "$TRACE"
            [ "$1" != "$FAIL_ACTION" ] || return 9
            if [ "$1" = bootout ]; then
                launched=0
                QUERY_FAIL="$QUERY_FAIL_ON_BOOTOUT"
                if [ "$REPLACE_ON_BOOTOUT" = 1 ]; then
                    printf 'changed' > "$installed_unit"
                fi
                if [ "$DELAY_ON_BOOTOUT" -gt 0 ]; then
                    printf '%s' "$DELAY_ON_BOOTOUT" > "$DELAY_UNLOAD"
                fi
            else launched=1; fi
            ;;
        *) return 98 ;;
    esac
}
python3() { return "$CALLER_RC"; }
expect() {
    local want="$1" rc=0; shift
    "$@" || rc=$?
    [ "$rc" = "$want" ] || { printf 'FAIL: expected rc %s, got %s: %s\n' "$want" "$rc" "$*"; exit 1; }
}
unchanged() { [ ! -s "$TRACE" ] || { cat "$TRACE"; exit 1; }; }
_OS=Linux
saved=$(svc_activation_snapshot "$file" "$target")
[ "$saved" = 'enabled loaded active' ]
CALLER_RC=1; expect 1 svc_activation_pause "$file" "$target" "$saved"; unchanged
CALLER_RC=3; expect 3 svc_activation_pause "$file" "$target" "$saved"; unchanged
CALLER_RC=0; QUERY_FAIL=1; expect 3 svc_activation_pause "$file" "$target" "$saved"; unchanged
QUERY_FAIL=0; SHADOW=1
expect 3 svc_activation_pause "$file" "$target" "$saved"
[ "$(cat "$TRACE")" = 'mask --runtime worker.service' ]  # no stop after an ineffective mask
: > "$TRACE"; SHADOW=0; FAIL_ACTION=mask
expect 9 svc_activation_pause "$file" "$target" "$saved"
[ "$(cat "$TRACE")" = 'mask --runtime worker.service' ]
: > "$TRACE"; FAIL_ACTION=""
mv "$file" "$file.parked"  # enrollment owner, not the adapter, parks the file
expect 0 svc_activation_pause "$file" "$target" "$saved"
expect 3 svc_activation_resume "$file" "$target" "$saved"
mv "$file.parked" "$file"
expect 0 svc_activation_resume "$file" "$target" "$saved"
[ "$(cat "$TRACE")" = "$(printf 'mask --runtime worker.service\nstop worker.service\nunmask --runtime worker.service\nstart worker.service')" ]
[ -f "$file" ]
# The exact timer may remain deactivating briefly after a successful stop.
file="$T/settling.timer"; target=settling.timer; : > "$file"; : > "$TRACE"
enabled=enabled; old_enabled=enabled; load=loaded; active=active; group=""
saved=$(svc_activation_snapshot "$file" "$target")
STOP_SETTLE=3
printf 3 > "$SETTLE_FILE"
expect 0 svc_activation_pause "$file" "$target" "$saved"
[ "$(cat "$SETTLE_FILE")" -le 0 ]
rm "$SETTLE_FILE"
STOP_SETTLE=0
# Parking its service first leaves the stopped, masked timer failed ("Unit to
# trigger vanished"). Only that exact timer's failure is reset, then verified.
file="$T/vanished.timer"; target=vanished.timer; : > "$file"; : > "$TRACE"
enabled=enabled; old_enabled=enabled; load=loaded; active=active; group=""
saved=$(svc_activation_snapshot "$file" "$target")
STOP_RESULT=failed
expect 0 svc_activation_pause "$file" "$target" "$saved"
[ "$(cat "$TRACE")" = "$(printf 'mask --runtime vanished.timer\nstop vanished.timer\nreset-failed vanished.timer')" ]
[ "$load:$active" = masked:inactive ]
load=loaded; enabled=enabled; active=active; : > "$TRACE"; FAIL_ACTION=reset-failed
expect 9 svc_activation_pause "$file" "$target" "$saved"  # a failed reset still refuses
FAIL_ACTION=""
# A service left failed after stop is never reset; pause refuses.
file="$T/vanished.service"; target=vanished.service; : > "$file"; : > "$TRACE"
load=loaded; enabled=enabled; active=active; group=/user.slice/vanished.service
saved=$(svc_activation_snapshot "$file" "$target")
expect 3 svc_activation_pause "$file" "$target" "$saved" 2>/dev/null
if grep -q reset-failed "$TRACE"; then echo 'FAIL: service failure was reset' >&2; exit 1; fi
# Only owner-declared timer services may clear a terminal failed marker.
load=loaded; enabled=enabled; old_enabled=enabled; active=failed; main_pid=0; control_pid=0; : > "$TRACE"
expect 0 svc_activation_pause "$file" "$target" 'enabled loaded inactive' "$$" timer-owned
[ "$(cat "$TRACE")" = "$(printf 'mask --runtime vanished.service\nstop vanished.service\nreset-failed vanished.service')" ]
[ "$load:$active" = masked:inactive ]
expect 0 svc_activation_resume "$file" "$target" 'enabled loaded inactive'
if grep -q '^start ' "$TRACE"; then echo 'FAIL: failed timer job replayed' >&2; exit 1; fi
load=loaded; enabled=enabled; active=failed; main_pid=42; : > "$TRACE"
expect 3 svc_activation_pause "$file" "$target" 'enabled loaded inactive' "$$" timer-owned 2>/dev/null
if grep -q reset-failed "$TRACE"; then echo 'FAIL: live producer failure reset' >&2; exit 1; fi
main_pid=0; control_pid=42; load=loaded; enabled=enabled; : > "$TRACE"
expect 3 svc_activation_pause "$file" "$target" 'enabled loaded inactive' "$$" timer-owned 2>/dev/null
if grep -q reset-failed "$TRACE"; then echo 'FAIL: live control failure reset' >&2; exit 1; fi
control_pid=0; load=loaded; enabled=enabled; active=failed; FAIL_ACTION=reset-failed; : > "$TRACE"
expect 9 svc_activation_pause "$file" "$target" 'enabled loaded inactive' "$$" timer-owned
FAIL_ACTION=""
STOP_RESULT=""
# Frozen bot ownership closes the private server behind the mask, before the
# blocking unit stop. Generic services never receive this capability.
(
    file="$T/worker.service"; target=worker.service
    load=loaded; enabled=enabled; active=active; main_pid=0; control_pid=0
    group=/user.slice/worker.service; STOP_RESULT=failed
    svc_activation_stop_private_server() {
        [ "$load" = masked ] && [ "$*" = "$T/bot worker $T retired" ] || return 3
        [ "${PRIVATE_UNKNOWN:-0}" = 0 ] || return 3
        printf 'private-server retired\n' >> "$TRACE"
    }
    _svc_cgroup_members() { [ "${CHILD_UNKNOWN:-0}" = 0 ] || return 3; printf '%s' "${CHILDREN:-}"; }
    : > "$TRACE"
    expect 0 svc_activation_pause "$file" "$target" 'enabled loaded active' "$$" bot-owned "$T/bot" worker "$T" 2> "$T/bot-failed.err"
    [ "$(cat "$TRACE")" = "$(printf 'mask --runtime worker.service\nprivate-server retired\nstop worker.service\nreset-failed worker.service')" ]
    grep -q 'raw state masked failed MainPID=0 ControlPID=0' "$T/bot-failed.err"
    load=loaded; enabled=enabled; active=active; STOP_RESULT=inactive; : > "$TRACE"
    expect 0 svc_activation_pause "$file" "$target" 'enabled loaded active' "$$" bot-owned "$T/bot" worker "$T"
    [ "$(cat "$TRACE")" = "$(printf 'mask --runtime worker.service\nprivate-server retired\nstop worker.service')" ]
    # Between two tries of a start that is turned away, the unit is masked and stopped too: that ends its tries.
    load=loaded; enabled=enabled; active=activating; sub=auto-restart; group=""; STOP_RESULT=inactive; : > "$TRACE"
    expect 0 svc_activation_pause "$file" "$target" 'enabled loaded active' "$$" bot-owned "$T/bot" worker "$T"
    [ "$(cat "$TRACE")" = "$(printf 'mask --runtime worker.service\nprivate-server retired\nstop worker.service')" ]
    [ "$load $active" = 'masked inactive' ]
    sub=""; group=/user.slice/worker.service; STOP_RESULT=failed
    for refusal in main control children unknown mask reset foreign private; do
        load=loaded; enabled=enabled; active=active; main_pid=0; control_pid=0
        CHILDREN=""; CHILD_UNKNOWN=0; PRIVATE_UNKNOWN=0; FAIL_ACTION=""; SHADOW=0; : > "$TRACE"
        label=worker
        case "$refusal" in
            main) main_pid=42 ;;
            control) control_pid=42 ;;
            children) CHILDREN=42 ;;
            unknown) CHILD_UNKNOWN=1 ;;
            mask) SHADOW=1 ;;
            reset) FAIL_ACTION=reset-failed ;;
            foreign) label=foreign ;;
            private) PRIVATE_UNKNOWN=1 ;;
        esac
        rc=3; [ "$refusal" != reset ] || rc=9
        expect "$rc" svc_activation_pause "$file" "$target" 'enabled loaded active' "$$" bot-owned "$T/bot" "$label" "$T" 2>/dev/null
        case "$refusal" in reset) ;; *) if grep -q reset-failed "$TRACE"; then exit 1; fi ;; esac
        case "$refusal" in mask|foreign|private) if grep -q 'private-server\|^stop ' "$TRACE"; then exit 1; fi ;; esac
    done
)
# Live bot.conf identity must still match the frozen socket before a kill.
mkdir -p "$T/identity-bot"
printf 'BOT_SERVICE=foreign\n' > "$T/identity-bot/bot.conf"
expect 3 svc_activation_stop_private_server "$T/identity-bot" worker "$T" retired
# An inactive, disabled timer stays inactive and disabled after restoration.
file="$T/worker.timer"; target=worker.timer; : > "$file"; : > "$TRACE"
enabled=disabled; old_enabled=disabled; load=loaded; active=inactive; group=""
saved=$(svc_activation_snapshot "$file" "$target")
expect 0 svc_activation_pause "$file" "$target" "$saved"
expect 0 svc_activation_resume "$file" "$target" "$saved"
[ "$(cat "$TRACE")" = "$(printf 'mask --runtime worker.timer\nstop worker.timer\nunmask --runtime worker.timer')" ]

# A queued auto-restart has no current process, but caller ancestry still
# requires a kernel cgroup proof against this exact unit name.
file="$T/worker.service"; target=worker.service; load=loaded; enabled=enabled
active=activating; sub=auto-restart; group=""; main_pid=0; control_pid=0
CALLER_RC=0; expect 0 svc_activation_assert_external "$file" "$target"
CALLER_RC=1; expect 1 svc_activation_assert_external "$file" "$target"
CALLER_RC=0; main_pid=42; expect 3 svc_activation_assert_external "$file" "$target"
main_pid=0; sub=running; expect 3 svc_activation_assert_external "$file" "$target"
sub=failed; active=failed; expect 0 svc_activation_assert_external "$file" "$target"
quiet=$(svc_activation_quiet "$file" "$target")
[ "$quiet" = $'inactive\tno-cgroup-witness' ]
main_pid=42; expect 3 svc_activation_quiet "$file" "$target"
main_pid=0
active=inactive; sub=""

mkdir -p "$T/loop-source" "$T/loop-installed" "$T/loop-bot"
loop_source="$T/loop-source/worker.service"
loop_installed="$T/loop-installed/worker.service"
printf 'owned loop\n' > "$loop_source"; cp "$loop_source" "$loop_installed"
file="$loop_installed"; target=worker.service; active=activating; sub=auto-restart
group=""; main_pid=0; control_pid=0; CALLER_RC=1; : > "$TRACE"
expect 3 svc_bot_disenroll_exact "$loop_source" "$loop_installed" "$target" "$T/loop-bot" worker "$T"
[ -f "$loop_installed" ] && [ ! -s "$TRACE" ]
CALLER_RC=0
loop_result=$(svc_bot_disenroll_exact "$loop_source" "$loop_installed" "$target" "$T/loop-bot" worker "$T")
[ "$loop_result" = effect-attempted ] && [ ! -e "$loop_installed" ]
[ "$(cat "$TRACE")" = "$(printf 'disable --now worker.service\ndaemon-reload')" ]
: > "$TRACE"; active=failed; sub=failed
expect 0 svc_bot_enroll_exact "$loop_source" "$loop_installed" "$target"
[ -f "$loop_installed" ]
[ "$(cat "$TRACE")" = "$(printf 'daemon-reload\nreset-failed worker.service\nenable --now worker.service')" ]
# A start that is only asked for does not wait, however the unit was found.
for found in inactive failed active; do
    load=loaded; active="$found"; sub="$found"; : > "$TRACE"
    expect 0 svc_bot_enroll_exact "$loop_source" "$loop_installed" "$target" "$T/loop-bot" operator ask
    case "$found" in
        inactive) asked='enable --now --no-block worker.service' ;;
        failed) asked=$(printf 'reset-failed worker.service\nenable --now --no-block worker.service') ;;
        active) asked=$(printf 'enable worker.service\nrestart --no-block worker.service') ;;
    esac
    [ "$(grep -v daemon-reload "$TRACE")" = "$asked" ] || { echo "FAIL: ask, $found: $(cat "$TRACE")"; exit 1; }
done

# A stop that leaves the unit failed resets it before it removes the file. The
# unit's processes are looked for in the cgroup it had before the stop, which
# systemd reports only while a process is in it.
(
    file="$loop_installed"; target=worker.service; CALLER_RC=0
    STOP_TRACE=$(printf 'disable --now worker.service\ndaemon-reload')
    RESET_TRACE=$(printf 'disable --now worker.service\nreset-failed worker.service\ndaemon-reload')
    ENDED_TRACE=$(printf 'disable --now worker.service\nprivate-server retired')
    # tmux leaves its socket file behind, so the stop's last step asks once more.
    LIVE_TRACE=$(printf 'disable --now worker.service\nprivate-server retired\nreset-failed worker.service\ndaemon-reload\nprivate-server retired')
    server="$T/tmux-$(id -u)/worker"; mkdir -p "${server%/*}"
    _svc_cgroup_members() {
        [ -z "$LEFT_UNKNOWN" ] || return 3
        case "$1" in
            /user.slice/worker.service) printf '%s' "$LEFT" ;;
            /user.slice/other.service) ;;  # empty
            *) return 3 ;;
        esac
    }
    disenroll() {
        : > "$TRACE"
        svc_bot_disenroll_exact "$loop_source" "$loop_installed" "$target" "$T/loop-bot" worker "$T" > "$T/stop.out"
    }
    nothing_left() {  # the next stop leaves no process, and its state can be read
        STOP_GROUP=""; STOP_MAIN_PID=""; STOP_CONTROL_PID=""; LEFT=""; LEFT_UNKNOWN=""; STOP_QUERY_FAIL=""; QUERY_FAIL=0
        SERVER_ENDED=""; SERVER_REFUSES=0; EXITS_IN=""; STARTED_AGAIN=""; rm -f "$server"
    }
    # The bot's tmux server refuses SERVER_REFUSES times, as one that is exiting
    # does, and its session's processes go EXITS_IN seconds after it has ended.
    # Only the wait's own pauses move the clock, one second each.
    svc_activation_stop_private_server() {
        [ "$*" = "$T/loop-bot worker $T retired" ] || return 3
        [ "$SERVER_REFUSES" = 0 ] || { SERVER_REFUSES=$((SERVER_REFUSES - 1)); return 3; }
        printf 'private-server retired\n' >> "$TRACE"; SERVER_ENDED=1
        [ "$EXITS_IN" != 0 ] || LEFT=""
    }
    sleep() {
        SECONDS=$((SECONDS + 1))
        [ -z "$SERVER_ENDED" ] || EXITS_IN=$((EXITS_IN - 1))
        [ "$EXITS_IN" != 0 ] || LEFT=""
        [ -z "$STARTED_AGAIN" ] || active=activating
    }
    begin() {  # ACTIVE SUB MAIN_PID CONTROL_PID: the unit as the stop finds it
        cp "$loop_source" "$loop_installed"; load=loaded; enabled=enabled; STOP_RESULT=failed; nothing_left
        active="$1"; sub="$2"; main_pid="$3"; control_pid="$4"; group=/user.slice/worker.service
        [ "$1" != failed ] || group=""
    }
    live_session() {  # EXITS_IN: a unit that failed after its session was up
        begin failed failed 0 0; group=/user.slice/worker.service; STOP_GROUP="$group"; LEFT=$'42\n43'; EXITS_IN="$1"
        (cd "${server%/*}" && command python3 -c 'import socket; socket.socket(socket.AF_UNIX).bind("worker")')
        [ -S "$server" ] || { echo 'FAIL: the test made no socket'; exit 1; }
    }
    finished() {  # TRACE: the stop made exactly these calls, and the unit file is gone
        [ "$(cat "$TRACE")" = "$1" ] || { echo "FAIL: the stop made these calls: $(tr '\n' ',' < "$TRACE")"; exit 1; }
        [ ! -e "$loop_installed" ] || { echo 'FAIL: the stop left the unit file'; exit 1; }
    }
    refused() {  # CASE TRACE WHY: the stop made exactly these calls, said why, and the unit file stays
        [ "$(cat "$TRACE")" = "$2" ] || { echo "FAIL: $1: $(cat "$TRACE")"; exit 1; }
        cmp "$loop_source" "$loop_installed"
        [ "$(cat "$T/stop.out")" = "effect-attempted
refused: worker.service was stopped, but 10 s later $3; its unit file is kept" ] \
            || { echo "FAIL: $1: $(cat "$T/stop.out")"; exit 1; }
    }
    begin activating start-pre 0 42; expect 0 disenroll
    finished "$RESET_TRACE"
    begin failed failed 0 0; expect 0 disenroll
    finished "$RESET_TRACE"
    begin active running 42 0; STOP_RESULT=inactive; expect 0 disenroll
    finished "$STOP_TRACE"
    # A session that is still exiting after a clean stop is no refusal here.
    begin active running 42 0; STOP_RESULT=inactive; LEFT=$'42\n43'; STOP_GROUP=/user.slice/worker.service
    expect 0 disenroll
    finished "$STOP_TRACE"
    # No ExecStop runs for a unit that failed after its session was up. The stop
    # ends that session's tmux server itself, and waits for its processes to go.
    for exits_in in 0 1 6; do
        live_session "$exits_in"; expect 0 disenroll "a failed unit whose session still runs, gone $exits_in s after its server"
        finished "$LIVE_TRACE"
    done
    live_session 1; SERVER_REFUSES=2; expect 0 disenroll 'a server that was already exiting'
    finished "$LIVE_TRACE"
    # With a process left, or a state that cannot be read, nothing is reset and
    # the file stays. The step says why, and the next stop finishes.
    for left in cgroup main control unread-cgroup other-cgroup unread-state; do
        begin activating start-pre 0 42; STOP_GROUP=/user.slice/worker.service
        case "$left" in
            cgroup) LEFT=$'42\n43'; why='it still has processes: 42 43' ;;
            main) STOP_MAIN_PID=44; LEFT=44; why='it still has processes: 44' ;;
            control) STOP_CONTROL_PID=42; LEFT=$'42\n43'; why='it still has processes: 42 43' ;;
            unread-cgroup) LEFT_UNKNOWN=1; why='its processes cannot be read' ;;
            other-cgroup) STOP_GROUP=/user.slice/other.service; why='its processes cannot be read' ;;
            unread-state) STOP_QUERY_FAIL=1; why='its state cannot be read' ;;
        esac
        expect 3 disenroll "$left" 2>/dev/null
        refused "$left" 'disable --now worker.service' "$why"
        case "$left" in
            cgroup) expect 3 disenroll "$left, still there" 2>/dev/null; cmp "$loop_source" "$loop_installed" ;;
        esac
        nothing_left; expect 0 disenroll "$left, then gone"
        finished "$RESET_TRACE"
    done
    # The same for a session that outlasts the wait, a tmux server that cannot
    # be ended, and a unit that something started again during the wait.
    live_session 99; expect 3 disenroll 'a session that stays' 2>/dev/null
    refused 'a session that stays' "$ENDED_TRACE" 'it still has processes: 42 43'
    live_session 0; SERVER_REFUSES=99; expect 3 disenroll 'a server that stays' 2>/dev/null
    refused 'a server that stays' 'disable --now worker.service' 'its tmux server cannot be ended'
    live_session 99; STARTED_AGAIN=1; expect 3 disenroll 'started again' 2>/dev/null
    refused 'started again' "$ENDED_TRACE" 'it reads activating'
    rm -f "$server"  # the macOS cases below use the same socket path
)

# systemd reports a runtime mask by its own link. Only this user's exact
# runtime link to /dev/null for the named target counts as masked.
export XDG_RUNTIME_DIR="$T/run"; mkdir -p "$XDG_RUNTIME_DIR/systemd/user" "$T/foreign-run"
file="$T/worker.service"; target=worker.service; load=masked; enabled=masked-runtime
active=inactive; sub=dead; group=""; old_enabled=enabled
MASK_FRAGMENT="$XDG_RUNTIME_DIR/systemd/user/worker.service"
ln -s "$file" "$MASK_FRAGMENT"
expect 3 svc_activation_snapshot "$file" "$target"
MASK_FRAGMENT="$T/foreign-run/worker.service"; ln -s /dev/null "$MASK_FRAGMENT"
expect 3 svc_activation_snapshot "$file" "$target"
MASK_FRAGMENT="$XDG_RUNTIME_DIR/systemd/user/worker.service"
rm "$MASK_FRAGMENT"; ln -s /dev/null "$MASK_FRAGMENT"
[ "$(svc_activation_snapshot "$file" "$target")" = 'masked-runtime masked inactive' ]
: > "$TRACE"; expect 0 svc_activation_resume "$file" "$target" 'enabled loaded active'
[ "$(cat "$TRACE")" = "$(printf 'unmask --runtime worker.service\nstart worker.service')" ]
# Residue: the restored higher-priority file loads, hiding a surviving runtime
# mask link. Only that exact link is removed; nothing is started.
ln -s /dev/null "$MASK_FRAGMENT"
[ "$(svc_activation_snapshot "$file" "$target")" = 'enabled loaded active' ]
: > "$TRACE"; [ "$(svc_activation_clear_runtime_mask "$file" "$target" 'enabled loaded active')" = removed ]
[ "$(cat "$TRACE")" = 'unmask --runtime worker.service' ] && [ ! -L "$MASK_FRAGMENT" ]
: > "$TRACE"; [ "$(svc_activation_clear_runtime_mask "$file" "$target" 'enabled loaded active')" = absent ]; unchanged
ln -s "$file" "$MASK_FRAGMENT"
expect 3 svc_activation_clear_runtime_mask "$file" "$target" 'enabled loaded active' 2>/dev/null; unchanged
expect 3 svc_activation_clear_runtime_mask "$file" "$target" 'masked-runtime masked inactive' 2>/dev/null; unchanged
rm "$MASK_FRAGMENT"
# Publication owns hidden-mask removal; start never starts over a surviving one.
ln -s /dev/null "$MASK_FRAGMENT"; active=inactive; : > "$TRACE"
expect 3 svc_activation_start "$file" "$target" 2>/dev/null
[ "$(cat "$TRACE")" = daemon-reload ] && [ -L "$MASK_FRAGMENT" ]
rm "$MASK_FRAGMENT"; : > "$TRACE"
[ "$(svc_activation_start "$file" "$target")" = start-requested ]
[ "$(cat "$TRACE")" = "$(printf 'daemon-reload\nstart worker.service')" ]
# Only asked for: systemd is told not to wait, and a unit that is still on its way up is no fault.
active=inactive; : > "$TRACE"
[ "$(svc_activation_start "$file" "$target" "" "" ask)" = start-requested ]
[ "$(cat "$TRACE")" = "$(printf 'daemon-reload\nstart --no-block worker.service')" ]
load=masked; enabled=masked-runtime; active=inactive; ln -s /dev/null "$MASK_FRAGMENT"
: > "$TRACE"; expect 0 svc_activation_resume "$file" "$target" 'enabled loaded active' "" "" ask
[ "$(cat "$TRACE")" = "$(printf 'unmask --runtime worker.service\nstart --no-block worker.service')" ]
[ "$active" = activating ]; active=active
unset MASK_FRAGMENT XDG_RUNTIME_DIR
# The abort reload helper only reloads the user manager; it is Linux-only.
: > "$TRACE"; expect 0 svc_activation_reload; [ "$(cat "$TRACE")" = daemon-reload ]
: > "$TRACE"; _OS=Darwin; expect 3 svc_activation_reload 2>/dev/null; unchanged; _OS=Linux

_OS=Darwin; file="$T/fleet.keepalive.plist"; target=gui/501/fleet.keepalive
: > "$file"; : > "$TRACE"
saved=$(svc_activation_snapshot "$file" "$target")
[ "$saved" = 'unchanged loaded active' ]
CALLER_RC=1; expect 1 svc_activation_pause "$file" "$target" "$saved"; unchanged
CALLER_RC=3; expect 3 svc_activation_pause "$file" "$target" "$saved"; unchanged
CALLER_RC=0; TEST_MANAGER=Background
expect 3 svc_activation_pause "$file" "$target" "$saved"; unchanged
TEST_MANAGER=Aqua; FAIL_ACTION=bootout
expect 9 svc_activation_pause "$file" "$target" "$saved"
[ "$launched" = 1 ]; : > "$TRACE"; FAIL_ACTION=""
expect 0 svc_activation_pause "$file" "$target" "$saved"
expect 0 svc_activation_resume "$file" "$target" "$saved"
[ "$(cat "$TRACE")" = "$(printf 'bootout %s\nbootstrap gui/501 %s' "$target" "$file")" ]
[ -f "$file" ]
# A successful bootout can remain visible briefly; wait for the exact target.
launched=1; : > "$TRACE"; DELAY_ON_BOOTOUT=2
saved=$(svc_activation_snapshot "$file" "$target")
expect 0 svc_activation_pause "$file" "$target" "$saved"
[ "$(cat "$DELAY_UNLOAD")" = 0 ]
[ "$(cat "$TRACE")" = "bootout $target" ]
# A job that never unloads still refuses, with the target named on stderr.
launched=1; : > "$TRACE"; DELAY_ON_BOOTOUT=99
saved=$(svc_activation_snapshot "$file" "$target")
if svc_activation_pause "$file" "$target" "$saved" 2> "$T/pause.err"; then
    echo 'FAIL: persistent loaded job passed pause' >&2; exit 1
fi
grep -Fq "$target did not unload after bootout" "$T/pause.err"
rm "$DELAY_UNLOAD"; DELAY_ON_BOOTOUT=0
launched=0; : > "$TRACE"; saved=$(svc_activation_snapshot "$file" "$target")
expect 0 svc_activation_pause "$file" "$target" "$saved"
expect 0 svc_activation_resume "$file" "$target" "$saved"; unchanged

# A detached manager has no loaded-job PID in launchctl's list. The exact
# inactive bot unit can be removed without booting out a running process,
# while the general activation ancestry guard remains strict.
mkdir -p "$T/generated" "$T/installed" "$T/bot"
source_unit="$T/generated/worker.plist"
installed_unit="$T/installed/worker.plist"
printf 'selected worker\n' > "$source_unit"
cp "$source_unit" "$installed_unit"
file="$installed_unit"; target=gui/501/worker; launched=1; JOB_PID=600; CALLER_RC=1
: > "$TRACE"
expect 3 svc_bot_disenroll_exact "$source_unit" "$installed_unit" "$target" "$T/bot" worker "$T"
[ -f "$installed_unit" ]; unchanged
JOB_PID=-; CALLER_RC=3
: > "$TRACE"
expect 3 svc_activation_assert_external "$installed_unit" "$target"
unchanged
# Acknowledgement alone cannot authorize removing the definition. Retain
# it if the target remains loaded or the next observation fails.
for mode in persistent unreadable; do
    launched=1; : > "$TRACE"
    case "$mode" in
        persistent) DELAY_ON_BOOTOUT=99 ;;
        unreadable) QUERY_FAIL_ON_BOOTOUT=1 ;;
    esac
    expect 3 svc_bot_disenroll_exact "$source_unit" "$installed_unit" "$target" "$T/bot" worker "$T"
    [ "$(cat "$TRACE")" = "bootout $target" ]
    cmp "$source_unit" "$installed_unit"
    rm -f "$DELAY_UNLOAD"; DELAY_ON_BOOTOUT=0; QUERY_FAIL_ON_BOOTOUT=0; QUERY_FAIL=0
done
launched=1; : > "$TRACE"; REPLACE_ON_BOOTOUT=1
expect 3 svc_bot_disenroll_exact "$source_unit" "$installed_unit" "$target" "$T/bot" worker "$T"
[ "$(cat "$TRACE")" = "bootout $target" ]
[ "$(cat "$installed_unit")" = changed ]
REPLACE_ON_BOOTOUT=0
cp "$source_unit" "$installed_unit"
launched=1; : > "$TRACE"; DELAY_ON_BOOTOUT=2
stop_output=$(svc_bot_disenroll_exact "$source_unit" "$installed_unit" "$target" "$T/bot" worker "$T")
[ "$stop_output" = effect-attempted ]
[ "$(cat "$DELAY_UNLOAD")" = 0 ]
rm "$DELAY_UNLOAD"; DELAY_ON_BOOTOUT=0
[ ! -e "$installed_unit" ]
[ "$(cat "$TRACE")" = "bootout $target" ]
JOB_PID=600; CALLER_RC=0
# A running job can take the whole exit timeout launchd reports to leave after
# bootout: start-bot.sh acts on SIGTERM only once its current command
# substitution returns, and launchd sends SIGKILL only after that timeout
# (#2713). Still loaded 3.5 s after bootout, within its 5 s, it is stopped.
cp "$source_unit" "$installed_unit"
launched=1; : > "$TRACE"; EXIT_TIMEOUT=5; DELAY_ON_BOOTOUT=35
stop_output=$(svc_bot_disenroll_exact "$source_unit" "$installed_unit" "$target" "$T/bot" worker "$T")
[ "$stop_output" = effect-attempted ]
[ "$(cat "$DELAY_UNLOAD")" = 0 ]
[ ! -e "$installed_unit" ]
[ "$(cat "$TRACE")" = "bootout $target" ]
# Still loaded once its exit timeout and one second more have passed: refused,
# and the definition stays.
cp "$source_unit" "$installed_unit"
launched=1; : > "$TRACE"; EXIT_TIMEOUT=1; DELAY_ON_BOOTOUT=99
if svc_bot_disenroll_exact "$source_unit" "$installed_unit" "$target" "$T/bot" worker "$T" \
        > /dev/null 2> "$T/disenroll.err"; then
    echo 'FAIL: a job loaded past its exit timeout passed disenroll' >&2; exit 1
fi
grep -Fq "$target did not unload after bootout" "$T/disenroll.err"
cmp "$source_unit" "$installed_unit"
rm -f "$DELAY_UNLOAD" "$installed_unit"; DELAY_ON_BOOTOUT=0; EXIT_TIMEOUT=""

# KillMode=process marks a bot unit inactive while the session it started is
# still exiting (#2227). Given settle seconds, the quiet check re-reads the
# cgroup it first saw, kept as the witness once systemd stops reporting it,
# until it empties. Processes left at the bound still refuse, any other refusal
# returns at once, and without settle seconds the cgroup is read exactly once.
_OS=Linux; file="$T/worker.service"; target=worker.service; : > "$file"
load=loaded; enabled=disabled; active=inactive; sub=dead; main_pid=0; control_pid=0
READS="$T/cgroup-reads"; LEFT="$T/members-left"; COLLECTED="$T/collected"; SHOWS="$T/shows"
_svc_cgroup_members() {
    printf '%s\n' "$1" >> "$READS"
    : > "$COLLECTED"  # from the second reading on, systemd reports no ControlGroup
    local left; left=$(cat "$LEFT")
    [ "$left" -gt 0 ] || return 0
    printf '%s' "$((left - 1))" > "$LEFT"
    printf '4242\n'
}
settle_case() { group=/user.slice/worker.service; printf '%s' "$1" > "$LEFT"; : > "$READS"; : > "$SHOWS"; rm -f "$COLLECTED"; }
settle_case 2
quiet=$(svc_activation_quiet "$file" "$target" "" 5)
[ "$quiet" = $'inactive\tcgroup-empty' ]
[ "$(sort -u "$READS")" = /user.slice/worker.service ] && [ "$(( $(wc -l < "$READS") ))" = 3 ]
settle_case 2
expect 3 svc_activation_quiet "$file" "$target" 2>"$T/quiet-err"
[ "$(( $(wc -l < "$READS") ))" = 1 ] && grep -q 'remaining cgroup members' "$T/quiet-err"
settle_case 100000; started=$(date +%s)
expect 3 svc_activation_quiet "$file" "$target" "" 1 2>"$T/quiet-err"
[ "$(( $(date +%s) - started ))" -ge 1 ] && [ "$(( $(wc -l < "$READS") ))" -gt 1 ]
grep -q 'remaining cgroup members after 1s' "$T/quiet-err"
settle_case 2; active=active
expect 3 svc_activation_quiet "$file" "$target" "" 5 2>/dev/null
[ ! -s "$READS" ] && [ "$(( $(wc -l < "$SHOWS") ))" = 1 ]
active=inactive
for bad in x -1 1.5 08 1000; do settle_case 0; expect 3 svc_activation_quiet "$file" "$target" "" "$bad"; done

# #2981: how many processes are still in a stopped unit's cgroup, which bot stop
# and the inventory name when the quiet check refuses. Only an inactive unit is
# counted, a unit systemd reports no cgroup for counts 0, and a cgroup that
# cannot be read, a unit still active, an unreadable unit and Darwin refuse.
_svc_cgroup_members() {
    printf '%s\n' "$1" >> "$READS"
    [ "$MEMBERS" != unreadable ] || return 3
    local n=0
    while [ "$n" -lt "$MEMBERS" ]; do printf '%s\n' "$((4240 + n))"; n=$((n + 1)); done
}
rm -f "$COLLECTED"; group=/user.slice/worker.service; : > "$READS"
MEMBERS=3; [ "$(svc_activation_cgroup_members "$file" "$target")" = 3 ]
[ "$(cat "$READS")" = /user.slice/worker.service ]
MEMBERS=1; [ "$(svc_activation_cgroup_members "$file" "$target")" = 1 ]
MEMBERS=0; [ "$(svc_activation_cgroup_members "$file" "$target")" = 0 ]
rm -f "$file"; load=not-found; MEMBERS=2  # the shape bot stop leaves: no file, still listed
[ "$(svc_activation_cgroup_members "$file" "$target")" = 2 ]
: > "$file"; load=loaded
group=""; MEMBERS=3; : > "$READS"
# One test a line: under set -e, a failed first test of an && list fails nothing (#2995).
[ "$(svc_activation_cgroup_members "$file" "$target")" = 0 ]
[ ! -s "$READS" ]
group=/user.slice/worker.service; MEMBERS=unreadable
expect 3 svc_activation_cgroup_members "$file" "$target"
MEMBERS=3; active=active; expect 3 svc_activation_cgroup_members "$file" "$target"
active=inactive; QUERY_FAIL=1; expect 3 svc_activation_cgroup_members "$file" "$target"
QUERY_FAIL=0
# Darwin has no cgroup, so the count refuses there before any read, even for a job
# launchd reads as stopped, which the state reader itself would answer (#2995).
_OS=Darwin; file="$T/fleet.worker.plist"; target=gui/501/fleet.worker; launched=0; : > "$file"
[ "$(svc_activation_snapshot "$file" "$target")" = 'unchanged unloaded inactive' ]
expect 3 svc_activation_cgroup_members "$file" "$target"
_OS=Linux; file="$T/worker.service"; target=worker.service
unset -f _svc_cgroup_members; COLLECTED=""; SHOWS=""

# Exercise the actual membership predicates with observed-data fixtures; only
# kernel reads are replaced. No real process ownership or service is queried.
unset -f python3
python3 - "$TEST_DIR/../claudlobby/_runtime_scripts/supervisor-caller.py" <<'PY'
import importlib.util
from pathlib import Path
import sys
from unittest.mock import patch
spec = importlib.util.spec_from_file_location('caller', sys.argv[1])
module = importlib.util.module_from_spec(spec); spec.loader.exec_module(module)
with patch.object(module, 'ancestry', return_value=[100, 600]):
    assert module.main('launchd', '100', '600:600 799') == 1
    assert module.main('launchd', '100', '799:600 799') == 0
    assert module.main('launchd', '100', '-:799') == 3
    with patch.object(Path, 'read_text', return_value='0::/user.slice/worker.service/child\n'):
        assert module.main('cgroup', '100', '/user.slice/worker.service') == 1
        assert module.main('cgroup', '100', '/user.slice/work') == 0
        assert module.main('unit', '100', 'worker.service') == 1
        assert module.main('unit', '100', 'other.service') == 0
        assert module.main('unit', '100', '../worker.service') == 3
    with patch.object(Path, 'read_text', return_value='0::/user.slice/worker\\x2dother.service\n'):
        assert module.main('unit', '100', 'worker-other.service') == 3
    with patch.object(Path, 'read_text', side_effect=OSError('unreadable')):
        assert module.main('cgroup', '100', '/user.slice/worker.service') == 3
print('PASS: activation ordering, refusal, restoration and membership contracts')
PY

# Exact job stop keeps generated/installed bytes for the Python owner to
# remove only after process/cgroup/socket witnesses are proved quiet.
python3() {
    # The policy parser reads stdin; its double must drain the producer too.
    if [ "${1:-}" = -I ]; then cat >/dev/null; fi
    return "$CALLER_RC"
}
# Verify the policy double consumes a shared input descriptor even when the
# producer wins the pipe race; otherwise a tiny printf can hide the defect.
printf 'policy fixture input\n' > "$T/policy-input"
exec 9< "$T/policy-input"
python3 -I -c fixture-policy <&9
remaining=$(cat <&9)
exec 9<&-
[ -z "$remaining" ]

_OS=Linux; CALLER_RC=0; QUERY_FAIL=0; FAIL_ACTION=""; SHADOW=0
file="$T/scoped-job.service"; target=scoped-job.service
source="$T/generated/scoped-job.service"; mkdir -p "${source%/*}"
printf 'owned\n' > "$file"; cp "$file" "$source"
enabled=enabled; load=loaded; active=active; group=/user.slice/scoped-job.service
main_pid=0; control_pid=0; sub=running
: > "$TRACE"
output=$(svc_job_stop_exact "$source" "$file" "$target" 0)
[ "$output" = $'effect-attempted\nstopped' ]
[ "$(cat "$TRACE")" = 'disable --now scoped-job.service' ]
[ -f "$file" ] && [ -f "$source" ]
: > "$TRACE"; printf 'foreign\n' > "$source"
expect 3 svc_job_stop_exact "$source" "$file" "$target" 0
[ ! -s "$TRACE" ]
cp "$file" "$source"; JOB_KILL_MODE=process
expect 3 svc_job_stop_exact "$source" "$file" "$target" 0
[ ! -s "$TRACE" ]; JOB_KILL_MODE=control-group
CALLER_RC=1
expect 3 svc_job_stop_exact "$source" "$file" "$target" 0
[ ! -s "$TRACE" ]; CALLER_RC=0

_OS=Darwin; TEST_MANAGER=Aqua; launched=1; JOB_PID=600
file="$T/scoped-job.plist"; source="$T/generated/scoped-job.plist"; target=gui/501/scoped-job
printf 'owned\n' > "$file"; cp "$file" "$source"; : > "$TRACE"
expect 3 svc_job_stop_exact "$source" "$file" "$target" 601
[ ! -s "$TRACE" ]
output=$(svc_job_stop_exact "$source" "$file" "$target" 600)
[ "$output" = $'effect-attempted\nstopped' ]
[ "$(cat "$TRACE")" = 'bootout gui/501/scoped-job' ]
[ -f "$file" ] && [ -f "$source" ]
# Public stop must observe the same delayed unload as activation pause.
launched=1; : > "$TRACE"; DELAY_ON_BOOTOUT=2
output=$(svc_job_stop_exact "$source" "$file" "$target" 600)
[ "$output" = $'effect-attempted\nstopped' ]
[ "$(cat "$DELAY_UNLOAD")" = 0 ] || { echo 'FAIL: public stop returned before unload'; exit 1; }
[ "$(cat "$TRACE")" = 'bootout gui/501/scoped-job' ]
[ -f "$file" ] && [ -f "$source" ]
# A persistent loaded job or failed observation retains both definitions and
# reports an attempted effect, without another bootout or a success marker.
for failure in loaded observation; do
    launched=1; QUERY_FAIL=0; : > "$TRACE"; rm -f "$DELAY_UNLOAD"
    DELAY_ON_BOOTOUT=99; QUERY_FAIL_ON_BOOTOUT=0
    [ "$failure" != observation ] || QUERY_FAIL_ON_BOOTOUT=1
    rc=0
    output=$(svc_job_stop_exact "$source" "$file" "$target" 600 2> "$T/job-stop.err") || rc=$?
    [ "$rc" = 3 ] && [ "$output" = effect-attempted ]
    [ "$(cat "$TRACE")" = 'bootout gui/501/scoped-job' ]
    [ -f "$file" ] && [ -f "$source" ]
    if [ "$failure" = loaded ]; then
        grep -Fq "$target did not unload after bootout" "$T/job-stop.err"
    else
        grep -Fq "$target state after bootout" "$T/job-stop.err"
    fi
done
printf 'scoped job stop adapter: passed\n'
