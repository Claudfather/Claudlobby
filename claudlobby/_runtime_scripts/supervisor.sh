#!/bin/bash
# claudlobby/_runtime_scripts/supervisor.sh — native supervisor adapter for legacy lifecycle callers
# and selected-release inventory, activation, bot, and host-job operations.
# Exact selected operations receive frozen installed paths and targets from
# the Python owner; they never derive identity from mutable bot.conf.
#
# Sourced by lib-common.sh immediately after detect_os runs, so every verb
# below uses the same OS selection. Exact readers refuse ambiguous ownership;
# mutation callers additionally enforce selected-release admission.
#
# keepalive.sh and spin-up/down-bot.sh use the action verbs below. Readers
# and installer bodies retain their separate contracts under #1607. The
# adapter is sourced and contract-tested
# (tests/test_supervisor_adapter.sh) against fake systemctl/launchctl
# binaries. tests/test_supervisor_ratchet.py fences every OTHER claudlobby/_runtime_scripts/ file's
# direct systemctl/launchctl calls at their current count — this file is the
# one place that count is allowed to grow, which is why it is excluded from
# that scan.
#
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
#   svc_enroll <bot_dir>          — installs + starts the composed unit.
#   svc_disenroll <bot_dir>       — removes supervision + the tmux server the
#                                    unit/plist cannot hook.
#
# Every verb resolves the OS through $_OS (set by detect_os). An OS neither
# Linux nor Darwin invokes no external binary and reports the fact in the
# shape each verb already defines (svc_is_registered returns 1; svc_kick /
# svc_enroll return 2) rather than guessing.
#
# bash 3.2 safe (tests/test_bash_parse.py covers claudlobby/_runtime_scripts/): no apostrophes inside
# $( ), printf '%s' for values, and every probing external call guarded with
# `|| true` where "not found" is a state, not an error — mirroring exactly
# which calls carry that guard in the source they were moved from. Action
# calls preserve their own status explicitly. Callers capture it to distinguish
# selection from failure, then restore their unguarded ERR/errexit boundary;
# capture must never turn a failed action into a second startup attempt.
#
# svc_enroll's sibling-script lookup is deliberately NOT $CLAUDLOBBY_ROOT/lib
# (see the comment beside this file's own source line in lib-common.sh for
# why): it is this file's own directory, self-derived from ${BASH_SOURCE[0]}
# exactly once, the same way lib-common.sh derives CLAUDLOBBY_ROOT from its
# own location rather than trusting an inherited variable. The `:=` form
# leaves a deliberate seam, and it is honoured in PRODUCTION too, not only in
# tests: any caller may pre-export _SUPERVISOR_LIB_DIR to redirect which
# installer svc_enroll executes. tests/test_supervisor_adapter.sh's hermetic
# svc_enroll cases use that same lever to point at a scratch dir of stand-in
# scripts rather than ever forking the real install-bot.sh, whose Darwin leg
# shells out to the absolute, unfakeable /bin/launchctl bootstrap -- a real
# call a hermetic test must never risk making.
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

# svc_bot_unit_owned_by <unit-file> <bot-dir>
# A label suffix is only a candidate, never ownership (#1811). Missing or
# unreadable ownership preserves the installed unit. Rc 2 is a parsed service
# without WorkingDirectory, and is useful only for foreign inventory. The reader is stdlib-only
# and reads WorkingDirectory; no unit content is sourced or executed.
svc_bot_unit_owned_by() {
    local unit="${1:?unit file required}" bot_dir="${2:?bot directory required}" rc=0 output=""
    local python="${CLAUDLOBBY_NATIVE_PYTHON-python3}"
    if command -v "$python" >/dev/null 2>&1; then
        # Settle the reader's status inside the substitution: Bash 3.2 fires
        # an inherited ERR trap there even when the outer assignment has ||.
        output="$(if "$python" "$_SUPERVISOR_LIB_DIR/bot-unit-owner.py" "$unit" "$bot_dir" 2>&1; then
                     printf '\n0'
                 else
                     printf '\n%s' "$?"
                 fi)"
        rc="${output##*$'\n'}"
        output="${output%$'\n'*}"
        # The reader has no output protocol. A traceback from a failed reader
        # must not be mistaken for its rc 1 (a known foreign owner).
        if [ -z "$output" ]; then
            case "$rc" in
                0|1|2) return "$rc" ;;
            esac
        fi
    fi
    printf 'unit ownership unknown; preserving %s (reader unavailable or unsupported unit)\n' "$unit" >&2
    return 3
}

# svc_unit_name <bot_dir>
# The shared label resolver. svc_is_registered builds on it;
# svc_kick and svc_disenroll read BOT_SERVICE inline, as the code they were
# moved from did, and svc_enroll needs no label at all. BOT_SERVICE is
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

# Request one already-loaded, inactive host timer's service. The selected
# publication and inventory owners check its bytes, scope and placement before
# this call; this final native read refuses a vanished or active unit. Never
# bootstrap, unmask or restart a resident process to satisfy a manual run.
svc_host_job_run_exact() {
    local file="$1" target="$2"
    [ -f "$file" ] || return 3
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_LOAD" = loaded ] || return 3
    case "$_OS" in
        Linux)
            case "$target" in *.service) ;; *) return 3 ;; esac
            case "$SVC_ACT_ACTIVE" in
                inactive) ;;
                failed) systemctl --user reset-failed "$target" || return $? ;;
                *) _svc_activation_unknown "$target ActiveState=$SVC_ACT_ACTIVE SubState=$SVC_ACT_SUB"; return 3 ;;
            esac
            printf 'invoking\n'
            systemctl --user start "$target" || return $?
            ;;
        Darwin)
            [ "$SVC_ACT_ACTIVE" = inactive ] || return 3
            printf 'invoking\n'
            launchctl kickstart "$target" || return $?
            ;;
        *) return 3 ;;
    esac
    printf 'run-requested\n'
}

# Fixed independent updater only. The Python owner verifies exact installed
# bytes and native overrides first. Neither verb enables, replaces or bounces
# a service; the updater must live outside the owner service process group.
# With "restart" as $3 it is the installation's other fixed job, the notice of
# a restart during an update: neither name ever passes for the other.
_svc_update_job_exact() {
    local file="$1" target="$2" label="${2##*/}" own='^com\.claudlobby\.update\.[0-9a-f]{16}'
    [ "${3:-}" != restart ] || own='^com\.claudlobby\.update\.restart\.[0-9a-f]{16}'
    case "$file" in /*) ;; *) return 3 ;; esac
    [ -f "$file" ] && [ ! -L "$file" ] || return 3
    case "$_OS" in
        Linux)
            [[ "$target" =~ $own\.service$ ]] || return 3
            [ "${file##*/}" = "$target" ] || return 3
            ;;
        Darwin)
            [[ "$label" =~ $own$ ]] || return 3
            [ "${file##*/}" = "$label.plist" ] || return 3
            _svc_inventory_domain "${target%/*}" || return 3
            ;;
        *) return 3 ;;
    esac
}

# Typed argv is required: systemctl show flattens the argument array with
# spaces, so its human-readable ExecStart cannot prove argument boundaries.
svc_update_job_exec() {
    local file="$1" target="$2" object
    [ "$_OS" = Linux ] || return 3
    _svc_update_job_exact "$file" "$target" || _svc_update_job_exact "$file" "$target" restart || return 3
    object="/org/freedesktop/systemd1/unit/${target//./_2e}"
    busctl --user --json=short --auto-start=no --allow-interactive-authorization=no --timeout=20 \
        get-property org.freedesktop.systemd1 "$object" org.freedesktop.systemd1.Service ExecStart
}

svc_update_job_enroll_exact() {
    local file="$1" target="$2"
    _svc_update_job_exact "$file" "$target" || return 3
    case "$_OS" in
        Linux)
            systemctl --user daemon-reload || return $?
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_LOAD" = loaded ] || return 3
            case "$SVC_ACT_ACTIVE" in
                active|activating) printf 'already-running\n'; return 0 ;;
                inactive|failed) printf 'enrolled\n'; return 0 ;;
                *) return 3 ;;
            esac
            ;;
        Darwin)
            _svc_activation_read "$file" "$target" || return 3
            if [ "$SVC_ACT_LOAD" = loaded ]; then
                case "$SVC_ACT_ACTIVE" in
                    active) printf 'already-running\n' ;;
                    inactive) printf 'already-enrolled\n' ;;
                    *) return 3 ;;
                esac
                return 0
            fi
            [ "$SVC_ACT_LOAD:$SVC_ACT_ACTIVE" = unloaded:inactive ] || return 3
            launchctl bootstrap "${target%/*}" "$file" || return $?
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_LOAD:$SVC_ACT_ACTIVE" = loaded:inactive ] || return 3
            printf 'enrolled\n'
            ;;
    esac
}

