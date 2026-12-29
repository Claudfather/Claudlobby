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

# svc_bot_start_loop <unit>: one word for this unit's start, for the Python readers (host doctor). It is
# service_is_crash_looping's (lib-common.sh), and `overdue` where that says `starting` and
# service_is_starting no longer does: a start past its time. The watchdogs ask both. Reads only.
svc_bot_start_loop() (
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    service_is_crash_looping "$1" || true
    if [ "$CRASH_LOOP_VERDICT" = starting ] && ! service_is_starting "$1"; then
        CRASH_LOOP_VERDICT=overdue
    fi
    printf '%s\n' "$CRASH_LOOP_VERDICT"
)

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

# Read-only current-session verdict for an already active exact bot unit.
# Reuse start-bot's session-scoped bridge readiness predicate; a stale startup
# marker alone never proves this session is ready. A caller with the frozen
# installed path and target can also prove the exact native job inactive when
# its private socket is missing; native read failure remains unknown.
svc_bot_session_observe() (
    local bot_dir="$1" expected="$2" tmpdir="$3" installed="${4:-}" target="${5:-}"
    local actual session socket pane token state declared_tmpdir
    if [ -n "$installed" ] || [ -n "$target" ]; then
        [ -n "$installed" ] && [ -n "$target" ] || return 3
    fi
    case "$bot_dir:$tmpdir" in /*:/*) ;; *) return 3 ;; esac
    case "$expected" in ''|*[!a-zA-Z0-9_.-]*) return 3 ;; esac
    export TMUX_TMPDIR="$tmpdir"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    declared_tmpdir=$(bot_conf_get_path "$bot_dir" TMUX_TMPDIR "") || return 3
    [ -z "$declared_tmpdir" ] || [ "$declared_tmpdir" = "$tmpdir" ] || return 3
    actual=$(tmux_socket_for_bot "$bot_dir") || return 3
    [ "$actual" = "$expected" ] || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    socket="$tmpdir/tmux-$(id -u)/$expected"
    if [ ! -e "$socket" ] && [ ! -L "$socket" ]; then
        if [ -n "$installed" ] && [ -n "$target" ]; then
            _svc_activation_read "$installed" "$target" || { printf 'unknown\n'; return 0; }
            if [ "$SVC_ACT_ACTIVE" = inactive ]; then
                printf 'absent\n'; return 0
            fi
            printf 'unknown\n'; return 0
        fi
        # systemd's active/exited is the existing steady-state signal. During
        # active/running start-bot may simply not have created its socket yet;
        # launchd has no equivalent phase proof here, so neither is restarted.
        if [ "$_OS" = Linux ]; then
            _unit_start_facts "$expected.service"
            if [ "$_USF_ACTIVE/$_USF_SUB" = active/exited ]; then
                printf 'absent\n'; return 0
            fi
        fi
        printf 'unknown\n'; return 0
    fi
    [ -S "$socket" ] && [ -O "$socket" ] || { printf 'unknown\n'; return 0; }
    check_tmux_session "$session" "$expected" || { printf 'unknown\n'; return 0; }
    pane=$(bot_tmux "$expected" list-panes -t "$session" -F '#{pane_pid}' 2>/dev/null) || {
        printf 'unknown\n'; return 0;
    }
    case "$pane" in ''|*[!0-9]*) printf 'unknown\n'; return 0 ;; esac
    token=$(resolve_bot_telegram_token "$bot_dir" 2>/dev/null || true)
    state=$(wait_bridge_ready_state "$bot_dir" 0 "$pane" "$token" "$session" "$expected") || {
        printf 'unknown\n'; return 0;
    }
    case "$state" in up|no_handle|no_token) printf 'ready\n' ;; *) printf 'unknown\n' ;; esac
)

# svc_bot_first_use <bot_dir> <tmpdir>
# bot_first_use's line for a bot that runs, nothing for a window that shows none of
# the screens. claudlobby/first_use.py asks, and only of a launch whose session has not
# reported its start.
svc_bot_first_use() (
    case "$1:$2" in /*:/*) ;; *) return 3 ;; esac
    export TMUX_TMPDIR="$2"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    bot_first_use "$1" || return 0
)

# svc_bot_fresh_handoff <bot_dir> <handoff file>
# What a start of this bot would do with that handoff in a fresh session:
# fresh_handoff_verdict's word and the handoff's age in seconds, tab between.
# By the bot's own settings, read as start-bot.sh reads them: bot.conf, then the
# .env files. bot.conf keeps a value that is there already, so the caller's are
# put aside: a manager's session carries its own.
svc_bot_fresh_handoff() (
    case "$1:$2" in /*:/*) ;; *) return 3 ;; esac
    unset RESUME_MAX_AGE_S SESSION_RESUME_COMMAND CLAUDE_CONFIG_DIR
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    BOT_DIR="$1"
    load_bot_conf "$1" >/dev/null || return 3
    source_env_tiered 2>/dev/null || true
    fresh_handoff_verdict "$2" "$1"
    printf '%s\t%s\n' "$_FRESH_HANDOFF" "$_FRESH_HANDOFF_AGE"
)

# svc_refused <bot_dir>
# Has Claude refused this bot's sign-in, with no tool call since? A tool call
# means Claude answered (claudlobby/claude_signin.py reads the record the same way).
svc_refused() {
    [ -f "$1/data/.signed-out" ] && [ ! "$1/data/.last-tool-call" -nt "$1/data/.signed-out" ]
}

# What Claude Code counts under the box while a command or a helper runs in the
# background ("1 shell", "2 background tasks").
_SVC_BACKGROUND_RE='(^|[^0-9])[0-9]+ ((background )?(shell|agent|task|monitor|command)s?|[a-z]+ still running)([^a-z]|$)'

# _svc_counts_background <text under the box>
# Does Claude Code count work of this session there? The item with the left arrow
# ("← 1 agent") is no such work: it counts the background sessions of the whole login
# that wait for their person, so every bot shows it, for as long as they wait.
_svc_counts_background() {
    local under="$1"
    if [[ "$under" =~ '← '[0-9]+' agent's? ]]; then under=${under/"${BASH_REMATCH[0]}"/}; fi
    [[ "$under" =~ $_SVC_BACKGROUND_RE ]]
}

# svc_refused_box_empty <bot_dir> <pane_text>
# Is a bot Claude refused at an empty box, with nothing running? Its box holds a
# hint ("Once fixed, send a message"), not the bare prompt pane_is_idle looks
# for, so this asks for more: the refusal on record, the turn hooks' word that
# the last turn ended and none is open, and a screen with no running turn, menu,
# typed or queued text, and no background work, which Claude Code counts under
# the box ("1 shell"). The box must be that one line, with its bottom rule right
# under it: a draft can start with an empty line. The prompt itself is looked for last and the same way as
# the rest, so a look that cannot be made reads as not idle. Reads lib-common.sh's
# pane helpers, so load that first.
svc_refused_box_empty() {
    local data="$1/data" text="$2" region
    svc_refused "$1" && [ -f "$data/.turn-ended" ] && [ ! -e "$data/.turn-open" ] || return 1
    _pane_utf8_locale || return 1
    local -x LC_ALL="$_PANE_UTF8_LOCALE"
    region=$(pane_input_region "$text")
    [ -n "$region" ] || return 1
    if pane_is_busy "$text" || pane_is_menu "$text" || pane_is_held "$text" || pane_box_end_held "$text"; then return 1; fi
    if [[ "$text" == *'Press up to edit queued messages'* ]] || _svc_counts_background "$region" \
        || [[ "$region" =~ '· '[0-9]+' '[a-z] ]]; then
        return 1
    fi
    grep -qE '^[[:space:]]*─' <<<"$(trap - ERR; sed -n 2p <<<"$region")" || return 1
    grep -qE '^[[:space:]]*(❯|>)' <<<"$region"
}

# svc_stop_look <bot_dir> <label> <tmpdir>
# The look a stop takes before it stops a bot that may be in the middle of a step
# (claudlobby/bot_stop.py). Prints `none` when nothing is running, or the one thing
# the stop waits for: step, queued_message, background_command (then a tab and the
# program's name, when one is known), compaction, unsent_message, unreadable_screen.
#
# The turn marks decide, and the screen can only add a reason to wait: a hint in the
# box, a menu, a refused sign-in and a usage limit are all bots doing nothing, and a
# stop that insisted on an idle screen would wait on them for ever. A session that is
# gone runs nothing, whatever its marks say.
#
# The stop is on record before this runs, and every Claudlobby sender checks for it
# under the pane's send lock (lib-common.sh), so once this has held that lock, no
# message of ours can start a turn behind it.
svc_stop_look() (
    local bot_dir="$1" expected="$2" tmpdir="$3" session said ended settle wait out rc=0
    case "$bot_dir:$tmpdir" in /*:/*) ;; *) return 3 ;; esac
    case "$expected" in ''|*[!a-zA-Z0-9_.-]*) return 3 ;; esac
    export TMUX_TMPDIR="$tmpdir"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    [ "$(tmux_socket_for_bot "$bot_dir")" = "$expected" ] || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    if ! said=$(bot_tmux "$expected" has-session -t "=$session" 2>&1); then
        case "$said" in
            *'no server running'*|*"can't find session"*|*'No such file or directory'*) printf 'none\n' ;;
            *) printf 'unreadable_screen\n' ;;
        esac
        return 0
    fi
    # Between a turn's end and the start of one queued behind it there can be a moment
    # with no mark: let it pass, as compact_tick does. A bot that never had a turn, or
    # whose mark is in the future, waits for nothing.
    settle="${COMPACT_TURN_SETTLE_S:-10}"
    case "$settle" in ''|*[!0-9]*) settle=10 ;; esac
    settle=$((10#$settle))
    ended=$(stat_mtime "$bot_dir/data/.turn-ended" 2>/dev/null) || ended=0
    wait=$(( ended + settle - $(date +%s) ))
    if [ "$wait" -gt 0 ] && [ "$wait" -le "$settle" ] && [ ! -e "$bot_dir/data/.turn-open" ]; then
        sleep "$wait"
    fi
    out=$(_pane_with_send_lock look 5 "$expected" "$session" _svc_stop_look_locked "$bot_dir" "$expected" "$session") || rc=$?
    case "$rc" in
        0) printf '%s\n' "$out" ;;
        75) printf 'unsent_message\n' ;; # a sender is typing into the box now
        *) return 3 ;;
    esac
)

_svc_stop_look_locked() {
    local bot_dir="$1" socket="$2" session="$3" frame region fleet pid
    fleet=$(bot_conf_get "$bot_dir" FLEET_NAME "${FLEET_NAME:-}")
    if compaction_lease_left "$fleet" "$session" >/dev/null 2>&1; then printf 'compaction'; return 0; fi
    if [ -e "$bot_dir/data/.turn-open" ]; then printf 'step'; return 0; fi
    frame=$(pane_capture "$socket" "=$session:" 2>/dev/null) || frame=""
    if [ -z "${frame//[[:space:]]/}" ]; then printf 'unreadable_screen'; return 0; fi
    if LC_ALL=C grep -qE $'^([\xc2-\xdf][\x80-\xbf]|[\xe0-\xef][\x80-\xbf]{2}|[\xf0-\xf4][\x80-\xbf]{3}) +Compacting conversation' <<<"$frame"; then
        printf 'compaction'; return 0
    fi
    # The second test is an activity line of several words, as a task's own name gives
    # it, told from an answer by its elapsed time.
    if pane_is_busy "$frame" || LC_ALL=C grep -qE $'^[\xc2-\xf4][\x80-\xbf]+ +[^ ].*\xe2\x80\xa6 \\((running |[0-9]+[hms])' <<<"$frame"; then
        printf 'step'; return 0
    fi
    region=$(pane_input_region "$frame")
    case "${region%%$'\n'*}" in
        *'Press up to edit queued messages'*) printf 'queued_message'; return 0 ;;
    esac
    if pane_is_held "$frame" || pane_box_end_held "$frame"; then printf 'unsent_message'; return 0; fi
    # Under the box only: a hint in it may count tasks too.
    case "$region" in *$'\n'*) region="${region#*$'\n'}" ;; *) region="" ;; esac
    if _svc_counts_background "$region"; then
        pid=$(bot_tmux "$socket" list-panes -t "=$session:" -F '#{pane_pid}' 2>/dev/null) || pid=""
        printf 'background_command\t%s' "$(svc_background_name "$pid")"
        return 0
    fi
    printf 'none'
}

# svc_background_name <pane_pid>
# The name of the program a bot left running in the background, or nothing when that
# is not one name.
svc_background_name() {
    svc_background_command "$1" || true
}

# svc_background_command <pane_pid>
# Does a command that Claude Code started still run in this session? 0 when one does,
# with the name of its program, or with nothing when that is not one name; 1 when none
# does; 2 when the processes cannot be read. Claude Code runs a command in a shell that
# loads its own snapshot file; the program is that shell's child. Only the name is
# printed, never the arguments, which can hold a secret: some programs put them in
# their title, so it is the first word. A path with a space in it may be a folder name
# or a path and its arguments: nobody can tell, so that program has no name.
svc_background_command() {
    case "$1" in ''|*[!0-9]*) return 2 ;; esac
    { ps -axwwo pid=,ppid=,args= && echo '--' && ps -axo pid=,comm= && echo '=='; } 2>/dev/null | LC_ALL=C awk -v root="$1" '
        function below(at) {
            for (; at in up && at != root && at > 1; at = up[at]) ;
            return at == root
        }
        $0 == "--" { names = 1; next }
        $0 == "==" { whole = 1; next }
        !names { up[$1] = $2; if (index($0, "/shell-snapshots/")) shell[$1] = 1; next }
        { pid = $1; sub(/^ *[0-9]+ +/, ""); sub(/ +$/, ""); if (/^\/.* /) $0 = ""; sub(/ .*/, ""); sub(/^.*\//, ""); name[pid] = $0 }
        END {
            if (!whole) exit 2
            for (pid in shell) if (below(pid)) runs = 1
            for (pid in up) {
                if (!(up[pid] in shell) || pid in shell) continue
                if (below(pid) && name[pid] ~ /^[A-Za-z0-9._+-]+$/ && length(name[pid]) <= 64 && !seen[name[pid]]++) { n++; one = name[pid] }
            }
            if (n == 1) printf "%s", one
            exit !runs
        }'
}

