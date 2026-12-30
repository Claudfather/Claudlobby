#!/bin/bash
# Ask a bot's running session to save its handoff, and say what happened.
# `claudlobby bot handoff BOT` is the one caller, through the native adapter
# (supervisor.sh svc_activation_handoff), before a manager gives the bot a
# fresh session. The session keeps running. No service unit runs this script:
# a bot unit's ExecStop only stops the bot's private tmux server.
#
# Usage: pre-stop-handoff.sh /path/to/bot/dir --explicit
# --explicit is required: given a bot directory without it, the script refuses
# (rc 2). The stop mode the name comes from, which ran without it, is gone.
# A setup failure (no bot directory argument, no bot.conf, a tmux socket it
# cannot resolve) exits 1 with no marker. Once setup succeeds, one marker on
# stdout is the handoff outcome bot handoff reads: handoff-saved,
# handoff-skipped:recent, handoff-skipped:capability and
# handoff-skipped:no-session exit 0; handoff-timeout and handoff-unavailable
# exit 3.

set -euo pipefail

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib-common.sh
. "$LIB_DIR/lib-common.sh"

BOT_DIR="${1:?Usage: pre-stop-handoff.sh /path/to/bot/dir --explicit}"
case "${2:-}" in
    --explicit) ;;
    *) echo "pre-stop-handoff.sh: --explicit is required (usage: pre-stop-handoff.sh /path/to/bot/dir --explicit)" >&2; exit 2 ;;
esac

install_error_trap "$BOT_DIR"
load_bot_conf "$BOT_DIR"
TMUX_SESSION="$(tmux_session_name "$BOT_DIR")"
# Per-bot tmux server socket (see start-bot.sh) — handoff is sent on the bot's
# OWN server. Fail fast (like start-bot.sh) if it can't be resolved rather than
# aborting silently on errexit.
TMUX_SOCKET="$(tmux_socket_for_bot "$BOT_DIR")" || {
    echo "pre-stop-handoff.sh: cannot resolve tmux socket for $BOT_DIR (check BOT_SERVICE in bot.conf)" >&2
    exit 1
}

# Where the handoff lands (#2924). clauDNA 0.35 and later save the current
# session's own R/sessions/<native session ID>/handoff.md, R being the bot's
# composed CLAUDNA_STATE_DIR; earlier versions and other providers save
# <cwd>/.claude/session.md, where cwd is the bot's runtime dir (start-bot.sh
# `cd "$BOT_DIR"` before tmux). handoff_files names the session's own file
# alone once it exists, since the readers then read it alone, and both, its
# own first, until it does (#2927). A change to a named file is a save; the
# shared verifier then judges the file the readers read.
HANDOFF_FILES="$(handoff_files watch "$BOT_DIR")"

# rc 0 when a watched file is a symlink.
_handoff_redirected() {
    local file
    while IFS= read -r file; do
        if [ -L "$file" ]; then return 0; fi
    done <<EOF
$HANDOFF_FILES
EOF
    return 1
}

# Each watched file's checksum, else `absent`, one line per file; `unreadable`
# for a file it cannot read, which the caller refuses.
_handoff_sums() {
    local file
    while IFS= read -r file; do
        if [ -e "$file" ]; then cksum 2>/dev/null < "$file" || echo unreadable; else echo absent; fi
    done <<EOF
$HANDOFF_FILES
EOF
}

# rc 0 when a watched file was written under $1 seconds ago.
_handoff_written_within() {
    local file age
    while IFS= read -r file; do
        [ -f "$file" ] || continue
        age=$(( $(date +%s) - $(stat_mtime "$file" 2>/dev/null || echo 0) ))
        if [ "$age" -lt "$1" ]; then return 0; fi
    done <<EOF
$HANDOFF_FILES
EOF
    return 1
}