# The notice of a restart: the end of an update puts it in or takes it away. It
# starts with the computer, so the first verb starts nothing on Linux; launchd
# runs a job it takes in once, and that run finds no restart. The second one
# removes the installed file, whose exact bytes the Python owner has checked.
svc_restart_notice_enable_exact() {
    local file="$1" target="$2"
    _svc_update_job_exact "$file" "$target" restart || return 3
    case "$_OS" in
        Linux)
            systemctl --user daemon-reload || return $?
            systemctl --user enable "$target" >&2 || return $?
            ;;
        Darwin)
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_LOAD" = loaded ] || launchctl bootstrap "${target%/*}" "$file" || return $?
            ;;
    esac
    printf 'enabled\n'
}

svc_restart_notice_remove_exact() {
    local file="$1" target="$2"
    _svc_update_job_exact "$file" "$target" restart || return 3
    case "$_OS" in
        Linux) systemctl --user disable --now "$target" >&2 || return $? ;;
        Darwin)
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_LOAD" != loaded ] || launchctl bootout "$target" || return $?
            ;;
    esac
    rm -f -- "$file" || return $?
    [ "$_OS" != Linux ] || systemctl --user daemon-reload || return $?
    printf 'removed\n'
}

svc_update_job_run_exact() {
    local file="$1" target="$2"
    _svc_update_job_exact "$file" "$target" || return 3
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_LOAD" = loaded ] || return 3
    case "$SVC_ACT_ACTIVE" in
        active|activating) printf 'already-running\n'; return 0 ;;
        inactive) ;;
        failed)
            [ "$_OS" = Linux ] || return 3
            systemctl --user reset-failed "$target" || return $?
            ;;
        *) return 3 ;;
    esac
    case "$_OS" in
        Linux) systemctl --user start --no-block "$target" || return $? ;;
        Darwin) launchctl kickstart "$target" || return $? ;;
        *) return 3 ;;
    esac
    printf 'run-requested\n'
}

# svc_enroll <bot_dir>
# In THIS PR, a thin dispatcher onto the two existing installer scripts —
# install-bot-systemd.sh's sequence (stale-unit cleanup, copy the composed
# unit, daemon-reload, enable --now) and install-bot.sh's (stale-plist
# cleanup, copy, bootstrap) are NOT duplicated here; PR B moves those bodies
# in and turns the two scripts into wrappers around this verb. An
# unrecognized OS invokes neither script.
svc_enroll() {
    local bot_dir="${1:?Usage: svc_enroll <bot_dir>}"
    case "$_OS" in
        Linux)  "$_SUPERVISOR_LIB_DIR/install-bot-systemd.sh" "$bot_dir" ;;
        Darwin) "$_SUPERVISOR_LIB_DIR/install-bot.sh" "$bot_dir" ;;
        *)
            printf 'svc_enroll: unsupported OS (%s) -- nothing to enroll with\n' "$_OS" >&2
            return 2
            ;;
    esac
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

# Selected-release bot lifecycle. The Python owner supplies the exact source,
# saved installed placement and target from the active activation journal after
# checking the complete native inventory. These verbs never discover a label
# from mutable bot.conf and never remove a differently owned definition.
# SOURCE INSTALLED TARGET [BOT_DIR CAUSE [ask]]: the call that starts the unit notes
# CAUSE for its start-bot.sh (_svc_noted_start). With "ask", on Linux, systemd takes
# the start and answers at once: the unit may still wait out its delay.
svc_bot_enroll_exact() {
    local source="$1" installed="$2" target="$3" bot_dir="${4:-}" cause="${5:-}" ask="${6:-}" state
    case "$source" in /*) ;; *) return 3 ;; esac
    case "$installed" in /*) ;; *) return 3 ;; esac
    [ "${source##*/}" = "${installed##*/}" ] || return 3
    [ -d "${installed%/*}" ] && [ ! -L "${installed%/*}" ] || return 3
    [ -f "$source" ] && [ ! -L "$source" ] || return 3
    case "$_OS" in
        Linux) [ "$target" = "${source##*/}" ] && [ "${target##*.}" = service ] || return 3 ;;
        Darwin) [ "${target##*/}.plist" = "${source##*/}" ] || return 3 ;;
        *) return 3 ;;
    esac
    if [ -e "$installed" ] || [ -L "$installed" ]; then
        [ -f "$installed" ] && [ ! -L "$installed" ] && cmp -s "$source" "$installed" || return 3
    else
        cp -p "$source" "$installed" || return $?
    fi
    if [ "$_OS" = Linux ]; then
            systemctl --user daemon-reload || return $?
    fi
    state=$(svc_inventory_state "$installed" "$target") || return 3
    case "$_OS:$state" in
        Linux:*' loaded active')
            systemctl --user enable "$target" || return $?
            _svc_noted_start "$bot_dir" "$cause" systemctl --user restart ${ask:+--no-block} "$target" || return $?
            ;;
        Linux:*' loaded inactive')
            _svc_noted_start "$bot_dir" "$cause" systemctl --user enable --now ${ask:+--no-block} "$target" || return $?
            ;;
        Linux:*' loaded failed')
            systemctl --user reset-failed "$target" || return $?
            _svc_noted_start "$bot_dir" "$cause" systemctl --user enable --now ${ask:+--no-block} "$target" || return $?
            ;;
        Darwin:'unchanged unloaded inactive')
            _svc_noted_start "$bot_dir" "$cause" launchctl bootstrap "${target%/*}" "$installed" || return $? ;;
        Darwin:'unchanged loaded inactive'|Darwin:'unchanged loaded active')
            _svc_noted_start "$bot_dir" "$cause" launchctl kickstart -k "$target" || return $? ;;
        *) return 3 ;;
    esac
}

_svc_bot_definition_matches() {
    local source="$1" installed="$2"
    [ "${source##*/}" = "${installed##*/}" ] || return 3
    [ -d "${installed%/*}" ] && [ ! -L "${installed%/*}" ] || return 3
    [ -f "$source" ] && [ ! -L "$source" ] || return 3
    [ -f "$installed" ] && [ ! -L "$installed" ] && cmp -s "$source" "$installed" || return 3
}

# End the bot's private tmux server if its socket is there: BOT_DIR SOCKET TMPDIR.
_svc_bot_stop_private_server() {
    [ ! -S "$3/tmux-$(id -u)/$2" ] || svc_activation_stop_private_server "$1" "$2" "$3" retired || return 3
}

# FILE TARGET GROUP BOT_DIR SOCKET TMPDIR: after its stop a unit must read
# inactive before its file is removed. systemd keeps a failed unit even without
# its file, so that no later start or stop accepts it: reset a failed one here.
# A stop in the start delay leaves one, and so does a unit that had failed
# before the stop. No ExecStop runs for that one, so its session can still be
# running: end its tmux server first. All of it gets 10 s to settle, well inside
# the 30 s that the caller gives the whole stop. What is still left then, or
# cannot be read, refuses on stdout and keeps the file, so that the stop can be
# run again. With no stop on record, as in bot start --fresh, keepalive starts a
# bot that has its file and no session, so a unit can read activating here.
_svc_bot_settle_stopped() {
    local file="$1" target="$2" known="$3" settle=10 deadline ended="" pids why
    shift 3
    deadline=$((SECONDS + settle + 1))
    while :; do
        why=""
        if ! _svc_activation_read "$file" "$target"; then
            why='its state cannot be read'
        elif [ "$SVC_ACT_ACTIVE" = inactive ]; then
            return 0
        elif [ "$SVC_ACT_ACTIVE" != failed ]; then
            why="it reads $SVC_ACT_ACTIVE"
        elif [ -z "$ended" ] && ! { _svc_bot_stop_private_server "$@" && ended=1; }; then
            why='its tmux server cannot be ended'
        elif ! pids=$(_svc_stopped_members "$known"); then
            why='its processes cannot be read'
        else
            pids=$(printf '%s\n' "$SVC_ACT_MAIN_PID" "$SVC_ACT_CONTROL_PID" "$pids" \
                | awk '$1 > 0 && !seen[$1]++ { printf "%s%s", sep, $1; sep = " " }')
            [ -z "$pids" ] || why="it still has processes: $pids"
        fi
        [ -n "$why" ] || break
        [ "$SECONDS" -lt "$deadline" ] || {
            printf 'refused: %s was stopped, but %s s later %s; its unit file is kept\n' \
                "$target" "$settle" "$why"
            return 3
        }
        sleep 0.25
    done
    systemctl --user reset-failed "$target"
}

