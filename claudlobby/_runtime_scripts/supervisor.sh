#!/bin/bash
# Remaining watchdog, session and throwaway bot teardown operations.
# Managed supervision and updates use the Python systemd and launchd adapters.
# Exact selected operations receive frozen installed paths and targets from
# the Python owner; they never derive identity from mutable bot.conf.
#
# Sourced by lib-common.sh immediately after detect_os runs, so every verb
# below uses the same OS selection. Exact readers refuse ambiguous ownership;
# mutation callers additionally enforce selected-release admission.
#
# keepalive.sh and spin-down-bot.sh still use these shell actions.
#   svc_unit_name <bot_dir>       — BOT_SERVICE, or the pre-rename BOT_NAME
#                                    fallback while a unit/plist by that name
#                                    exists; prints the bare label.
#   svc_is_registered <bot_dir> [loaded_label]
#                                  — rc 0/1: is a unit/plist installed. An
#                                    explicit label uses the caller's sourced
#                                    bot.conf snapshot, including empty.
#   svc_kick <bot_dir> [...]      — restart/kickstart; SVC_KICK_SELECTED=0
#                                    and rc 2 if no branch applies. A selected
#                                    action preserves native status (also 2).
#                                    The caller owns a no-target fallback.
#   svc_disenroll <bot_dir>       — removes supervision + the tmux server the
#                                    unit/plist cannot hook.
#
# Every verb resolves the OS through $_OS (set by detect_os). An OS neither
# Linux nor Darwin invokes no external binary and reports the fact in the
# shape each verb defines. svc_is_registered returns 1 and svc_kick returns 2.
#
# bash 3.2 safe (tests/test_bash_parse.py covers claudlobby/_runtime_scripts/): no apostrophes inside
# $( ), printf '%s' for values, and every probing external call guarded with
# `|| true` where "not found" is a state, not an error — mirroring exactly
# which calls carry that guard in the source they were moved from. Action
# calls preserve their own status explicitly. Callers capture it to distinguish
# selection from failure, then restore their unguarded ERR/errexit boundary;
# capture must never turn a failed action into a second startup attempt.
#
# The default is a parameter expansion, not `$(cd "$(dirname ...)" && pwd)`:
# that idiom forks a subshell on every source, and lib-common.sh (which
# sources this file on hot paths) already assigns the variable from its own
# forkless derivation before the source line, so in the normal case this
# expansion never fires at all. It stays for a DIRECT source of this file.
case "${_SUPERVISOR_LIB_DIR:-}" in
    "")
        case "${BASH_SOURCE[0]}" in
            */*) _SUPERVISOR_LIB_DIR="${BASH_SOURCE[0]%/*}" ;;
            *)   _SUPERVISOR_LIB_DIR="." ;;
        esac
        ;;
esac

# svc_unit_name <bot_dir>
# The shared label resolver. svc_is_registered builds on it;
# svc_kick and svc_disenroll read BOT_SERVICE inline, as the code they were
# moved from did. BOT_SERVICE is
# the source of truth; when it is unset (or explicitly empty — bot_conf_get's
# ${val:-$default} treats both the same), the pre-rename fallback is BOT_NAME,
# but ONLY while a unit/plist by that bare name is actually installed —
# keepalive.sh's restart_bot_service carries the identical fallback shape.
# Always rc 0: an unresolved label is a valid answer (the empty string), not
# a failure — callers that need a boolean ask svc_is_registered instead.
svc_unit_name() {
    local bot_dir="${1:?Usage: svc_unit_name <bot_dir>}"
    local label
    label="$(bot_conf_get "$bot_dir" BOT_SERVICE "")"
    if [ -n "$label" ]; then
        printf '%s' "$label"
        return 0
    fi
    local bot_name
    bot_name="$(bot_conf_get "$bot_dir" BOT_NAME "")"
    [ -n "$bot_name" ] || return 0
    case "$_OS" in
        Linux)
            [ -f "$HOME/.config/systemd/user/$bot_name.service" ] && printf '%s' "$bot_name"
            ;;
        Darwin)
            [ -f "$HOME/Library/LaunchAgents/$bot_name.plist" ] && printf '%s' "$bot_name"
            ;;
    esac
    return 0
}

# svc_is_registered <bot_dir>
# rc 0 = a unit/plist is installed for the resolved label; rc 1 otherwise
# (including an unresolved label, or an OS this adapter does not recognize).
svc_is_registered() {
    local bot_dir="${1:?Usage: svc_is_registered <bot_dir>}"
    local label
    if [ "$#" -ge 2 ]; then label="$2"; else label="$(svc_unit_name "$bot_dir")"; fi
    [ -n "$label" ] || return 1
    case "$_OS" in
        Linux)  [ -f "$HOME/.config/systemd/user/$label.service" ] ;;
        Darwin) [ -f "$HOME/Library/LaunchAgents/$label.plist" ] ;;
        *)      return 1 ;;
    esac
}

# svc_kick <bot_dir> [before_action_function [loaded_service [loaded_name]]]
# Resolve once, then announce before acting. With a callback, it owns output;
# without one, preserve the original printed-description contract. Explicit
# identity arguments are snapshots sourced by the caller, including an empty
# value. The one-argument API retains bot_conf_get parsing for direct users.
# SVC_KICK_SELECTED is a SAME-SHELL result: 0 means no target (rc 2), while 1
# means a target was selected, even if the callback or native command failed.
# In particular native rc 2 must never license an extra start-bot fallback.
svc_kick() {
    local bot_dir="${1:?Usage: svc_kick <bot_dir>}"
    local before_action="${2:-}" bot_service bot_name desc target kind rc
    SVC_KICK_SELECTED=0
    if [ "$#" -ge 3 ]; then bot_service="$3"; else bot_service="$(bot_conf_get "$bot_dir" BOT_SERVICE "")"; fi
    if [ "$#" -ge 4 ]; then bot_name="$4"; else bot_name="$(bot_conf_get "$bot_dir" BOT_NAME "")"; fi
    if [ "$_OS" = "Linux" ] && [ -n "$bot_service" ] && [ -f "$HOME/.config/systemd/user/$bot_service.service" ]; then
        desc="systemctl --user restart $bot_service"
        target="$bot_service.service"; kind=systemd
    elif [ "$_OS" = "Linux" ] && { [ "$#" -ge 4 ] || [ -n "$bot_name" ]; } && [ -f "$HOME/.config/systemd/user/$bot_name.service" ]; then
        desc="systemctl --user restart $bot_name (pre-rename)"
        target="$bot_name.service"; kind=systemd
    elif [ "$_OS" = "Darwin" ] && [ -n "$bot_service" ] && [ -f "$HOME/Library/LaunchAgents/$bot_service.plist" ]; then
        desc="launchctl kickstart $bot_service"
        target="gui/$(id -u)/$bot_service"; kind=launchd
    else
        return 2
    fi
    SVC_KICK_SELECTED=1
    if [ -n "$before_action" ]; then
        "$before_action" "$desc" || return $?
    else
        printf '%s\n' "$desc" || return $?
    fi
    rc=0
    case "$kind" in
        systemd) _svc_noted_start "$bot_dir" "${CLAUDLOBBY_START_CAUSE:-}" systemctl --user restart "$target" || rc=$? ;;
        launchd) _svc_noted_start "$bot_dir" "${CLAUDLOBBY_START_CAUSE:-}" launchctl kickstart -k "$target" || rc=$? ;;
    esac
    return "$rc"
}

# svc_start_cause_note <bot_dir> <cause>
# A unit runs start-bot.sh with its own fixed environment, so the
# CLAUDLOBBY_START_CAUSE of whoever asked for the start never reaches it. The
# verb that starts the unit writes the cause, with this boot's ID
# (host_boot_id), into data/.start-cause just before its start call
# (_svc_noted_start), and start-bot.sh reads and removes it (start_cause_take).
# The boot-ID reader and the word check live in lib-common.sh, which the
# native adapter does not source, so the note loads it in a subshell
# (_svc_start_cause_write), as the other verbs that need it do. An empty cause
# writes nothing. A cause that is not one lowercase word, no boot ID, a
# lib-common.sh that does not load, or a write that fails is said on stderr and
# never stops the start: that start then records the cause it can prove, or
# unattributed.
svc_start_cause_note() {
    local rc=0
    [ -n "$2" ] || return 0
    _svc_start_cause_write "$1" "$2" || rc=$?
    if [ "$rc" -ne 0 ]; then
        printf 'start cause %s not recorded: lib-common.sh did not load (rc %s)\n' "$2" "$rc" >&2
    fi
    return 0
}

# The note itself, in a subshell that loads lib-common.sh (a no-op where it is
# already loaded). Every refusal is said here and returns 0, so a nonzero rc
# means the load itself failed: lib-common.sh exits when it cannot start.
_svc_start_cause_write() (
    local bot_dir="$1" cause="$2" boot
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    if ! _start_cause_word "$cause"; then
        printf 'start cause not recorded: %s is not one lowercase word\n' "$cause" >&2
        return 0
    fi
    boot=$(host_boot_id)
    if [ -z "$boot" ]; then
        printf 'start cause %s not recorded: no boot ID\n' "$cause" >&2
        return 0
    fi
    if ! { mkdir -p "$bot_dir/data" && printf '%s %s\n' "$cause" "$boot" >"$bot_dir/data/.start-cause"; } 2>/dev/null; then
        printf 'start cause %s not recorded in %s/data/.start-cause\n' "$cause" "$bot_dir" >&2
    fi
    return 0
)

# _svc_noted_start <bot_dir> <cause> <command...>
# Run the command that starts a bot's unit with CAUSE noted for its start-bot.sh
# just before it, and remove the note when that command fails, so a note never
# outlives a start that did not happen. An empty BOT_DIR or CAUSE runs the
# command alone. A note that cannot be removed is said on stderr. Returns the
# command's rc.
_svc_noted_start() {
    local bot_dir="$1" cause="$2" rc=0
    shift 2
    if [ -z "$bot_dir" ] || [ -z "$cause" ]; then
        "$@"
        return $?
    fi
    svc_start_cause_note "$bot_dir" "$cause"
    "$@" || rc=$?
    if [ "$rc" -ne 0 ] && ! rm -f "$bot_dir/data/.start-cause" 2>/dev/null; then
        printf 'start cause note left in %s/data/.start-cause after a failed start\n' "$bot_dir" >&2
    fi
    return "$rc"
}

# svc_disenroll <bot_dir> [log_function [loaded_service [launchctl_command]]]
# Supervision first, then the OS-independent private tmux teardown. No legacy
# BOT_NAME fallback: spin-down never had one. A callback receives the existing
# spin-down log text; absent a callback, preserve the adapter diagnostic voice.
# The production reaper passes /bin/launchctl explicitly, preserving its binary
# resolution. The optional command only scopes direct contract-test invocations;
# there is no host-global binary override.
svc_disenroll() {
    local bot_dir="${1:?Usage: svc_disenroll <bot_dir>}"
    local logger="${2:-}" label launchctl_command="${4:-launchctl}" message
    if [ "$#" -ge 3 ]; then label="$3"; else label="$(bot_conf_get "$bot_dir" BOT_SERVICE "")"; fi
    if [ -z "$label" ]; then
        if [ -n "$logger" ]; then
            "$logger" "BOT_SERVICE unset — no supervised unit to remove" || return $?
        else
            case "$_OS" in
                Linux) printf 'svc_disenroll: BOT_SERVICE unset for %s -- no supervised unit to remove\n' "$bot_dir" ;;
                Darwin) printf 'svc_disenroll: BOT_SERVICE unset for %s -- no supervised agent to remove\n' "$bot_dir" ;;
                *) printf 'svc_disenroll: unsupported OS (%s) -- skipping supervision leg\n' "$_OS" >&2 ;;
            esac
        fi
    else
        case "$_OS" in
            Linux)
                local ud="$HOME/.config/systemd/user"
                systemctl --user disable --now "$label.service" 2>/dev/null || true
                rm -f "$ud/$label.service" "$ud/default.target.wants/$label.service"
                systemctl --user daemon-reload 2>/dev/null || true
                systemctl --user reset-failed "$label.service" 2>/dev/null || true
                message="systemd user unit $label.service stopped + disabled + removed"
                ;;
            Darwin)
                "$launchctl_command" bootout "gui/$(id -u)/$label" 2>/dev/null || true
                rm -f "$HOME/Library/LaunchAgents/$label.plist"
                message="launchd agent $label booted out + plist removed"
                ;;
            *) message="unsupported OS ($_OS) — skipping supervision leg" ;;
        esac
        if [ -n "$logger" ]; then
            "$logger" "$message" || return $?
        elif [ "$_OS" = Linux ] || [ "$_OS" = Darwin ]; then
            printf '%s\n' "$message"
        else
            printf 'svc_disenroll: unsupported OS (%s) -- skipping supervision leg\n' "$_OS" >&2
        fi
    fi
    local sock
    sock="$(tmux_socket_for_bot "$bot_dir" 2>/dev/null)" || sock=""
    if [ -n "$sock" ]; then
        bot_tmux "$sock" kill-server 2>/dev/null || true
        [ -z "$logger" ] || "$logger" "tmux server -L $sock killed" || return $?
    else
        [ -z "$logger" ] || "$logger" "no resolvable tmux socket — skipping tmux leg" || return $?
    fi
    rm -f "$bot_dir/.tmux-env" 2>/dev/null || true
    return 0
}

# Only the shared startup bridge check still needs the runtime environment.
# Keep the token inside this shell and scope readiness to the observed pane PID.
svc_bot_bridge_ready() (
    local bot_dir="$1" expected="$2" pane="$4" token state
    export TMUX_TMPDIR="$3"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    token=$(resolve_bot_telegram_token "$bot_dir" 2>/dev/null || true)
    state=$(wait_bridge_ready_state "$bot_dir" 0 "$pane" "$token" "${bot_dir##*/}" "$expected") || return 1
    case "$state" in up|no_handle|no_token) return 0 ;; *) return 1 ;; esac
)

