#!/bin/bash
# signal-guard.sh — PreToolUse: refuse a Bash command that signals a process
# the caller did not start (#1069).
#
# WHY A HOOK. Every bot on a host runs as one user, so pkill, killall and a
# pid read back from ps, pgrep or $PPID can reach another bot. Worse, an
# orphaned job can be re-parented to the user manager, so a "parent" read back
# with ps -o ppid= can be the manager that runs every bot: a cleanup loop that
# killed a pattern match and its parent by pid stopped every bot on a host for
# 15 hours (#2158). Warnings were composed into every bot and did not stop it,
# and the host's bare Bash allow means no permission rule can refuse it.
#
# PROVENANCE, NOT VERB. Killing by pid is safe only for a pid the caller
# started, so signal-decide.py allows a signal only to the caller's own
# handles ($!, job specs, $$, a pid file) and refuses the rest. What it
# refuses, what it allows and what is out of its reach are stated once, in
# its docstring.
#
# FAILS OPEN, LOUDLY. A missing python3, an unparseable payload, or a
# decider that cannot answer allows the call and leaves a breadcrumb: refusing
# every kill fleet-wide on a broken install is worse than the hazard it guards.
set -uo pipefail

PLANE_EMIT_CLASS=hook   # a live Claude Code turn waits on its plane record: its socket deadline (#1693, claudlobby/_runtime_scripts/plane-emit.sh)

_allow() { exit 0; }   # no decision — normal permission flow applies

# --- prefilters, zero-fork up to 1,000 characters ----------------------------
# A payload naming none of kill, pkill, killall, skill or fuser cannot send a
# signal through any form the decider judges. Quotes and backslashes are
# stripped first, so a name split by quoting (k'ill', p"k"ill) or by a line
# continuation (the JSON text \\\n, deleted first) is still seen, and the
# word skills (a directory every bot names) is dropped, since no signal verb
# is a part of it. An ANSI-C string can spell a name in escapes,
# so a payload holding one goes to the decider whatever it names. The strip
# runs on bytes: a quote byte never occurs inside a UTF-8 sequence. One sed
# strips a payload of over 1,000 characters; bash strips a shorter one, and a
# longer one when sed cannot.
payload="$(cat)"
_bare_payload() {
    local LC_ALL=C
    _bare=
    [ "${#payload}" -le 1000 ] ||
        _bare="$(printf '%s' "$payload" | LC_ALL=C sed -e 's/\\\\\\n//g' -e "s/[\"'\\\\]//g" -e 's/[sS]kills//g')" ||
        _bare=
    [ -z "$_bare" ] || return 0
    _bare="${payload//\\\\\\n/}"; _bare="${_bare//[\"\'\\]/}"; _bare="${_bare//[sS]kills/}"
}
_bare_payload
case "$_bare" in
*kill*|*fuser*) ;;
*)
    case "$payload" in
    *"\$'"*) ;;
    *) _allow ;;
    esac
    ;;
esac
case "$payload" in
*Bash*) ;;
*) _allow ;;
esac

LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

_record() { # <message> — leave a breadcrumb
    # lib-common is sourced in a subshell: an `exit` inside it ends the subshell,
    # not this hook.
    (
        # shellcheck source=lib-common.sh
        . "$LIB_DIR/lib-common.sh" &&
            emit_script_error "" "signal-guard.sh" 1 "$1"
    ) >/dev/null 2>&1 || true
}

_bail() { # <reason> — fail open, but leave a breadcrumb
    _record "$1 — signal guard INACTIVE"
    _allow
}

_event() { # <event> <data_json> — count a refusal
    # A subshell, as in _bail.
    (
        # shellcheck source=lib-common.sh
        . "$LIB_DIR/lib-common.sh" &&
            emit_fleet_event "$1" signal-guard "$2"
    ) >/dev/null 2>&1 || true
}

_deny() { # <reason> — print the refusal; the caller then records it and exits
    # --rawfile and not -Rs, which can split a character between two of its blocks.
    _feed "$1" "${JQ[@]}" -nc --rawfile r /dev/stdin \
        '{hookSpecificOutput:{hookEventName:"PreToolUse",permissionDecision:"deny",permissionDecisionReason:($r|rtrimstr("\n"))}}'
}

_feed() { # <text> <command...> — the command reads the text through a pipe; its own status counts
    printf '%s\n' "$1" | "${@:2}"
    return "${PIPESTATUS[1]}"
}

PY_BIN="$(command -v python3 || true)"
[ -n "$PY_BIN" ] || _bail "python3 not available"
# -S -E -B: without a bot's Python settings, and no compiled file, which a full disk can cut short.
# Without jq, python3 reads the request and writes the answer: slower, the same answer.
JQ=(jq)
command -v jq >/dev/null 2>&1 || {
    JQ=("$PY_BIN" -S -E -B "$LIB_DIR/guard-json.py")
    [ -r "$LIB_DIR/guard-json.py" ] || _bail "jq not available and guard-json.py missing"
    # Recorded as the hook ends: the answer never waits for its record.
    trap 'LIB_COMMON_NO_SCRATCH=1 _record "jq not available — python3 does its work, so this only slows the signal guard, and does not switch it off; install jq"' EXIT
}
DECIDER="$LIB_DIR/signal-decide.py"
[ -r "$DECIDER" ] || _bail "signal-decide.py missing"

# One jq for both fields: another tool's call has no command to judge.
cmd="$(_feed "$payload" "${JQ[@]}" -r 'if .tool_name == "Bash" then .tool_input.command // empty else empty end' 2>/dev/null)" \
    || _bail "unparseable hook payload"
[ -n "$cmd" ] || _allow

verdict="$(_feed "$cmd" "$PY_BIN" -S -E -B "$DECIDER" 2>/dev/null)" || _bail "decider failed"
# kind, kinds, reason, with tabs between. The tabs added here leave a missing field empty.
rest="$verdict"$'\t\t'
kind="${rest%%$'\t'*}"; rest="${rest#*$'\t'}"
kinds="${rest%%$'\t'*}"; rest="${rest#*$'\t'}"
# What is left is the reason and the tabs added above. They go from the end, in one pass.
reason="${rest%$'\t'}"; reason="${reason%$'\t'}"

case "$kind" in
allow) _allow ;;
deny)
    [ -n "$reason" ] || _bail "decider returned no reason"
    _deny "$reason" || _bail "answer not built"
    # The record names the kinds of target refused, never the command.
    _event signal_guard_refused "$("${JQ[@]}" -nc --arg k "$kinds" '{kinds: ($k | split(","))}' 2>/dev/null || echo '{}')"
    exit 0
    ;;
esac
_bail "decider returned an unknown verdict"