# Exact native-session generation; hooks additionally prove their nearest
# Claude ancestor is this pane, so headless/subagent hooks cannot replace it.
svc_bot_native_session() (
    local bot_dir="$1" expected="$2" tmpdir="$3" caller="${4:-}" inspect="${5:-}" session pane created text region idle=unready actual started
    export TMUX_TMPDIR="$tmpdir"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    [ "$(tmux_socket_for_bot "$bot_dir")" = "$expected" ] || return 3
    [ "$(bot_conf_get_path "$bot_dir" TMUX_TMPDIR "")" = "$tmpdir" ] || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    pane=$(bot_tmux "$expected" list-panes -t "$session" -F '#{pane_pid}') || return 3
    created=$(bot_tmux "$expected" display-message -p -t "$session" '#{session_created}') || return 3
    case "$pane:$created" in *[!0-9:]*|:*|*:) return 3 ;; esac
    if [ -n "$caller" ]; then
        actual=$("$_SUPERVISOR_LIB_DIR/claude-session-pid.sh" --from "$caller") || return 3
        [ "$actual" = "$pane" ] || return 3
    fi
    text=$(pane_capture "$expected" "$session" -S -80) || return 3
    region=$(pane_input_region "$text")
    if [ -n "$region" ] && ! pane_is_busy "$text" && ! pane_is_menu "$text" \
            && { pane_is_idle "$text" || svc_refused_box_empty "$bot_dir" "$text"; } && ! pane_is_held "$text" \
            && [[ "$text" != *'Press up to edit queued messages'* ]]; then
        idle=idle
    fi
    [ "$(bot_tmux "$expected" list-panes -t "$session" -F '#{pane_pid}')" = "$pane" ] || return 3
    case "$inspect" in
        '') printf '%s\t%s\t%s\n' "$pane" "$created" "$idle" ;;
        start)
            case "$_OS" in
                Darwin)
                    started=$(LC_ALL=C TZ=UTC ps -p "$pane" -o lstart=) || return 3
                    started="${started#"${started%%[! ]*}"}" ;;
                Linux)
                    started=$("${CLAUDLOBBY_NATIVE_PYTHON-python3}" -I -B - "$pane" <<'PY'
import os
from pathlib import Path
import re
import sys
try:
    process = Path("/proc") / sys.argv[1]
    if process.stat().st_uid != os.getuid():
        raise ValueError()
    raw = (process / "stat").read_text()
    ticks = raw.rsplit(")", 1)[1].split()[19]
    machine = Path("/etc/machine-id").read_text().strip()
    namespace = os.readlink(process / "ns/pid")
    if (not ticks.isdigit() or not re.fullmatch(r"[0-9a-f]{32}", machine)
            or not re.fullmatch(r"pid:\[[0-9]+\]", namespace)
            or (process / "stat").read_text().rsplit(")", 1)[1].split()[19] != ticks):
        raise ValueError()
    print(ticks + ":linux:" + machine + ":" + namespace)
except (OSError, ValueError, IndexError):
    sys.exit(3)
PY
                    ) || return 3 ;;
                *) return 3 ;;
            esac
            [ -n "$started" ] || return 3
            printf '%s\t%s\t%s\t%s:%s\n' "$pane" "$created" "$idle" "$_OS" "$started" ;;
        *) return 3 ;;
    esac
)