svc_bot_disenroll_exact() {
    local source="$1" installed="$2" target="$3" bot_dir="$4" socket="$5" tmpdir="$6" state link
    case "$source" in /*) ;; *) return 3 ;; esac
    case "$installed" in /*) ;; *) return 3 ;; esac
    case "$bot_dir" in /*) ;; *) return 3 ;; esac
    case "$tmpdir" in /*) ;; *) return 3 ;; esac
    _svc_bot_definition_matches "$source" "$installed" || return 3
    case "$socket" in ''|*[!a-zA-Z0-9_.-]*) return 3 ;; esac
    case "$_OS" in
        Linux) [ "$target" = "${source##*/}" ] && [ "${target##*.}" = service ] || return 3 ;;
        Darwin) [ "${target##*/}.plist" = "${source##*/}" ] || return 3 ;;
        *) return 3 ;;
    esac
    state=$(svc_inventory_state "$installed" "$target") || return 3
    # A launchd job can finish its start-bot wrapper while its private tmux
    # server remains live. With no job PID, caller ancestry cannot identify a
    # detached manager as external. Bootout of this exact inactive job has no
    # running launchd process to stop; public bot-stop admission separately
    # refuses the caller's own bot before reaching this adapter. Keep ancestry
    # proof for every active target and for Linux.
    case "$_OS:$state" in
        Darwin:'unchanged loaded inactive'|Darwin:'unchanged unloaded inactive') ;;
        *) svc_activation_assert_external "$installed" "$target" || return 3 ;;
    esac
    case "$_OS:$state" in
        Linux:*' loaded '*)
            link="${installed%/*}/default.target.wants/${installed##*/}"
            if [ -e "$link" ] || [ -L "$link" ]; then
                [ -L "$link" ] || return 3
                case "$(readlink "$link")" in "$installed"|"../${installed##*/}") ;; *) return 3 ;; esac
            fi
            printf 'effect-attempted\n'
            systemctl --user disable --now "$target" || return $?
            _svc_bot_settle_stopped "$installed" "$target" "$SVC_ACT_GROUP" "$bot_dir" "$socket" "$tmpdir" || return $?
            rm -f "$installed" "$link" || return $?
            systemctl --user daemon-reload || return $?
            ;;
        Darwin:'unchanged loaded '*)
            printf 'effect-attempted\n'
            _svc_bootout_and_wait "$installed" "$target" || return $?
            # The installation may have changed while waiting for unload.
            _svc_bot_definition_matches "$source" "$installed" || return 3
            rm -f "$installed" || return $?
            ;;
        Darwin:'unchanged unloaded inactive')
            printf 'effect-attempted\n'
            rm -f "$installed" || return $? ;;
        *) return 3 ;;
    esac
    # The exact unit is now disabled or booted out, so tmux's exact no-server
    # text for this socket is a stale file from a clean exit. A live matching
    # server is still stopped; any other answer refuses. The caller's
    # quiescence check then probes the socket independently.
    _svc_bot_stop_private_server "$bot_dir" "$socket" "$tmpdir" || return 3
    rm -f "$bot_dir/.tmux-env" || return $?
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
    unset RESUME_MAX_AGE_S SESSION_RESUME_COMMAND CLAUDE_CONFIG_DIR CLAUDE_CODE_PLUGIN_DIRS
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

# Private activation controls. FILE/TARGET come from the verified enrollment
# manifest, not a label glob. TARGET is a systemd basename (including suffix),
# or an explicit launchd gui/<uid>/<label> or user/<uid>/<label>.
# Snapshot stdout is three atoms: unit-file state, load state, active state.
# The activation owner journals it BEFORE parking installed systemd files; pause
# accepts a parked FILE, resume requires it restored. This adapter never removes
# source files or enablement links. Runtime masks do NOT survive reboot: durable
# activation/start admission belongs to the activation owner, not this adapter.
# Preflight EVERY target before parking any. Pause rechecks caller membership.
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

# Reload this user's manager once so observations see files the caller just
# restored (early adoption abort) or published (Linux phase publication).
# Never starts, stops or retries.
svc_activation_reload() {
    [ "$_OS" = Linux ] || { _svc_activation_unknown "reload is Linux-only"; return 3; }
    systemctl --user daemon-reload
}

# A higher-priority installed file hides a surviving runtime mask from load
# state. Remove only this user's exact mask link for TARGET; never start, stop
# or retry. Callers: early adoption abort, whose SAVED is the frozen originally
# unmasked state; and Linux phase publication, whose SAVED is the candidate's
# fresh snapshot, so its ownership proof is Python's frozen-original check.
svc_activation_clear_runtime_mask() {
    local file="$1" target="$2" saved="$3" link
    [ "$_OS" = Linux ] || { _svc_activation_unknown "runtime masks are Linux-only"; return 3; }
    _svc_activation_saved "$saved" || return 3
    [ "$SVC_ACT_OLD_LOAD" = loaded ] || { _svc_activation_unknown "$target was not originally unmasked"; return 3; }
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_LOAD" = loaded ] || { _svc_activation_unknown "$target restored file does not load"; return 3; }
    link="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/systemd/user/$target"
    if [ -e "$link" ] || [ -L "$link" ]; then
        _svc_activation_runtime_mask "$link" "$target" || { _svc_activation_unknown "$target runtime node is not a mask"; return 3; }
        systemctl --user unmask --runtime "$target" || return $?
        [ ! -e "$link" ] && [ ! -L "$link" ] || { _svc_activation_unknown "$target runtime mask remains"; return 3; }
        printf 'removed\n'
    else
        printf 'absent\n'
    fi
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_FILE_STATE $SVC_ACT_LOAD" = "$SVC_ACT_OLD_FILE $SVC_ACT_OLD_LOAD" ]
}

# svc_activation_retire FILE TARGET: end the pause of a unit whose definition the
# caller has removed for good, and prove that nothing is left of it. On Linux it
# removes only this user's exact runtime mask for TARGET; a restart may have
# taken that already. It also clears what systemd keeps of a last run that failed,
# once no process is left. It never starts or stops anything.
svc_activation_retire() {
    local file="$1" target="$2" link
    [ ! -e "$file" ] && [ ! -L "$file" ] || { _svc_activation_unknown "$target still has a definition"; return 3; }
    case "$_OS" in
        Linux)
            _svc_activation_linux_target "$file" "$target" || return 3
            link="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/systemd/user/$target"
            if [ -e "$link" ] || [ -L "$link" ]; then
                _svc_activation_runtime_mask "$link" "$target" || { _svc_activation_unknown "$target runtime node is not a mask"; return 3; }
                systemctl --user unmask --runtime "$target" || return $?
            fi
            systemctl --user daemon-reload || return $?
            _svc_activation_read "$file" "$target" || return 3
            # systemd keeps a failed unit after its file is gone until this command clears it.
            if [ "$SVC_ACT_LOAD:$SVC_ACT_ACTIVE:${SVC_ACT_MAIN_PID:-0}:${SVC_ACT_CONTROL_PID:-0}:$SVC_ACT_GROUP" = not-found:failed:0:0: ]; then
                systemctl --user reset-failed "$target" || return $?
            fi
            ;;
    esac
    _svc_activation_read "$file" "$target" || return 3
    case "$_OS:$SVC_ACT_LOAD:$SVC_ACT_ACTIVE" in
        Linux:not-found:inactive|Darwin:unloaded:inactive) return 0 ;;
    esac
    _svc_activation_unknown "$target is still there"
}

# The names a Linux activation read asks the manager about; anything else
# refuses before any manager call.
_svc_activation_linux_target() {
    case "$2" in *[!a-zA-Z0-9_.@-]*|'') return 3 ;; esac
    case "$2" in *.service|*.timer|*.socket|*.path) ;; *) return 3 ;; esac
    [ "${1##*/}" = "$2" ] || return 3
}

# The one property read behind _svc_activation_read on Linux, for one or more
# units: one block each, separated by a blank line.
_svc_activation_show() {
    systemctl --user show --property=Id,LoadState,ActiveState,SubState,UnitFileState,FragmentPath,ControlGroup,MainPID,ControlPID "$@"
}