! _handoff_redirected || { echo "handoff-unavailable"; exit 3; }
_handoff_before="$(_handoff_sums)"
case "$_handoff_before" in *unreadable*) echo "handoff-unavailable"; exit 3 ;; esac

# The shared capture verifier judges both the file write and last_updated,
# in the current session's own file when it has one, else .claude/session.md
# (#2924). A recently written file can contain older context, with or without
# the activation reference envelope.
# It is asked through the CLI's private _handoff-files door: a managed
# installation has no interpreter beside its CLI that imports the package.
# No CLI, refusal or timeout means not recent; the normal handoff path follows.
_capture_recent_age() {
    case "${CLAUDLOBBY_CLI:-}" in
        /*) ;;
        *) echo "pre-stop-handoff.sh: no CLAUDLOBBY_CLI to read the capture; not recent" >&2; return 0 ;;
    esac
    with_timeout 5 "$CLAUDLOBBY_CLI" _handoff-files recent "$BOT_DIR"
}

_recent_age=""
if _handoff_written_within 300; then
    _recent_age="$(_capture_recent_age || true)"
    case "$_recent_age" in *[!0-9]*) _recent_age="" ;; esac
fi
if [ -n "$_recent_age" ]; then
    echo "handoff-skipped:recent"
    exit 0
fi

# Ask the running session for a handoff
if check_tmux_session "$TMUX_SESSION" "$TMUX_SOCKET"; then
    # Through pane_send_verified, not a bare send-keys: a swallowed Enter here
    # presents as the 30s timeout below with the session context silently lost,
    # which is the exact failure the verify-retry exists to catch. Verbatim send
    # (no sanitize, no 'set +H;') because the payload is a slash command.
    # Capability gate (#1163), the same predicate start-bot uses for resume —
    # one helper, not a second mechanism. Under `plugins.include_defaults: false`
    # a hardcoded command could not resolve here; the gate answers
    # handoff-skipped:capability instead of typing it.
    #
    # Fail OPEN, identically: only a positive finding of absence suppresses the
    # send. A wasted keystroke is visible and harmless; not sending when we
    # should have loses the handoff silently.
    _HANDOFF_CMD="${SESSION_HANDOFF_COMMAND-$_SESSION_HANDOFF_COMMAND_DEFAULT}"
    # `|| true` INSIDE the substitution and the status judged by VALUE (the
    # predicate's own table: rc 0 = available | unverifiable, rc 1 = no-command
    # | provider-absent): on bash 3.2 a function returning 1 as the last
    # command of a `$( )` fires the inherited ERR trap even under an `if` —
    # one phantom `script_error` per bot per restart, measured on the flip's
    # rolling restart (the #1460 class).
    _handoff_status="$(session_command_status "$_HANDOFF_CMD" "$BOT_DIR" || true)"
    case "$_handoff_status" in
        available|unverifiable) _handoff_inject=1 ;;
        *) _handoff_inject=0 ;;
    esac
    if [ "$_handoff_inject" -eq 1 ]; then
        pane_send_verified "$TMUX_SOCKET" "$TMUX_SESSION" "$_HANDOFF_CMD" || {
            echo "handoff-unavailable"; exit 3;
        }
    else
        echo "HANDOFF SKIP — no session-handoff capability [$_handoff_status]" >&2
        echo "handoff-skipped:capability"
        exit 0
    fi
    # Wait up to 30 seconds for handoff to complete
    for _ in $(seq 1 30); do
        if _handoff_written_within 60; then
            ! _handoff_redirected || { echo "handoff-unavailable"; exit 3; }
            _handoff_after="$(_handoff_sums)"
            case "$_handoff_after" in *unreadable*) echo "handoff-unavailable"; exit 3 ;; esac
            if [ "$_handoff_after" != "$_handoff_before" ]; then
                echo "handoff-saved"
                exit 0
            fi
        fi
        sleep 1
    done
    echo "handoff-timeout"
    exit 3
fi
echo "handoff-skipped:no-session"
exit 0