# Submit exactly one explicit control to the selected bot's private session.
# The public owner has already proved the frozen bot.conf and native unit. Check
# that binding again here before touching tmux; never discover a pane by name.
svc_bot_control_exact() (
    local bot_dir="$1" expected="$2" tmpdir="$3" control="$4"
    local session
    case "$control" in interrupt|compact) ;; *) return 3 ;; esac
    [ "$(svc_bot_session_observe "$bot_dir" "$expected" "$tmpdir")" = ready ] || return 3
    export TMUX_TMPDIR="$tmpdir"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    if [ "$control" = interrupt ]; then
        # Esc requests one turn/tool cancellation without Ctrl-C's idle-prompt
        # exit behavior. Tmux submission does not verify Claude cancelled it.
        # It takes the pane's send lock (#2036): an Escape landing inside
        # another sender's chunks would act on that half-typed payload.
        pane_send_key "$expected" "$session" Escape interrupt || return 3
    else
        # Keep the existing chunked pane primitive, but disable its optional
        # Enter repair: this explicit control is never automatically resent.
        PANE_SEND_VERIFY_TICKS=0 pane_send_verified "$expected" "$session" /compact || return 3
    fi
    printf 'control-submitted\n'
)

# When a bot has no socket, verify its exact installed unit before
# reporting the session absent. The caller supplies the frozen path and target.
_svc_activation_unknown() {
    printf 'activation supervision unknown: %s\n' "$*" >&2
    return 3
}