# _svc_activation_show_each <target>...
# One _svc_activation_show of all these units. SVC_ACT_BLOCKS is then one block
# per unit, in order, or empty: another number of blocks, or a block that is
# empty or has no Id line, is no whole read of every unit.
_svc_activation_show_each() {
    local shown line block="" i=0 nl=$'\n'
    SVC_ACT_BLOCKS=()
    shown=$(_svc_activation_show "$@") || return 0
    while IFS= read -r line; do
        if [ -n "$line" ]; then
            block="${block:+$block$nl}$line"
        else
            SVC_ACT_BLOCKS[${#SVC_ACT_BLOCKS[@]}]="$block"; block=""
        fi
    done <<EOF
$shown
EOF
    SVC_ACT_BLOCKS[${#SVC_ACT_BLOCKS[@]}]="$block"
    [ "${#SVC_ACT_BLOCKS[@]}" -eq "$#" ] || SVC_ACT_BLOCKS=()
    while [ "$i" -lt "${#SVC_ACT_BLOCKS[@]}" ]; do
        case "$nl${SVC_ACT_BLOCKS[$i]}" in *"${nl}Id="*) i=$((i + 1)) ;; *) SVC_ACT_BLOCKS=() ;; esac
    done
}

# _svc_activation_read <file> <target> [shown]
# SHOWN, Linux only, is this unit's block of one _svc_activation_show_each; it
# is checked exactly as the read of this unit alone.
_svc_activation_read() {
    local file="$1" target="$2" output key value seen=" " uid manager pid status label extra count=0
    case "$file" in /*) ;; *) _svc_activation_unknown "installed path is not absolute"; return 3 ;; esac
    SVC_ACT_FILE_STATE=""; SVC_ACT_LOAD=""; SVC_ACT_ACTIVE=""; SVC_ACT_SUB=""; SVC_ACT_GROUP=""; SVC_ACT_PID="-"; SVC_ACT_JOB_PIDS=""
    SVC_ACT_MAIN_PID=""; SVC_ACT_CONTROL_PID=""
    case "$_OS" in
        Linux)
            _svc_activation_linux_target "$file" "$target" || return 3
            if [ "$#" -ge 3 ]; then
                output="$3"
            else
                output=$(_svc_activation_show "$target") || return 3
            fi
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

svc_activation_snapshot() {
    [ -f "$1" ] || { _svc_activation_unknown "missing installed file: $1"; return 3; }
    _svc_activation_read "$@" || { _svc_activation_unknown "$2 state"; return 3; }
    case "$SVC_ACT_FILE_STATE" in enabled|enabled-runtime|disabled|static|masked|masked-runtime|unchanged) ;; *) return 3 ;; esac
    printf '%s %s %s\n' "$SVC_ACT_FILE_STATE" "$SVC_ACT_LOAD" "$SVC_ACT_ACTIVE"
}

# _svc_activation_external_check <file> <target> [shown]
# What svc_activation_assert_external asks about one unit, from its state:
# SVC_ACT_CHECK is the supervisor-caller.py predicate (cgroup, unit or
# launchd) and SVC_ACT_CHECK_ARG its argument, or SVC_ACT_CHECK=rc and the
# status itself. A state that cannot be read says so and returns 3, with
# SVC_ACT_CHECK=unread.
_svc_activation_external_check() {
    local file="$1" target="$2"
    shift 2
    SVC_ACT_CHECK=unread; SVC_ACT_CHECK_ARG=3
    _svc_activation_read "$file" "$target" "$@" || { _svc_activation_unknown "$target state/domain"; return 3; }
    SVC_ACT_CHECK=rc; SVC_ACT_CHECK_ARG=0
    case "$_OS" in
        Linux)
            if [ -n "$SVC_ACT_GROUP" ]; then
                SVC_ACT_CHECK=cgroup; SVC_ACT_CHECK_ARG="$SVC_ACT_GROUP"
            elif [ "${target##*.}" = service ]; then
                case "$SVC_ACT_ACTIVE:$SVC_ACT_SUB:$SVC_ACT_MAIN_PID:$SVC_ACT_CONTROL_PID" in
                    activating:auto-restart:0:0|failed:*:0:0)
                        SVC_ACT_CHECK=unit; SVC_ACT_CHECK_ARG="$target"
                        ;;
                    active:*|activating:*|deactivating:*) SVC_ACT_CHECK_ARG=3 ;;
                esac
            fi
            ;;
        Darwin)
            # A detached/reparented child can lack the target's current PID in
            # its chain. Prove a different loaded job owns the chain, or block.
            SVC_ACT_CHECK=launchd; SVC_ACT_CHECK_ARG="$SVC_ACT_PID:$SVC_ACT_JOB_PIDS"
            ;;
        *) SVC_ACT_CHECK_ARG=3 ;;
    esac
}

# The status svc_activation_assert_external returns for TARGET, from the
# predicate status RC, saying why when it is not 0.
_svc_activation_external_verdict() {
    case "$2" in
        0) return 0 ;;
        1) printf 'activation refused: %s hosts the caller ancestry\n' "$1" >&2; return 1 ;;
        *) _svc_activation_unknown "$1 caller ancestry"; return 3 ;;
    esac
}

# rc 0 external, 1 hosted by this unit, 3 unable to establish either fact.
# Kernel ancestry/control-group data only: never BOT_SERVICE/env or argv text.
svc_activation_assert_external() {
    local file="$1" target="$2" caller="${3:-$$}" rc
    local python="${CLAUDLOBBY_NATIVE_PYTHON-python3}"
    _svc_activation_external_check "$file" "$target" || return 3
    rc="$SVC_ACT_CHECK_ARG"
    if [ "$SVC_ACT_CHECK" != rc ]; then
        rc=0
        "$python" "$_SUPERVISOR_LIB_DIR/supervisor-caller.py" "$SVC_ACT_CHECK" "$caller" "$SVC_ACT_CHECK_ARG" || rc=$?
    fi
    _svc_activation_external_verdict "$target" "$rc"
}

# svc_activation_assert_external_each <caller> <file> <target> [<file> <target>]...
# svc_activation_assert_external for each unit, in one process: one line per
# unit, in order, holding the status that verb returns for it (0, 1 or 3),
# with its messages. On Linux one show reads every unit when every target
# passes the single read's name checks and the show answers one block per
# target; otherwise each unit is read alone. One supervisor-caller.py answers
# every unit that needs a kernel ancestry check, reading that ancestry once.
svc_activation_assert_external_each() {
    local caller="${1:-}" python="${CLAUDLOBBY_NATIVE_PYTHON-python3}"
    local named="" line i=0 j=0 n output failed=3
    local -a files=() targets=() kinds=() statuses=() args=() asked=()
    [ "$#" -ge 3 ] && [ $(( ($# - 1) % 2 )) -eq 0 ] || return 3
    shift
    while [ "$#" -gt 0 ]; do
        files[${#files[@]}]="$1"; targets[${#targets[@]}]="$2"
        shift 2
    done
    n=${#targets[@]}
    SVC_ACT_BLOCKS=()
    if [ "$_OS" = Linux ]; then
        named=checked
        while [ "$i" -lt "$n" ]; do
            case "${files[$i]}" in /*) ;; *) named="" ;; esac
            case "${targets[$i]}" in -*) named="" ;; esac
            _svc_activation_linux_target "${files[$i]}" "${targets[$i]}" || named=""
            i=$((i + 1))
        done
        # Without a whole block for each, every unit is read alone.
        [ -z "$named" ] || _svc_activation_show_each "${targets[@]}"
    fi
    i=0
    while [ "$i" -lt "$n" ]; do
        if [ "${#SVC_ACT_BLOCKS[@]}" -eq "$n" ]; then
            _svc_activation_external_check "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}" || true
        else
            _svc_activation_external_check "${files[$i]}" "${targets[$i]}" || true
        fi
        kinds[$i]="$SVC_ACT_CHECK"; statuses[$i]="$SVC_ACT_CHECK_ARG"
        case "$SVC_ACT_CHECK" in
            rc|unread) ;;
            *) args[${#args[@]}]="$SVC_ACT_CHECK"; args[${#args[@]}]="$SVC_ACT_CHECK_ARG" ;;
        esac
        i=$((i + 1))
    done
    if [ "${#args[@]}" -gt 0 ]; then
        # A checker that fails gives each predicate its exit status, as it
        # would give one; one that answers other than one status per
        # predicate leaves each unknown.
        if output=$("$python" "$_SUPERVISOR_LIB_DIR/supervisor-caller.py" each "$caller" "${args[@]}"); then
            while IFS= read -r line; do
                asked[${#asked[@]}]="$line"
            done <<EOF
$output
EOF
            [ "${#asked[@]}" -eq $(( ${#args[@]} / 2 )) ] || asked=()
        else
            failed=$?
        fi
    fi
    i=0
    while [ "$i" -lt "$n" ]; do
        case "${kinds[$i]}" in
            unread) printf '3\n' ;;
            *)
                if [ "${kinds[$i]}" != rc ]; then
                    statuses[$i]="${asked[$j]:-$failed}"
                    j=$((j + 1))
                fi
                if _svc_activation_external_verdict "${targets[$i]}" "${statuses[$i]}"; then
                    printf '0\n'
                else
                    printf '%s\n' "$?"
                fi
                ;;
        esac
        i=$((i + 1))
    done
}

_svc_activation_saved() {
    local extra=""
    read -r SVC_ACT_OLD_FILE SVC_ACT_OLD_LOAD SVC_ACT_OLD_ACTIVE extra <<EOF
$1
EOF
    [ -z "$extra" ] || return 3
    case "$_OS:$SVC_ACT_OLD_FILE:$SVC_ACT_OLD_LOAD" in
        Linux:enabled:loaded|Linux:enabled-runtime:loaded|Linux:disabled:loaded|Linux:static:loaded|Linux:masked:masked|Linux:masked-runtime:masked|Darwin:unchanged:loaded|Darwin:unchanged:unloaded) ;;
        *) return 3 ;;
    esac
    case "$SVC_ACT_OLD_ACTIVE" in active|inactive) ;; *) return 3 ;; esac
    case "$SVC_ACT_OLD_LOAD:$SVC_ACT_OLD_ACTIVE" in masked:active|unloaded:active) return 3 ;; esac
}

svc_activation_pause() {
    local file="$1" target="$2" saved="$3" remaining=20 reset=0 owner="${5:-}" bot_group="" members
    case "$owner" in ""|timer-owned|bot-owned) ;; *) return 3 ;; esac
    case "$owner:$_OS" in
        timer-owned:Linux) [ "${target##*.}" = service ] || return 3 ;;
        bot-owned:Linux)
            [ "$#" = 8 ] && [ "$target" = "${7}.service" ] && [ "${file##*/}" = "$target" ] || return 3 ;;
        bot-owned:Darwin)
            [ "$#" = 8 ] && [ "${target##*/}" = "$7" ] && [ "${file##*/}" = "$7.plist" ] || return 3 ;;
        :*) ;;
        *) return 3 ;;
    esac
    _svc_activation_saved "$saved" || return 3
    svc_activation_assert_external "$file" "$target" "${4:-$$}" || return $?
    bot_group="$SVC_ACT_GROUP"
    case "$_OS" in
        Linux)
            # The enrollment owner parks higher-priority installed bytes first.
            # A successful command alone is not evidence that its mask won.
            case "$SVC_ACT_OLD_FILE" in masked|masked-runtime) ;;
                *) systemctl --user mask --runtime "$target" || return $? ;;
            esac
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_LOAD" = masked ] || { _svc_activation_unknown "$target mask did not take precedence"; return 3; }
            if [ "$owner" = bot-owned ]; then
                # The owner has already bound a fresh capture/stop intent. Keep
                # the verified mask in place while the subreaper loses its last
                # child; TERM alone cannot make that reaper exit.
                svc_activation_stop_private_server "$6" "$7" "$8" retired || return $?
            fi
            systemctl --user stop "$target" || return $?
            # systemctl may acknowledge a timer stop while the exact unit is
            # still deactivating. Observe its final state before publication.
            while :; do
                _svc_activation_read "$file" "$target" || return 3
                if [ "$SVC_ACT_LOAD" = masked ] && [ "$SVC_ACT_ACTIVE" = inactive ]; then
                    break
                fi
                # Parking a timer's service first fails the timer ("Unit to
                # trigger vanished"); stop does not clear that. Reset only this
                # exact masked, stopped timer, once; a failed service refuses.
                if [ "$reset" = 0 ] && [ "${target##*.}" = timer ] \
                        && [ "$SVC_ACT_LOAD:$SVC_ACT_ACTIVE" = masked:failed ]; then
                    systemctl --user reset-failed "$target" || return $?
                    reset=1
                    continue
                fi
                # The owner supplies this capability only from frozen timer
                # or admitted bot membership. Preserve the raw native failure.
                if [ "$reset" = 0 ] && { [ "$owner" = timer-owned ] || [ "$owner" = bot-owned ]; } \
                        && [ "$SVC_ACT_LOAD:$SVC_ACT_ACTIVE:$SVC_ACT_MAIN_PID:$SVC_ACT_CONTROL_PID" = masked:failed:0:0 ]; then
                    printf 'activation parking: %s raw state masked failed MainPID=0 ControlPID=0\n' "$target" >&2
                    if [ "$owner" = bot-owned ]; then
                        # Unknown or remaining children cannot be reset.
                        members=$(_svc_stopped_members "$bot_group") || return 3
                        [ -z "$members" ] || { _svc_activation_unknown "$target failed unit has remaining cgroup members"; return 3; }
                    fi
                    systemctl --user reset-failed "$target" || return $?
                    reset=1
                    continue
                fi
                [ "$remaining" -gt 0 ] || {
                    _svc_activation_unknown "$target did not settle after stop"; return 3;
                }
                remaining=$((remaining - 1))
                sleep 0.1 || return 3
            done
            ;;
        Darwin)
            if [ "$SVC_ACT_LOAD" != unloaded ]; then
                _svc_bootout_and_wait "$file" "$target" || return $?
            fi
            if [ "$owner" = bot-owned ]; then
                # The exited launch wrapper can leave its private tmux server
                # alive. Stop only the frozen bot endpoint after native unload.
                svc_activation_stop_private_server "$6" "$7" "$8" retired || return $?
            fi
            ;;
    esac
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_ACTIVE" = inactive ] || return 3
    case "$_OS:$SVC_ACT_LOAD" in Linux:masked|Darwin:unloaded) return 0 ;; *) return 3 ;; esac
}