# svc_bot_fresh_handoff <bot_dir> <handoff file>
# What a start of this bot would do with that handoff in a fresh session:
# fresh_handoff_verdict's word and the handoff's age in seconds, tab between.
# By the bot's own settings, read as start-bot.sh reads them: bot.conf, then the
# .env files. bot.conf keeps a value that is there already, so the caller's are
# put aside: a manager's session carries its own.
svc_bot_fresh_handoff() (
    case "$1:$2" in /*:/*) ;; *) return 3 ;; esac
    unset RESUME_MAX_AGE_S SESSION_RESUME_COMMAND CLAUDE_CONFIG_DIR CLAUDE_CODE_PLUGIN_DIRS
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    BOT_DIR="$1"
    load_bot_conf "$1" >/dev/null || return 3
    source_env_tiered 2>/dev/null || true
    fresh_handoff_verdict "$2" "$1" || return 3
    printf '%s\t%s\n' "$_FRESH_HANDOFF" "$_FRESH_HANDOFF_AGE"
)

# svc_refused <bot_dir>
# Has Claude refused this bot's sign-in, with no tool call since? A tool call
# means Claude answered (claudlobby/claude_signin.py reads the record the same way).
svc_refused() {
    [ -f "$1/data/.signed-out" ] && [ ! "$1/data/.last-tool-call" -nt "$1/data/.signed-out" ]
}

# The sign-in restart requires the turn hooks and an empty, quiet box.
# Use the same reader as the native session wait, under the sender's lock.
svc_refused_box_empty() {
    local data="$1/data"
    svc_refused "$1" && [ -f "$data/.turn-ended" ] && [ ! -e "$data/.turn-open" ] || return 1
    printf '%s' "$2" | KEEPALIVE_BUSY_PATTERNS="${KEEPALIVE_BUSY_PATTERNS:-}" \
        python3 -I -S "$_LIB_COMMON_DIR/../standalone/pane_send.py" refused
}

svc_activation_stop_private_server() (
    local bot_dir="$1" expected="$2" tmpdir="$3" sessions session physical_tmpdir absent="${4:-refuse}"
    case "$absent" in refuse|retired|retired-purge) ;; *) return 3 ;; esac
    case "$bot_dir" in /*) ;; *) return 3 ;; esac
    case "$expected" in ''|*[!a-zA-Z0-9_.-]*) return 3 ;; esac
    case "$tmpdir" in /*) ;; *) return 3 ;; esac
    case "$tmpdir" in *$'\n'*|*$'\t'*) return 3 ;; esac
    export TMUX_TMPDIR="$tmpdir"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    [ "$(tmux_socket_for_bot "$bot_dir")" = "$expected" ] || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    if ! sessions=$(trap - ERR; LC_ALL=C bot_tmux "$expected" list-sessions -F '#{session_name}' 2>&1); then
        # Diagnostics classify the exact endpoint; they do not prove absence.
        # A full live-server backlog can also print no-server text.
        case "$absent" in retired|retired-purge) ;; *) return 3 ;; esac
        physical_tmpdir=$(cd "$tmpdir" 2>/dev/null && pwd -P) || physical_tmpdir="$tmpdir"
        case "$sessions" in
            "no server running on $tmpdir/tmux-$(id -u)/$expected"|\
            "no server running on $physical_tmpdir/tmux-$(id -u)/$expected"|\
            "error connecting to $tmpdir/tmux-$(id -u)/$expected (No such file or directory)"|\
            "error connecting to $physical_tmpdir/tmux-$(id -u)/$expected (No such file or directory)")
                if [ "$absent" = retired-purge ]; then
                    echo 'retired private server liveness is unverified; inspect the retained socket and bot session, then clean up manually before purge' >&2
                    return 3
                fi
                # Same named-socket proof as activation quiescence: lstat must
                # prove absence, or an owned socket must refuse a bounded
                # connection. Never unlink it or infer a host-wide quiet state.
                "${CLAUDLOBBY_NATIVE_PYTHON-python3}" -I -B - "$tmpdir/tmux-$(id -u)/$expected" <<'PY'
import os
import socket
import stat
import sys

try:
    path = sys.argv[1]
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        sys.exit(0)
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        sys.exit(3)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        try:
            probe.connect(path)
        except ConnectionRefusedError:
            sys.exit(0)
except OSError:
    pass
sys.exit(3)
PY
                return $? ;;
            *) return 3 ;;
        esac
    fi
    [ "$sessions" = "$session" ] || return 3
    printf 'effect-attempted\n'
    bot_tmux "$expected" kill-server || return 3
)

# Reuse the restart owner's readiness policy without invoking its fleet walk.
# Source only inside these cold activation calls, never the per-tool hot path.
svc_activation_bot_fence() (
    export CLAUDLOBBY_ROOT="$1"
    local bot_dir="$2" ceiling token override="${3:-}"
    [ -d "$bot_dir" ] && [ -r "$bot_dir/bot.conf" ] || return 3
    . "$_SUPERVISOR_LIB_DIR/rolling-restart.sh" || return 3
    if [ -n "$override" ]; then
        case "$override" in *[!0-9]*) return 3 ;; esac
        [ "$override" -gt 0 ] || return 3
        ceiling="$override"
    else
        ceiling=$(rr_bot_ceiling "$bot_dir") || return 3
    fi
    case "$ceiling" in ''|*[!0-9]*) return 3 ;; esac
    token=$(bridge_fence_write "$bot_dir") || return 3
    [ -n "$token" ] && grep -Fq -- "$token" "$bot_dir/logs/startup.log" || return 3
    printf '%s\t%s\n' "$ceiling" "$token"
)

svc_activation_bot_ready() (
    export CLAUDLOBBY_ROOT="$1"
    local bot_dir="$2" ceiling="$3" token="$4" tmpdir="${5:-}" declared_tmpdir socket session outcome=channel handle
    local started="$SECONDS" confirmation cli status
    case "$bot_dir:$tmpdir" in /*:/*) ;; *) return 3 ;; esac
    case "$ceiling" in ''|*[!0-9]*) return 3 ;; esac
    [ -n "$token" ] || return 3
    . "$_SUPERVISOR_LIB_DIR/rolling-restart.sh" || return 3
    declared_tmpdir=$(bot_conf_get_path "$bot_dir" TMUX_TMPDIR "") || return 3
    [ -n "$declared_tmpdir" ] && [ "$declared_tmpdir" = "$tmpdir" ] || return 3
    export TMUX_TMPDIR="$tmpdir"
    handle=$(bot_conf_get "$bot_dir" TELEGRAM_BOT_HANDLE "") || return 3
    if [ -z "$handle" ]; then
        outcome=no_handle
    elif bot_expects_no_token "$bot_dir"; then
        outcome=expected_no_token
    fi
    wait_bridge_ready "$bot_dir" "$ceiling" "$token" "$outcome" || {
        status=$?
        # Answered, and not ready: the caller names the missing token or the screen to the person.
        case "$WAIT_BRIDGE_READY_OUTCOME" in
            no_token) printf 'no-token\n'; return 0 ;;
            first-use*) printf '%s\n' "$WAIT_BRIDGE_READY_OUTCOME"; return 0 ;;
        esac
        return "$status"
    }
    socket=$(tmux_socket_for_bot "$bot_dir") || return 3
    [ -n "$socket" ] || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    cli=$(bot_conf_get_path "$bot_dir" CLAUDLOBBY_CLI "") || return 3
    while :; do
        check_tmux_session "$session" "$socket" || return 3
        confirmation=0
        "$cli" --root "$CLAUDLOBBY_ROOT" _native-session confirm "$bot_dir" "$socket" "$tmpdir" || confirmation=$?
        case "$confirmation" in
            0) break ;;
            # Only a retained launch waiting for its SessionStart hook, which Claude
            # does not run before its first-use screens are past.
            75) ! bot_first_use "$bot_dir" || return 0 ;;
            *) return 3 ;;
        esac
        # Share the original readiness ceiling, including the bridge wait.
        [ "$((SECONDS - started))" -lt "$ceiling" ] || return 3
        sleep 0.5
    done
    case "$WAIT_BRIDGE_READY_OUTCOME" in
        bridge) printf 'bridge-ready\n' ;;
        session) printf 'session-ready\n' ;;
        *) return 3 ;;
    esac
)

# Read-only enrollment observations. Catalog rows are tab-separated; native
# property output remains native output, parsed strictly by the inventory owner.
# List both search paths and loaded names: either list alone misses consumers.
svc_inventory_catalog() {
    local output path name rest uid manager domain
    printf 'manager\t%s\n' "$_OS"
    case "$_OS" in
        Linux)
            # Ask the running manager, not caller-dependent XDG defaults.
            # UnitPath is a space-separated property; unsupported escaping or
            # multiline output must refuse rather than hide a search directory.
            output=$(trap - ERR; systemctl --user show --property=UnitPath --value) || return 3
            case "$output" in ''|*$'\n'*|*$'\r'*|*$'\t'*|*\\*) return 3 ;; esac
            local -a unit_paths
            IFS=' ' read -r -a unit_paths <<< "$output"
            [ "${#unit_paths[@]}" -gt 0 ] || return 3
            for path in "${unit_paths[@]}"; do
                case "$path" in /*) ;; *) return 3 ;; esac
            done
            for path in "${unit_paths[@]}"; do
                printf 'directory\t%s\n' "$path"
            done
            # Directory reads can restrict both systemd listings to
            # exact service names. With no arguments retain the full catalog.
            for name in "$@"; do
                [[ "$name" =~ ^[a-zA-Z0-9_.][a-zA-Z0-9_.@:-]*\.service$ ]] || return 3
            done
            output=$(trap - ERR; systemctl --user list-unit-files --no-legend --no-pager --plain "$@") || return 3
            while read -r name rest; do
                [ -z "$name" ] || printf 'installed\t%s\n' "$name"
            done <<EOF
$output
EOF
            output=$(trap - ERR; systemctl --user list-units --all --no-legend --no-pager --plain "$@") || return 3
            while read -r name rest; do
                [ -z "$name" ] || printf 'loaded\t%s\n' "$name"
            done <<EOF
$output
EOF
            ;;
        Darwin)
            uid=$(trap - ERR; launchctl manageruid) || return 3
            case "$uid" in ''|*[!0-9]*) return 3 ;; esac
            manager=$(trap - ERR; launchctl managername) || return 3
            case "$manager" in Aqua) domain="gui/$uid" ;; Background) domain="user/$uid" ;; *) return 3 ;; esac
            printf 'domain\t%s\n' "$domain"
            printf 'directory\t%s\n' "$HOME/Library/LaunchAgents" /Library/LaunchAgents /System/Library/LaunchAgents
            # Its reader takes a carriage return for a line end, which would make one job two.
            output=$(trap - ERR; launchctl list) || return 3
            case "$output" in *$'\r'*) return 3 ;; esac
            printf '%s\n' "$output"
            ;;
        *) return 3 ;;
    esac
}

# A Background caller's current catalog omits the same user's GUI domain.
svc_inventory_gui_list() {
    [ "$_OS" = Darwin ] || return 3
    /bin/launchctl asuser "$(id -u)" /bin/launchctl list
}