# `mask --runtime` reports its own link as FragmentPath, not /dev/null. Accept
# only this user's exact runtime link for TARGET, and only to /dev/null.
_svc_activation_runtime_mask() {
    local link="$1" target="$2" runtime="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"
    case "$runtime" in /*) ;; *) return 1 ;; esac
    [ "$link" = "$runtime/systemd/user/$target" ] && [ -L "$link" ] && [ -O "${link%/*}" ] \
        && [ "$(readlink "$link")" = /dev/null ]
}

# The names a Linux activation read asks the manager about; anything else
# refuses before any manager call.
_svc_activation_linux_target() {
    case "$2" in *[!a-zA-Z0-9_.@-]*|'') return 3 ;; esac
    case "$2" in *.service|*.timer|*.socket|*.path) ;; *) return 3 ;; esac
    [ "${1##*/}" = "$2" ] || return 3
}

_svc_activation_read() {
    local file="$1" target="$2" output key value seen=" " uid manager pid status label extra count=0
    case "$file" in /*) ;; *) _svc_activation_unknown "installed path is not absolute"; return 3 ;; esac
    SVC_ACT_FILE_STATE=""; SVC_ACT_LOAD=""; SVC_ACT_ACTIVE=""; SVC_ACT_SUB=""; SVC_ACT_GROUP=""; SVC_ACT_PID="-"; SVC_ACT_JOB_PIDS=""
    SVC_ACT_MAIN_PID=""; SVC_ACT_CONTROL_PID=""
    case "$_OS" in
        Linux)
            _svc_activation_linux_target "$file" "$target" || return 3
            output=$(systemctl --user show --property=Id,LoadState,ActiveState,SubState,UnitFileState,FragmentPath,ControlGroup,MainPID,ControlPID "$target") || return 3
            local identity="" fragment=""
            while IFS='=' read -r key value; do
                case "$seen" in *" $key "*) return 3 ;; esac
                seen="$seen$key "
                case "$key" in
                    Id) identity="$value" ;;
                    LoadState) SVC_ACT_LOAD="$value" ;;
                    ActiveState) SVC_ACT_ACTIVE="$value" ;;
                    SubState) SVC_ACT_SUB="$value" ;;
                    UnitFileState) SVC_ACT_FILE_STATE="$value" ;;
                    FragmentPath) fragment="$value" ;;
                    ControlGroup) SVC_ACT_GROUP="$value" ;;
                    MainPID) SVC_ACT_MAIN_PID="$value" ;;
                    ControlPID) SVC_ACT_CONTROL_PID="$value" ;;
                    *) return 3 ;;
                esac
            done <<EOF
$output
EOF
            [ "$identity" = "$target" ] || return 3
            for key in Id LoadState ActiveState SubState UnitFileState FragmentPath; do
                case "$seen" in *" $key "*) ;; *) return 3 ;; esac
            done
            if [ "${target##*.}" = service ]; then
                for key in ControlGroup MainPID ControlPID; do
                    case "$seen" in *" $key "*) ;; *) return 3 ;; esac
                done
                case "$SVC_ACT_MAIN_PID:$SVC_ACT_CONTROL_PID" in
                    *[!0-9:]*|:*|*:) return 3 ;;
                esac
            fi
            case "$SVC_ACT_LOAD" in
                loaded) [ "$fragment" = "$file" ] || return 3 ;;
                masked) [ "$fragment" = /dev/null ] || _svc_activation_runtime_mask "$fragment" "$target" || return 3 ;;
                not-found) [ ! -e "$file" ] || return 3; SVC_ACT_FILE_STATE=not-found ;;
                *) return 3 ;;
            esac
            case "$SVC_ACT_SUB" in ''|*[!a-zA-Z0-9_-]*) return 3 ;; esac
            ;;
        Darwin)
            local domain="${target%/*}" name="${target##*/}"
            [ "${file##*/}" = "$name.plist" ] || return 3
            case "$name" in *[!a-zA-Z0-9_.-]*|'') return 3 ;; esac
            uid=$(launchctl manageruid) || return 3
            case "$uid" in ''|*[!0-9]*) return 3 ;; esac
            manager=$(launchctl managername) || return 3
            case "$domain:$manager" in "gui/$uid:Aqua"|"user/$uid:Background") ;; *) return 3 ;; esac
            # Unlike print/procinfo, list has a documented three-column format.
            # It queries the caller's domain, hence the explicit context proof.
            output=$(launchctl list) || return 3
            SVC_ACT_FILE_STATE=unchanged; SVC_ACT_LOAD=unloaded; SVC_ACT_ACTIVE=inactive
            while read -r pid status label extra; do
                if [ "$count" -eq 0 ]; then
                    [ "$pid $status $label $extra" = 'PID Status Label ' ] || return 3
                else
                    [ -z "$extra" ] && [ -n "$label" ] || return 3
                    case "$pid" in -) ;; ''|*[!0-9]*) return 3 ;; esac
                    case "${status#-}" in ''|*[!0-9]*) return 3 ;; esac
                    if [ "$pid" != - ]; then
                        [ "$pid" -gt 1 ] || return 3
                        SVC_ACT_JOB_PIDS="$SVC_ACT_JOB_PIDS $pid"
                    fi
                    if [ "$label" = "$name" ]; then
                        [ "$SVC_ACT_LOAD" = unloaded ] || return 3
                        SVC_ACT_LOAD=loaded
                        if [ "$pid" != - ]; then
                            [ "$pid" -gt 1 ] || return 3
                            SVC_ACT_PID="$pid"; SVC_ACT_ACTIVE=active
                        fi
                    fi
                fi
                count=$((count + 1))
            done <<EOF