# FILE TARGET SAVED [BOT_DIR CAUSE [ask]]: the call that starts a bot's unit notes
# CAUSE for its start-bot.sh (_svc_noted_start). With `ask`, Linux is asked for
# that start and it is not waited for: the unit's boot delay goes by meanwhile.
svc_activation_resume() {
    local file="$1" target="$2" saved="$3" bot_dir="${4:-}" cause="${5:-}" ask="${6:-}"
    [ -f "$file" ] || { _svc_activation_unknown "restore installed file before resume: $file"; return 3; }
    _svc_activation_saved "$saved" || return 3
    _svc_activation_read "$file" "$target" || return 3
    case "$_OS" in
        Linux)
            case "$SVC_ACT_OLD_FILE" in masked|masked-runtime) ;;
                *) systemctl --user unmask --runtime "$target" || return $? ;;
            esac
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_FILE_STATE $SVC_ACT_LOAD" = "$SVC_ACT_OLD_FILE $SVC_ACT_OLD_LOAD" ] || return 3
            if [ "$SVC_ACT_OLD_ACTIVE" = active ]; then
                _svc_noted_start "$bot_dir" "$cause" systemctl --user start ${ask:+--no-block} "$target" || return $?
            fi
            ;;
        Darwin)
            if [ "$SVC_ACT_OLD_LOAD" = loaded ] && [ "$SVC_ACT_LOAD" = unloaded ]; then
                _svc_noted_start "$bot_dir" "$cause" launchctl bootstrap "${target%/*}" "$file" || return $?
            fi
            ;;
    esac
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_LOAD" = "$SVC_ACT_OLD_LOAD" ] || return 3
    # Nothing can be said yet of a start that was only asked for.
    [ -z "$ask" ] || return 0
    # Restoring a launchd definition also restores its normal launch policy;
    # the activation owner sequences those starts and owns readiness checks.
    [ "$_OS" = Darwin ] || [ "$SVC_ACT_ACTIVE" = "$SVC_ACT_OLD_ACTIVE" ]
}

# Exact candidate start after the publication owner verified bytes and quiet
# ownership. The coordinator holds EX and arms the release-bound unit grant.
# No enable/install/discovery: timers are started by their exact .timer target.
# FILE TARGET [BOT_DIR CAUSE [ask]]: the call that starts a bot's unit notes CAUSE
# for its start-bot.sh (_svc_noted_start). `ask` is svc_activation_resume's.
svc_activation_start() {
    local file="$1" target="$2" bot_dir="${3:-}" cause="${4:-}" ask="${5:-}"
    [ -f "$file" ] || { _svc_activation_unknown "missing candidate: $file"; return 3; }
    case "$_OS" in
        Linux)
            case "$target" in *[!a-zA-Z0-9_.@-]*|'') return 3 ;; esac
            case "$target" in *.service|*.timer) ;; *) return 3 ;; esac
            [ "${file##*/}" = "$target" ] || return 3
            systemctl --user daemon-reload || return $?
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_ACTIVE" = inactive ] || return 3
            if [ "$SVC_ACT_LOAD" = masked ]; then
                [ "$SVC_ACT_FILE_STATE" = masked-runtime ] || return 3
                systemctl --user unmask --runtime "$target" || return $?
                systemctl --user daemon-reload || return $?
            fi
            # Publication removes the original pause's hidden runtime masks; a
            # surviving runtime node under a loaded candidate is never started.
            local link="${XDG_RUNTIME_DIR:-/run/user/$(id -u)}/systemd/user/$target"
            [ ! -e "$link" ] && [ ! -L "$link" ] || {
                _svc_activation_unknown "$target runtime mask survives publication"; return 3;
            }
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_LOAD $SVC_ACT_ACTIVE" = 'loaded inactive' ] || return 3
            _svc_noted_start "$bot_dir" "$cause" systemctl --user start ${ask:+--no-block} "$target" || return $?
            ;;
        Darwin)
            _svc_activation_read "$file" "$target" || return 3
            [ "$SVC_ACT_ACTIVE" = inactive ] || return 3
            if [ "$SVC_ACT_LOAD" = unloaded ]; then
                # RunAtLoad is allowed only inside the already-armed scope.
                _svc_noted_start "$bot_dir" "$cause" launchctl bootstrap "${target%/*}" "$file" || return $?
            else
                _svc_noted_start "$bot_dir" "$cause" launchctl kickstart "$target" || return $?
            fi
            ;;
        *) return 3 ;;
    esac
    printf 'start-requested\n' # native acknowledgement, not application readiness
}

# The three calls below are for many units at once, on Linux only: starting a
# call, and the manager reading all its units again after it, is most of what
# one unit costs. Each prints one line per unit, in order, and a line that
# starts with 0 says of its unit what the call for one unit says with status 0.
# Any other line, or any other status of the whole call, says nothing: the
# caller then asks for that unit by itself, and that call decides and says why.