$output
EOF
            ;;
        *) return 3 ;;
    esac
    case "$_OS:$SVC_ACT_ACTIVE" in
        Linux:active|Linux:inactive|Linux:failed|Linux:activating|Linux:deactivating|\
        Darwin:active|Darwin:inactive) ;;
        *) _svc_activation_unknown "$target ActiveState=$SVC_ACT_ACTIVE SubState=$SVC_ACT_SUB"; return 3 ;;
    esac
}

# bot handoff asks the running session for a handoff on its exact private tmux
# server; the session keeps running. Its one mode is explicit: there is no stop
# mode. The coordinator supplies paths/socket from frozen, verified unit
# ownership; no fleet walk or process-table search occurs.
svc_activation_handoff() (
    local bot_dir="$1" expected="$2" tmpdir="$3" mode="${4:-}" actual session sessions declared_tmpdir
    [ "$mode" = explicit ] || return 3
    [ -d "$bot_dir" ] || return 3
    case "$tmpdir" in /*) ;; *) return 3 ;; esac
    case "$tmpdir" in *$'\n'*|*$'\t'*) return 3 ;; esac
    export TMUX_TMPDIR="$tmpdir"
    . "$_SUPERVISOR_LIB_DIR/lib-common.sh" || return 3
    declared_tmpdir=$(bot_conf_get_path "$bot_dir" TMUX_TMPDIR "") || return 3
    [ -z "$declared_tmpdir" ] || [ "$declared_tmpdir" = "$tmpdir" ] || return 3
    actual=$(tmux_socket_for_bot "$bot_dir") || return 3
    [ "$actual" = "$expected" ] || return 3
    session=$(tmux_session_name "$bot_dir") || return 3
    sessions=$(bot_tmux "$expected" list-sessions -F '#{session_name}' 2>/dev/null) || return 3
    [ "$sessions" = "$session" ] || return 3
    "$_SUPERVISOR_LIB_DIR/pre-stop-handoff.sh" "$bot_dir" --explicit
)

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