# svc_activation_look_each <function> <file> <target> [<function> <file> <target>]...
# svc_inventory_state, svc_activation_snapshot or svc_activation_quiet (without
# a known cgroup or a wait) for each unit, from one show of them all: its
# status, a tab, its answer.
svc_activation_look_each() {
    local i=0 rc answer
    local -a asks=() files=() targets=()
    [ "$_OS" = Linux ] && [ "$#" -ge 3 ] && [ $(($# % 3)) -eq 0 ] || return 3
    while [ "$#" -gt 0 ]; do
        case "$1" in
            svc_inventory_state|svc_activation_snapshot) asks[${#asks[@]}]="$1" ;;
            svc_activation_quiet) asks[${#asks[@]}]=_svc_activation_quiet_look ;;
            *) return 3 ;;
        esac
        case "$3" in -*) return 3 ;; esac
        _svc_activation_linux_target "$2" "$3" || return 3
        files[${#files[@]}]="$2"; targets[${#targets[@]}]="$3"
        shift 3
    done
    _svc_activation_show_each "${targets[@]}"
    [ "${#SVC_ACT_BLOCKS[@]}" -gt 0 ] || return 3
    while [ "$i" -lt "${#targets[@]}" ]; do
        rc=0
        answer=$("${asks[$i]}" "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}") || rc=$?
        printf '%s\t%s\n' "$rc" "$answer"
        i=$((i + 1))
    done
}
_svc_activation_quiet_look() { _svc_activation_quiet_once "$1" "$2" "" "$3"; }

# svc_activation_pause_each <caller> <file> <target> [<file> <target>]...
# svc_activation_pause for timers, or for the services that they start: once
# none of them is seen to host CALLER, one mask takes them all, and once every
# mask is seen to hold, one stop names them all. The failure that the mask itself
# leaves on a waiting timer is cleared; a service that failed keeps its own turn.
svc_activation_pause_each() {
    local caller="${1:-}" i=0 answer
    local -a pairs=() files=() targets=() failed=()
    [ "$_OS" = Linux ] && [ "$#" -ge 3 ] && [ $(($# % 2)) -eq 1 ] || return 3
    shift
    pairs=("$@")
    while [ "$#" -gt 0 ]; do
        case "$2" in -*) return 3 ;; *.timer|*.service) ;; *) return 3 ;; esac
        _svc_activation_linux_target "$1" "$2" || return 3
        files[${#files[@]}]="$1"; targets[${#targets[@]}]="$2"
        shift 2
    done
    answer=$(svc_activation_assert_external_each "$caller" "${pairs[@]}") || return 3
    [ "$answer" = "$(printf '%.0s0\n' "${targets[@]}")" ] || return 3
    systemctl --user mask --runtime "${targets[@]}" >&2 || return $?
    _svc_activation_show_each "${targets[@]}"
    [ "${#SVC_ACT_BLOCKS[@]}" -gt 0 ] || return 3
    while [ "$i" -lt "${#targets[@]}" ]; do
        _svc_activation_read "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}" || return 3
        [ "$SVC_ACT_LOAD" = masked ] || { _svc_activation_unknown "${targets[$i]} mask did not take precedence"; return 3; }
        i=$((i + 1))
    done
    # Its status is about all of them together. Each unit's own state decides.
    systemctl --user stop "${targets[@]}" >&2 || true
    _svc_activation_show_each "${targets[@]}"
    # A masked timer has no unit to trigger, and systemd marks one that waited
    # as failed. As in svc_activation_pause, stop does not clear that.
    i=0
    while [ "$i" -lt "${#SVC_ACT_BLOCKS[@]}" ]; do
        if [ "${targets[$i]##*.}" = timer ] \
                && _svc_activation_read "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}" \
                && [ "$SVC_ACT_LOAD $SVC_ACT_ACTIVE" = 'masked failed' ]; then
            failed[${#failed[@]}]="${targets[$i]}"
        fi
        i=$((i + 1))
    done
    if [ "${#failed[@]}" -gt 0 ]; then
        systemctl --user reset-failed "${failed[@]}" >&2 || true
        _svc_activation_show_each "${targets[@]}"
    fi
    i=0
    while [ "$i" -lt "${#SVC_ACT_BLOCKS[@]}" ]; do
        if _svc_activation_read "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}" \
                && [ "$SVC_ACT_LOAD $SVC_ACT_ACTIVE" = 'masked inactive' ]; then
            printf '0\n'
        else
            printf '3\n'
        fi
        i=$((i + 1))
    done
}

# svc_activation_resume_each <file> <target> <saved> [<file> <target> <saved>]...
# svc_activation_resume for timers, or for the services that they start: one
# unmask takes them all, and once each is seen enabled and loaded as in SAVED,
# one start names those that ran.
svc_activation_resume_each() {
    local i=0
    local -a files=() targets=() saved=() starts=()
    [ "$_OS" = Linux ] && [ "$#" -ge 3 ] && [ $(($# % 3)) -eq 0 ] || return 3
    while [ "$#" -gt 0 ]; do
        [ -f "$1" ] || { _svc_activation_unknown "restore installed file before resume: $1"; return 3; }
        case "$2" in -*) return 3 ;; *.timer|*.service) ;; *) return 3 ;; esac
        _svc_activation_linux_target "$1" "$2" || return 3
        _svc_activation_saved "$3" && [ "$SVC_ACT_OLD_LOAD" = loaded ] || return 3
        [ "$SVC_ACT_OLD_ACTIVE" = inactive ] || starts[${#starts[@]}]="$2"
        files[${#files[@]}]="$1"; targets[${#targets[@]}]="$2"; saved[${#saved[@]}]="$3"
        shift 3
    done
    systemctl --user unmask --runtime "${targets[@]}" >&2 || return $?
    _svc_activation_show_each "${targets[@]}"
    [ "${#SVC_ACT_BLOCKS[@]}" -gt 0 ] || return 3
    while [ "$i" -lt "${#targets[@]}" ]; do
        _svc_activation_read "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}" || return 3
        [ "$SVC_ACT_FILE_STATE $SVC_ACT_LOAD" = "${saved[$i]% *}" ] || return 3
        i=$((i + 1))
    done
    # Its status is about all of them together. Each unit's own state decides.
    [ "${#starts[@]}" -eq 0 ] || systemctl --user start "${starts[@]}" >&2 || true
    _svc_activation_show_each "${targets[@]}"
    i=0
    while [ "$i" -lt "${#SVC_ACT_BLOCKS[@]}" ]; do
        if _svc_activation_read "${files[$i]}" "${targets[$i]}" "${SVC_ACT_BLOCKS[$i]}" \
                && [ "$SVC_ACT_FILE_STATE $SVC_ACT_LOAD $SVC_ACT_ACTIVE" = "${saved[$i]}" ]; then
            printf '0\n'
        else
            printf '3\n'
        fi
        i=$((i + 1))
    done
}

# Print the processes in a Linux v2 cgroup tree, one pid per line: none for an
# empty cgroup, or for one already removed (systemd removes an emptied unit's
# cgroup, and the kernel removes only an empty one, so a tree that vanishes
# while it is read was empty). rc 3 when a tree still present cannot be read.
_svc_cgroup_members() {
    local cgroup="$1" tree paths path
    case "$cgroup" in /*) ;; *) return 3 ;; esac
    case "$cgroup" in /|*..*|*$'\n'*) return 3 ;; esac
    [ -r /sys/fs/cgroup/cgroup.controllers ] || { _svc_activation_unknown 'cgroup v2 unavailable'; return 3; }
    tree="/sys/fs/cgroup$cgroup"
    [ -e "$tree" ] || return 0
    if [ -d "$tree" ] && [ -r "$tree/cgroup.procs" ] \
            && paths=$(find "$tree" -type f -name cgroup.procs -print 2>/dev/null) && [ -n "$paths" ]; then
        while IFS= read -r path; do
            cat "$path" 2>/dev/null || [ ! -e "$path" ] || return 3
        done <<EOF
$paths
EOF
        return 0
    fi
    [ ! -e "$tree" ] || return 3
}

# Print the processes left of a stopped unit that _svc_activation_read has just
# read. GROUP is its cgroup from before the stop, because systemd no longer
# reports one it has collected; when it is empty, the one reported now counts.
# rc 3 when the unit now reports another cgroup.
_svc_stopped_members() {
    local group="${1:-$SVC_ACT_GROUP}"
    [ "${SVC_ACT_GROUP:-$group}" = "$group" ] || return 3
    [ -z "$group" ] || _svc_cgroup_members "$group"
}

# One reading of the proof below. rc 0 prints the verdict, rc 3 refuses, and
# rc 4 means inactive with processes still in the cgroup named by
# _SVC_QUIET_CGROUP. A fourth argument is _svc_activation_read's SHOWN.
_svc_activation_quiet_once() {
    local file="$1" target="$2" known="${3:-}" cgroup members
    _svc_activation_read "$file" "$target" ${4:+"$4"} || return 3
    if [ "$_OS:$SVC_ACT_ACTIVE" != Linux:failed ]; then
        [ "$SVC_ACT_ACTIVE" = inactive ] || { _svc_activation_unknown "$target remains active"; return 3; }
    else
        [ "$SVC_ACT_MAIN_PID:$SVC_ACT_CONTROL_PID" = 0:0 ] && [ -z "$SVC_ACT_GROUP" ] || {
            _svc_activation_unknown "$target failed unit still has process witnesses"; return 3;
        }
    fi
    if [ "$_OS" = Linux ]; then
        cgroup="${known:-$SVC_ACT_GROUP}"
        if [ -n "$cgroup" ]; then
            members=$(_svc_cgroup_members "$cgroup") || return 3
            [ -z "$members" ] || { _SVC_QUIET_CGROUP="$cgroup"; return 4; }
            printf 'inactive\tcgroup-empty\n'; return 0
        fi
    fi
    printf 'inactive\tno-cgroup-witness\n'
}

# Native inactive plus exact Linux v2 cgroup emptiness, when a group is known.
# Darwin needs the caller's pre-stop PID/socket witnesses as well. This does
# not infer that arbitrary detached processes on the host are absent.
#
# SETTLE (seconds, 0 to 999, default 0) is for a caller that has just stopped
# the unit. With KillMode=process, systemd marks a bot unit inactive once its
# ExecStop returns, while the session it started is still exiting (#2227). Only
# that state is re-read, every 0.25 s, from the cgroup first seen, which stays
# the witness when systemd collects the emptied unit and stops reporting it.
# Processes left after SETTLE seconds still refuse; any other refusal returns
# at once, and without SETTLE the cgroup is read exactly once.
svc_activation_quiet() {
    local file="$1" target="$2" known="${3:-}" settle="${4:-0}" deadline rc
    case "$settle" in 0|[1-9]|[1-9][0-9]|[1-9][0-9][0-9]) ;; *) return 3 ;; esac
    deadline=$((SECONDS + settle + 1))
    while :; do
        rc=0; _svc_activation_quiet_once "$file" "$target" "$known" || rc=$?
        [ "$rc" = 4 ] || return "$rc"
        known="$_SVC_QUIET_CGROUP"
        if [ "$settle" = 0 ]; then
            _svc_activation_unknown "$target has remaining cgroup members"; return 3
        fi
        if [ "$SECONDS" -ge "$deadline" ]; then
            _svc_activation_unknown "$target has remaining cgroup members after ${settle}s"; return 3
        fi
        sleep 0.25 || return 3
    done
}

# How many processes are still in a stopped unit's Linux v2 cgroup (#2981). The
# quiet check above refuses while any are left, for that reason or another; this
# read counts them, so `bot stop` and the enrollment inventory can say that a
# stopped session is still exiting. Prints the count, 0 once systemd reports no
# cgroup for the unit. rc 3 when the unit is not inactive, when its state or its
# cgroup cannot be read, and on Darwin, which has no cgroup.
svc_activation_cgroup_members() {
    local file="$1" target="$2" members pid count=0
    [ "$_OS" = Linux ] || return 3
    _svc_activation_read "$file" "$target" || return 3
    [ "$SVC_ACT_ACTIVE" = inactive ] || return 3
    if [ -n "$SVC_ACT_GROUP" ]; then
        members=$(_svc_cgroup_members "$SVC_ACT_GROUP") || return 3
        while IFS= read -r pid; do
            [ -z "$pid" ] || count=$((count + 1))
        done <<EOF
$members
EOF
    fi
    printf '%s\n' "$count"
}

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

# One read-only domain proof per batch. Keep the individual print status
# and stderr: only a proved missing service can trigger the user-domain read.
svc_inventory_launchd_batch() {
    local domain="$1" name rc
    shift || return 3
    [ "$#" -gt 0 ] && [ "$#" -le 96 ] || return 3
    _svc_inventory_read_domain "$domain" || return 3
    for name in "$@"; do
        case "$name" in ''|*[!a-zA-Z0-9_.@:-]*) return 3 ;; esac
        rc=0
        launchctl print "$domain/$name" || rc=$?
        printf '\000%d\000' "$rc" || return 3
        printf '\000' >&2 || return 3
    done
}

svc_inventory_properties() {
    case "$_OS" in
        Linux)
            local name
            [ "$#" -gt 0 ] || return 3
            for name in "$@"; do
                [[ "$name" =~ ^([a-zA-Z0-9_.@:-]|\\x[0-9a-fA-F]{2})+$ ]] || return 3
                case "$name" in -*) return 3 ;; esac
            done
            systemctl --user show --property=Id,LoadState,ActiveState,UnitFileState,FragmentPath,WorkingDirectory,Environment,ExecStart,DropInPaths,NeedDaemonReload,Triggers,TriggeredBy "$@"
            ;;
        Darwin)
            # launchctl list in an Aqua session also reports same-UID user
            # services. This read-only inventory query may inspect either
            # domain; activation controls still require the manager domain.
            _svc_inventory_read_domain "${1%/*}" || return 3
            case "${1##*/}" in ''|*[!a-zA-Z0-9_.@:-]*) return 3 ;; esac
            launchctl print "$1"
            ;;
        *) return 3 ;;
    esac
}

# Native controls require exact caller-domain proof. Read-only print output is
# not an Apple API: the inventory owner validates the observed macOS grammar and
# refuses unknown shapes. These queries neither load nor alter a launchd job.
_svc_inventory_domain() {
    [ "$_OS" = Darwin ] || return 3
    local uid manager
    uid=$(launchctl manageruid) || return 3
    case "$uid" in ''|*[!0-9]*) return 3 ;; esac
    manager=$(launchctl managername) || return 3
    case "$1:$manager" in "gui/$uid:Aqua"|"user/$uid:Background") return 0 ;; *) return 3 ;; esac
}

# Read-only inventory may also inspect user services visible from Aqua. Keep
# control-domain proof separate: this helper never permits a native mutation.
_svc_inventory_read_domain() {
    [ "$_OS" = Darwin ] || return 3
    if ! _svc_inventory_domain "$1"; then
        local uid manager
        uid=$(launchctl manageruid) || return 3
        manager=$(launchctl managername) || return 3
        case "$uid" in ''|*[!0-9]*) return 3 ;; esac
        [ "$manager" = Aqua ] && [ "$1" = "user/$uid" ] || return 3
    fi
}

svc_inventory_disabled() {
    _svc_inventory_read_domain "$1" || return 3
    launchctl print-disabled "$1"
}

# A parked file is legitimate during activation recovery. Unlike snapshot,
# this query does not require source bytes to remain at the installed path.
svc_inventory_state() {
    _svc_activation_read "$@" || return 3
    printf '%s %s %s\n' "$SVC_ACT_FILE_STATE" "$SVC_ACT_LOAD" "$SVC_ACT_ACTIVE"
}

# The units the manager holds failed or between states, for the failed-units
# read (#2532), after the catalog's manager line. Linux: one systemctl show
# block per such unit, none when there is none. Darwin: launchctl list, the
# catalog's read, whose Status column is each job's last exit status. Reads
# only; which of these units are owned is the inventory owner's question.
svc_inventory_failed() {
    printf 'manager\t%s\n' "$_OS"
    case "$_OS" in
        Linux)
            local output name rest
            output=$(systemctl --user list-units --all --no-legend --no-pager --plain --full \
                --state=failed,activating,deactivating,reloading) || return 3
            set --
            while read -r name rest; do
                [ -z "$name" ] || set -- "$@" "$name"
            done <<EOF
$output
EOF
            [ "$#" -eq 0 ] || systemctl --user show \
                --property=Id,ActiveState,SubState,Result,ExecMainStatus -- "$@" || return 3
            ;;
        Darwin)
            launchctl list || return 3
            ;;
        *) return 3 ;;
    esac
}


# Job lifecycle reads/effects: the Python owner binds the complete committed
# family and retains process witnesses before calling these exact-unit doors.
_svc_job_child_policy() {
    local target="$1" output key value seen=" " mode="" sig="" send=""
    case "$_OS" in
        Linux)
            case "$target" in *.timer) return 0 ;; *.service) ;; *) return 3 ;; esac
            output=$(systemctl --user show --property=KillMode,KillSignal,SendSIGKILL "$target") || return 3
            while IFS='=' read -r key value; do
                case "$seen" in *" $key "*) return 3 ;; esac
                seen="$seen$key "
                case "$key" in
                    KillMode) mode="$value" ;; KillSignal) sig="$value" ;; SendSIGKILL) send="$value" ;;
                    *) return 3 ;;
                esac
            done <<EOF
$output
EOF
            [ "$mode:$sig:$send" = control-group:15:yes ] || return 3 ;;
        Darwin)
            local python="${CLAUDLOBBY_NATIVE_PYTHON-python3}"
            output=$(launchctl print "$target") || return 3
            printf '%s\n' "$output" | "$python" -I -c '
import sys
from pathlib import Path
native = Path(sys.argv[2]).resolve(strict=True)
if (native.name != "_runtime_scripts" or native.parent.name != "claudlobby"
        or not (native.parent / "job_operations.py").is_file()):
    raise SystemExit(3)
# The managed interpreter contains dependencies, not an editable core package.
sys.path.insert(0, str(native.parent.parent))
from claudlobby.job_operations import darwin_native_children_owned
try:
    allowed = darwin_native_children_owned(sys.stdin.read(), sys.argv[1])
except Exception:
    allowed = False
raise SystemExit(0 if allowed else 3)
' "$target" "$_SUPERVISOR_LIB_DIR" || return 3 ;;
        *) return 3 ;;
    esac
}

# launchd can acknowledge bootout before the job leaves the domain. Issue
# one stop, then observe only that target. Never infer unload from receipt.
# A running job can take the whole exit timeout launchd reports for it: the
# bootout sends SIGTERM, launchd sends SIGKILL that many seconds later, and
# start-bot.sh (bash 3.2 with an EXIT trap) acts on SIGTERM only once its
# current command substitution returns. Wait that long and one second more;
# without a reported timeout, two seconds.
_svc_bootout_and_wait() {
    local file="$1" target="$2" remaining=20 printed line
    printed=$(launchctl print "$target" 2>/dev/null) || printed=""
    while IFS= read -r line; do
        line="${line#"${line%%[![:space:]]*}"}"
        case "$line" in
            'exit timeout = '[1-9]|'exit timeout = '[1-9][0-9]|'exit timeout = '[1-9][0-9][0-9])
                remaining=$(( (${line#exit timeout = } + 1) * 10 )); break ;;
        esac
    done <<EOF
$printed
EOF
    launchctl bootout "$target" || return $?
    while :; do
        _svc_activation_read "$file" "$target" || {
            _svc_activation_unknown "$target state after bootout"; return 3;
        }
        if [ "$SVC_ACT_LOAD" = unloaded ] && [ "$SVC_ACT_ACTIVE" = inactive ]; then
            return 0
        fi
        [ "$remaining" -gt 0 ] || {
            _svc_activation_unknown "$target did not unload after bootout"; return 3;
        }
        remaining=$((remaining - 1))
        sleep 0.1 || {
            _svc_activation_unknown "$target post-bootout wait interrupted"; return 3;
        }
    done
}

svc_job_witness() {
    _svc_activation_read "$1" "$2" || return 3
    [ "$SVC_ACT_LOAD" = loaded ] || return 3
    _svc_job_child_policy "$2" || return 3
    case "$_OS" in
        Darwin)
            case "$SVC_ACT_PID" in -) printf 'pid\t0\ngroup\t\n' ;;
                *) printf 'pid\t%s\ngroup\t\n' "$SVC_ACT_PID" ;; esac ;;
        Linux) printf 'pid\t%s\ngroup\t%s\n' "${SVC_ACT_MAIN_PID:-0}" "$SVC_ACT_GROUP" ;;
        *) return 3 ;;
    esac
}

svc_job_stop_exact() {
    local source="$1" installed="$2" target="$3" expected="$4" pid
    case "$source:$installed" in /*:/*) ;; *) return 3 ;; esac
    [ "${source##*/}" = "${installed##*/}" ] || return 3
    [ -f "$source" ] && [ ! -L "$source" ] && [ -f "$installed" ] && [ ! -L "$installed" ] || return 3
    [ -d "${installed%/*}" ] && [ ! -L "${installed%/*}" ] && cmp -s "$source" "$installed" || return 3
    case "$expected" in ''|*[!0-9]*) return 3 ;; esac
    _svc_activation_read "$installed" "$target" || return 3
    [ "$SVC_ACT_LOAD" = loaded ] || return 3
    _svc_job_child_policy "$target" || return 3
    case "$_OS" in
        Darwin)
            pid="$SVC_ACT_PID"; [ "$pid" != - ] || pid=0
            [ "$pid" = "$expected" ] || return 3
            if [ "$pid" != 0 ]; then
                svc_activation_assert_external "$installed" "$target" || return 3
            fi
            printf 'effect-attempted\n'
            _svc_bootout_and_wait "$installed" "$target" || return $?
            ;;
        Linux)
            case "$target" in *.service|*.timer) ;; *) return 3 ;; esac
            svc_activation_assert_external "$installed" "$target" || return 3
            printf 'effect-attempted\n'
            # Timer first is a caller-owned complete-family invariant. Disable
            # also removes the exact enablement link; generated files remain.
            systemctl --user disable --now "$target" || return $? ;;
        *) return 3 ;;
    esac
    printf 'stopped\n'
}

svc_job_reload() {
    [ "$_OS" = Linux ] || return 3
    systemctl --user daemon-reload || return $?
    printf 'reloaded\n'
}
